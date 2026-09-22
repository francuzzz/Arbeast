"""История капитала: снимок счетов всех бирж раз в 15 минут.

Капитал меняется не только от торговли, но и от переводов: депозит на
Binance, чтобы подкормить маржу тесной ноги, поднял бы график, хотя
заработка не было. Поэтому в каждом снимке — ещё и сумма переводов с
прошлого снимка по данным бирж (TRANSFER у Binance и Aster, депозиты и
выводы у Gate). Из неё считается вторая линия — результат без переводов:
капитал минус всё, что было внесено, плюс всё, что выведено.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

logger = logging.getLogger(__name__)

SNAPSHOT_SEC = 900
ZERO = Decimal(0)
TRANSFER = "TRANSFER"

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    ts INTEGER PRIMARY KEY,
    equity REAL NOT NULL,
    wallet REAL NOT NULL,
    unrealized REAL NOT NULL,
    available REAL NOT NULL,
    notional REAL NOT NULL,
    flows REAL NOT NULL,
    venues TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class Snapshot:
    ts: int
    equity: float
    wallet: float
    unrealized: float
    available: float
    notional: float
    flows: float                    # переводы с прошлого снимка: + внесено, − выведено
    venues: dict                    # биржа → {equity, wallet, unrealized, notional, flows}


class CapitalStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def write(self, snap: Snapshot) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?,?,?)",
                (snap.ts, snap.equity, snap.wallet, snap.unrealized, snap.available,
                 snap.notional, snap.flows, json.dumps(snap.venues)),
            )

    def last_ts(self) -> int | None:
        with self._connect() as db:
            row = db.execute("SELECT MAX(ts) FROM snapshots").fetchone()
        return row[0] if row and row[0] is not None else None

    def series(self, since_ts: int = 0) -> list[Snapshot]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT ts, equity, wallet, unrealized, available, notional, flows, venues "
                "FROM snapshots WHERE ts >= ? ORDER BY ts", (since_ts,)
            ).fetchall()
        return [Snapshot(*r[:7], venues=json.loads(r[7])) for r in rows]


_stores: dict[str, CapitalStore] = {}
_root: Path | None = None


def configure_root(path: Path | str | None) -> None:
    global _root
    _root = Path(path) if path else None
    _stores.clear()


def store_for(network: str) -> CapitalStore:
    if network not in _stores:
        root = _root
        if root is None:
            from .config import get_settings

            root = Path(get_settings().journal_path).parent
        _stores[network] = CapitalStore(root / f"capital-{network}.sqlite")
    return _stores[network]


async def _flows(exchange: str, since_ms: int) -> Decimal:
    """Переводы на фьючерсный счёт биржи с момента since_ms: + внесено, − выведено."""
    from .exchanges import ExchangeError, get_adapter

    try:
        rows = await get_adapter(exchange).income(income_type=TRANSFER, start_time=since_ms, limit=1000)
    except ExchangeError as exc:
        logger.info("переводы %s не получены: %s", exchange, exc)
        return ZERO
    return sum((r.amount for r in rows if r.income_type == TRANSFER and r.asset in ("USDT", "USDC")), ZERO)


async def take_snapshot(network: str, now: float | None = None) -> Snapshot | None:
    """Снять счета всех бирж и записать. None — ни одна биржа не ответила."""
    from .capital import capital

    now = now or time.time()
    store = store_for(network)
    last = await asyncio.to_thread(store.last_ts)
    cap = await capital()
    venues = [v for v in cap.venues if v.account is not None]
    if not venues:
        return None
    # Первый снимок переводов не считает: всё, что было до него, — стартовый капитал
    flows = (
        await asyncio.gather(*(_flows(v.exchange, last * 1000 + 1) for v in venues))
        if last is not None else [ZERO] * len(venues)
    )
    snap = Snapshot(
        ts=int(now),
        equity=float(sum((v.account.equity for v in venues), ZERO)),
        wallet=float(sum((v.account.wallet for v in venues), ZERO)),
        unrealized=float(sum((v.account.unrealized for v in venues), ZERO)),
        available=float(sum((v.account.available for v in venues), ZERO)),
        notional=float(sum((v.notional for v in venues), ZERO)),
        flows=float(sum(flows, ZERO)),
        venues={
            v.exchange: {
                "equity": float(v.account.equity),
                "wallet": float(v.account.wallet),
                "unrealized": float(v.account.unrealized),
                "notional": float(v.notional),
                "flows": float(f),
            }
            for v, f in zip(venues, flows)
        },
    )
    await asyncio.to_thread(store.write, snap)
    return snap


class CapitalCollector:
    """Снимок сразу при старте, дальше — на каждой границе 15 минут."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _run(self) -> None:
        from .network import current

        while True:
            try:
                await take_snapshot(current())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("снимок капитала не снят: %s", exc)
            now = time.time()
            await asyncio.sleep(SNAPSHOT_SEC - now % SNAPSHOT_SEC + 1)


collector = CapitalCollector()


def with_result(snaps: list[Snapshot]) -> list[dict]:
    """Точки графика: капитал и результат без переводов.

    Результат начинается с капитала первого снимка окна и дальше меняется
    только от торговли: каждый перевод после первого снимка вычитается
    (депозит) или прибавляется обратно (вывод).
    """
    out = []
    moved = 0.0
    for i, s in enumerate(snaps):
        if i:
            moved += s.flows
        out.append({
            "ts": s.ts,
            "equity": s.equity,
            "result": s.equity - moved,
            "wallet": s.wallet,
            "unrealized": s.unrealized,
            "available": s.available,
            "notional": s.notional,
            "flows": s.flows if i else 0.0,
            "venues": {ex: v["equity"] for ex, v in s.venues.items()},
        })
    return out
