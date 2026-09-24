"""Фандинг-фарм: история ставок по общим парам и поиск стабильной разницы.

Идея — не ловить схождение цен, а держать парную позицию днями: лонг там, где
фандинг ниже, шорт там, где выше. Цены ног компенсируют друг друга, а разница
ставок капает каждую выплату. Имеет смысл, только если разница устойчива: одна
сильная выплата ничего не значит, если завтра знак сменится.

Что отдают биржи (проверено 15.09.2026 на боевых сетях):

* `GET /fapi/v1/fundingRate` у обеих — история с листинга инструмента:
  BTCUSDT на Binance с 2019 года, на Aster с 2021-го. До 1000 строк за запрос
  при заданном `startTime`; `startTime=0` обе биржи игнорируют и отдают
  последние записи, поэтому окно всегда начинается с реальной даты.
* Заголовка с израсходованным весом на этот эндпоинт нет. У Binance на него
  отдельный лимит — 500 запросов за 5 минут с IP, у Aster лимит неизвестен.
  Поэтому история качается медленно, по одному запросу с паузой.
* Интервалы выплат у одной пары могут различаться: из 549 общих пар у 37 —
  например, 8 часов на Binance и час на Aster. Ставки за выплату сравнивать
  нельзя, поэтому всё считается суммой за сутки.
* Общая история пары начинается с листинга на второй бирже: LSKUSDT на Binance
  с 2024 года, на Aster — с сентября 2026-го. Пара без достаточной общей
  истории в кандидаты не попадает.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .exchanges import ExchangeError, get_adapter
from .exchanges.base import DEFAULT_FEES, RateLimited

logger = logging.getLogger(__name__)

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
FUNDING_PATH = "/fapi/v1/fundingRate"
INFO_PATH = "/fapi/v1/fundingInfo"

# Сколько истории держим и максимальное окно анализа
HISTORY_DAYS = 90
# Пауза между запросами: около 85 в минуту, заметно ниже 500 за 5 минут Binance
REQUEST_PAUSE_SEC = 0.7
# Hyperliquid считает вес: история фандинга по монете стоит 20 и больше при
# лимите 1200 в минуту
REQUEST_PAUSE_BY_EXCHANGE = {"hyperliquid": 4.0}
CYCLE_SEC = 600.0
# Выплата появляется в истории не мгновенно — даём ей минуту
FRESH_GRACE_MS = 60_000
# Историю собираем шире, чем показываем: порог объёма в интерфейсе можно
# опустить, и история для таких пар уже должна быть
COLLECT_MIN_VOLUME_USD = Decimal(50_000)
COLLECT_MAX_PAIRS = 300
INTERVALS_TTL_SEC = 3600.0
# Разница больше процента в сутки — не фарм, а особый режим рынка: делистинг,
# ставка на границе. У MTLUSDT было 2.87% в сутки.
ANOMALY_DAILY_PCT = 1.0
# Цены разошлись больше чем на 5% — это разные контракты, как MEMEUSDT
ANOMALY_SPREAD_PCT = 5.0
# Какую долю окна должна покрывать общая история пары
MIN_COVERAGE = 0.9
# Комиссии круга: четыре тейкерские сделки по типовой ставке
ROUND_FEE_PCT = float((DEFAULT_FEES[1] + DEFAULT_FEES[1]) * 2 * 100)

Row = tuple[int, float]   # (время выплаты, мс; ставка за выплату, доля)


def _now_ms() -> int:
    return int(time.time() * 1000)


# --- хранилище ---

_root: Path | None = None


def configure_root(path: Path | str | None) -> None:
    """Где лежит история. None — рядом с журналом охоты."""
    global _root
    _root = Path(path) if path else None
    _stores.clear()


def _data_root() -> Path:
    if _root is not None:
        return _root
    from .config import get_settings

    return Path(get_settings().journal_path).parent / "funding"


class FundingStore:
    """История ставок на диске: файл на пару и биржу, строка на выплату.

    Файл дописывается, а не переписывается: за цикл сборщика прибавляется по
    выплате-другой на пару. Целиком он переписывается, только когда старые
    строки выходят за окно хранения — раз в сутки.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cache: dict[tuple[str, str], list[Row]] = {}

    def _file(self, exchange: str, symbol: str) -> Path:
        return self.root / exchange / f"{symbol}.csv"

    def load(self, exchange: str, symbol: str) -> list[Row]:
        key = (exchange, symbol)
        if key in self._cache:
            return self._cache[key]
        rows: list[Row] = []
        try:
            for line in self._file(exchange, symbol).read_text(encoding="utf-8").splitlines():
                stamp, _, rate = line.partition(",")
                try:
                    rows.append((int(stamp), float(rate)))
                except ValueError:
                    continue
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("история фандинга %s %s не прочитана: %s", exchange, symbol, exc)
        rows.sort()
        self._cache[key] = rows
        return rows

    def last_time(self, exchange: str, symbol: str) -> int | None:
        rows = self.load(exchange, symbol)
        return rows[-1][0] if rows else None

    def extend(self, exchange: str, symbol: str, fresh: list[Row], now_ms: int | None = None) -> int:
        """Дописывает выплаты новее последней известной. Возвращает, сколько новых."""
        rows = self.load(exchange, symbol)
        last = rows[-1][0] if rows else -1
        new = sorted({stamp: rate for stamp, rate in fresh if stamp > last}.items())
        rows.extend(new)
        horizon = (now_ms or _now_ms()) - (HISTORY_DAYS + 7) * DAY_MS
        path = self._file(exchange, symbol)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if rows and rows[0][0] < horizon:
                rows[:] = [row for row in rows if row[0] >= horizon]
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text("".join(f"{t},{r!r}\n" for t, r in rows), encoding="utf-8")
                tmp.replace(path)
            elif new:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write("".join(f"{t},{r!r}\n" for t, r in new))
        except OSError as exc:
            logger.warning("история фандинга %s %s не записана: %s", exchange, symbol, exc)
        return len(new)


