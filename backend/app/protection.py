"""Защита открытой позиции: take-profit и stop-loss по спреду.

У парной позиции цена сама по себе ничего не значит — она сокращается между
ногами. Поэтому стоп «по цене» здесь бессмысленен, и биржевые STOP_MARKET тоже
не годятся: ни одна биржа не умеет триггериться на соотношение цен на другой
бирже. Сторож локальный и следит за тем, что реально важно, — сколько даст
немедленное закрытие позиции по стакану с учётом комиссий.

**Закрытие подтверждается.** Запуск закрывающей задачи — ещё не закрытие:
задача может упасть, биржа — отклонить ордер, ответ — потеряться. Раньше
сторож завершался сразу после запуска, охотник видел конец задачи и снова
заходил в пару, хотя позиция могла остаться открытой. Теперь сторож в
состоянии `CLOSING` держит позицию, пока обе биржи не покажут ноль и наших
заявок не останется. Не вышло за несколько попыток — `FAILED`, и пара
заблокирована.

**Перезапуск.** Сторож локальный, и пока процесс лежит, защиты нет — биржевой
стоп пережил бы это, этот нет. Но состояние сторожей пишется на диск и при
запуске восстанавливается раньше, чем API начнёт принимать запросы: позиция
снова под защитой, прежде чем кто-то сможет запустить новый вход.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from enum import Enum
from pathlib import Path

from . import tradelog
from .exchanges import ExchangeAdapter, ExchangeError, Order, get_adapter
from .exchanges.base import RateLimited
from .executor import CLIENT_ID_PREFIX, OrderStyle, SpreadJob, SpreadJobConfig, start_job, stop_job
from .positions import spread_position

logger = logging.getLogger(__name__)

ZERO = Decimal(0)
# Сколько сетевых сбоев подряд терпим, прежде чем признать защиту неработающей
MAX_CONSECUTIVE_FAILURES = 5
# Сколько раз пытаемся закрыть позицию, прежде чем признать, что не выходит
MAX_CLOSE_ATTEMPTS = 8
# С какой попытки закрываем по рынку, не торгуясь за цену
MARKET_AFTER_ATTEMPTS = 4
# Сколько ждём одну закрывающую задачу
CLOSE_JOB_TIMEOUT_SEC = 120.0
# Пауза перед проверкой, чтобы биржи успели отразить сделки в позициях
CLOSE_SETTLE_SEC = 1.0
# Дольше этого паузу биржи за частоту запросов не ждём за раз: лучше проверить
# позицию ещё раз, чем спать вслепую
RATE_LIMIT_WAIT_MAX_SEC = 30.0

DECIMAL_FIELDS = (
    "take_profit_pct", "take_profit_usdt", "stop_loss_pct", "stop_loss_usdt", "part_qty",
    "close_slippage_pct",
)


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
    CLOSING = "CLOSING"      # условие сработало, закрываем и проверяем по биржам
    TRIGGERED = "TRIGGERED"  # сработал, закрытие подтверждено на обеих биржах
    STOPPED = "STOPPED"      # снят вручную или позиция закрылась без нас
    FAILED = "FAILED"        # ошибка, требующая внимания: позиция могла остаться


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
    # Закрываем лимиткой IOC с допуском к цене, а не рынком: 18.09.2026 восемь
    # закрытий по рынку на GUSDT исполнились в среднем на 0.3% хуже стакана, по
    # которому сработал порог, а в худшем — на 1.4%. Допуск растёт с попытками,
    # и если цена так и не даётся, последние попытки идут по рынку: незакрытая
    # позиция опаснее плохой цены.
    order_style: OrderStyle = "IOC"
    close_slippage_pct: Decimal = Decimal("0.05")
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
    job_id: str | None = None          # последняя задача закрытия
    error: str | None = None
    net_pnl: Decimal = ZERO            # последний замер
    net_pct: Decimal = ZERO
    qty: Decimal = ZERO
    # Видели ли позицию открытой хоть раз: до этого пустота значит «вход идёт»
    armed: bool = False
    close_attempts: int = 0
    # Сеть, в которой стоит сторож: позиция другой сети — не его позиция
    network: str = ""
    log: list[str] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def note(self, message: str) -> None:
        self.log.append(f"{time.strftime('%H:%M:%S')} {message}")
        del self.log[:-100]
        tradelog.write("guard", self.id, f"{self.config.symbol}: {message}")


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
        from .network import current

        self.guard = guard
        self.cfg = guard.config
        self._stop = asyncio.Event()
        if not guard.network:
            guard.network = current()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        guard, cfg = self.guard, self.cfg
        failures = 0
        cancelled = False
        try:
            if not cfg.has_any_threshold:
                raise ValueError("не задан ни один порог — сторожить нечего")
            validate_thresholds(
                cfg.take_profit_pct,
                cfg.take_profit_usdt,
                cfg.stop_loss_pct,
                cfg.stop_loss_usdt,
            )

            if guard.status is GuardStatus.CLOSING:
                # Процесс перезапустился посреди закрытия — доводим его до конца
                guard.note("закрытие было прервано перезапуском — продолжаем")
                await self._close_until_flat()
                return

            while not self._stop.is_set():
                self._check_network()
                try:
                    # История начислений сторожу не нужна, а она самый дорогой запрос.
                    pos = await spread_position(
                        cfg.symbol, cfg.exchange_a, cfg.exchange_b, with_funding_history=False
                    )
                except RateLimited as exc:
                    # Пауза за частоту запросов — не поломка биржи, а ожидание.
                    # 19.09.2026 открытая вкладка терминала выбрала вес Binance
                    # (запрос начислений стоит 30 из 2400 в минуту), сторожа
                    # получили паузу пять раз подряд и упали в FAILED, оставив
                    # две позиции без защиты. Паузу пережидаем, не считая сбоем:
                    # ордера на закрытие мягкий тормоз не держит.
                    guard.note(f"биржа на паузе ({exc}) — жду {exc.retry_in:.0f} с")
                    await self._sleep(min(exc.retry_in, RATE_LIMIT_WAIT_MAX_SEC))
                    continue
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

                if pos.close is None:
                    waited = time.time() - guard.started_at >= cfg.arm_timeout_sec
                    if not pos.is_open:
                        # До первого появления позиции пустота значит «вход ещё
                        # идёт», а не «позиция закрыта». Без этого различения
                        # сторож, поставленный одновременно с входом, снимал сам
                        # себя на первом же опросе.
                        if guard.armed:
                            guard.status = GuardStatus.STOPPED
                            guard.note("позиция закрыта — сторож больше не нужен")
                            break
                        if waited:
                            guard.status = GuardStatus.STOPPED
                            guard.note("позиция так и не появилась — вход не состоялся")
                            break
                    elif guard.armed or waited:
                        # Позиция есть, но непарная: одна нога пустая. Стоп по
                        # спреду тут не посчитать, а голая нога — чистый риск.
                        legs = ", ".join(f"{leg.exchange} {leg.qty}" for leg in pos.legs)
                        guard.reason = f"непарная позиция ({legs})"
                        guard.note(f"сработало: {guard.reason} — закрываем")
                        await self._close_until_flat()
                        break
                    await self._sleep(cfg.poll_interval_sec)
                    continue

                if not guard.armed:
                    guard.armed = True
                    guard.note(f"позиция взята под защиту: {pos.close.qty}")
                    _save()

                close = pos.close
                guard.net_pnl, guard.net_pct, guard.qty = close.net_pnl, close.net_pct, close.qty

                reason = check_thresholds(cfg, close.net_pnl, close.net_pct)
                if reason:
                    guard.reason = reason
                    guard.note(f"сработало: {reason}")
                    await self._close_until_flat()
                    break

                await self._sleep(cfg.poll_interval_sec)
            else:
                guard.status = GuardStatus.STOPPED
                guard.note("снят вручную")
        except asyncio.CancelledError:
            # Процесс останавливается. Состояние на диске не трогаем: после
            # запуска защита продолжится с того же места.
            cancelled = True
            guard.note("процесс останавливается — защита продолжится после перезапуска")
            raise
        except Exception as exc:
            guard.status = GuardStatus.FAILED
            guard.error = str(exc) or type(exc).__name__
            guard.note(f"ошибка: {guard.error}")
        finally:
            guard.finished_at = time.time()
            if not cancelled:
                _save()

    def _check_network(self) -> None:
        from .network import current

        if current() != self.guard.network:
            raise ExchangeError(
                "spread",
                f"сеть переключилась на {current()} — сторож сети {self.guard.network} остановлен",
            )

    # --- закрытие ---

    async def _close_until_flat(self) -> None:
        """Закрывает позицию и не отпускает её, пока обе биржи не покажут ноль."""
        guard, cfg = self.guard, self.cfg
        guard.status = GuardStatus.CLOSING
        _save()
        while True:
            if self._stop.is_set():
                guard.status = GuardStatus.STOPPED
                guard.note("снят вручную посреди закрытия — позиция может оставаться открытой")
                return

            legs, orders = await self._exposure()
            for adapter, order in orders:
                try:
                    await adapter.cancel_order(cfg.symbol, order.order_id)
                    guard.note(f"снята наша заявка {order.client_order_id} на {adapter.name}")
                except ExchangeError as exc:
                    guard.note(f"заявку {order.client_order_id} на {adapter.name} не снять: {exc}")

            if not orders and all(qty == 0 for qty in legs.values()):
                guard.status = GuardStatus.TRIGGERED
                guard.note("закрытие подтверждено: позиций и наших заявок на обеих биржах нет")
                return

            if guard.close_attempts >= MAX_CLOSE_ATTEMPTS:
                shown = ", ".join(f"{name} {qty}" for name, qty in legs.items())
                raise ExchangeError(
                    "spread",
                    f"позиция не закрыта после {guard.close_attempts} попыток ({shown}"
                    + (", остались заявки" if orders else "")
                    + ") — вход в пару заблокирован, проверьте позиции вручную",
                )

            guard.close_attempts += 1
            _save()
            if any(qty != 0 for qty in legs.values()):
                await self._close_once(legs)
            await self._sleep(CLOSE_SETTLE_SEC)

    async def _exposure(self) -> tuple[dict[str, Decimal], list[tuple[ExchangeAdapter, Order]]]:
        """Позиции на обеих биржах и наши заявки, оставшиеся в стаканах."""
        cfg = self.cfg
        failures = 0
        while True:
            try:
                legs: dict[str, Decimal] = {}
                orders: list[tuple[ExchangeAdapter, Order]] = []
                for name in (cfg.exchange_a, cfg.exchange_b):
                    adapter = get_adapter(name)
                    positions = await adapter.positions(cfg.symbol)
                    legs[name] = sum((p.qty for p in positions if p.symbol == cfg.symbol), ZERO)
                    orders += [
                        (adapter, o)
                        for o in await adapter.open_orders(cfg.symbol)
                        if o.client_order_id.startswith(CLIENT_ID_PREFIX)
                    ]
                return legs, orders
            except RateLimited as exc:
                self.guard.note(f"биржа на паузе ({exc}) — жду {exc.retry_in:.0f} с")
                await asyncio.sleep(min(exc.retry_in, RATE_LIMIT_WAIT_MAX_SEC))
            except ExchangeError as exc:
                failures += 1
                self.guard.note(f"не удалось проверить закрытие ({exc}), попытка {failures}")
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    raise
                await asyncio.sleep(cfg.poll_interval_sec)

    async def _close_once(self, legs: dict[str, Decimal]) -> None:
        guard, cfg = self.guard, self.cfg
        qty_a, qty_b = legs[cfg.exchange_a], legs[cfg.exchange_b]
        # Допуск к цене расширяется с каждой попыткой, а после MARKET_AFTER_ATTEMPTS
        # закрываем по рынку: цена уже не важнее самого закрытия
        market = guard.close_attempts >= MARKET_AFTER_ATTEMPTS
        style: OrderStyle = "MARKET" if market else cfg.order_style
        slippage = cfg.close_slippage_pct * max(1, guard.close_attempts)
        limit = "по рынку" if market else f"допуск {slippage}%"

        if qty_a != 0 and qty_b != 0 and (qty_a > 0) != (qty_b > 0):
            qty = min(abs(qty_a), abs(qty_b))
            part = cfg.part_qty or qty
            job = start_job(
                SpreadJobConfig(
                    origin="guard",
                    symbol=cfg.symbol,
                    total_qty=qty,
                    part_qty=min(part, qty),
                    exchange_a=cfg.exchange_a,
                    exchange_b=cfg.exchange_b,
                    # Позицию надо закрыть по факту срабатывания, а не ждать спреда.
                    trigger_spread_pct=Decimal("-1000"),
                    order_style=style,
                    max_slippage_pct=slippage,
                    reduce_only=True,
                    interval_sec=cfg.interval_sec,
                )
            )
            guard.job_id = job.id
            guard.note(
                f"попытка {guard.close_attempts}: закрытие {qty} задачей {job.id[:8]} ({limit})"
            )
            await self._wait(job)
            return

        # Парной части нет — остались непарные ноги. Каждую закрываем по рынку.
        for name, qty in legs.items():
            if qty == 0:
                continue
            adapter = get_adapter(name)
            side = "SELL" if qty > 0 else "BUY"
            try:
                rounded = (await adapter.market(cfg.symbol)).round_qty(abs(qty))
                await adapter.place_order(
                    cfg.symbol,
                    side,  # type: ignore[arg-type]
                    rounded,
                    type="MARKET",
                    reduce_only=True,
                    client_order_id=f"{CLIENT_ID_PREFIX}g{guard.id[:8]}-{guard.close_attempts}{name[:1]}",
                )
                guard.note(f"попытка {guard.close_attempts}: {side} {rounded} на {name} по рынку")
            except ExchangeError as exc:
                # Что бы ни случилось с ордером, следующая проверка увидит правду
                guard.note(f"!! попытка {guard.close_attempts}: {name} не закрыт ({exc})")

    async def _wait(self, job: SpreadJob) -> None:
        if job.task is None:
            return
        done, _ = await asyncio.wait({job.task}, timeout=CLOSE_JOB_TIMEOUT_SEC)
        if not done:
            self.guard.note(
                f"задача закрытия {job.id[:8]} идёт дольше {CLOSE_JOB_TIMEOUT_SEC:.0f} с — останавливаем"
            )
            stop_job(job.id)
            await asyncio.wait({job.task}, timeout=30)
        self.guard.note(
            f"задача закрытия {job.id[:8]}: {job.status.value}"
            + (f" ({job.error})" if job.error else "")
        )

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass


# --- реестр ---

_guards: dict[str, Guard] = {}
_watchers: dict[str, GuardWatcher] = {}
# Файл с состоянием сторожей текущей сети. None — не сохраняем (тесты)
_store: Path | None = None


def configure_store(path: Path | str | None) -> None:
    global _store
    _store = Path(path) if path else None


def _record(guard: Guard) -> dict:
    config = asdict(guard.config)
    for name in DECIMAL_FIELDS:
        config[name] = str(config[name]) if config[name] is not None else None
    return {
        "id": guard.id,
        "network": guard.network,
        "status": guard.status.value,
        "armed": guard.armed,
        "reason": guard.reason,
        "closeAttempts": guard.close_attempts,
        "config": config,
    }


def _save() -> None:
    """Пишет на диск сторожей, которым ещё есть что делать."""
    if _store is None:
        return
    active = [
        _record(g) for g in _guards.values() if g.status in (GuardStatus.WATCHING, GuardStatus.CLOSING)
    ]
    try:
        _store.parent.mkdir(parents=True, exist_ok=True)
        tmp = _store.with_name(_store.name + ".tmp")
        tmp.write_text(json.dumps(active, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(_store)
    except OSError as exc:
        logger.warning("состояние сторожей не сохранено: %s", exc)


def _launch(guard: Guard) -> None:
    watcher = GuardWatcher(guard)
    _guards[guard.id] = guard
    _watchers[guard.id] = watcher
    guard.task = asyncio.create_task(watcher.run())


def restore_guards() -> int:
    """Поднимает сторожей, сохранённых до остановки процесса."""
    if _store is None or not _store.exists():
        return 0
    try:
        items = json.loads(_store.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("состояние сторожей не прочитано: %s", exc)
        return 0

    restored = 0
    for item in items:
        if item.get("id") in _guards:
            continue
        raw = dict(item["config"])
        for name in DECIMAL_FIELDS:
            # Поля, которых не было в старом файле, берут значение по умолчанию:
            # пустой допуск к цене уронил бы закрытие уже на бирже
            if name not in raw:
                continue
            raw[name] = Decimal(raw[name]) if raw[name] is not None else None
        if raw.get("close_slippage_pct") is None:
            raw.pop("close_slippage_pct", None)
        guard = Guard(
            id=item["id"],
            config=GuardConfig(**raw),
            status=GuardStatus(item.get("status", GuardStatus.WATCHING.value)),
            armed=bool(item.get("armed")),
            reason=item.get("reason"),
            close_attempts=int(item.get("closeAttempts", 0)),
            network=item.get("network", ""),
        )
        guard.note(
            "восстановлен после перезапуска"
            + (" посреди закрытия" if guard.status is GuardStatus.CLOSING else "")
        )
        _launch(guard)
        restored += 1
    return restored


def start_guard(config: GuardConfig) -> Guard:
    from .network import current, ensure_can_start

    ensure_can_start("сторожа")
    guard = Guard(id=uuid.uuid4().hex, config=config, network=current())
    _launch(guard)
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
    _save()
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
    """Остановка процесса. Сторожей не снимаем, а прерываем: их состояние
    остаётся на диске, и после запуска защита продолжится."""
    tasks = [g.task for g in _guards.values() if g.task and not g.task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
