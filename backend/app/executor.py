"""Исполнитель спреда: заливает парную позицию порциями по триггеру.

Обе ноги ставятся одновременно. Два риска, которые здесь решаются явно:

1. **Разный шаг лота.** У Binance BTCUSDT шаг 0.0001, у Aster — 0.001. Если
   округлять каждую ногу по своему шагу, позиции разъедутся. Поэтому объём
   порции квантуется по более грубому шагу из двух.
2. **Частичное исполнение.** IOC может залить одну ногу целиком, а вторую —
   наполовину. Разницу тут же срезаем reduce-only ордером на перекошенной
   ноге: восстановить хедж важнее, чем добрать объём.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Literal

from .config import get_settings
from .exchanges import ExchangeAdapter, ExchangeError, Order, get_adapter, get_stream
from .positions import spread_position
from .spread import Direction, SpreadSide, quote_spread

ZERO = Decimal(0)
OrderStyle = Literal["MARKET", "IOC", "MAKER"]
# Статусы, после которых ордера в стакане больше нет
TERMINAL_STATUSES = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}


# Нижняя граница шага опроса, когда стакан приходит по HTTP, а не стримом.
REST_POLL_FLOOR_SEC = 1.0


def poll_pause(configured: float, streaming: bool) -> float:
    """Шаг опроса спреда.

    По стриму расчёт стоит доли миллисекунды, поэтому опрашиваем так часто,
    как попросили. По HTTP каждый опрос — четыре запроса к биржам, поэтому
    шаг не опускается ниже секунды, каким бы ни был конфиг.
    """
    return configured if streaming else max(configured, REST_POLL_FLOOR_SEC)


def maker_price(
    bid: Decimal, ask: Decimal, tick: Decimal, side: str, improve_ticks: int
) -> Decimal:
    """Цена, по которой ставим лимитку в стакан.

    Встать *по* лучшей цене — значит попасть в хвост очереди на этом уровне.
    На тестнете там бывают десятки тысяч контрактов, и заявка не исполнится
    никогда. Поэтому по умолчанию улучшаем лучшую цену на тик: становимся
    первыми в очереди, оставаясь при этом мейкером.

    Цена всегда остаётся строго внутри спреда — иначе заявка пересекла бы
    противоположную сторону, и биржа отклонила бы её как post-only.
    """
    if improve_ticks <= 0 or tick <= 0 or bid <= 0 or ask <= 0:
        return bid if side == "BUY" else ask

    shift = tick * improve_ticks
    if side == "BUY":
        # выше лучшего бида, но строго ниже аска
        return min(bid + shift, ask - tick) if ask - tick > bid else bid
    # ниже лучшего аска, но строго выше бида
    return max(ask - shift, bid + tick) if bid + tick < ask else ask


class JobStatus(str, Enum):
    WAITING = "WAITING"    # ждём триггер спреда
    FILLING = "FILLING"    # заливаем порцию
    DONE = "DONE"          # набрали весь объём
    STOPPED = "STOPPED"    # остановлен вручную или по таймауту
    FAILED = "FAILED"      # ошибка, требующая внимания


@dataclass
class SpreadJobConfig:
    symbol: str
    total_qty: Decimal
    part_qty: Decimal
    exchange_a: str = "binance"
    exchange_b: str = "aster"
    interval_sec: float = 1.0
    # минимальный спред в процентах, при котором заливаем очередную порцию
    trigger_spread_pct: Decimal = Decimal("0.05")
    # None — берём то направление, которое сейчас выгоднее
    direction: Direction | None = None
    order_style: OrderStyle = "IOC"
    # --- параметры мейкерского режима ---
    # Нога, которая стоит лимиткой. None — та, где мейкерская комиссия ниже.
    maker_exchange: str | None = None
    # Сколько ждём исполнения лимитки в рамках одной порции
    maker_timeout_sec: float = 30.0
    # Как часто проверяем исполнение и не ушла ли цена
    maker_poll_sec: float = 0.3
    # На сколько тиков должна уйти цена, чтобы переставить заявку
    repeg_ticks: int = 1
    # На сколько тиков улучшаем лучшую цену, чтобы встать в начало очереди
    maker_improve_ticks: int = 1
    # для IOC: насколько отступаем от расчётной цены, чтобы заявка успела исполниться
    max_slippage_pct: Decimal = Decimal("0.02")
    leverage: int | None = None
    # Со стримом опрашиваем часто; на REST-откате шаг поднимается автоматически.
    poll_interval_sec: float = 0.05
    # сколько ждём триггер; None — пока не остановят руками
    timeout_sec: float | None = None
    # Сколько порций подряд могут не исполниться, прежде чем задача сдастся.
    # Без этого мейкер с недостижимой ценой крутился бы вечно.
    max_empty_parts: int = 3
    # закрытие спреда вместо набора
    reduce_only: bool = False
    depth: int = 20


@dataclass
class PartFill:
    index: int
    ts: float
    direction: Direction
    long_exchange: str
    short_exchange: str
    buy_price: Decimal
    buy_qty: Decimal
    sell_price: Decimal
    sell_qty: Decimal
    spread_pct: Decimal
    residual_delta: Decimal
    fee_pct: Decimal = ZERO

    @property
    def realized_net_spread_pct(self) -> Decimal:
        """Фактический спред за вычетом комиссий круга."""
        return self.realized_spread_pct - self.fee_pct

    @property
    def realized_spread_pct(self) -> Decimal:
        """Спред, который реально получился по ценам исполнения."""
        if self.buy_price == 0:
            return ZERO
        return (self.sell_price - self.buy_price) / self.buy_price * Decimal(100)


@dataclass
class SpreadJob:
    id: str
    config: SpreadJobConfig
    status: JobStatus = JobStatus.WAITING
    filled_qty: Decimal = ZERO
    fills: list[PartFill] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    error: str | None = None
    # Последний замер метрики, по которой ждём триггер. Без этого в интерфейсе
    # видно только «ждёт триггер», но не насколько далеко до срабатывания.
    last_metric_pct: Decimal | None = None
    last_metric_net_pct: Decimal | None = None
    metric_label: str = "спред"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def note(self, message: str) -> None:
        self.log.append(f"{time.strftime('%H:%M:%S')} {message}")
        del self.log[:-200]

    @property
    def avg_buy_price(self) -> Decimal:
        qty = sum((f.buy_qty for f in self.fills), ZERO)
        if qty == 0:
            return ZERO
        return sum((f.buy_price * f.buy_qty for f in self.fills), ZERO) / qty

    @property
    def avg_sell_price(self) -> Decimal:
        qty = sum((f.sell_qty for f in self.fills), ZERO)
        if qty == 0:
            return ZERO
        return sum((f.sell_price * f.sell_qty for f in self.fills), ZERO) / qty

    @property
    def avg_spread_pct(self) -> Decimal:
        buy = self.avg_buy_price
        if buy == 0:
            return ZERO
        return (self.avg_sell_price - buy) / buy * Decimal(100)

    @property
    def avg_fee_pct(self) -> Decimal:
        if not self.fills:
            return ZERO
        return sum((f.fee_pct for f in self.fills), ZERO) / Decimal(len(self.fills))

    @property
    def avg_net_spread_pct(self) -> Decimal:
        """Средний спред за вычетом комиссий — то, что реально останется."""
        return self.avg_spread_pct - self.avg_fee_pct

    @property
    def residual_delta(self) -> Decimal:
        return sum((f.residual_delta for f in self.fills), ZERO)


class SpreadExecutor:
    def __init__(self, job: SpreadJob) -> None:
        self.job = job
        self.cfg = job.config
        self._stop = asyncio.Event()
        # Спред, по которому позиция была набрана. Заполняется только при
        # закрытии — по нему считается, сколько круг заработает суммарно.
        self._entry_spread_pct: Decimal | None = None

    def stop(self) -> None:
        self._stop.set()

    # --- основной цикл ---

    async def run(self) -> None:
        job, cfg = self.job, self.cfg
        try:
            await self._guard_testnet()
            if cfg.reduce_only and cfg.direction is None:
                cfg.direction = await self._resolve_close_direction()
            step = await self._common_step()
            await self._apply_leverage()

            deadline = time.time() + cfg.timeout_sec if cfg.timeout_sec else None
            index = 0
            empty_parts = 0

            while job.filled_qty < cfg.total_qty and not self._stop.is_set():
                remaining = cfg.total_qty - job.filled_qty
                part = self._quantize(min(cfg.part_qty, remaining), step)
                if part <= 0:
                    job.note(f"остаток {remaining} меньше шага лота {step} — заканчиваем")
                    break

                job.status = JobStatus.WAITING
                side = await self._wait_for_trigger(part, deadline)
                if side is None:
                    job.status = JobStatus.STOPPED
                    job.note("остановлено: триггер не сработал")
                    break

                job.status = JobStatus.FILLING
                index += 1
                if cfg.order_style == "MAKER":
                    fill = await self._fill_part_maker(side, part, index)
                else:
                    fill = await self._fill_part(side, part, index, step)
                job.fills.append(fill)
                part_filled = min(fill.buy_qty, fill.sell_qty)
                job.filled_qty += part_filled

                if part_filled <= 0:
                    empty_parts += 1
                    if empty_parts >= cfg.max_empty_parts:
                        job.status = JobStatus.STOPPED
                        job.note(
                            f"остановлено: {empty_parts} порции подряд не исполнились"
                        )
                        break
                else:
                    empty_parts = 0

                job.note(
                    f"порция {index}: {fill.buy_qty} @ {fill.buy_price} / "
                    f"{fill.sell_qty} @ {fill.sell_price}, "
                    f"спред {fill.realized_spread_pct:.4f}% "
                    f"(нетто {fill.realized_net_spread_pct:.4f}%)"
                    + (f", хвост {fill.residual_delta}" if fill.residual_delta else "")
                )

                if job.filled_qty < cfg.total_qty and not self._stop.is_set():
                    await self._sleep(cfg.interval_sec)

            if job.status not in (JobStatus.STOPPED, JobStatus.FAILED):
                job.status = JobStatus.DONE if job.filled_qty >= cfg.total_qty else JobStatus.STOPPED
        except asyncio.CancelledError:
            job.status = JobStatus.STOPPED
            job.note("отменено")
            raise
        except Exception as exc:
            job.status = JobStatus.FAILED
            job.error = str(exc)
            job.note(f"ошибка: {exc}")
        finally:
            job.finished_at = time.time()

    # --- подготовка ---

    async def _guard_testnet(self) -> None:
        # Неторговую площадку отсекаем до всего остального: узнать об этом на
        # середине парного входа — значит остаться с голой второй ногой.
        for name in (self.cfg.exchange_a, self.cfg.exchange_b):
            if get_adapter(name).read_only:
                raise ExchangeError(name, "площадка только для данных, торговать через неё нельзя")

        if get_settings().allow_mainnet:
            return
        for name in (self.cfg.exchange_a, self.cfg.exchange_b):
            adapter = get_adapter(name)
            if not adapter.is_testnet:
                raise ExchangeError(
                    name, "боевая сеть заблокирована: включите ALLOW_MAINNET осознанно"
                )
            if not adapter.has_credentials:
                raise ExchangeError(name, "нет ключей — торговать нечем")

    async def _resolve_close_direction(self) -> Direction:
        """Направление закрытия определяется реальной позицией, а не спредом.

        При открытии направление можно выбирать по тому, что сейчас выгоднее —
        обе стороны эквивалентны. При закрытии это не так: если позиция
        binance LONG / aster SHORT, закрывать её можно только продажей на
        binance и покупкой на aster. Другое направление reduce-only отклонит
        биржа (нельзя "уменьшить" позицию ордером в ту же сторону), и раньше
        мы ловили именно эту ошибку, выбирая направление по спреду вслепую.
        """
        cfg = self.cfg
        pos = await spread_position(cfg.symbol, cfg.exchange_a, cfg.exchange_b)
        a_leg = next(leg for leg in pos.legs if leg.exchange == cfg.exchange_a)
        b_leg = next(leg for leg in pos.legs if leg.exchange == cfg.exchange_b)

        if a_leg.qty == 0 and b_leg.qty == 0:
            raise ExchangeError("spread", f"нет открытой позиции по {cfg.symbol} — закрывать нечего")
        if (a_leg.qty > 0) == (b_leg.qty > 0):
            raise ExchangeError(
                "spread",
                f"позиция не спредовая: {cfg.exchange_a}={a_leg.qty}, "
                f"{cfg.exchange_b}={b_leg.qty} — обе ноги в одну сторону или одна пустая",
            )

        # Закрываем в направлении, обратном текущей позиции: если сейчас
        # a в лонге, "открывающая" сторона a_long была бы BUY на a — а нам
        # нужна продажа, поэтому берём противоположный вариант.
        direction: Direction = "B_LONG_A_SHORT" if a_leg.qty > 0 else "A_LONG_B_SHORT"
        self._entry_spread_pct = pos.entry_spread_pct
        self.job.note(
            f"закрытие: {cfg.exchange_a} {a_leg.qty} / {cfg.exchange_b} {b_leg.qty} "
            f"-> направление {direction}, спред входа {pos.entry_spread_pct:.4f}%"
        )
        return direction

    async def _common_step(self) -> Decimal:
        """Более грубый шаг лота из двух — по нему равняем обе ноги."""
        a = await get_adapter(self.cfg.exchange_a).market(self.cfg.symbol)
        b = await get_adapter(self.cfg.exchange_b).market(self.cfg.symbol)
        return max(a.step_size, b.step_size)

    @staticmethod
    def _quantize(qty: Decimal, step: Decimal) -> Decimal:
        if step <= 0:
            return qty
        return (qty // step) * step

    async def _apply_leverage(self) -> None:
        if not self.cfg.leverage:
            return
        for name in (self.cfg.exchange_a, self.cfg.exchange_b):
            try:
                await get_adapter(name).set_leverage(self.cfg.symbol, self.cfg.leverage)
            except ExchangeError as exc:
                self.job.note(f"плечо на {name} не выставлено: {exc}")

    async def _sleep(self, seconds: float) -> None:
        """Спим, но просыпаемся сразу, если попросили остановиться."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    # --- ожидание триггера ---

    def _pick_side(self, sides: list[SpreadSide]) -> SpreadSide | None:
        if self.cfg.direction:
            return next((s for s in sides if s.direction == self.cfg.direction), None)
        return max(sides, key=lambda s: s.spread_pct)

    def _trigger_metric(self, side: SpreadSide) -> tuple[Decimal, Decimal, str]:
        """С чем сравнивать триггер: (значение, значение за вычетом комиссий, подпись).

        При наборе это спред текущего входа — чем он шире, тем выгоднее заходить.

        При закрытии сравнивать с ним бессмысленно: спред обратного входа
        положителен только если рынок полностью развернулся, поэтому задача
        висела бы вечно, пока прибыльное закрытие ждёт рядом. Считаем то, что
        реально интересует на выходе, — сколько спреда захвачено за круг:
        спред входа плюс спред закрытия (последний обычно отрицательный).
        """
        if self.cfg.reduce_only and self._entry_spread_pct is not None:
            captured = self._entry_spread_pct + side.spread_pct
            return captured, captured - side.fee_pct, "спред за круг"
        return side.spread_pct, side.net_spread_pct, "спред"

    async def _wait_for_trigger(self, part: Decimal, deadline: float | None) -> SpreadSide | None:
        cfg, job = self.cfg, self.job
        last_seen: Decimal | None = None
        last_note = 0.0

        while not self._stop.is_set():
            if deadline and time.time() > deadline:
                return None

            quote = await quote_spread(
                cfg.symbol, cfg.exchange_a, cfg.exchange_b, part, cfg.depth
            )
            # Пока стакан приходит стримом, опрос почти бесплатен. Если стрим
            # отвалился и мы ходим по HTTP, замедляемся, чтобы не выесть лимиты.
            streaming = quote.a.source == "ws" and quote.b.source == "ws"
            pause = poll_pause(cfg.poll_interval_sec, streaming)

            side = self._pick_side(quote.sides)
            if side is not None:
                metric, metric_net, label = self._trigger_metric(side)
                job.last_metric_pct = metric
                job.last_metric_net_pct = metric_net
                job.metric_label = label
                if metric >= cfg.trigger_spread_pct:
                    if side.fillable_qty >= part:
                        return side
                    job.note(
                        f"{label} {metric:.4f}% есть, но в стакане только "
                        f"{side.fillable_qty} из {part}"
                    )
                elif (
                    time.time() - last_note > 1.0
                    and (last_seen is None or abs(metric - last_seen) > Decimal("0.005"))
                ):
                    # На частом опросе лог захлебнётся — пишем не чаще раза в секунду.
                    job.note(
                        f"ждём: {label} {metric:.4f}% "
                        f"(нетто {metric_net:.4f}%) < "
                        f"триггера {cfg.trigger_spread_pct}%"
                    )
                    last_note = time.time()
                last_seen = metric

            await self._sleep(pause)
        return None

    # --- исполнение порции ---

    async def _fill_part(
        self, side: SpreadSide, qty: Decimal, index: int, step: Decimal
    ) -> PartFill:
        long_ad = get_adapter(side.long_exchange)
        short_ad = get_adapter(side.short_exchange)
        tag = f"as-{self.job.id[:8]}-{index}"

        buy_task = self._place(long_ad, "BUY", qty, side.buy_price, f"{tag}-l")
        sell_task = self._place(short_ad, "SELL", qty, side.sell_price, f"{tag}-s")
        buy_res, sell_res = await asyncio.gather(buy_task, sell_task, return_exceptions=True)

        buy_err = buy_res if isinstance(buy_res, BaseException) else None
        sell_err = sell_res if isinstance(sell_res, BaseException) else None

        if buy_err and sell_err:
            raise ExchangeError("spread", f"обе ноги не встали: {buy_err} | {sell_err}")

        # одна нога встала, вторая отвалилась — позиция голая, немедленно закрываем
        if buy_err or sell_err:
            naked_adapter = short_ad if buy_err else long_ad
            naked_order: Order = sell_res if buy_err else buy_res  # type: ignore[assignment]
            failed = buy_err or sell_err
            self.job.note(f"нога не встала ({failed}) — закрываем голую позицию")
            await self._unwind(naked_adapter, naked_order)
            raise ExchangeError("spread", f"порция {index} отменена: {failed}")

        buy: Order = buy_res  # type: ignore[assignment]
        sell: Order = sell_res  # type: ignore[assignment]

        # Если биржа так и не отдала цену исполнения, в отчёт уйдёт расчётная —
        # это надо видеть, иначе «фактический» спред окажется копией расчётного.
        for order in (buy, sell):
            if order.filled_qty > 0 and order.avg_price <= 0:
                self.job.note(
                    f"!! {order.exchange} не отдал цену исполнения по ордеру "
                    f"{order.order_id} — в отчёте расчётная цена"
                )

        residual, trimmed_buy, trimmed_sell = await self._rebalance(
            long_ad, short_ad, buy, sell, step
        )

        return PartFill(
            index=index,
            ts=time.time(),
            direction=side.direction,
            long_exchange=side.long_exchange,
            short_exchange=side.short_exchange,
            buy_price=buy.avg_price or side.buy_price,
            buy_qty=buy.filled_qty - trimmed_buy,
            sell_price=sell.avg_price or side.sell_price,
            sell_qty=sell.filled_qty - trimmed_sell,
            spread_pct=side.spread_pct,
            residual_delta=residual,
            fee_pct=side.fee_pct,
        )

    # --- мейкерское исполнение ---

    async def _maker_roles(
        self, side: SpreadSide
    ) -> tuple[ExchangeAdapter, ExchangeAdapter, str, str]:
        """Кто стоит в стакане, а кто хеджирует по рынку.

        По умолчанию лимитку ставим там, где мейкерская комиссия ниже.
        """
        long_ad = get_adapter(side.long_exchange)
        short_ad = get_adapter(side.short_exchange)

        maker_name = self.cfg.maker_exchange
        if not maker_name:
            long_fees, short_fees = await asyncio.gather(
                long_ad.fees(self.cfg.symbol), short_ad.fees(self.cfg.symbol)
            )
            maker_name = (
                side.long_exchange if long_fees.maker <= short_fees.maker else side.short_exchange
            )

        if maker_name == side.long_exchange:
            return long_ad, short_ad, "BUY", "SELL"
        return short_ad, long_ad, "SELL", "BUY"

    async def _best_price(
        self, adapter: ExchangeAdapter, side: str, tick: Decimal
    ) -> Decimal | None:
        """Цена постановки лимитки: по стриму, иначе по REST."""
        stream = get_stream(adapter.name)
        book = stream.book(self.cfg.symbol) if stream is not None else None
        if book is None:
            book = await adapter.order_book(self.cfg.symbol, 5)
        bid, ask = book.best_bid, book.best_ask
        if bid is None or ask is None:
            return bid if side == "BUY" else ask
        return maker_price(bid, ask, tick, side, self.cfg.maker_improve_ticks)

    async def _hedge(self, adapter: ExchangeAdapter, side: str, qty: Decimal) -> Order | None:
        """Закрывает вторую ногу по рынку. Скорость здесь важнее цены:
        пока хедж не встал, позиция голая."""
        market = await adapter.market(self.cfg.symbol)
        qty = market.round_qty(qty)
        if qty <= 0:
            return None
        try:
            return await adapter.place_order(
                self.cfg.symbol,
                side,  # type: ignore[arg-type]
                qty,
                type="MARKET",
                reduce_only=self.cfg.reduce_only,
            )
        except ExchangeError as exc:
            self.job.note(f"!! хедж {qty} на {adapter.name} не встал: {exc} — позиция голая")
            return None

    async def _cancel_quietly(self, adapter: ExchangeAdapter, order: Order) -> None:
        try:
            await adapter.cancel_order(self.cfg.symbol, order.order_id)
        except ExchangeError:
            # ордер мог исполниться или отмениться сам — исполнение всё равно подберём
            pass

    async def _fill_part_maker(self, side: SpreadSide, qty: Decimal, index: int) -> PartFill:
        """Одна порция мейкером: держим лимитку, переставляем за ценой,
        каждое исполнение немедленно хеджируем на второй бирже."""
        maker_ad, taker_ad, maker_side, taker_side = await self._maker_roles(side)
        market = await maker_ad.market(self.cfg.symbol)
        tick = market.tick_size

        state = {
            "filled": ZERO,          # исполнено мейкерской ногой
            "maker_notional": ZERO,
            "hedged": ZERO,          # захеджировано на второй ноге
            "hedge_notional": ZERO,
            "counted": ZERO,         # учтено по текущему ордеру
        }
        order: Order | None = None
        order_price: Decimal | None = None
        deadline = time.time() + self.cfg.maker_timeout_sec

        async def absorb(fresh: Order) -> None:
            """Подбирает новое исполнение и сразу хеджирует именно его."""
            new = fresh.filled_qty - state["counted"]
            if new <= 0:
                return
            state["counted"] = fresh.filled_qty
            state["filled"] += new
            state["maker_notional"] += new * (fresh.avg_price or order_price or ZERO)
            hedge = await self._hedge(taker_ad, taker_side, new)
            if hedge is not None:
                state["hedged"] += hedge.filled_qty
                state["hedge_notional"] += hedge.filled_qty * (
                    hedge.avg_price or ZERO
                )

        try:
            while (
                state["filled"] < qty
                and time.time() < deadline
                and not self._stop.is_set()
            ):
                best = await self._best_price(maker_ad, maker_side, tick)
                if best is None:
                    await self._sleep(self.cfg.maker_poll_sec)
                    continue
                target = market.round_price(best)

                moved = (
                    order_price is not None
                    and abs(target - order_price) >= tick * self.cfg.repeg_ticks
                )
                if order is not None and moved:
                    await self._cancel_quietly(maker_ad, order)
                    try:
                        await absorb(await maker_ad.get_order(self.cfg.symbol, order.order_id))
                    except ExchangeError:
                        pass
                    order, order_price, state["counted"] = None, None, ZERO

                if order is None:
                    remaining = market.round_qty(qty - state["filled"])
                    if remaining <= 0:
                        break
                    try:
                        order = await maker_ad.place_order(
                            self.cfg.symbol,
                            maker_side,  # type: ignore[arg-type]
                            remaining,
                            type="LIMIT",
                            price=target,
                            time_in_force="GTX",
                            reduce_only=self.cfg.reduce_only,
                        )
                        order_price, state["counted"] = target, ZERO
                    except ExchangeError as exc:
                        # GTX отклоняется, если заявка встала бы тейкером: цена ушла.
                        self.job.note(f"мейкер: заявка отклонена ({exc}), пробуем заново")
                        order, order_price = None, None
                        await self._sleep(self.cfg.maker_poll_sec)
                        continue

                await self._sleep(self.cfg.maker_poll_sec)
                try:
                    fresh = await maker_ad.get_order(self.cfg.symbol, order.order_id)
                except ExchangeError:
                    continue
                await absorb(fresh)
                if fresh.status in TERMINAL_STATUSES:
                    order, order_price, state["counted"] = None, None, ZERO
        finally:
            if order is not None:
                await self._cancel_quietly(maker_ad, order)
                try:
                    await absorb(await maker_ad.get_order(self.cfg.symbol, order.order_id))
                except ExchangeError:
                    pass

        filled = state["filled"]
        hedged = state["hedged"]
        maker_price = state["maker_notional"] / filled if filled else ZERO
        hedge_price = state["hedge_notional"] / hedged if hedged else ZERO

        if filled == 0:
            self.job.note(f"мейкер: порция {index} не исполнилась за {self.cfg.maker_timeout_sec}с")

        if maker_side == "BUY":
            buy_price, buy_qty, sell_price, sell_qty = maker_price, filled, hedge_price, hedged
        else:
            buy_price, buy_qty, sell_price, sell_qty = hedge_price, hedged, maker_price, filled

        # Комиссия круга здесь дешевле: одна нога мейкерская, вторая тейкерская.
        maker_fees, taker_fees = await asyncio.gather(
            maker_ad.fees(self.cfg.symbol), taker_ad.fees(self.cfg.symbol)
        )
        fee_pct = (maker_fees.maker + taker_fees.taker) * Decimal(2) * Decimal(100)

        return PartFill(
            index=index,
            ts=time.time(),
            direction=side.direction,
            long_exchange=side.long_exchange,
            short_exchange=side.short_exchange,
            buy_price=buy_price,
            buy_qty=buy_qty,
            sell_price=sell_price,
            sell_qty=sell_qty,
            spread_pct=side.spread_pct,
            residual_delta=filled - hedged,
            fee_pct=fee_pct,
        )

    async def _place(
        self, adapter: ExchangeAdapter, side: str, qty: Decimal, reference: Decimal, tag: str
    ) -> Order:
        market = await adapter.market(self.cfg.symbol)
        qty = market.round_qty(qty)

        if self.cfg.order_style == "MARKET":
            return await adapter.place_order(
                self.cfg.symbol,
                side,  # type: ignore[arg-type]
                qty,
                type="MARKET",
                reduce_only=self.cfg.reduce_only,
                client_order_id=tag,
            )

        # IOC по цене с допуском: берём ликвидность сразу, но не хуже лимита
        slip = self.cfg.max_slippage_pct / Decimal(100)
        limit = reference * (Decimal(1) + slip) if side == "BUY" else reference * (Decimal(1) - slip)
        return await adapter.place_order(
            self.cfg.symbol,
            side,  # type: ignore[arg-type]
            qty,
            type="LIMIT",
            price=market.round_price(limit),
            time_in_force="IOC",
            reduce_only=self.cfg.reduce_only,
            client_order_id=tag,
        )

    async def _unwind(self, adapter: ExchangeAdapter, order: Order) -> None:
        """Закрывает случайно оставшуюся голую ногу по рынку."""
        if order.filled_qty <= 0:
            return
        opposite = "SELL" if order.side == "BUY" else "BUY"
        try:
            await adapter.place_order(
                self.cfg.symbol,
                opposite,  # type: ignore[arg-type]
                order.filled_qty,
                type="MARKET",
                reduce_only=True,
            )
        except ExchangeError as exc:
            self.job.note(f"!! не удалось закрыть голую ногу на {adapter.name}: {exc}")

    async def _rebalance(
        self,
        long_ad: ExchangeAdapter,
        short_ad: ExchangeAdapter,
        buy: Order,
        sell: Order,
        step: Decimal,
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Срезает перекос между ногами.

        Возвращает (несрезанный остаток, срезано с длинной ноги, срезано с короткой).
        Срезанное надо вычесть из учёта: в позиции этого объёма уже нет, и в
        среднюю цену входа он попадать не должен.
        """
        delta = buy.filled_qty - sell.filled_qty
        if abs(delta) < step:
            return delta, ZERO, ZERO

        heavy_adapter, heavy_side = (long_ad, "SELL") if delta > 0 else (short_ad, "BUY")
        excess = abs(delta)
        market = await heavy_adapter.market(self.cfg.symbol)
        trim = market.round_qty(excess)

        price = buy.avg_price if delta > 0 else sell.avg_price
        if trim <= 0 or (price and trim * price < market.min_notional):
            self.job.note(
                f"перекос {excess} на {heavy_adapter.name} меньше минимального ордера — оставляем"
            )
            return delta, ZERO, ZERO

        try:
            await heavy_adapter.place_order(
                self.cfg.symbol,
                heavy_side,  # type: ignore[arg-type]
                trim,
                type="MARKET",
                reduce_only=True,
            )
            self.job.note(f"перекос {trim} срезан на {heavy_adapter.name}")
            residual = delta - (trim if delta > 0 else -trim)
            if delta > 0:
                return residual, trim, ZERO
            return residual, ZERO, trim
        except ExchangeError as exc:
            self.job.note(f"!! перекос {excess} на {heavy_adapter.name} не срезан: {exc}")
            return delta, ZERO, ZERO


# --- реестр задач ---

_jobs: dict[str, SpreadJob] = {}
_executors: dict[str, SpreadExecutor] = {}


def start_job(config: SpreadJobConfig) -> SpreadJob:
    job = SpreadJob(id=uuid.uuid4().hex, config=config)
    executor = SpreadExecutor(job)
    _jobs[job.id] = job
    _executors[job.id] = executor
    job.task = asyncio.create_task(executor.run())
    job.note(
        f"старт: {config.symbol} {config.total_qty} порциями по {config.part_qty}, "
        f"триггер {config.trigger_spread_pct}%"
    )
    return job


def get_job(job_id: str) -> SpreadJob | None:
    return _jobs.get(job_id)


def list_jobs() -> list[SpreadJob]:
    return sorted(_jobs.values(), key=lambda j: j.started_at, reverse=True)


def stop_job(job_id: str) -> bool:
    executor = _executors.get(job_id)
    if executor is None:
        return False
    executor.stop()
    return True


async def stop_all() -> None:
    for executor in _executors.values():
        executor.stop()
    tasks = [j.task for j in _jobs.values() if j.task and not j.task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