_stores: dict[str, FundingStore] = {}


def store_for(network: str) -> FundingStore:
    """История у каждой сети своя: ставки тестнета к бою отношения не имеют."""
    if network not in _stores:
        _stores[network] = FundingStore(_data_root() / network)
    return _stores[network]


# --- запросы к биржам ---


async def fetch_history(exchange: str, symbol: str, since_ms: int) -> list[Row]:
    """Выплаты с `since_ms` до сейчас — у каждой биржи свой формат и постраничность."""
    return await get_adapter(exchange).funding_history(symbol, since_ms)


_intervals: dict[tuple[str, str], tuple[float, dict[str, int]]] = {}


async def intervals(exchange: str) -> dict[str, int]:
    """Интервалы выплат в часах. Пары без особых настроек в ответе нет — у них 8."""
    from .network import current

    key = (current(), exchange)
    hit = _intervals.get(key)
    if hit and time.time() - hit[0] < INTERVALS_TTL_SEC:
        return hit[1]
    parsed = await get_adapter(exchange).funding_intervals()
    _intervals[key] = (time.time(), parsed)
    return parsed


async def collection_targets(exchange_a: str, exchange_b: str) -> list[str]:
    """Пары, по которым собираем историю: общие, к USDT, с живым объёмом."""
    from .universe import candidates

    picked = [
        c
        for c in await candidates(exchange_a, exchange_b)
        if c.volume_usd >= COLLECT_MIN_VOLUME_USD and not c.mismatch
    ]
    picked.sort(key=lambda c: c.volume_usd, reverse=True)
    return [c.symbol for c in picked[:COLLECT_MAX_PAIRS]]


# --- сборщик ---


@dataclass
class CollectorStatus:
    network: str = ""
    running: bool = False
    busy: bool = False
    pairs_total: int = 0
    pairs_ready: int = 0
    requests: int = 0
    last_cycle_at: float | None = None
    last_error: str | None = None
    targets: list[str] = field(default_factory=list)


