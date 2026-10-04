"""Исполнитель спреда: заливает парную позицию порциями по триггеру.

Обе ноги ставятся одновременно. Риски, которые здесь решаются явно:

1. **Разный шаг лота.** У Binance BTCUSDT шаг 0.0001, у Aster — 0.001. Если
   округлять каждую ногу по своему шагу, позиции разъедутся. Поэтому объём
   порции квантуется по более грубому шагу из двух.
2. **Частичное исполнение.** IOC может залить одну ногу целиком, а вторую —
   наполовину. На входе разницу срезаем reduce-only ордером на перекошенной
   ноге: восстановить хедж важнее, чем добрать объём. На выходе срезать нельзя —
   это снова открыло бы позицию, — поэтому дозакрываем отстающую ногу.
3. **Неизвестный результат.** Таймаут или обрыв на постановке ордера не значит
   «ордера нет»: биржа могла его принять и залить. Каждый ордер ставится со
   своим `clientOrderId`, и после потерянного ответа его сначала ищут на бирже.
   Компенсировать вслепую нельзя: закрыв вторую ногу, пока первая на самом деле
   стоит, получили бы голую позицию ровно там, где её не ждали.
4. **Сверка по позициям.** После любого сбоя учёт задачи правду знать не может,
   поэтому перекос между ногами проверяется и устраняется по данным самих бирж.
   Не вышло — задача помечается `unhedged`, и охотник не заходит в пару снова.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Literal

from . import fills as fills_journal
from . import state, tradelog
from .config import get_settings
from .exchanges import ExchangeAdapter, ExchangeError, Order, get_adapter, get_stream
from .exchanges.base import OutcomeUnknown
from .positions import spread_position
from .spread import Direction, SpreadQuote, SpreadSide, quote_spread

logger = logging.getLogger(__name__)

ZERO = Decimal(0)
OrderStyle = Literal["MARKET", "IOC", "MAKER"]
# Статусы, после которых ордера в стакане больше нет
TERMINAL_STATUSES = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}
# Начало clientOrderId всех наших ордеров: по нему сторож отличает свои заявки
# от чужих, когда проверяет, что после закрытия ничего не осталось.
CLIENT_ID_PREFIX = "as-"

# Сколько раз ищем ордер, ответ на который потерялся, и с какой паузой
ORDER_LOOKUP_ATTEMPTS = 5
ORDER_LOOKUP_PAUSE_SEC = 1.0
# Сколько раз проверяем, что снятая лимитка действительно снята
CANCEL_CONFIRM_ATTEMPTS = 5
# Сверка по позициям после сбоя. Пауза нужна, чтобы биржи успели отразить
# последние сделки в позиции.
SETTLE_ATTEMPTS = 3
SETTLE_DELAY_SEC = 1.0

# Нижняя граница шага опроса, когда стакан приходит по HTTP, а не стримом.
REST_POLL_FLOOR_SEC = 1.0


# Плечо на паре выставляется один раз и запоминается. Раньше каждый вход слал
# его заново на обе биржи по очереди — это ~300 мс между сигналом и первым
# замером, а спред 17.09.2026 на UAIUSDT прожил меньше 100 мс. Запоминаем не
# навсегда: плечо могут поменять руками на бирже.
LEVERAGE_CACHE_SEC = 1800.0
# Стакан из стрима старше этого триггер перепроверяет по REST. Тихий стакан
# стрим отдаёт хоть минутной давности: 20.09.2026 на BTWUSDT триггер сработал
# по цене Aster возрастом 1.7 с, ask к тому моменту ушёл, нога не исполнилась.
TRIGGER_MAX_BOOK_AGE_MS = 500
# Перепроверка по REST стоит веса: на стоячем спреде не чаще раза в секунду
STALE_CONFIRM_PAUSE_SEC = 1.0
# Строки «ждём» пишутся в trade.log не чаще раза в столько секунд
WAIT_LOG_PERSIST_SEC = 60.0
_leverage_set: dict[tuple[str, str, str], tuple[int, bool, float]] = {}


def leverage_is_set(exchange: str, symbol: str, leverage: int, cross: bool = True) -> bool:
    from .network import current

    cached = _leverage_set.get((current(), exchange, symbol))
    return (
        cached is not None
        and cached[:2] == (leverage, cross)
        and time.time() - cached[2] < LEVERAGE_CACHE_SEC
    )


async def ensure_leverage(
    symbol: str, exchanges: tuple[str, ...], leverage: int, cross: bool = True
) -> dict[str, str]:
    """Выставляет режим маржи и плечо там, где они ещё не выставлены, на всех
    биржах разом. По умолчанию — кросс-маржа: изолированная нога живёт только
    на своей марже и ликвидируется проливом, при котором счёт её спас бы.

    Возвращает ошибки по биржам; удачно выставленное запоминается. Режим,
    который биржа отказалась менять (Binance — при открытой позиции), тоже
    запоминается: повтор упрётся в то же самое.
    """
    from .network import current

    todo = [name for name in exchanges if not leverage_is_set(name, symbol, leverage, cross)]

    async def one(name: str) -> None:
        adapter = get_adapter(name)
        problem = None
        try:
            await adapter.set_margin_mode(symbol, cross)
        except ExchangeError as exc:
            problem = f"режим маржи не сменён: {exc}"
        await adapter.set_leverage(symbol, leverage, cross)
        _leverage_set[(current(), name, symbol)] = (leverage, cross, time.time())
        if problem:
            raise ExchangeError(name, problem)

    results = await asyncio.gather(*(one(n) for n in todo), return_exceptions=True)
    errors = {}
    for name, res in zip(todo, results):
        if isinstance(res, BaseException) and not isinstance(res, Exception):
            raise res
        if isinstance(res, Exception):
            errors[name] = str(res)
    return errors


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
    # Кросс-маржа (по умолчанию) или изолированная
    margin_cross: bool = True
    # Коридор TP/SL на биржах после входа, ±% от марка; None — не ставить
    protect_pct: Decimal | None = None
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
    # Когда охотник увидел сигнал (time.time()). Задача отмечает в логе, сколько
    # от него прошло до плеча, замера и ордеров: спред живёт доли секунды, и
    # без этих отметок не видно, где теряется время.
    signal_ts: float | None = None
    # Очерёдность ног. None — обе разом. Имя биржи — сначала IOC на ней, а
    # вторая нога идёт рыночным ордером только на исполненный объём. Выгодная
    # цена обычно стоит на отстающей бирже, и её первыми снимают боты быстрее
    # нас: при одновременной постановке опережающая биржа исполнялась, а
    # отстающая нет, и исполненную ногу приходилось срезать с убытком
    # (17.09.2026, BULLAUSDT). По очереди промах ничего не стоит, но на время
    # хеджа — сотня-другая миллисекунд — позиция открыта с одной стороны.
    first_leg: str | None = None
    # Возраст стакана, после которого сработавший триггер перепроверяется по
    # REST. None — верить стрику любой давности
    max_book_age_ms: int | None = TRIGGER_MAX_BOOK_AGE_MS
    # Кто завёл задачу: manual, hunter или guard. Нужно журналу порций —
    # ручные заливы в истории смотрят отдельно от охотника
    origin: str = "manual"
    # Позиции по символу на обеих биржах до задачи: {биржа: qty строкой}.
    # None — задача снимет их сама перед первым ордером. Охотник передаёт нули:
    # он заходит только в символ без позиций и уже проверил это своим снимком,
    # а лишний запрос стоил бы ему времени на входе
    baseline: dict | None = None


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
    # Сеть, в которой задача запущена. Ордер в другой сети она не поставит.
    network: str = ""
    # Перекос между ногами, который не удалось устранить даже сверкой по
    # позициям. Пока он есть, заходить в пару снова нельзя.
    unhedged: bool = False
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def note(self, message: str, persist: bool = True) -> None:
        """Запись в журнал задачи; persist=False — только в интерфейс, не на диск."""
        self.log.append(f"{time.strftime('%H:%M:%S')} {message}")
        del self.log[:-200]
        if persist:
            tradelog.write("job", self.id, f"{self.config.symbol}: {message}")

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
        from .network import current

        self.job = job
        self.cfg = job.config
        self._stop = asyncio.Event()
        # Спред, по которому позиция была набрана. Заполняется только при
        # закрытии — по нему считается, сколько круг заработает суммарно.
        self._entry_spread_pct: Decimal | None = None
        if not job.network:
            job.network = current()
        self._seq = 0
        # Уходил ли в сеть хоть один ордер: сверять позиции без него незачем
        self._orders_sent = False
        # Позиции по символу до первого ордера: от них считает перекос сверка
        self._baseline: dict[str, Decimal] | None = None
        # Был сбой, после которого учёт мог разойтись с биржами
        self._trouble = False
        # Последний замер спреда: по нему видно, какие стаканы стояли за решением
        self._last_quote: SpreadQuote | None = None
        # Отметки времени от сигнала охотника, ещё не записанные в лог
        self._marks: list[str] = []
        self._last_quote_marked = False
        # Процесс останавливается — задача не снята, а прервана
        self._shutdown = False

    def stop(self, shutdown: bool = False) -> None:
        """Снять задачу. `shutdown=True` — процесс останавливается, а не человек.

        Разница важна для восстановления: снятое руками не поднимается после
        перезапуска, а прерванное остановкой сервера — поднимается.
        """
        self._shutdown = shutdown
        self._stop.set()

    # --- основной цикл ---

    async def run(self) -> None:
        job = self.job
        try:
            await self._run()
            if self._trouble:
                await self._settle()
            await self._protect()
        except asyncio.CancelledError:
            job.status = JobStatus.STOPPED
            job.note("отменено")
            raise
        except Exception as exc:
            job.status = JobStatus.FAILED
            job.error = str(exc) or type(exc).__name__
            job.note(f"ошибка: {job.error}")
            if self._orders_sent:
                await self._settle()
        finally:
            job.finished_at = time.time()

    async def _run(self) -> None:
        job, cfg = self.job, self.cfg
        await self._guard_testnet()
        if cfg.reduce_only and cfg.direction is None:
            cfg.direction = await self._resolve_close_direction()
        step = await self._common_step()
        await self._apply_leverage()
        await self._snapshot_baseline()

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
            state.save("job", job.id, job.status.value, cfg)
            side = await self._wait_for_trigger(part, deadline)
            if side is None:
                job.status = JobStatus.STOPPED
                if not self._shutdown:
                    job.note("остановлено: триггер не сработал")
                break

            job.status = JobStatus.FILLING
            # С этого момента ордера могут уйти: после перезапуска задачу
            # продолжать нельзя, её разбирает сверка
            state.save("job", job.id, job.status.value, cfg)
            index += 1
            if cfg.order_style == "MAKER":
                fill = await self._fill_part_maker(side, part, index)
            elif cfg.first_leg:
                fill = await self._fill_part_sequential(side, part, index, step)
            else:
                fill = await self._fill_part(side, part, index, step)
            job.fills.append(fill)
            self._journal_fill(fill)
            part_filled = min(fill.buy_qty, fill.sell_qty)
            job.filled_qty += part_filled

            if part_filled <= 0:
                empty_parts += 1
                if empty_parts >= cfg.max_empty_parts:
                    job.status = JobStatus.STOPPED
                    job.note(f"остановлено: {empty_parts} порции подряд не исполнились")
                    break
            else:
                empty_parts = 0

            # Ожидание против факта: по нему видно, во что обходится задержка
            # между замером и исполнением. На закрытии именно она съедала прибыль.
            slip = fill.realized_spread_pct - fill.spread_pct
            job.note(
                f"порция {index}: {fill.buy_qty} @ {fill.buy_price} / "
                f"{fill.sell_qty} @ {fill.sell_price}, "
                f"спред {fill.realized_spread_pct:.4f}% "
                f"(нетто {fill.realized_net_spread_pct:.4f}%)"
                + (f", ожидали {fill.spread_pct:.4f}%, {'хуже' if slip < 0 else 'лучше'} на "
                   f"{abs(slip):.4f}%" if fill.buy_qty > 0 or fill.sell_qty > 0 else "")
                + (f", хвост {fill.residual_delta}" if fill.residual_delta else "")
            )

            if job.filled_qty < cfg.total_qty and not self._stop.is_set():
                await self._sleep(cfg.interval_sec)

        if job.status not in (JobStatus.STOPPED, JobStatus.FAILED):
            job.status = JobStatus.DONE if job.filled_qty >= cfg.total_qty else JobStatus.STOPPED
        if not self._shutdown:
            state.forget("job", job.id)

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

    async def _protect(self) -> None:
        """Коридор TP/SL на биржах после входа — ставится заново от цен входа
        ног, поэтому после долива он вокруг новой средней."""
        cfg = self.cfg
        if cfg.reduce_only or not cfg.protect_pct or self.job.filled_qty <= 0:
            return
        from . import brackets

        try:
            bracket = await brackets.protect(cfg.symbol, [cfg.exchange_a, cfg.exchange_b], cfg.protect_pct)
        except ExchangeError as exc:
            self.job.note(f"коридор TP/SL не поставлен: {exc}")
            return
        self.job.note(
            f"коридор TP/SL ±{cfg.protect_pct}% поставлен"
            + (f", ошибки: {bracket.errors}" if bracket.errors else "")
        )

    async def _apply_leverage(self) -> None:
        # Закрытию плечо и режим маржи ни к чему: менять их на открытой
        # позиции посреди выхода — лишний риск
        if not self.cfg.leverage or self.cfg.reduce_only:
            return
        errors = await ensure_leverage(
            self.cfg.symbol, (self.cfg.exchange_a, self.cfg.exchange_b), self.cfg.leverage,
            self.cfg.margin_cross,
        )
        for name, err in errors.items():
            self.job.note(f"плечо или режим маржи на {name}: {err}")
        self._mark("плечо")

    def _mark(self, step: str) -> None:
        """Запоминает, через сколько миллисекунд от сигнала пройден шаг."""
        if self.cfg.signal_ts is not None:
            self._marks.append(f"{step} +{(time.time() - self.cfg.signal_ts) * 1000:.0f}")

    def _flush_marks(self) -> str:
        if not self._marks:
            return ""
        out = "; от сигнала, мс: " + ", ".join(self._marks)
        self._marks = []
        return out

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
        last_saved = 0.0
        last_confirm = 0.0

        while not self._stop.is_set():
            if deadline and time.time() > deadline:
                return None

            quote = await quote_spread(
                cfg.symbol, cfg.exchange_a, cfg.exchange_b, part, cfg.depth
            )
            self._last_quote = quote
            if self._last_quote_marked is False:
                self._mark("замер")
                self._last_quote_marked = True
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
                    stale = self._stale_legs(quote)
                    if stale:
                        # Спред нарисован старым стаканом — перепроверяем его
                        # по REST, но не чаще раза в секунду
                        if time.time() - last_confirm < STALE_CONFIRM_PAUSE_SEC:
                            await self._sleep(pause)
                            continue
                        last_confirm = time.time()
                        quote = await quote_spread(
                            cfg.symbol, cfg.exchange_a, cfg.exchange_b, part, cfg.depth,
                            max_age_ms=cfg.max_book_age_ms,
                        )
                        self._last_quote = quote
                        side = self._pick_side(quote.sides)
                        fresh_metric = self._trigger_metric(side)[0] if side is not None else None
                        if side is None or fresh_metric < cfg.trigger_spread_pct:
                            job.note(
                                f"{label} {metric:.4f}% был на старом стакане ({stale}); "
                                "по свежему — "
                                + (f"{fresh_metric:.4f}%" if fresh_metric is not None else "нет стороны")
                                + ", ждём"
                            )
                            last_seen = None
                            await self._sleep(pause)
                            continue
                        metric, metric_net, label = self._trigger_metric(side)
                        job.last_metric_pct, job.last_metric_net_pct = metric, metric_net
                    if side.fillable_qty >= part:
                        job.note(
                            f"триггер: {label} {metric:.4f}% ≥ {cfg.trigger_spread_pct:.4f}%; "
                            f"{self._describe_books(quote)}{self._flush_marks()}"
                        )
                        return side
                    job.note(
                        f"{label} {metric:.4f}% есть, но в стакане только "
                        f"{side.fillable_qty} из {part}"
                    )
                elif (
                    time.time() - last_note > 1.0
                    and (last_seen is None or abs(metric - last_seen) > Decimal("0.005"))
                ):
                    # На частом опросе лог захлебнётся — в интерфейс пишем не
                    # чаще раза в секунду, а на диск — раз в минуту. Строки
                    # «ждём» от одной задачи съедали весь trade.log за сутки, и
                    # 23.09.2026 запись о входе по 龙虾USDT уже была стёрта
                    # ротацией, когда понадобился разбор
                    persist = time.time() - last_saved >= WAIT_LOG_PERSIST_SEC
                    job.note(
                        f"ждём: {label} {metric:.4f}% "
                        f"(нетто {metric_net:.4f}%) < "
                        f"триггера {cfg.trigger_spread_pct}%"
                        + (f"; {self._describe_books(quote)}{self._flush_marks()}" if self._marks else ""),
                        persist=persist,
                    )
                    last_note = time.time()
                    if persist:
                        last_saved = last_note
                last_seen = metric

            await self._sleep(pause)
        return None

    def _journal_fill(self, fill: PartFill) -> None:
        """Порция с исполнением хоть на одной ноге — в журнал на диске."""
        if fill.buy_qty <= 0 and fill.sell_qty <= 0:
            return
        cfg = self.cfg
        fills_journal.append(
            fills_journal.FillRecord(
                id=f"{self.job.id}-{fill.index}",
                job_id=self.job.id,
                network=self.job.network,
                origin=cfg.origin,
                symbol=cfg.symbol,
                ts=fill.ts,
                reduce_only=cfg.reduce_only,
                long_exchange=fill.long_exchange,
                short_exchange=fill.short_exchange,
                buy_qty=fill.buy_qty,
                buy_price=fill.buy_price,
                sell_qty=fill.sell_qty,
                sell_price=fill.sell_price,
                spread_pct=fill.realized_spread_pct,
                fee_pct=fill.fee_pct,
                order_style=cfg.order_style,
            )
        )

    def _stale_legs(self, quote: SpreadQuote) -> str:
        """Ноги со стаканом из стрима старше предела: «aster 1726 мс». Пусто — все свежие."""
        limit = self.cfg.max_book_age_ms
        if limit is None:
            return ""
        return ", ".join(
            f"{leg.exchange} {leg.book_age_ms} мс"
            for leg in (quote.a, quote.b)
            if leg.source == "ws" and leg.book_age_ms > limit
        )

    # --- постановка ордеров ---

    def _check_network(self) -> None:
        from .network import current

        if current() != self.job.network:
            raise ExchangeError(
                "spread",
                f"сеть переключилась на {current()} посреди задачи, начатой в {self.job.network}",
            )

    def _client_id(self, role: str) -> str:
        """Свой clientOrderId на каждый ордер: по нему ордер ищут после сбоя."""
        self._seq += 1
        return f"{CLIENT_ID_PREFIX}{self.job.id[:8]}-{self._seq}{role}"

    async def _submit(
        self,
        adapter: ExchangeAdapter,
        side: str,
        qty: Decimal,
        *,
        role: str,
        type: str = "MARKET",
        price: Decimal | None = None,
        time_in_force: str = "GTC",
        reduce_only: bool = False,
    ) -> Order:
        """Ставит ордер и добивается определённости.

        Возвращает ордер, если он есть на бирже. Бросает `ExchangeError`, если
        его точно нет, и `OutcomeUnknown`, если выяснить так и не удалось.
        """
        self._check_network()
        client_id = self._client_id(role)
        self._orders_sent = True
        try:
            return await adapter.place_order(
                self.cfg.symbol,
                side,  # type: ignore[arg-type]
                qty,
                type=type,  # type: ignore[arg-type]
                price=price,
                time_in_force=time_in_force,  # type: ignore[arg-type]
                reduce_only=reduce_only,
                client_order_id=client_id,
            )
        except OutcomeUnknown as exc:
            self.job.note(
                f"!! {adapter.name}: ответ на ордер {client_id} потерян ({exc}) — ищем его на бирже"
            )
            found = await self._lookup(adapter, client_id, exc, resting=time_in_force == "GTX")
            self.job.note(
                f"{adapter.name}: ордер {client_id} найден — {found.status}, исполнено {found.filled_qty}"
            )
            return found

    async def _lookup(
        self, adapter: ExchangeAdapter, client_id: str, cause: Exception, resting: bool
    ) -> Order:
        """Ищет ордер по clientOrderId после потерянного ответа."""
        misses = 0
        last_error: Exception | None = None
        last_seen: Order | None = None
        for attempt in range(ORDER_LOOKUP_ATTEMPTS):
            if attempt:
                await asyncio.sleep(ORDER_LOOKUP_PAUSE_SEC)
            try:
                order = await adapter.find_order(self.cfg.symbol, client_id)
            except ExchangeError as exc:
                last_error = exc
                continue
            if order is None:
                misses += 1
                # Одного «не найден» мало: биржа могла ещё не записать ордер.
                if misses >= 2:
                    raise ExchangeError(
                        adapter.name, f"ордер {client_id} до биржи не дошёл: {cause}"
                    ) from cause
                continue
            # Лимитка в стакане так и стоит — это нормально. IOC и рыночный
            # ждём до конечного статуса, чтобы знать исполненный объём.
            if resting or order.status in TERMINAL_STATUSES:
                return order
            last_seen = order
        if last_seen is not None:
            return last_seen
        self._trouble = True
        raise OutcomeUnknown(
            adapter.name,
            f"результат ордера {client_id} неизвестен: {last_error or cause}",
        )

    async def _place(
        self, adapter: ExchangeAdapter, side: str, qty: Decimal, reference: Decimal, role: str
    ) -> Order:
        market = await adapter.market(self.cfg.symbol)
        qty = market.round_qty(qty)

        if self.cfg.order_style == "MARKET":
            return await self._submit(
                adapter, side, qty, role=role, type="MARKET", reduce_only=self.cfg.reduce_only
            )

        # IOC по цене с допуском: берём ликвидность сразу, но не хуже лимита
        slip = self.cfg.max_slippage_pct / Decimal(100)
        limit = reference * (Decimal(1) + slip) if side == "BUY" else reference * (Decimal(1) - slip)
        return await self._submit(
            adapter,
            side,
            qty,
            role=role,
            type="LIMIT",
            price=market.round_price(limit),
            time_in_force="IOC",
            reduce_only=self.cfg.reduce_only,
        )

    # --- исполнение порции ---

    async def _fill_part(
        self, side: SpreadSide, qty: Decimal, index: int, step: Decimal
    ) -> PartFill:
        long_ad = get_adapter(side.long_exchange)
        short_ad = get_adapter(side.short_exchange)

        self._mark("ордера")
        buy_res, sell_res = await asyncio.gather(
            self._place(long_ad, "BUY", qty, side.buy_price, "l"),
            self._place(short_ad, "SELL", qty, side.sell_price, "s"),
            return_exceptions=True,
        )
        self._mark("ответы")
        if self._marks:
            self.job.note(f"порция {index}: ордера ушли{self._flush_marks()}")
        for res in (buy_res, sell_res):
            if isinstance(res, BaseException) and not isinstance(res, Exception):
                raise res  # отмена задачи и подобное не глотаем

        buy_err = buy_res if isinstance(buy_res, Exception) else None
        sell_err = sell_res if isinstance(sell_res, Exception) else None

        if isinstance(buy_err, OutcomeUnknown) or isinstance(sell_err, OutcomeUnknown):
            # Одна из ног могла встать, а могла нет. Закрывать вторую по нашему
            # учёту нельзя — голой осталась бы как раз первая. Решает сверка.
            self._trouble = True
            raise OutcomeUnknown(
                "spread", f"порция {index}: результат ордера неизвестен — {buy_err or sell_err}"
            )

        if buy_err and sell_err:
            raise ExchangeError("spread", f"обе ноги не встали: {buy_err} | {sell_err}")

        if buy_err or sell_err:
            failed = buy_err or sell_err
            if self.cfg.reduce_only:
                buy_res, sell_res = await self._retry_close_leg(
                    long_ad, short_ad, buy_res, sell_res, failed  # type: ignore[arg-type]
                )
            else:
                # Вход: одна нога встала, вторая точно нет — закрываем голую
                filled_ad = short_ad if buy_err else long_ad
                filled_order: Order = sell_res if buy_err else buy_res  # type: ignore[assignment]
                self.job.note(f"нога не встала ({failed}) — закрываем голую позицию")
                await self._unwind(filled_ad, filled_order)
                raise ExchangeError("spread", f"порция {index} отменена: {failed}")

        buy: Order = buy_res  # type: ignore[assignment]
        sell: Order = sell_res  # type: ignore[assignment]
        await self._explain_misses((long_ad, buy, side.buy_price), (short_ad, sell, side.sell_price), qty=qty)

        # Если биржа так и не отдала цену исполнения, в отчёт уйдёт расчётная —
        # это надо видеть, иначе «фактический» спред окажется копией расчётного.
        for order in (buy, sell):
            if order.filled_qty > 0 and order.avg_price <= 0:
                self.job.note(
                    f"!! {order.exchange} не отдал цену исполнения по ордеру "
                    f"{order.order_id} — в отчёте расчётная цена"
                )

        residual, buy_adj, sell_adj, fix_price = await self._rebalance(long_ad, short_ad, buy, sell, step)

        return PartFill(
            index=index,
            ts=time.time(),
            direction=side.direction,
            long_exchange=side.long_exchange,
            short_exchange=side.short_exchange,
            buy_price=self._leg_price(buy, buy_adj, fix_price, side.buy_price),
            buy_qty=buy.filled_qty + buy_adj,
            sell_price=self._leg_price(sell, sell_adj, fix_price, side.sell_price),
            sell_qty=sell.filled_qty + sell_adj,
            spread_pct=side.spread_pct,
            residual_delta=residual,
            fee_pct=side.fee_pct,
        )

    async def _fill_part_sequential(
        self, side: SpreadSide, qty: Decimal, index: int, step: Decimal
    ) -> PartFill:
        """Порция по очереди: IOC на первой бирже, затем рыночный хедж на исполненное."""
        long_ad = get_adapter(side.long_exchange)
        short_ad = get_adapter(side.short_exchange)
        first_is_long = side.long_exchange == self.cfg.first_leg
        first_ad, second_ad = (long_ad, short_ad) if first_is_long else (short_ad, long_ad)
        first_side, second_side = ("BUY", "SELL") if first_is_long else ("SELL", "BUY")
        first_ref = side.buy_price if first_is_long else side.sell_price
        first_role, second_role = ("l", "s") if first_is_long else ("s", "l")

        self._mark("ордера")
        try:
            first = await self._place(first_ad, first_side, qty, first_ref, first_role)
        except OutcomeUnknown:
            # Могла встать — решает сверка по позициям
            self._trouble = True
            raise
        self._mark(f"{first_ad.name}")

        hedge_qty = self._quantize(first.filled_qty, step)
        second: Order | None = None
        if hedge_qty > 0:
            try:
                second = await self._submit(
                    second_ad, second_side, hedge_qty, role=second_role, type="MARKET",
                    reduce_only=self.cfg.reduce_only,
                )
            except OutcomeUnknown:
                self._trouble = True
                raise
            except ExchangeError as exc:
                self._trouble = True
                if not self.cfg.reduce_only:
                    self.job.note(f"хедж на {second_ad.name} не встал ({exc}) — закрываем {first_ad.name}")
                    await self._unwind(first_ad, first)
                raise ExchangeError("spread", f"порция {index}: хедж не встал: {exc}") from exc
            self._mark(f"хедж {second_ad.name}")
        if self._marks:
            self.job.note(f"порция {index}: сначала {first_ad.name}, затем {second_ad.name}{self._flush_marks()}")
        await self._explain_misses((first_ad, first, first_ref), qty=qty)

        if second is None:
            # Первая нога не исполнилась (или меньше шага лота) — хеджировать нечего
            empty = Order(
                exchange=second_ad.name, symbol=self.cfg.symbol, order_id="", client_order_id="",
                side=second_side, type="MARKET", status="NOT_SENT", price=ZERO, qty=ZERO,
                filled_qty=ZERO, avg_price=ZERO,
            )
            second = empty
        buy, sell = (first, second) if first_is_long else (second, first)
        residual, buy_adj, sell_adj, fix_price = await self._rebalance(long_ad, short_ad, buy, sell, step)

        return PartFill(
            index=index,
            ts=time.time(),
            direction=side.direction,
            long_exchange=side.long_exchange,
            short_exchange=side.short_exchange,
            buy_price=self._leg_price(buy, buy_adj, fix_price, side.buy_price),
            buy_qty=buy.filled_qty + buy_adj,
            sell_price=self._leg_price(sell, sell_adj, fix_price, side.sell_price),
            sell_qty=sell.filled_qty + sell_adj,
            spread_pct=side.spread_pct,
            residual_delta=residual,
            fee_pct=side.fee_pct,
        )

    @staticmethod
    def _describe_books(quote: SpreadQuote) -> str:
        """Какие стаканы стояли за решением: откуда, какой давности и с каким опозданием."""
        parts = []
        for leg in (quote.a, quote.b):
            parts.append(
                f"{leg.exchange} bid {leg.book.best_bid} / ask {leg.book.best_ask} "
                f"[{leg.source}, возраст {leg.book_age_ms} мс, опоздание {leg.book_lag_ms} мс]"
            )
        return "; ".join(parts)

    async def _explain_misses(
        self, *legs: tuple[ExchangeAdapter, Order, Decimal], qty: Decimal
    ) -> None:
        """Нога не исполнилась целиком — пишем, где на самом деле была цена.

        IOC не исполняется, если цена ушла дальше допуска. Когда так случается,
        важно знать, ушла ли она за те сотни миллисекунд, что шёл ордер, или
        стакан, по которому считали спред, уже тогда не совпадал с биржей.
        """
        for adapter, order, reference in legs:
            if order.filled_qty >= qty:
                continue
            try:
                book = await adapter.order_book(self.cfg.symbol, 5)
            except ExchangeError as exc:
                self.job.note(f"{adapter.name}: {order.side} исполнен на {order.filled_qty} из {qty}, стакан не получили: {exc}")
                continue
            actual = book.best_ask if order.side == "BUY" else book.best_bid
            gap = (
                f"{(actual - reference) / reference * 100:+.3f}%"
                if actual and reference
                else "?"
            )
            self.job.note(
                f"{adapter.name}: {order.side} IOC по {order.price} исполнен на {order.filled_qty} из {qty}; "
                f"расчётная цена {reference}, на бирже сейчас "
                f"{'ask' if order.side == 'BUY' else 'bid'} {actual} ({gap} от расчётной)"
            )

    async def _retry_close_leg(
        self,
        long_ad: ExchangeAdapter,
        short_ad: ExchangeAdapter,
        buy_res: Order | Exception,
        sell_res: Order | Exception,
        failed: Exception,
    ) -> tuple[Order, Order]:
        """Закрытие: одна нога закрылась, вторая точно нет.

        Откатывать закрывшуюся ногу — значит снова открыть позицию. Цель
        закрытия другая, поэтому дозакрываем ту, что не встала.
        """
        if isinstance(buy_res, Exception):
            done: Order = sell_res  # type: ignore[assignment]
            adapter, side = long_ad, "BUY"
        else:
            done = buy_res
            adapter, side = short_ad, "SELL"
        if done.filled_qty <= 0:
            raise ExchangeError("spread", f"нога закрытия не встала: {failed}")

        self.job.note(f"нога закрытия на {adapter.name} не встала ({failed}) — повторяем по рынку")
        qty = (await adapter.market(self.cfg.symbol)).round_qty(done.filled_qty)
        try:
            retry = await self._submit(adapter, side, qty, role="r", type="MARKET", reduce_only=True)
        except ExchangeError as exc:
            self._trouble = True
            raise ExchangeError(
                "spread", f"нога закрытия на {adapter.name} не встала и после повтора: {exc}"
            ) from exc
        return (retry, done) if side == "BUY" else (done, retry)

    async def _unwind(self, adapter: ExchangeAdapter, order: Order) -> None:
        """Закрывает на входе голую ногу по рынку."""
        if order.filled_qty <= 0:
            return
        opposite = "SELL" if order.side == "BUY" else "BUY"
        try:
            fix = await self._submit(
                adapter, opposite, order.filled_qty, role="u", type="MARKET", reduce_only=True
            )
        except ExchangeError as exc:
            self._trouble = True
            self.job.note(f"!! не удалось закрыть голую ногу на {adapter.name}: {exc}")
            return
        if fix.filled_qty < order.filled_qty:
            self._trouble = True
            self.job.note(
                f"!! голая нога на {adapter.name} закрыта частично: "
                f"{fix.filled_qty} из {order.filled_qty}"
            )

    def _leg_price(self, order: Order, adjustment: Decimal, fix_price: Decimal, quote: Decimal) -> Decimal:
        """Фактическая цена ноги порции с учётом компенсации.

        Дозакрытие (поправка > 0) — средневзвешенная по ордеру и добору. Срез на
        входе (поправка < 0) — чистая стоимость оставшегося объёма. Котировка —
        только если биржа не отдала ни одной цены, и это пишется в журнал.
        """
        base_qty, base_px = order.filled_qty, order.avg_price
        if adjustment != 0 and fix_price > 0:
            total = base_qty + adjustment
            if total > 0:
                return (base_qty * base_px + adjustment * fix_price) / total
            return base_px or fix_price
        if base_px > 0:
            return base_px
        if base_qty > 0 or adjustment != 0:
            self.job.note(f"!! {order.exchange}: цены исполнения нет — в журнале котировка {quote}")
        return quote

    async def _rebalance(
        self,
        long_ad: ExchangeAdapter,
        short_ad: ExchangeAdapter,
        buy: Order,
        sell: Order,
        step: Decimal,
    ) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        """Устраняет перекос между ногами порции.

        Возвращает (оставшийся перекос, поправку к купленному, поправку к
        проданному, цену исполнения компенсации). Поправки — фактически
        исполненный объём компенсации: на входе срезанное вычитается из учёта,
        на выходе дозакрытое прибавляется. Цена нужна, чтобы порция записала
        фактическую цену ноги, а не котировку: 23.09.2026 выход по 龙虾USDT
        записался «по 0.1994», хотя дозакрыт рынком по 0.20064.
        """
        delta = buy.filled_qty - sell.filled_qty
        if abs(delta) < step:
            return delta, ZERO, ZERO, ZERO

        if not self.cfg.reduce_only:
            # Вход: одна нога набрала больше — срезаем лишнее с неё.
            adapter, side, leg, sign = (
                (long_ad, "SELL", "buy", -1) if delta > 0 else (short_ad, "BUY", "sell", -1)
            )
        else:
            # Выход: одна нога закрылась сильнее. Срезать её нельзя — reduce-only
            # в ту же сторону биржа отклонит, а позицию надо закрыть, а не
            # открыть. Купили больше, чем продали, — значит недопродан лонг.
            adapter, side, leg, sign = (
                (short_ad, "SELL", "sell", 1) if delta > 0 else (long_ad, "BUY", "buy", 1)
            )

        excess = abs(delta)
        market = await adapter.market(self.cfg.symbol)
        want = market.round_qty(excess)
        price = buy.avg_price or sell.avg_price
        if want <= 0 or (price and want * price < market.min_notional):
            self.job.note(
                f"перекос {excess} на {adapter.name} меньше минимального ордера — оставляем"
            )
            return delta, ZERO, ZERO, ZERO

        try:
            fix = await self._submit(adapter, side, want, role="f", type="MARKET", reduce_only=True)
        except ExchangeError as exc:
            self._trouble = True
            self.job.note(f"!! перекос {excess} на {adapter.name} не устранён: {exc}")
            return delta, ZERO, ZERO, ZERO

        # Считаем исполненное, а не запрошенное: биржа могла залить меньше
        done = min(fix.filled_qty, want)
        adjustment = Decimal(sign) * done
        buy_adj, sell_adj = (adjustment, ZERO) if leg == "buy" else (ZERO, adjustment)
        residual = (buy.filled_qty + buy_adj) - (sell.filled_qty + sell_adj)
        if done < want:
            self._trouble = True
            self.job.note(
                f"!! перекос устранён частично: {done} из {want} на {adapter.name}, "
                f"осталось {residual}"
            )
        else:
            action = "дозакрыт" if self.cfg.reduce_only else "срезан"
            price_note = f" по {fix.avg_price}" if fix.avg_price > 0 else ""
            self.job.note(f"перекос {done} {action} на {adapter.name}{price_note}")
        return residual, buy_adj, sell_adj, fix.avg_price

    # --- сверка по позициям ---

    async def _snapshot_baseline(self) -> None:
        """Запомнить позиции по символу до первого ордера задачи.

        Сверка выравнивает только то, что изменилось с этого момента. Раньше
        она смотрела на позиции целиком: 21.09.2026 задача Gate⇄Aster по
        龙虾USDT упёрлась в лимит Aster, ни одного ордера не исполнила, а
        сверка приняла шорт 200 на Aster — хедж связки Binance⇄Aster — за
        перекос и откупила его, оставив лонг на Binance голым.

        Без снимка задача ордеров не ставит: разобрать сбой потом было бы не
        по чему.
        """
        cfg, job = self.cfg, self.job
        if cfg.baseline is not None:
            self._baseline = {ex: Decimal(str(q)) for ex, q in cfg.baseline.items()}
            return
        last_error: Exception | None = None
        for _ in range(SETTLE_ATTEMPTS):
            try:
                found = await asyncio.gather(
                    *(get_adapter(ex).positions(cfg.symbol) for ex in (cfg.exchange_a, cfg.exchange_b))
                )
            except Exception as exc:
                last_error = exc
                await asyncio.sleep(SETTLE_DELAY_SEC)
                continue
            self._baseline = {
                ex: sum((p.qty for p in rows if p.symbol == cfg.symbol), ZERO)
                for ex, rows in zip((cfg.exchange_a, cfg.exchange_b), found)
            }
            if any(self._baseline.values()):
                job.note(
                    "позиции до задачи: "
                    + ", ".join(f"{ex} {q}" for ex, q in self._baseline.items())
                    + " — перекос сверка считает от них"
                )
            return
        raise ExchangeError(
            "spread", f"позиции по {cfg.symbol} до задачи не получены ({last_error}) — ордера не ставим"
        )

    async def _settle(self) -> None:
        """Сверяет ноги по позициям бирж и устраняет перекос.

        Учёт задачи после сбоя правду знать не может: ответ мог потеряться,
        компенсация — исполниться частично. Позиции на биржах — единственное,
        чему здесь можно верить. Правило одно для входа и выхода: лишнее — у
        ноги, которая смотрит в сторону перекоса, её и уменьшаем.
        """
        cfg, job = self.cfg, self.job
        for attempt in range(SETTLE_ATTEMPTS):
            await asyncio.sleep(SETTLE_DELAY_SEC)
            try:
                pos = await spread_position(
                    cfg.symbol, cfg.exchange_a, cfg.exchange_b, with_funding_history=False
                )
                step = await self._common_step()
            except Exception as exc:
                job.note(f"сверка позиций не удалась ({exc})")
                continue

            # Перекос — только то, что изменилось за задачу. Позиции, бывшие
            # на счёте до неё, принадлежат другим связкам
            base = self._baseline or {}
            net = pos.net_delta - sum(base.values(), ZERO)
            if abs(net) < step:
                job.note("сверка: перекос устранён" if attempt else "сверка: ноги ровные")
                job.unhedged = False
                return

            candidates = [leg for leg in pos.legs if leg.qty != 0 and (leg.qty > 0) == (net > 0)]
            leg = max(candidates, key=lambda item: abs(item.qty))
            adapter = get_adapter(leg.exchange)
            side = "SELL" if net > 0 else "BUY"
            try:
                qty = (await adapter.market(cfg.symbol)).round_qty(min(abs(net), abs(leg.qty)))
                job.note(f"сверка: перекос {net} — {side} {qty} на {leg.exchange}")
                await self._submit(adapter, side, qty, role="c", type="MARKET", reduce_only=True)
            except Exception as exc:
                job.note(f"!! сверка: ордер на {leg.exchange} не прошёл ({exc})")

        job.unhedged = True
        job.note("!! перекос между ногами не устранён — нужна ручная проверка позиций")
        if job.status is not JobStatus.FAILED:
            job.status = JobStatus.FAILED
            job.error = "перекос между ногами не устранён"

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
        """Закрывает вторую ногу по рынку. Скорость здесь важнее цены: пока
        хедж не встал, позиция голая.

        None — объём меньше шага лота, хеджировать пока нечего. Отказ биржи
        бросается наружу: решать, что с ним делать, должен вызывающий.
        """
        market = await adapter.market(self.cfg.symbol)
        qty = market.round_qty(qty)
        if qty <= 0:
            return None
        return await self._submit(
            adapter, side, qty, role="h", type="MARKET", reduce_only=self.cfg.reduce_only
        )

    async def _cancel_confirmed(self, adapter: ExchangeAdapter, order: Order) -> Order:
        """Снимает лимитку и дожидается, что её больше нет в стакане.

        Ставить новую заявку, пока отмена старой не подтверждена, нельзя: если
        старая жива, исполнятся обе. Раньше отказ отмены молча глотался, и
        следом ставилась новая заявка.
        """
        last_error: Exception | None = None
        for attempt in range(CANCEL_CONFIRM_ATTEMPTS):
            if attempt:
                await asyncio.sleep(self.cfg.maker_poll_sec)
            try:
                await adapter.cancel_order(self.cfg.symbol, order.order_id)
            except ExchangeError as exc:
                # Отказ отмены не значит, что заявка стоит: она могла
                # исполниться или сняться сама. Что с ней, скажет статус.
                last_error = exc
            try:
                fresh = await adapter.get_order(self.cfg.symbol, order.order_id)
            except ExchangeError as exc:
                last_error = exc
                continue
            if fresh.status in TERMINAL_STATUSES:
                return fresh
        self._trouble = True
        raise OutcomeUnknown(
            adapter.name,
            f"отмена заявки {order.order_id} не подтверждена"
            + (f": {last_error}" if last_error else ""),
        )

    async def _fill_part_maker(self, side: SpreadSide, qty: Decimal, index: int) -> PartFill:
        """Одна порция мейкером: держим лимитку, переставляем за ценой,
        каждое исполнение немедленно хеджируем на второй бирже.

        Не встал хедж — новых заявок не ставим: иначе мейкерская нога
        продолжала бы набирать объём, не покрытый ничем.
        """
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
        unhedged = False
        order: Order | None = None
        order_price: Decimal | None = None
        deadline = time.time() + self.cfg.maker_timeout_sec

        async def absorb(fresh: Order) -> None:
            """Подбирает новое исполнение и сразу хеджирует непокрытое."""
            nonlocal unhedged
            new = fresh.filled_qty - state["counted"]
            if new > 0:
                state["counted"] = fresh.filled_qty
                state["filled"] += new
                state["maker_notional"] += new * (fresh.avg_price or order_price or ZERO)
            outstanding = state["filled"] - state["hedged"]
            if outstanding <= 0 or unhedged:
                return
            try:
                hedge = await self._hedge(taker_ad, taker_side, outstanding)
            except ExchangeError as exc:
                unhedged = True
                self._trouble = True
                self.job.note(
                    f"!! хедж {outstanding} на {taker_ad.name} не встал: {exc} — "
                    "новые заявки не ставим"
                )
                return
            if hedge is None:
                return
            state["hedged"] += hedge.filled_qty
            state["hedge_notional"] += hedge.filled_qty * (hedge.avg_price or ZERO)
            if hedge.filled_qty < hedge.qty:
                unhedged = True
                self._trouble = True
                self.job.note(
                    f"!! хедж на {taker_ad.name} исполнился частично: "
                    f"{hedge.filled_qty} из {hedge.qty} — новые заявки не ставим"
                )

        try:
            while (
                state["filled"] < qty
                and time.time() < deadline
                and not self._stop.is_set()
                and not unhedged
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
                    fresh = await self._cancel_confirmed(maker_ad, order)
                    order = None
                    await absorb(fresh)
                    order_price, state["counted"] = None, ZERO
                    continue

                if order is None:
                    remaining = market.round_qty(qty - state["filled"])
                    if remaining <= 0:
                        break
                    try:
                        order = await self._submit(
                            maker_ad,
                            maker_side,
                            remaining,
                            role="m",
                            type="LIMIT",
                            price=target,
                            time_in_force="GTX",
                            reduce_only=self.cfg.reduce_only,
                        )
                        order_price, state["counted"] = target, ZERO
                    except OutcomeUnknown:
                        # Стоит ли заявка, неизвестно — новую поверх не ставим
                        raise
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
                fresh = await self._cancel_confirmed(maker_ad, order)
                await absorb(fresh)

        if unhedged:
            raise ExchangeError(
                "spread",
                f"мейкер: хедж на {taker_ad.name} не встал — порция {index} остановлена, "
                "новые заявки не ставим",
            )

        filled = state["filled"]
        hedged = state["hedged"]
        maker_avg = state["maker_notional"] / filled if filled else ZERO
        hedge_avg = state["hedge_notional"] / hedged if hedged else ZERO

        if filled == 0:
            self.job.note(f"мейкер: порция {index} не исполнилась за {self.cfg.maker_timeout_sec}с")

        if maker_side == "BUY":
            buy_price, buy_qty, sell_price, sell_qty = maker_avg, filled, hedge_avg, hedged
        else:
            buy_price, buy_qty, sell_price, sell_qty = hedge_avg, hedged, maker_avg, filled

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


# --- реестр задач ---

_jobs: dict[str, SpreadJob] = {}
_executors: dict[str, SpreadExecutor] = {}


def start_job(config: SpreadJobConfig, job_id: str | None = None) -> SpreadJob:
    from .network import current, ensure_can_start

    ensure_can_start("задачу исполнения")
    job = SpreadJob(id=job_id or uuid.uuid4().hex, config=config, network=current())
    executor = SpreadExecutor(job)
    _jobs[job.id] = job
    _executors[job.id] = executor
    # Пока ордера не ушли, задачу можно поднять после перезапуска как есть
    state.save("job", job.id, job.status.value, config)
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


def resume_jobs() -> int:
    """Поднимает задачи, прерванные остановкой процесса.

    Только те, что ещё ждали триггер: на бирже по ним ничего нет, и продолжить
    ожидание безопасно. Задача, прерванная посреди залива, не продолжается —
    её ноги разбирают сторож и сверка позиций.
    """
    from .network import current

    restored = 0
    for item in state.saved("job", current()):
        if item["id"] in _jobs:
            continue
        if item["status"] != JobStatus.WAITING.value:
            # Ордера уже уходили — сами не продолжаем
            logger.warning(
                "задача %s прервана посреди залива и не восстановлена: позицию разбирает сверка",
                item["id"][:8],
            )
            state.forget("job", item["id"])
            continue
        try:
            config = state.load_config(SpreadJobConfig, item["config"])
        except Exception as exc:
            logger.warning("задача %s не восстановлена: %s", item["id"][:8], exc)
            state.forget("job", item["id"])
            continue
        job = start_job(config, job_id=item["id"])
        job.note("задача восстановлена после перезапуска — ордера ещё не уходили")
        restored += 1
    return restored


def stop_job(job_id: str) -> bool:
    executor = _executors.get(job_id)
    if executor is None:
        return False
    state.forget("job", job_id)
    executor.stop()
    return True


async def stop_all() -> None:
    for job in _jobs.values():
        if job.status is JobStatus.WAITING:
            job.note("сервер останавливается — задача продолжит ждать триггер после запуска")
        elif job.status is JobStatus.FILLING:
            # Ордера уже уходили: сама такая задача не продолжится, её ноги
            # разбирают сторож и сверка позиций
            job.note("!! сервер останавливается посреди залива — позицию разберёт сверка")
    for executor in _executors.values():
        executor.stop(shutdown=True)
    tasks = [j.task for j in _jobs.values() if j.task and not j.task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
