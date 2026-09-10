"""Алерты по сканеру: следит за спредами и копит срабатывания.

Уведомление показывает фронтенд — бэкенд лишь фиксирует факт. Так алерт
переживает перезагрузку вкладки: срабатывания лежат на сервере, а не в
состоянии страницы.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

from .exchanges import ExchangeError
from .scanner import ScanRow, scan

ZERO = Decimal(0)
MAX_HITS = 100
MAX_CONSECUTIVE_FAILURES = 10


class AlertStatus(str, Enum):
    WATCHING = "WATCHING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


@dataclass
class AlertConfig:
    # Порог по спреду за круг: нетто не учитывает обратный переход через
    # спред, и алерт по нему звал бы в заведомо убыточные входы.
    min_round_pct: Decimal = Decimal("0.05")
    notional: Decimal = Decimal("100")
    exchange_a: str = "binance"
    exchange_b: str = "aster"
    symbols: list[str] | None = None      # None — все общие пары
    poll_interval_sec: float = 5.0
    # Пока пара «горит», повторно не сообщаем — иначе один затянувшийся спред
    # завалит уведомлениями.
    cooldown_sec: float = 120.0
    # Требовать, чтобы стакан вмещал весь объём: иначе спред красивый, а зайти нельзя.
    require_fillable: bool = True


@dataclass
class AlertHit:
    ts: float
    symbol: str
    gross_pct: Decimal
    net_pct: Decimal
    round_net_pct: Decimal
    qty: Decimal
    long_exchange: str
    short_exchange: str


@dataclass
class Alert:
    id: str
    config: AlertConfig
    status: AlertStatus = AlertStatus.WATCHING
    error: str | None = None
    hits: list[AlertHit] = field(default_factory=list)
    scanned_at: float = 0.0
    best_now: ScanRow | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)


class AlertWatcher:
    def __init__(self, alert: Alert) -> None:
        self.alert = alert
        self.cfg = alert.config
        self._stop = asyncio.Event()
        self._last_fired: dict[str, float] = {}

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        alert, cfg = self.alert, self.cfg
        failures = 0
        try:
            while not self._stop.is_set():
                try:
                    rows = await scan(cfg.exchange_a, cfg.exchange_b, cfg.notional, cfg.symbols)
                except ExchangeError as exc:
                    failures += 1
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        raise
                    await self._sleep(cfg.poll_interval_sec)
                    continue
                failures = 0

                alert.scanned_at = time.time()
                alert.best_now = rows[0] if rows else None

                now = time.time()
                for row in rows:
                    if row.round_net_pct < cfg.min_round_pct:
                        break  # список отсортирован — дальше только хуже
                    if cfg.require_fillable and not row.is_fillable:
                        continue
                    if now - self._last_fired.get(row.symbol, 0.0) < cfg.cooldown_sec:
                        continue
                    self._last_fired[row.symbol] = now
                    alert.hits.append(
                        AlertHit(
                            ts=now,
                            symbol=row.symbol,
                            gross_pct=row.gross_pct,
                            net_pct=row.net_pct,
                            round_net_pct=row.round_net_pct,
                            qty=row.qty,
                            long_exchange=row.long_exchange,
                            short_exchange=row.short_exchange,
                        )
                    )
                    del alert.hits[:-MAX_HITS]

                await self._sleep(cfg.poll_interval_sec)
            alert.status = AlertStatus.STOPPED
        except asyncio.CancelledError:
            alert.status = AlertStatus.STOPPED
            raise
        except Exception as exc:
            alert.status = AlertStatus.FAILED
            alert.error = str(exc) or type(exc).__name__
        finally:
            alert.finished_at = time.time()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass


_alerts: dict[str, Alert] = {}
_watchers: dict[str, AlertWatcher] = {}


def start_alert(config: AlertConfig) -> Alert:
    alert = Alert(id=uuid.uuid4().hex, config=config)
    watcher = AlertWatcher(alert)
    _alerts[alert.id] = alert
    _watchers[alert.id] = watcher
    alert.task = asyncio.create_task(watcher.run())
    return alert


def get_alert(alert_id: str) -> Alert | None:
    return _alerts.get(alert_id)


def list_alerts() -> list[Alert]:
    return sorted(_alerts.values(), key=lambda a: a.started_at, reverse=True)


def stop_alert(alert_id: str) -> bool:
    watcher = _watchers.get(alert_id)
    if watcher is None:
        return False
    watcher.stop()
    return True


async def stop_all() -> None:
    for watcher in _watchers.values():
        watcher.stop()
    tasks = [a.task for a in _alerts.values() if a.task and not a.task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