class FundingCollector:
    """Фоновая догрузка истории.

    Первый проход качает 90 дней по каждой паре — это минуты. Дальше пара
    запрашивается, только когда по ней должна была пройти новая выплата.
    """

    def __init__(
        self,
        exchange_a: str = "binance",
        exchange_b: str = "aster",
        exchanges: tuple[str, ...] | None = None,
    ) -> None:
        # Биржи, между которыми ищем пары. История нужна по каждой паре бирж:
        # анализатор спредов и фарм считают любую комбинацию, а не только
        # Binance⇄Aster
        self.exchanges = tuple(exchanges) if exchanges else (exchange_a, exchange_b)
        self.status = CollectorStatus()
        self._task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        # Когда пару спрашивали последний раз: у пары без выплат в окне нет
        # «последней выплаты», и без этой отметки её спрашивали бы каждый цикл
        self._checked: dict[tuple[str, str, str], float] = {}

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._wake = asyncio.Event()
            self._task = asyncio.create_task(self._run())
            self.status.running = True

    def wake(self) -> None:
        """Начать цикл сейчас — например, после смены сети."""
        if self._wake is not None:
            self._wake.set()

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self.status.running = False

    async def _run(self) -> None:
        assert self._wake is not None
        while True:
            # Сбрасываем до прохода, а не после: пробуждение, пришедшее во время
            # прохода (сменили сеть — проход прервался), иначе стиралось бы, и
            # история новой сети ждала бы полный цикл.
            self._wake.clear()
            try:
                await self.cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status.last_error = str(exc) or type(exc).__name__
                logger.warning("сбор истории фандинга: %s", self.status.last_error)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=CYCLE_SEC)
            except asyncio.TimeoutError:
                pass

    async def cycle(self) -> None:
        from itertools import combinations

        from .network import current

        network = current()
        st = self.status
        st.network, st.busy, st.last_error = network, True, None
        try:
            pairs: list[tuple[str, str, str]] = []
            plan: dict[str, list[str]] = {ex: [] for ex in self.exchanges}
            for ex_a, ex_b in combinations(self.exchanges, 2):
                try:
                    symbols = await collection_targets(ex_a, ex_b)
                except ExchangeError as exc:
                    st.last_error = str(exc)
                    continue
                for symbol in symbols:
                    pairs.append((symbol, ex_a, ex_b))
                    for ex in (ex_a, ex_b):
                        if symbol not in plan[ex]:
                            plan[ex].append(symbol)
            st.targets = list(dict.fromkeys(p[0] for p in pairs))
            st.pairs_total = len(pairs)
            store = store_for(network)

            async def one_exchange(exchange: str) -> None:
                try:
                    known = await intervals(exchange)
                except ExchangeError as exc:
                    st.last_error = str(exc)
                    return
                for symbol in plan[exchange]:
                    if current() != network:
                        return  # сеть сменилась — докачивать чужую историю незачем
                    if not self._due(network, exchange, symbol, known.get(symbol, 8), store):
                        continue
                    last = store.last_time(exchange, symbol)
                    since = last + 1 if last is not None else _now_ms() - HISTORY_DAYS * DAY_MS
                    st.requests += 1
                    try:
                        rows = await fetch_history(exchange, symbol, since)
                    except RateLimited as exc:
                        st.last_error = str(exc)
                        await asyncio.sleep(min(exc.retry_in, CYCLE_SEC))
                        continue
                    except ExchangeError as exc:
                        st.last_error = str(exc)
                        continue
                    self._checked[(network, exchange, symbol)] = time.time()
                    store.extend(exchange, symbol, rows)
                    st.pairs_ready = self._ready(store, pairs)
                    await asyncio.sleep(REQUEST_PAUSE_BY_EXCHANGE.get(exchange, REQUEST_PAUSE_SEC))

            # У каждой биржи свои лимиты — качаем их одновременно
            await asyncio.gather(*(one_exchange(ex) for ex in self.exchanges))
            st.pairs_ready = self._ready(store, pairs)
            st.last_cycle_at = time.time()
        finally:
            st.busy = False

    def _ready(self, store: FundingStore, pairs: list[tuple[str, str, str]]) -> int:
        return sum(1 for s, a, b in pairs if store.load(a, s) and store.load(b, s))

    def _due(
        self, network: str, exchange: str, symbol: str, interval_h: int, store: FundingStore
    ) -> bool:
        last = store.last_time(exchange, symbol)
        if last is not None and _now_ms() < last + interval_h * HOUR_MS + FRESH_GRACE_MS:
            return False
        checked = self._checked.get((network, exchange, symbol))
        if checked is not None and time.time() - checked < min(interval_h * 3600, 3600):
            return False
        return True


