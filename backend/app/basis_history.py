"""История цен по 15-минутным свечам: чтобы статистика пары была сразу, а не через месяц.

Свои корзины (см. basis) копятся с момента запуска, и надёжная статистика по
ним появилась бы через недели. Биржи отдают свечи за прошлое, и расхождение
цен пары за 30 дней по ним считается сразу. Цена закрытия свечи — это
последняя сделка, а не стакан: для статистики возвратов годится, для входа —
нет, вход считается по живым лучшим ценам.

Хранение — строка на биржу и инструмент: цены на сетке в 15 минут, упакованные
в массив чисел. 2880 точек — около 23 КБ, на 1800 рядов — десятки мегабайт.
Первый проход качает 30 дней по всем рядам (минут десять-пятнадцать), дальше
раз в час дописываются новые свечи.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
from array import array
from dataclasses import dataclass, field
from pathlib import Path

from .exchanges import ExchangeError, get_adapter
from .exchanges.base import RateLimited

logger = logging.getLogger(__name__)

STEP_SEC = 900
HISTORY_DAYS = 30
CYCLE_SEC = 3600.0
# Пауза между рядами: у Binance и Aster свечи дороже по весу. Hyperliquid
# даёт 1200 веса в минуту на IP, а месяц свечей по монете стоит около 70 —
# без паузы догрузка съела бы лимит, нужный торговле
PAUSE_SEC = {"binance": 0.35, "aster": 0.35, "hyperliquid": 5.0}
DEFAULT_PAUSE_SEC = 0.15
# Догрузка истории — работа фоновая и терпит. Если биржа уже израсходовала
# столько веса за минуту, ждём: торговля и сторожа важнее свечей.
WEIGHT_BACKOFF = 1200
WEIGHT_BACKOFF_SLEEP_SEC = 10.0
NAN = float("nan")


@dataclass
class Closes:
    """Цены закрытия на сетке: точка i — свеча, начавшаяся в start + i·15 мин."""

    start: int
    values: array

    @property
    def end(self) -> int:
        return self.start + (len(self.values) - 1) * STEP_SEC

    def last_ts(self) -> int | None:
        for i in range(len(self.values) - 1, -1, -1):
            if not math.isnan(self.values[i]):
                return self.start + i * STEP_SEC
        return None

    @classmethod
    def from_points(cls, points: list[tuple[int, float]]) -> "Closes":
        points = sorted(points)
        start = points[0][0] // STEP_SEC * STEP_SEC
        size = (points[-1][0] // STEP_SEC * STEP_SEC - start) // STEP_SEC + 1
        values = array("d", [NAN]) * size
        for ts, close in points:
            values[(ts // STEP_SEC * STEP_SEC - start) // STEP_SEC] = close
        return cls(start, values)

    def merged(self, points: list[tuple[int, float]], keep_from: int) -> "Closes":
        combined = {
            self.start + i * STEP_SEC: v for i, v in enumerate(self.values) if not math.isnan(v)
        }
        combined.update(points)
        return Closes.from_points([(t, v) for t, v in combined.items() if t >= keep_from])


class HistoryStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS closes (exchange TEXT NOT NULL, symbol TEXT NOT NULL, "
                "start INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY (exchange, symbol)) WITHOUT ROWID"
            )
        self._cache: dict[tuple[str, str], Closes] | None = None

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def all(self) -> dict[tuple[str, str], Closes]:
        if self._cache is None:
            cache = {}
            with self._connect() as db:
                for exchange, symbol, start, data in db.execute("SELECT exchange, symbol, start, data FROM closes"):
                    values = array("d")
                    values.frombytes(data)
                    cache[(exchange, symbol)] = Closes(start, values)
            self._cache = cache
        return self._cache

    def get(self, exchange: str, symbol: str) -> Closes | None:
        return self.all().get((exchange, symbol))

    def put(self, exchange: str, symbol: str, closes: Closes) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO closes VALUES (?,?,?,?)",
                (exchange, symbol, closes.start, closes.values.tobytes()),
            )
        self.all()[(exchange, symbol)] = closes


_stores: dict[str, HistoryStore] = {}
_root: Path | None = None


def configure_root(path: Path | str | None) -> None:
    global _root
    _root = Path(path) if path else None
    _stores.clear()


def store_for(network: str) -> HistoryStore:
    if network not in _stores:
        if _root is not None:
            root = _root
        else:
            from .config import get_settings

            root = Path(get_settings().journal_path).parent
        _stores[network] = HistoryStore(root / f"prices-{network}.sqlite")
    return _stores[network]


def aligned(a: Closes, b: Closes) -> list[tuple[int, float, float]]:
    """Общие точки двух рядов: (время, цена A, цена B)."""
    start = max(a.start, b.start)
    end = min(a.end, b.end)
    out = []
    ts = start
    while ts <= end:
        va = a.values[(ts - a.start) // STEP_SEC]
        vb = b.values[(ts - b.start) // STEP_SEC]
        if not (math.isnan(va) or math.isnan(vb)) and va > 0 and vb > 0:
            out.append((ts, va, vb))
        ts += STEP_SEC
    return out


# --- догрузка ---


@dataclass
class HistoryStatus:
    network: str = ""
    running: bool = False
    busy: bool = False
    series_total: int = 0
    series_ready: int = 0
    requests: int = 0
    last_cycle_at: float | None = None
    last_error: str | None = None
    errors: dict[str, str] = field(default_factory=dict)


class HistoryCollector:
    def __init__(self, clock=time.time) -> None:
        self._clock = clock
        self.status = HistoryStatus()
        self._task: asyncio.Task | None = None
        self._checked: dict[tuple[str, str, str], float] = {}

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
        # Список пар даёт сборщик спредов — ждём его первый проход
        await asyncio.sleep(30)
        while True:
            try:
                await self.cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status.last_error = str(exc) or type(exc).__name__
                logger.warning("история цен: %s", self.status.last_error)
            await asyncio.sleep(CYCLE_SEC)

    def _stop_requested(self, network: str) -> bool:
        from .network import current

        return current() != network

    def targets(self) -> dict[str, list[str]]:
        from .basis import collector

        plan: dict[str, set[str]] = {}
        for (ex_a, ex_b), symbols in collector._eligible.items():
            plan.setdefault(ex_a, set()).update(symbols)
            plan.setdefault(ex_b, set()).update(symbols)
        return {ex: sorted(symbols) for ex, symbols in plan.items()}

    async def cycle(self) -> None:
        from .network import current

        network = current()
        st = self.status
        st.network, st.busy, st.last_error = network, True, None
        plan = self.targets()
        store = await asyncio.to_thread(store_for, network)
        await asyncio.to_thread(store.all)
        st.series_total = sum(len(v) for v in plan.values())
        now = int(self._clock())
        keep_from = (now - HISTORY_DAYS * 86400) // STEP_SEC * STEP_SEC

        def ready() -> int:
            return sum(1 for ex, symbols in plan.items() for s in symbols if store.get(ex, s) is not None)

        async def one_exchange(exchange: str, symbols: list[str]) -> None:
            adapter = get_adapter(exchange)
            pause = PAUSE_SEC.get(exchange, DEFAULT_PAUSE_SEC)
            for symbol in symbols:
                if current() != network:
                    return
                used = adapter.rate_limit.last_used_weight or 0
                while used > WEIGHT_BACKOFF and not self._stop_requested(network):
                    # Вес почти выбран — ждём, иначе биржа поставит паузу всем,
                    # включая сторожей (19.09.2026 они из-за этого упали)
                    await asyncio.sleep(WEIGHT_BACKOFF_SLEEP_SEC)
                    used = adapter.rate_limit.last_used_weight or 0
                have = store.get(exchange, symbol)
                last = have.last_ts() if have else None
                if last is not None and now - last < CYCLE_SEC:
                    continue
                since = max(keep_from, last + STEP_SEC) if last is not None else keep_from
                st.requests += 1
                try:
                    points = await adapter.closes_15m(symbol, since)
                except RateLimited as exc:
                    st.errors[exchange] = str(exc)
                    await asyncio.sleep(min(exc.retry_in, 300))
                    continue
                except ExchangeError as exc:
                    st.errors[exchange] = str(exc)
                    continue
                st.errors.pop(exchange, None)
                if points:
                    closes = have.merged(points, keep_from) if have else Closes.from_points(points)
                    await asyncio.to_thread(store.put, exchange, symbol, closes)
                st.series_ready = ready()
                await asyncio.sleep(pause)

        try:
            await asyncio.gather(*(one_exchange(ex, symbols) for ex, symbols in plan.items()))
            st.series_ready = ready()
            st.last_cycle_at = self._clock()
        finally:
            st.busy = False


collector = HistoryCollector()
