"""Защита открытой позиции: take-profit и stop-loss по спреду.

У парной позиции цена сама по себе ничего не значит — она сокращается между
ногами. Поэтому стоп «по цене» здесь бессмысленен, и биржевые STOP_MARKET тоже
не годятся: ни одна биржа не умеет триггериться на соотношение цен на другой
бирже. Сторож локальный и следит за тем, что реально важно, — сколько даст
немедленное закрытие позиции по стакану с учётом комиссий.

**Важное ограничение.** Раз сторож локальный, он работает только пока жив этот
процесс. Биржевой стоп пережил бы перезапуск, этот — нет.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

from .exchanges import ExchangeError
from .executor import OrderStyle, SpreadJobConfig, start_job
from .positions import spread_position

ZERO = Decimal(0)
# Сколько сетевых сбоев подряд терпим, прежде чем признать защиту неработающей
MAX_CONSECUTIVE_FAILURES = 5


def validate_thresholds(
    take_profit_pct: Decimal | None,
    take_profit_usdt: Decimal | None,
    stop_loss_pct: Decimal | None,
    stop_loss_usdt: Decimal | None,
) -> None:
    """Проверяет пороги выхода. Бросает ValueError.

    Ноль в стопе выглядит как «выйти в безубыток», а означает «выйти при первом
    же минусе». Парная позиция сразу после входа минусовая на стоимость круга —
    два перехода через спред и комиссии, — поэтому нулевой стоп срабатывал бы
    мгновенно после каждого входа и выносил бы позицию с гарантированным
    убытком. Ноль в тейке точно так же закрывал бы позицию, ничего не заработав.
    """
    named = (
        ("тейк-профит, %", take_profit_pct),
        ("тейк-профит, USDT", take_profit_usdt),
        ("стоп-лосс, %", stop_loss_pct),
        ("стоп-лосс, USDT", stop_loss_usdt),
    )
    for label, value in named:
        if value is not None and value <= 0:
            raise ValueError(
                f"{label} должен быть больше нуля (задано {value}): порог в ноль "
                "сработает сразу после входа — позиция начинается в минусе на "
                "стоимость круга. Чтобы порога не было, оставьте поле пустым"
            )


class GuardStatus(str, Enum):
    WATCHING = "WATCHING"    # следит за позицией
    TRIGGERED = "TRIGGERED"  # условие сработало, закрытие запущено
    STOPPED = "STOPPED"      # снят вручную или позиция закрылась без нас
    FAILED = "FAILED"        # ошибка, требующая внимания


@dataclass
class GuardConfig:
    symbol: str
    exchange_a: str = "binance"
    exchange_b: str = "aster"
    # Порог прибыли: закрыть, когда закрытие даёт не меньше. В процентах от
    # номинала входа либо в USDT — можно задать любой из двух или оба.
    take_profit_pct: Decimal | None = None
    take_profit_usdt: Decimal | None = None
    # Порог убытка. Задаётся положительным числом — это размер убытка,
    # сработает при результате закрытия <= -значение.
    stop_loss_pct: Decimal | None = None
    stop_loss_usdt: Decimal | None = None
    # Стоп обязан исполниться, поэтому по умолчанию рынок, а не мейкер.
    order_style: OrderStyle = "MARKET"
    part_qty: Decimal | None = None       # None — закрывать одной порцией
    interval_sec: float = 0.0
    poll_interval_sec: float = 2.0
    # Сколько ждать появления позиции, если сторож поставлен раньше входа.
    # Охотник вешает защиту сразу при запуске входа, а не после него: иначе
    # между заполнением ног и постановкой сторожа позиция стояла бы голой.
    arm_timeout_sec: float = 90.0

    @property
    def has_any_threshold(self) -> bool:
        return any(
            v is not None
            for v in (
                self.take_profit_pct,
                self.take_profit_usdt,
                self.stop_loss_pct,
                self.stop_loss_usdt,
            )
        )


@dataclass
class Guard:
    id: str
    config: GuardConfig
    status: GuardStatus = GuardStatus.WATCHING
    reason: str | None = None          # что именно сработало
    job_id: str | None = None          # задача закрытия, которую сторож запустил
    error: str | None = None
    net_pnl: Decimal = ZERO            # последний замер
    net_pct: Decimal = ZERO
    qty: Decimal = ZERO
    log: list[str] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def note(self, message: str) -> None:
        self.log.append(f"{time.strftime('%H:%M:%S')} {message}")
        del self.log[:-100]


def check_thresholds(cfg: GuardConfig, net_pnl: Decimal, net_pct: Decimal) -> str | None:
    """Сработал ли порог. Возвращает причину или None.

    Стоп проверяется раньше профита: если рынок дёрнулся так, что подходят оба,
    выходить надо по стопу.
    """
    if cfg.stop_loss_usdt is not None and net_pnl <= -abs(cfg.stop_loss_usdt):
        return f"стоп-лосс {abs(cfg.stop_loss_usdt)} USDT (закрытие даёт {net_pnl:.4f})"
    if cfg.stop_loss_pct is not None and net_pct <= -abs(cfg.stop_loss_pct):
        return f"стоп-лосс {abs(cfg.stop_loss_pct)}% (закрытие даёт {net_pct:.4f}%)"
    if cfg.take_profit_usdt is not None and net_pnl >= cfg.take_profit_usdt:
        return f"тейк-профит {cfg.take_profit_usdt} USDT (закрытие даёт {net_pnl:.4f})"
    if cfg.take_profit_pct is not None and net_pct >= cfg.take_profit_pct:
        return f"тейк-профит {cfg.take_profit_pct}% (закрытие даёт {net_pct:.4f}%)"
    return None


class GuardWatcher:
    def __init__(self, guard: Guard) -> None:
        self.guard = guard
        self.cfg = guard.config
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        guard, cfg = self.guard, self.cfg
        failures = 0
        armed = False   # видели ли позицию открытой хоть раз
        try:
            if not cfg.has_any_threshold:
                raise ValueError("не задан ни один порог — сторожить нечего")
            validate_thresholds(
                cfg.take_profit_pct,
                cfg.take_profit_usdt,
                cfg.stop_loss_pct,
                cfg.stop_loss_usdt,
            )

            while not self._stop.is_set():
                try:
                    # История начислений сторожу не нужна, а она самый дорогой запрос.
                    pos = await spread_position(
                        cfg.symbol, cfg.exchange_a, cfg.exchange_b, with_funding_history=False
                    )
                except ExchangeError as exc:
                    # Сбой связи нельзя принимать за «позиция закрыта»: так защита
                    # тихо снялась бы сама. Повторяем, но не бесконечно — если биржа
                    # недоступна долго, честнее упасть в FAILED, чем делать вид,
                    # что стоп на месте.
                    failures += 1
                    guard.note(f"не удалось снять позицию ({exc}), попытка {failures}")
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        raise
                    await self._sleep(cfg.poll_interval_sec)
                    continue
                failures = 0

                if not pos.is_open or pos.close is None:
                    # До первого появления позиции пустота значит «вход ещё идёт»,
                    # а не «позиция закрыта». Без этого различения сторож,
                    # поставленный одновременно с входом, снимал сам себя на
                    # первом же опросе и позиция оставалась без защиты.
                    if armed:
                        guard.status = GuardStatus.STOPPED
                        guard.note("позиция закрыта — сторож больше не нужен")
                        break
                    if time.time() - guard.started_at >= cfg.arm_timeout_sec:
                        guard.status = GuardStatus.STOPPED
                        guard.note("позиция так и не появилась — вход не состоялся")
                        break
                    await self._sleep(cfg.poll_interval_sec)
                    continue

                if not armed:
                    armed = True
                    guard.note(f"позиция взята под защиту: {pos.close.qty}")

                close = pos.close
                guard.net_pnl, guard.net_pct, guard.qty = close.net_pnl, close.net_pct, close.qty

                reason = check_thresholds(cfg, close.net_pnl, close.net_pct)
                if reason:
                    guard.reason = reason
                    guard.note(f"сработало: {reason}")
                    await self._close(close.qty)
                    guard.status = GuardStatus.TRIGGERED
                    break

                await self._sleep(cfg.poll_interval_sec)
            else:
                guard.status = GuardStatus.STOPPED
                guard.note("снят вручную")
        except asyncio.CancelledError:
            guard.status = GuardStatus.STOPPED
            guard.note("отменён")
            raise
        except Exception as exc:
            guard.status = GuardStatus.FAILED
            guard.error = str(exc) or type(exc).__name__
            guard.note(f"ошибка: {guard.error}")
        finally:
            guard.finished_at = time.time()

    async def _close(self, qty: Decimal) -> None:
        cfg = self.cfg
        part = cfg.part_qty or qty
        job = start_job(
            SpreadJobConfig(
                symbol=cfg.symbol,
                total_qty=qty,
                part_qty=min(part, qty),
                exchange_a=cfg.exchange_a,
                exchange_b=cfg.exchange_b,
                # Позицию надо закрыть по факту срабатывания, а не ждать спреда.
                trigger_spread_pct=Decimal("-1000"),
                order_style=cfg.order_style,
                reduce_only=True,
                interval_sec=cfg.interval_sec,
            )
        )
        self.guard.job_id = job.id
        self.guard.note(f"запущено закрытие {qty} задачей {job.id[:8]}")

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass


# --- реестр ---

_guards: dict[str, Guard] = {}
_watchers: dict[str, GuardWatcher] = {}


def start_guard(config: GuardConfig) -> Guard:
    guard = Guard(id=uuid.uuid4().hex, config=config)
    watcher = GuardWatcher(guard)
    _guards[guard.id] = guard
    _watchers[guard.id] = watcher
    guard.task = asyncio.create_task(watcher.run())
    thresholds = ", ".join(
        part
        for part in (
            f"TP {config.take_profit_pct}%" if config.take_profit_pct is not None else "",
            f"TP {config.take_profit_usdt} USDT" if config.take_profit_usdt is not None else "",
            f"SL {config.stop_loss_pct}%" if config.stop_loss_pct is not None else "",
            f"SL {config.stop_loss_usdt} USDT" if config.stop_loss_usdt is not None else "",
        )
        if part
    )
    guard.note(f"сторож на {config.symbol}: {thresholds}")
    return guard


def get_guard(guard_id: str) -> Guard | None:
    return _guards.get(guard_id)


def list_guards() -> list[Guard]:
    return sorted(_guards.values(), key=lambda g: g.started_at, reverse=True)


def stop_guard(guard_id: str) -> bool:
    watcher = _watchers.get(guard_id)
    if watcher is None:
        return False
    watcher.stop()
    return True


async def stop_all() -> None:
    for watcher in _watchers.values():
        watcher.stop()
    tasks = [g.task for g in _guards.values() if g.task and not g.task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