def _all_exchanges() -> tuple[str, ...]:
    from .exchanges.registry import list_adapters

    return tuple(list_adapters())


collector = FundingCollector(exchanges=_all_exchanges())


# --- расчёт ---


@dataclass(frozen=True)
class PairDays:
    """Суточные суммы ставок по полным дням, где выплаты были на обеих биржах."""

    long_exchange: str
    short_exchange: str
    days: list[int]            # начало суток, мс UTC
    long_pct: list[float]      # сумма ставок за сутки на ноге лонга, %
    short_pct: list[float]
    gap_pct: list[float]       # доход позиции за сутки: шорт получает, лонг платит


def _daily(rows: list[Row], start: int, end: int) -> dict[int, float]:
    out: dict[int, float] = {}
    for stamp, rate in rows:
        if start <= stamp < end:
            day = stamp // DAY_MS * DAY_MS
            out[day] = out.get(day, 0.0) + rate * 100
    return out


def pair_days(
    rows_a: list[Row],
    rows_b: list[Row],
    exchange_a: str,
    exchange_b: str,
    window_days: int,
    now_ms: int,
) -> PairDays | None:
    """Суточная разница ставок за окно и направление позиции.

    Текущие сутки не берём: они неполные, и выплат в них меньше, чем в
    остальных. Направление — то, что выгодно в сумме за окно: лонг на бирже,
    где фандинг ниже. Положительная ставка значит, что лонг платит шорту.
    """
    end = now_ms // DAY_MS * DAY_MS
    start = end - window_days * DAY_MS
    daily_a, daily_b = _daily(rows_a, start, end), _daily(rows_b, start, end)
    days = sorted(set(daily_a) & set(daily_b))
    if not days:
        return None
    b_minus_a = [daily_b[d] - daily_a[d] for d in days]
    if sum(b_minus_a) >= 0:
        return PairDays(
            exchange_a, exchange_b, days,
            [daily_a[d] for d in days], [daily_b[d] for d in days], b_minus_a,
        )
    return PairDays(
        exchange_b, exchange_a, days,
        [daily_b[d] for d in days], [daily_a[d] for d in days], [-g for g in b_minus_a],
    )


@dataclass(frozen=True)
class FarmRow:
    symbol: str
    long_exchange: str
    short_exchange: str
    days: int                       # полных дней общей истории в окне
    avg_daily_pct: float
    positive_share: float           # доля дней, когда разница в пользу позиции
    stdev_daily_pct: float
    worst_day_pct: float
    worst_streak_days: int          # самая длинная серия дней против позиции
    total_pct: float                # доход за окно
    now_daily_pct: float | None     # по текущим ставкам, в сутки
    round_cost_pct: float           # вход и выход: комиссии и два перехода через спред
    breakeven_days: float | None
    interval_long_h: int
    interval_short_h: int
    volume_usd: float
    exit_cost_pct: float
    anomaly: bool
    # Спред входа сейчас по лучшим ценам: продаём по биду шорта, покупаем по
    # аску лонга. None — цен нет
    entry_spread_pct: float | None = None

    @property
    def apr_pct(self) -> float:
        return self.avg_daily_pct * 365


