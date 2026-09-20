"""История спредов между биржами: сборщик и хранилище.

Зачем. На Bybit и Gate расхождение цен одной пары бывает не мгновенным, а
устойчивым: LSKUSDT 17.09.2026 стоял на Bybit на 3.5% выше остальных бирж.
Входить в такое «на схождение» бессмысленно — оно висит неделями. Деньги в
другом: во всплесках сверх обычного уровня и в фандинге, который такой
перекос оплачивает. Чтобы отличить всплеск от обычного уровня, нужна история
расхождения по каждой паре бирж — её и собирает этот модуль.

Как. Раз в `SAMPLE_SEC` снимаются лучшие цены всех бирж массовыми запросами
(по запросу-два на биржу — отдельно по парам ничего не спрашивается). По
каждой общей паре с живым объёмом на каждой паре бирж считаются:

* `mid` — расхождение середин стаканов A − B, в % от общей середины, со знаком;
* `long_a` — спред входа «купить на A по аску, продать на B по биду», в %;
* `long_b` — обратный вход;
* `exit` — стоимость одного перехода через спред на обеих биржах, в %.

Замеры копятся в корзины по `BUCKET_SEC` и пишутся в SQLite: среднее,
минимум и максимум расхождения, лучшие спреды входа в обе стороны. Корзина в
15 минут переживает недели истории по тысячам пар в сотнях мегабайт, а
всплеск в минуту-другую в ней виден по максимуму.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
from array import array
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations
from pathlib import Path

from .exchanges import ExchangeError, get_adapter
from .exchanges.base import RateLimited

logger = logging.getLogger(__name__)

SAMPLE_SEC = 15.0
BUCKET_SEC = 900
# ~1600 пар бирж × 96 корзин в сутки ≈ 150 тыс. строк; 30 дней — около 300 МБ
RETENTION_DAYS = 30
# Пары тоньше этого на любой из двух бирж не пишем: мёртвые рынки дают
# «расхождение», которого не взять
MIN_VOLUME_USD = Decimal(50_000)
# Кто дальше — это разные контракты под одним тикером
MAX_GAP_PCT = 5.0
# Список пар по объёму пересчитывается не на каждом замере
ELIGIBLE_TTL_SEC = 60.0
# Устаревшие цены биржи в замер не идут: пропущенный опрос не должен
# выдавать старое расхождение за нынешнее
MAX_BOOK_AGE_SEC = 30.0
# Короткое окно: расхождение за последние два часа, замер к замеру. Корзины по
# 15 минут такие движения сглаживают, а живут они минутами — именно их и видно
# в чужих терминалах как «rolling z-score».
SHORT_WINDOW_SEC = 7200
SHORT_POINTS = int(SHORT_WINDOW_SEC / SAMPLE_SEC)
# Меньше этого считать среднее и разброс не по чему
MIN_SHORT_POINTS = 60

Key = tuple[str, str, str]   # (символ, биржа A, биржа B), A раньше B в списке бирж


@dataclass
class Sample:
    ts: float
    mid: float
    long_a: float
    long_b: float
    exit: float


def measure(a_bid: float, a_ask: float, b_bid: float, b_ask: float) -> tuple[float, float, float, float] | None:
    """Расхождение середин, спреды входа в обе стороны и стоимость перехода, в %."""
    if min(a_bid, a_ask, b_bid, b_ask) <= 0 or a_bid > a_ask or b_bid > b_ask:
        return None
    mid_a, mid_b = (a_bid + a_ask) / 2, (b_bid + b_ask) / 2
    ref = (mid_a + mid_b) / 2
    mid = (mid_a - mid_b) / ref * 100
    if abs(mid) > MAX_GAP_PCT:
        return None
    long_a = (b_bid - a_ask) / a_ask * 100
    long_b = (a_bid - b_ask) / b_ask * 100
    exit_cost = ((a_ask - a_bid) / 2 + (b_ask - b_bid) / 2) / ref * 100
    return mid, long_a, long_b, exit_cost


class Ring:
    """Последние N значений по паре: массив чисел вместо списка объектов.

    По 1600 парам бирж список питоновских чисел занял бы десятки мегабайт —
    на машине с гигабайтом это заметно. Массив double на 480 точек весит
    четыре килобайта.
    """

    __slots__ = ("values", "pos", "count")

    def __init__(self, size: int = SHORT_POINTS) -> None:
        self.values = array("d", [0.0]) * size
        self.pos = 0
        self.count = 0

    def add(self, value: float) -> None:
        self.values[self.pos] = value
        self.pos = (self.pos + 1) % len(self.values)
        self.count = min(self.count + 1, len(self.values))

    def stats(self) -> tuple[float, float, int] | None:
        """Среднее, стандартное отклонение и число точек окна."""
        n = self.count
        if n < MIN_SHORT_POINTS:
            return None
        size = len(self.values)
        start = (self.pos - n) % size
        total = 0.0
        for i in range(n):
            total += self.values[(start + i) % size]
        mean = total / n
        var = 0.0
        for i in range(n):
            d = self.values[(start + i) % size] - mean
            var += d * d
        return mean, math.sqrt(var / n), n


@dataclass
class Bucket:
    n: int = 0
    mid_sum: float = 0.0
    mid_min: float = float("inf")
    mid_max: float = float("-inf")
    long_a_max: float = float("-inf")
    long_b_max: float = float("-inf")
    exit_sum: float = 0.0

    def add(self, s: Sample) -> None:
        self.n += 1
        self.mid_sum += s.mid
        self.mid_min = min(self.mid_min, s.mid)
        self.mid_max = max(self.mid_max, s.mid)
        self.long_a_max = max(self.long_a_max, s.long_a)
        self.long_b_max = max(self.long_b_max, s.long_b)
        self.exit_sum += s.exit


# --- хранилище ---

SCHEMA = """
CREATE TABLE IF NOT EXISTS buckets (
    symbol TEXT NOT NULL,
    ex_a TEXT NOT NULL,
    ex_b TEXT NOT NULL,
    ts INTEGER NOT NULL,
    n INTEGER NOT NULL,
    mid_mean REAL NOT NULL,
    mid_min REAL NOT NULL,
    mid_max REAL NOT NULL,
    long_a_max REAL NOT NULL,
    long_b_max REAL NOT NULL,
    exit_mean REAL NOT NULL,
    PRIMARY KEY (symbol, ex_a, ex_b, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS buckets_ts ON buckets (ts);
"""


@dataclass(frozen=True)
class BucketRow:
    ts: int
    n: int
    mid_mean: float
    mid_min: float
    mid_max: float
    long_a_max: float
    long_b_max: float
    exit_mean: float


class BasisStore:
    """SQLite: корзина на строку. Пишется и читается из потока, не из цикла событий."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def write(self, ts: int, buckets: dict[Key, Bucket]) -> int:
        rows = [
            (s, a, b, ts, k.n, k.mid_sum / k.n, k.mid_min, k.mid_max, k.long_a_max, k.long_b_max, k.exit_sum / k.n)
            for (s, a, b), k in buckets.items()
            if k.n
        ]
        with self._connect() as db:
            db.executemany("INSERT OR REPLACE INTO buckets VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    def prune(self, before_ts: int) -> int:
        with self._connect() as db:
            return db.execute("DELETE FROM buckets WHERE ts < ?", (before_ts,)).rowcount

    def series(self, since_ts: int, keys: set[Key] | None = None) -> dict[Key, list[BucketRow]]:
        """Корзины с `since_ts`, сгруппированные по паре и биржам, по времени.

        `keys` ограничивает выборку. Анализатору корзины нужны только там, где
        свечей ещё нет, а без ограничения месяц корзин по всем парам — это
        сотни тысяч объектов в памяти на каждый разбор.
        """
        out: dict[Key, list[BucketRow]] = {}
        if keys is not None and not keys:
            return out
        with self._connect() as db:
            cursor = db.execute(
                "SELECT symbol, ex_a, ex_b, ts, n, mid_mean, mid_min, mid_max, long_a_max, long_b_max, exit_mean "
                "FROM buckets WHERE ts >= ? ORDER BY ts",
                (since_ts,),
            )
            for s, a, b, *rest in cursor:
                key = (s, a, b)
                if keys is not None and key not in keys:
                    continue
                out.setdefault(key, []).append(BucketRow(*rest))
        return out

    def pair(self, symbol: str, ex_a: str, ex_b: str, since_ts: int) -> list[BucketRow]:
        with self._connect() as db:
            cursor = db.execute(
                "SELECT ts, n, mid_mean, mid_min, mid_max, long_a_max, long_b_max, exit_mean FROM buckets "
                "WHERE symbol = ? AND ex_a = ? AND ex_b = ? AND ts >= ? ORDER BY ts",
                (symbol, ex_a, ex_b, since_ts),
            )
            return [BucketRow(*row) for row in cursor]


_stores: dict[str, BasisStore] = {}
_root: Path | None = None


def configure_root(path: Path | str | None) -> None:
    global _root
    _root = Path(path) if path else None
    _stores.clear()


def store_for(network: str) -> BasisStore:
    if network not in _stores:
        if _root is not None:
            root = _root
        else:
            from .config import get_settings

            root = Path(get_settings().journal_path).parent
        _stores[network] = BasisStore(root / f"basis-{network}.sqlite")
    return _stores[network]


# --- сборщик ---


@dataclass
class BasisStatus:
    network: str = ""
    running: bool = False
    samples: int = 0
    last_sample_at: float | None = None
    pairs: int = 0                      # пар бирж × символов в последнем замере
    buckets_written: int = 0
    last_error: str | None = None
    exchanges: dict[str, str | None] = field(default_factory=dict)   # биржа → ошибка


class BasisCollector:
    def __init__(self, exchanges: tuple[str, ...], clock=time.time) -> None:
        self.exchanges = exchanges
        self._clock = clock
        self.status = BasisStatus()
        self.latest: dict[Key, Sample] = {}
        # Расхождение за последние два часа по каждой паре бирж
        self.recent: dict[Key, Ring] = {}
        self._buckets: dict[Key, Bucket] = {}
        self._bucket_ts: int | None = None
        self._eligible: dict[tuple[str, str], set[str]] = {}
        self._eligible_at = 0.0
        self._pruned_day: int | None = None
        self._network: str | None = None
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
            self.status.running = True

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self.status.running = False

    async def _run(self) -> None:
        while True:
            started = self._clock()
            try:
                await self.sample()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status.last_error = str(exc) or type(exc).__name__
                logger.warning("история спредов: %s", self.status.last_error)
            await asyncio.sleep(max(1.0, SAMPLE_SEC - (self._clock() - started)))

    async def _refresh_eligible(self) -> None:
        """Какие пары писать: общие, к USDT, с объёмом на обеих биржах."""
        from .universe import candidates

        if self._clock() - self._eligible_at < ELIGIBLE_TTL_SEC and self._eligible:
            return
        eligible: dict[tuple[str, str], set[str]] = {}
        for ex_a, ex_b in combinations(self.exchanges, 2):
            try:
                cands = await candidates(ex_a, ex_b)
            except ExchangeError as exc:
                self.status.exchanges[f"{ex_a}-{ex_b}"] = str(exc)
                continue
            self.status.exchanges[f"{ex_a}-{ex_b}"] = None
            eligible[(ex_a, ex_b)] = {
                c.symbol for c in cands if c.volume_usd >= MIN_VOLUME_USD and not c.mismatch
            }
        self._eligible, self._eligible_at = eligible, self._clock()

    async def _tops(self) -> dict[str, dict[str, tuple[float, float]]]:
        async def one(exchange: str) -> tuple[str, dict[str, tuple[float, float]]]:
            try:
                items = await get_adapter(exchange).book_tickers()
            except RateLimited as exc:
                self.status.exchanges[exchange] = str(exc)
                return exchange, {}
            except ExchangeError as exc:
                self.status.exchanges[exchange] = str(exc)
                return exchange, {}
            self.status.exchanges[exchange] = None
            tops = {}
            for item in items:
                try:
                    tops[item["symbol"]] = (float(item["bidPrice"]), float(item["askPrice"]))
                except (KeyError, TypeError, ValueError):
                    continue
            return exchange, tops

        return dict(await asyncio.gather(*(one(ex) for ex in self.exchanges)))

    async def sample(self) -> None:
        from .network import current

        network = current()
        if network != self._network:
            # Другая сеть — другой рынок: недописанные корзины старой сети
            # в новую базу не кладём, ошибки старых хостов не показываем
            self._buckets, self._bucket_ts, self.latest = {}, None, {}
            self.recent = {}
            self.status.exchanges = {}
            self._eligible_at = 0.0
            self._network = network
        self.status.network = network

        await self._refresh_eligible()
        tops = await self._tops()
        now = self._clock()
        bucket_ts = int(now // BUCKET_SEC * BUCKET_SEC)
        if self._bucket_ts is not None and bucket_ts != self._bucket_ts and self._buckets:
            await self._flush(network)
        self._bucket_ts = bucket_ts

        count = 0
        for (ex_a, ex_b), symbols in self._eligible.items():
            tops_a, tops_b = tops.get(ex_a, {}), tops.get(ex_b, {})
            for symbol in symbols:
                a, b = tops_a.get(symbol), tops_b.get(symbol)
                if a is None or b is None:
                    continue
                measured = measure(a[0], a[1], b[0], b[1])
                if measured is None:
                    continue
                sample = Sample(now, *measured)
                key = (symbol, ex_a, ex_b)
                self.latest[key] = sample
                self.recent.setdefault(key, Ring()).add(sample.mid)
                self._buckets.setdefault(key, Bucket()).add(sample)
                count += 1

        # Пара, по которой цен давно нет, из «сейчас» уходит
        stale = [k for k, s in self.latest.items() if now - s.ts > MAX_BOOK_AGE_SEC]
        for key in stale:
            del self.latest[key]
            self.recent.pop(key, None)

        st = self.status
        st.samples += 1
        st.pairs = count
        st.last_sample_at = now
        st.last_error = None

    def short_stats(self, key: Key) -> tuple[float, float, int] | None:
        """Среднее и разброс расхождения за короткое окно. None — данных мало."""
        ring = self.recent.get(key)
        return ring.stats() if ring is not None else None

    async def _flush(self, network: str) -> None:
        buckets, ts = self._buckets, self._bucket_ts
        self._buckets = {}
        if ts is None:
            return
        store = store_for(network)
        written = await asyncio.to_thread(store.write, ts, buckets)
        self.status.buckets_written += written
        day = int(self._clock() // 86400)
        if day != self._pruned_day:
            self._pruned_day = day
            await asyncio.to_thread(store.prune, int(self._clock()) - RETENTION_DAYS * 86400)


def _all_exchanges() -> tuple[str, ...]:
    from .exchanges.registry import list_adapters

    return tuple(list_adapters())


collector = BasisCollector(_all_exchanges())