def analyze(
    symbol: str,
    series: PairDays,
    *,
    interval_long_h: int,
    interval_short_h: int,
    now_long_rate: float | None,
    now_short_rate: float | None,
    volume_usd: float,
    exit_cost_pct: float,
    fee_pct: float = ROUND_FEE_PCT,
    entry_spread_pct: float | None = None,
) -> FarmRow:
    gaps = series.gap_pct
    count = len(gaps)
    avg = sum(gaps) / count
    stdev = (sum((g - avg) ** 2 for g in gaps) / count) ** 0.5

    streak = worst_streak = 0
    for gap in gaps:
        streak = streak + 1 if gap < 0 else 0
        worst_streak = max(worst_streak, streak)

    now = None
    if now_long_rate is not None and now_short_rate is not None:
        now = (
            now_short_rate * 24 / interval_short_h - now_long_rate * 24 / interval_long_h
        ) * 100

    if entry_spread_pct is None:
        # Цен нет — считаем, что они на биржах совпадают: два перехода через спред
        round_cost = fee_pct + 2 * exit_cost_pct
    else:
        # Вход по текущему спреду — переход через стакан на входе в нём уже
        # есть, — и выход при сошедшихся ценах: ещё один переход. Шорт сейчас
        # дороже лонга — вход сам приносит часть стоимости круга, дешевле —
        # добавляет к ней.
        round_cost = fee_pct + exit_cost_pct - entry_spread_pct
    anomaly = (
        max(abs(g) for g in gaps) > ANOMALY_DAILY_PCT
        or (now is not None and abs(now) > ANOMALY_DAILY_PCT)
        # Цены разошлись так, что это, скорее всего, разные контракты
        or (entry_spread_pct is not None and abs(entry_spread_pct) > ANOMALY_SPREAD_PCT)
    )
    return FarmRow(
        symbol=symbol,
        long_exchange=series.long_exchange,
        short_exchange=series.short_exchange,
        days=count,
        avg_daily_pct=avg,
        positive_share=sum(1 for g in gaps if g > 0) / count,
        stdev_daily_pct=stdev,
        worst_day_pct=min(gaps),
        worst_streak_days=worst_streak,
        total_pct=sum(gaps),
        now_daily_pct=now,
        round_cost_pct=round_cost,
        # Круг, который окупается уже на входе, окупается сразу, а не «за −2 дня»
        breakeven_days=max(round_cost, 0.0) / avg if avg > 0 else None,
        interval_long_h=interval_long_h,
        interval_short_h=interval_short_h,
        volume_usd=volume_usd,
        exit_cost_pct=exit_cost_pct,
        anomaly=anomaly,
        entry_spread_pct=entry_spread_pct,
    )


def entry_spread_pct(long_item: dict | None, short_item: dict | None) -> float | None:
    """Спред входа по верхушке стакана: бид шорта против аска лонга, в %.

    На объёме больше лучшего уровня будет хуже — это оценка, а не котировка.
    """
    try:
        ask = float(long_item["askPrice"])  # type: ignore[index]
        bid = float(short_item["bidPrice"])  # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        return None
    if ask <= 0 or bid <= 0:
        return None
    return (bid - ask) / ask * 100


def _rate(item: dict | None) -> float | None:
    try:
        return float(item["lastFundingRate"]) if item else None
    except (KeyError, TypeError, ValueError):
        return None


async def farm(exchange_a: str, exchange_b: str, window_days: int, now_ms: int | None = None) -> list[FarmRow]:
    """Расчёт по всем общим парам, у которых есть история на обеих биржах."""
    from .network import current
    from .universe import candidates, market_data

    store = store_for(current())
    now_ms = now_ms or _now_ms()
    cands = await candidates(exchange_a, exchange_b)
    bulk_a, bulk_b = await asyncio.gather(market_data(exchange_a), market_data(exchange_b))
    iv_a, iv_b = await asyncio.gather(intervals(exchange_a), intervals(exchange_b))
    iv = {exchange_a: iv_a, exchange_b: iv_b}
    rates = {exchange_a: bulk_a, exchange_b: bulk_b}

    rows: list[FarmRow] = []
    for cand in cands:
        rows_a, rows_b = store.load(exchange_a, cand.symbol), store.load(exchange_b, cand.symbol)
        if not rows_a or not rows_b:
            continue
        series = pair_days(rows_a, rows_b, exchange_a, exchange_b, window_days, now_ms)
        if series is None:
            continue
        long_ex, short_ex = series.long_exchange, series.short_exchange
        rows.append(
            analyze(
                cand.symbol,
                series,
                interval_long_h=iv[long_ex].get(cand.symbol, 8),
                interval_short_h=iv[short_ex].get(cand.symbol, 8),
                now_long_rate=_rate(rates[long_ex].get(cand.symbol)),
                now_short_rate=_rate(rates[short_ex].get(cand.symbol)),
                volume_usd=float(cand.volume_usd),
                exit_cost_pct=float(cand.exit_cost_pct),
                entry_spread_pct=entry_spread_pct(
                    rates[long_ex].get(cand.symbol), rates[short_ex].get(cand.symbol)
                ),
            )
        )
    return rows
