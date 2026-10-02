"""Охотник: ищет спред по всем парам и заходит сам.

Сканер уже находит расхождения, исполнитель уже умеет заходить парой, сторож
уже умеет закрывать по порогу. Охотник связывает их: увидел спред выше порога —
запустил вход и сразу повесил на позицию TP/SL.

Автономная торговля требует ограничителей, и здесь их два рода.

**Политика** — сколько позиций держать одновременно: это решает трейдер.

**Корректность** — то, без чего бот сломается независимо от настроек:

* Вход запускается асинхронно, а позиция появляется на бирже через секунды.
  Пока её не видно, следующий тик сканера зашёл бы в ту же пару ещё раз, и так
  каждые несколько секунд. Поэтому пара помечается занятой сразу при запуске
  входа, а не когда позиция доедет до биржи.
* Между сканом и постановкой ордеров спред может исчезнуть. Поэтому порог
  передаётся исполнителю: он проверяет его ещё раз в момент входа и не заходит
  вслепую по устаревшему замеру.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

from . import journal, state, tradelog
from .config import get_settings
from .network import is_mainnet
from .exchanges import ExchangeError, get_adapter, get_stream
from .exchanges.base import RateLimited
from .executor import (
    OrderStyle,
    SpreadJobConfig,
    ensure_leverage,
    get_job,
    leverage_is_set,
    start_job,
)
from .brackets import DEFAULT_PCT as DEFAULT_PROTECT_PCT
from .pnl import pnl_report
from .positions import spread_position
from .protection import (
    GuardConfig,
    GuardStatus,
    check_thresholds,
    get_guard,
    list_guards,
    start_guard,
    stop_guard,
    validate_thresholds,
)
from .scanner import ScanRow, _scan_one, scan
from .spread import NoLiveBook

logger = logging.getLogger(__name__)

ZERO = Decimal(0)
HUNDRED = Decimal(100)
MAX_CONSECUTIVE_FAILURES = 10
MAX_EVENTS = 200
# Паузу биржи пережидаем кусками: запись в журнал раз в пять минут показывает,
# что охотник жив, а не завис.
RATE_LIMIT_WAIT_STEP_SEC = 300.0
BLOCKED_NOTE_EVERY_SEC = 60.0

# Потолок плеча, который нельзя поднять из интерфейса.
#
# Позиция дельта-нейтральна, но ноги стоят на разных биржах, и убыток одной не
# покрывается прибылью другой, пока позиция открыта: деньги лежат на чужом
# счёте. Движение цены примерно на 100/L процентов ликвидирует убыточную ногу —
# и прибыль второй остаётся невостребованной. Поэтому плечо здесь ограничивает
# не доходность, а то, переживёт ли позиция всплеск.
HARD_MAX_LEVERAGE = 20

# Сколько ждём, что вход состоится, прежде чем освободить пару. Спред живёт
# недолго: если за это время не залилось, ловить в нём уже нечего.
ENTRY_TIMEOUT_SEC = 60.0

# --- реакция на стакан ---
#
# Скан раз в пару секунд опаздывает к спреду, который живёт доли секунды:
# 17.09.2026 на UAIUSDT Binance провалился на 0.8%, Aster догнал его через
# 47 мс, а скан заметил расхождение через 163 мс. Поэтому охотник слушает
# стримы и проверяет пару сразу, как только у неё сменился стакан. Скан
# остаётся: он обновляет выборку, лучший спред и бумажные круги.
#
# Обновления одной пары копим столько, прежде чем проверять
REACT_BATCH_SEC = 0.02
# Полный расчёт пары не чаще этого: дешёвая проверка лучших цен идёт на каждом
# проходе, а дорогой расчёт — только когда она прошла
REACT_RECHECK_SEC = 0.25
# Снимок позиций на биржах для проверки пары перед входом. Раньше перед
# каждым входом позиции спрашивались по REST — ещё сотня-другая миллисекунд.
EXPOSURE_REFRESH_SEC = 3.0
EXPOSURE_MAX_AGE_SEC = 6.0
# Плечо заранее выставляется всем парам выборки, по одной за раз с такой
# паузой. Раньше — только парам, чей круг уже дотягивал до половины порога, но
# спред появляется скачком: 17.09 на AKEUSDT и BULLAUSDT плечо выставлялось
# после сигнала, 307 мс, и к первому замеру спреда уже не было.
LEVERAGE_PREWARM_PAUSE_SEC = 0.2
SKIP_NOTE_EVERY_SEC = 10.0

# --- чему не давать заходить ---
#
# 18.09.2026 на проде из 137 кругов исполнилось 8, все на GUSDT, и все в минус:
# −0.78 USDT. Вход исполнялся даже лучше расчёта (0.76% против 0.63%), а
# закрытие уходило в среднем на 0.3% хуже стакана, по которому сработал порог.
# Тейк 0.2% такого шума не покрывает. Отсюда три ограничителя:
#
# Тейк должен покрывать стоимость выхода: комиссии входа (они уже уплачены и в
# тейк не входят), переход через спред на выходе и запас на исполнение.
EXIT_SLIPPAGE_BUFFER_PCT = Decimal("0.2")
# Пара, у которой за сутки был 15-минутный ход больше этого, — не наш рынок:
# у GUSDT он 2.26%, у USELESSUSDT 5.05%, а у половины рынка ниже 1.5%. При
# пороге 2% за ночь 18–19.09 отсев срабатывал больше тысячи раз на каждой
# машине и закрывал почти весь список, поэтому порог поднят: 3% всё равно не
# пропускает AKEUSDT с его 8% хода, но оставляет рабочих кандидатов.
MAX_MOVE_15M_PCT = Decimal("3.0")
# Сколько убыточных кругов подряд по паре терпим и насколько её потом закрываем
MAX_LOSSES_BEFORE_COOLDOWN = 2
LOSS_COOLDOWN_SEC = 6 * 3600.0
# Как часто пересчитываем ход цены по паре
MOVE_TTL_SEC = 900.0


class HunterStatus(str, Enum):
    HUNTING = "HUNTING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


@dataclass
class HunterConfig:
    # Порог входа по спреду за круг: за вычетом комиссий И обратного перехода
    # через спред на выходе. Порог по одному только нетто был приглашением
    # зайти туда, откуда выход дороже входа.
    min_round_pct: Decimal = Decimal("0.24")
    # Размер задаётся одним из двух способов. Номинал — сколько встанет в рынок;
    # маржа — сколько своих денег под это заморозится. Второй способ понятнее,
    # потому что бюджет у трейдера в марже, а не в номинале, и при плече номинал
    # получается кратно больше.
    notional: Decimal = Decimal("100")
    margin_per_position: Decimal | None = None
    exchange_a: str = "binance"
    exchange_b: str = "aster"
    symbols: list[str] | None = None
    # Какие пары обходить, если явного списка нет. Точный скан всех ~400 пар по
    # стакану — сотни запросов за проход; «wide» оценивает весь рынок по лучшим
    # ценам и отдаёт в точный скан только лучшие.
    universe_filter: str = "mixed"
    universe_limit: int = 30
    min_volume_usd: Decimal = Decimal(200_000)
    # Пары сверх выборки — всегда в скане, без порога объёма
    pinned: list[str] | None = None
    usdt_only: bool = True
    # Политика: сколько пар держать открытыми одновременно
    max_positions: int = 3
    order_style: OrderStyle = "IOC"
    # Очерёдность ног: None — разом, имя биржи — сначала на ней (см. SpreadJobConfig)
    first_leg: str | None = None
    # Запас на исполнение выхода поверх комиссий и перехода через спред
    exit_slippage_buffer_pct: Decimal = EXIT_SLIPPAGE_BUFFER_PCT
    # Порог суточной дёрганности пары; 0 — не фильтровать
    max_move_15m_pct: Decimal = MAX_MOVE_15M_PCT
    max_slippage_pct: Decimal = Decimal("0.05")
    # Следопыт: всё как на охоте, но вместо ордеров — запись в журнал. Нужен,
    # чтобы проверять пороги и характеры, не платя за проверку. Метрика входа
    # у нас однажды систематически врала целые сутки; такой прогон показал бы
    # это за час и бесплатно.
    dry_run: bool = False
    # Не трогать пары, где обратный переход через спред дороже этого.
    #
    # Стоимость выхода уже вычтена из метрики круга, так что дело не в
    # арифметике. Дело в том, что на широкой книге оценка выхода наименее
    # надёжна: цена, по которой мы реально выйдем, известна хуже всего именно
    # там, где спред широк. Позицию по FET вынесло стопом через девять секунд
    # после входа не потому, что рынок ушёл, а потому что выход стоил дороже
    # преимущества. Ограничение отсекает такие пары до входа.
    max_exit_cost_pct: Decimal | None = None
    # Плечо задаётся всегда: без явной установки биржа возьмёт то, что осталось
    # в настройках символа (у Binance по умолчанию 20x), и размер позиции
    # перестал бы соответствовать заявленной марже.
    leverage: int = 3
    max_leverage: int = 10
    parts: int = 1
    interval_sec: float = 0.0
    poll_interval_sec: float = 2.0
    # Пороги для сторожа, который вешается на каждую позицию
    take_profit_pct: Decimal | None = None
    take_profit_usdt: Decimal | None = None
    stop_loss_pct: Decimal | None = None
    stop_loss_usdt: Decimal | None = None
    # Сторож закрывает лимиткой с допуском, а не по рынку: рыночный выход
    # 18.09.2026 исполнялся на 0.3–1.4% хуже стакана (см. protection)
    guard_order_style: OrderStyle = "IOC"

    @property
    def has_exit_plan(self) -> bool:
        return any(
            v is not None
            for v in (
                self.take_profit_pct,
                self.take_profit_usdt,
                self.stop_loss_pct,
                self.stop_loss_usdt,
            )
        )

    @property
    def leg_notional(self) -> Decimal:
        """Номинал одной ноги.

        Маржа задаётся на позицию целиком, потому что «поза» здесь парная:
        половина бюджета уходит в лонг на одной бирже, половина в шорт на
        другой. Отсюда деление пополам.
        """
        if self.margin_per_position is None:
            return self.notional
        return self.margin_per_position * self.leverage / 2

    @property
    def margin_per_leg(self) -> Decimal:
        """Сколько своих денег занимает одна нога на своей бирже."""
        return self.leg_notional / self.leverage

    @property
    def margin_budget_per_exchange(self) -> Decimal:
        """Верхняя граница занятой маржи на каждой из бирж.

        Маржа не переливается между площадками, поэтому лимит считается для
        каждой отдельно, а не на сумму.
        """
        return self.margin_per_leg * self.max_positions

    @property
    def liquidation_move_pct(self) -> Decimal:
        """Движение цены, примерно ликвидирующее убыточную ногу.

        Оценка сверху: поддерживающая маржа биржи сработает чуть раньше.
        """
        return Decimal(100) / self.leverage

    def validate(self) -> None:
        """Проверяет настройки до первого ордера. Бросает ValueError."""
        if not self.has_exit_plan:
            raise ValueError(
                "не задан ни один порог выхода — охотник набирал бы позиции "
                "без плана закрытия"
            )
        validate_thresholds(
            self.take_profit_pct,
            self.take_profit_usdt,
            self.stop_loss_pct,
            self.stop_loss_usdt,
        )
        from .universe import FILTERS, MAX_LIMIT, MAX_PINNED

        if self.universe_filter not in FILTERS:
            raise ValueError(f"неизвестный фильтр пар: {self.universe_filter}")
        if self.universe_filter == "manual" and not self.symbols:
            raise ValueError("для своего списка нужны пары")
        if not 1 <= self.universe_limit <= MAX_LIMIT:
            raise ValueError(f"выборка — от 1 до {MAX_LIMIT} пар")
        if self.pinned and len(self.pinned) > MAX_PINNED:
            raise ValueError(f"закрепить можно не больше {MAX_PINNED} пар")
        if self.min_volume_usd < 0:
            raise ValueError("порог объёма не может быть отрицательным")
        if not self.dry_run and is_mainnet() and not get_settings().allow_mainnet:
            # Живой охотник на боевой сети — только когда торговля там открыта
            # осознанно (ALLOW_MAINNET). Иначе исполнитель всё равно отказал бы,
            # но уже после того, как охотник нашёл вход.
            raise ValueError(
                "торговля на боевой сети закрыта (ALLOW_MAINNET=false) — "
                "включите «считать, но не торговать»"
            )
        if self.first_leg is not None:
            if self.first_leg not in (self.exchange_a, self.exchange_b):
                raise ValueError(f"первая нога должна быть на {self.exchange_a} или {self.exchange_b}")
            if self.order_style == "MAKER":
                raise ValueError("очерёдность ног — для IOC и рыночных входов, у мейкера она своя")
        if self.leverage < 1:
            raise ValueError("плечо не может быть меньше 1")
        if self.leverage > self.max_leverage:
            raise ValueError(
                f"плечо {self.leverage}x выше собственного ограничения {self.max_leverage}x"
            )
        if self.max_leverage > HARD_MAX_LEVERAGE:
            raise ValueError(
                f"ограничение плеча {self.max_leverage}x выше потолка {HARD_MAX_LEVERAGE}x: "
                "ноги стоят на разных биржах, и убыточную ликвидирует раньше, "
                "чем пригодится прибыль второй"
            )
        if self.margin_per_position is not None and self.margin_per_position <= 0:
            raise ValueError("маржа на позицию должна быть положительной")
        if self.leg_notional <= 0:
            raise ValueError("размер позиции получился нулевым")


@dataclass
class HunterShot:
    """Один автоматический вход."""

    ts: float
    symbol: str
    net_pct: Decimal
    gross_pct: Decimal
    qty: Decimal
    long_exchange: str
    short_exchange: str
    job_id: str
    guard_id: str | None = None
    # Ниже — то, что нужно только следопыту: закрытие бумажного круга считается
    # арифметикой, и для неё нужны направление входа и комиссия круга.
    direction: str = ""
    fee_pct: Decimal = ZERO
    dry: bool = False


@dataclass
class Hunter:
    id: str
    config: HunterConfig
    status: HunterStatus = HunterStatus.HUNTING
    error: str | None = None
    scanned_at: float = 0.0
    best_now: ScanRow | None = None
    shots: list[HunterShot] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    # Пары, по которым вход запущен или позиция ещё жива: symbol -> shot
    busy: dict[str, HunterShot] = field(default_factory=dict)
    # Сколько кандидатов какой фильтр отсеял с начала охоты. Без этого
    # «охотник не заходит» — загадка: в журнале видно только последние записи.
    skips: dict[str, int] = field(default_factory=dict)

    def note(self, message: str) -> None:
        self.log.append(f"{time.strftime('%H:%M:%S')} {message}")
        del self.log[:-MAX_EVENTS]
        tradelog.write("hunter", self.id, message)


class HunterLoop:
    def __init__(self, hunter: Hunter) -> None:
        self.hunter = hunter
        self.cfg = hunter.config
        self._stop = asyncio.Event()
        # Когда последний раз писали, что в пару заходить нельзя
        self._blocked_noted: dict[str, float] = {}
        self._skip_noted: dict[str, float] = {}
        # Убыточные круги по паре и до какого времени пара закрыта
        self._losses: dict[str, int] = {}
        self._cooling_until: dict[str, float] = {}
        # Самый большой 15-минутный ход пары за сутки: символ → (значение, когда считали)
        self._move: dict[str, tuple[Decimal | None, float]] = {}
        # Пары текущей выборки — на их стаканы охотник реагирует
        self._targets_now: set[str] = set()
        # Пары со сменившимся стаканом: символ → когда пришло первое обновление
        self._dirty: dict[str, float] = {}
        self._wake = asyncio.Event()
        self._evaluated_at: dict[str, float] = {}
        # Вход из скана и из реакции на стакан не должен пройти дважды
        self._shoot_lock = asyncio.Lock()
        # Снимок позиций: биржа → символ → количество
        self._exposure: dict[str, dict[str, Decimal]] = {}
        self._exposure_at = 0.0
        self._background: list[asyncio.Task] = []
        self._listening: list = []
        # Процесс останавливается — охота не отменена, а прервана
        self._shutdown = False

    def stop(self, shutdown: bool = False) -> None:
        """Остановить охоту. `shutdown=True` — процесс останавливается, а не человек.

        Снятая руками охота после перезапуска не поднимается, прерванная
        остановкой сервера — поднимается.
        """
        self._shutdown = shutdown
        self._stop.set()

    async def run(self) -> None:
        hunter, cfg = self.hunter, self.cfg
        failures = 0
        try:
            cfg.validate()
            hunter.note(
                ("следопыт (вхолостую): " if cfg.dry_run else "охота: ")
                + f"за круг ≥ {cfg.min_round_pct}%, нога {cfg.leg_notional} USDT "
                f"при {cfg.leverage}x (маржа {cfg.margin_per_leg} USDT на ногу), "
                f"не больше {cfg.max_positions} позиций"
                + (f", сначала {cfg.first_leg}, потом хедж по рынку" if cfg.first_leg else ", ноги разом")
                + (f", выход не дороже {cfg.max_exit_cost_pct}%" if cfg.max_exit_cost_pct else "")
            )
            # Следопыту маржа не нужна: он ничего не занимает.
            if not cfg.dry_run:
                await self._check_budget()
            self._start_background()

            while not self._stop.is_set():
                await self._release_finished()

                try:
                    scan_started = time.time()
                    targets = await self._targets()
                    self._targets_now = set(targets)
                    rows = await scan(
                        cfg.exchange_a,
                        cfg.exchange_b,
                        cfg.leg_notional,
                        targets,
                        # Широкий отбор меняет выборку на ходу: за стаканом новой
                        # пары по REST не ходим, он придёт из стрима
                        allow_rest=cfg.universe_filter != "wide",
                    )
                except RateLimited as exc:
                    # Пауза за частоту запросов — не поломка. Раньше охотник
                    # тратил на неё десять попыток за двадцать секунд и падал,
                    # хотя пауза длилась час. Ждём её конца; позиции живут под
                    # своими сторожами, а их ордера предохранитель не держит,
                    # пока пауза мягкая.
                    wait = min(max(exc.retry_in, cfg.poll_interval_sec), RATE_LIMIT_WAIT_STEP_SEC)
                    hunter.note(f"биржа на паузе ({exc}), жду {wait:.0f} с")
                    await self._sleep(wait)
                    continue
                except ExchangeError as exc:
                    failures += 1
                    hunter.note(f"скан не прошёл ({exc}), попытка {failures}")
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        raise
                    await self._sleep(cfg.poll_interval_sec)
                    continue
                failures = 0

                hunter.scanned_at = time.time()
                hunter.best_now = rows[0] if rows else None
                await self._review_paper(rows)

                for row in rows:
                    if row.round_net_pct < cfg.min_round_pct:
                        break  # список отсортирован — дальше только хуже
                    await self._consider(row, scan_started, "скан")

                await self._sleep(cfg.poll_interval_sec)
            hunter.status = HunterStatus.STOPPED
            if self._shutdown:
                hunter.note("сервер останавливается — охота продолжится после запуска")
            else:
                state.forget("hunter", hunter.id)
                hunter.note("охота остановлена")
            self._abandon_paper("следопыт остановлен")
        except asyncio.CancelledError:
            # Снятие процессом — не отмена охоты: состояние остаётся на диске,
            # и после перезапуска охота поднимется сама
            hunter.status = HunterStatus.STOPPED
            self._abandon_paper("следопыт снят")
            raise
        except Exception as exc:
            hunter.status = HunterStatus.FAILED
            hunter.error = str(exc) or type(exc).__name__
            state.forget("hunter", hunter.id)
            hunter.note(f"ошибка: {hunter.error}")
        finally:
            await self._stop_background()
            hunter.finished_at = time.time()

    async def _consider(self, row: ScanRow, signal_ts: float, source: str) -> bool:
        """Заходит по строке, если её можно взять. Один вход за раз."""
        if row.round_net_pct < self.cfg.min_round_pct:
            return False
        async with self._shoot_lock:
            if not self._can_take(row):
                return False
            await self._shoot(row, signal_ts, source)
        return True

    # --- фоновые задачи: реакция на стакан, снимок позиций ---

    def _start_background(self) -> None:
        cfg = self.cfg
        streams = [get_stream(name) for name in (cfg.exchange_a, cfg.exchange_b)]
        if all(s is not None for s in streams):
            for stream in streams:
                stream.add_listener(self._on_book)
            self._listening = streams
            self._background.append(asyncio.create_task(self._react()))
        if not cfg.dry_run:
            self._background.append(asyncio.create_task(self._refresh_exposure()))
            if cfg.leverage:
                self._background.append(asyncio.create_task(self._prewarm_leverage()))

    async def _stop_background(self) -> None:
        for stream in self._listening:
            stream.remove_listener(self._on_book)
        self._listening = []
        tasks, self._background = self._background, []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _on_book(self, exchange: str, symbol: str) -> None:
        # Зовётся на каждое сообщение стрима — только отметка, никаких расчётов
        if symbol in self._targets_now and symbol not in self._dirty:
            self._dirty[symbol] = time.time()
            self._wake.set()

    def _top_spread_passes(self, symbol: str) -> bool:
        """Дешёвая проверка по лучшим ценам: есть ли смысл считать пару целиком.

        Круг — это спред минус комиссии, стоимость выхода и проход по стакану,
        так что спред по лучшим ценам ниже порога круга не даст входа точно.
        """
        cfg = self.cfg
        books = []
        for name in (cfg.exchange_a, cfg.exchange_b):
            stream = get_stream(name)
            book = stream.book(symbol) if stream is not None else None
            if book is None:
                return False
            books.append(book)
        a_bid, a_ask = books[0].best_bid, books[0].best_ask
        b_bid, b_ask = books[1].best_bid, books[1].best_ask
        if not (a_bid and a_ask and b_bid and b_ask):
            return False
        gross = max((b_bid - a_ask) / a_ask, (a_bid - b_ask) / b_ask) * Decimal(100)
        return gross >= cfg.min_round_pct

    async def _react(self) -> None:
        hunter, cfg = self.hunter, self.cfg
        while not self._stop.is_set():
            await self._wake.wait()
            self._wake.clear()
            await asyncio.sleep(REACT_BATCH_SEC)
            dirty, self._dirty = self._dirty, {}
            for symbol, seen_at in dirty.items():
                if symbol in hunter.busy or len(hunter.busy) >= cfg.max_positions:
                    continue
                if not self._top_spread_passes(symbol):
                    continue
                now = time.time()
                if now - self._evaluated_at.get(symbol, 0.0) < REACT_RECHECK_SEC:
                    # Считали только что — вернёмся, когда пройдёт пауза
                    self._dirty.setdefault(symbol, seen_at)
                    continue
                self._evaluated_at[symbol] = now
                try:
                    row = await _scan_one(
                        symbol, cfg.exchange_a, cfg.exchange_b, cfg.leg_notional, allow_rest=False
                    )
                except (NoLiveBook, RateLimited):
                    continue
                except Exception as exc:
                    logger.warning("охотник: расчёт %s по стакану не прошёл: %s", symbol, exc)
                    continue
                if row is not None:
                    await self._consider(row, seen_at, "стакан")
            if self._dirty:
                # Отложенные пары: проверим на следующем проходе
                await asyncio.sleep(REACT_RECHECK_SEC / 5)
                self._wake.set()

    async def _refresh_exposure(self) -> None:
        cfg = self.cfg
        names = (cfg.exchange_a, cfg.exchange_b)
        while not self._stop.is_set():
            try:
                found = await asyncio.gather(*(get_adapter(n).positions() for n in names))
                self._exposure = {
                    name: {p.symbol: p.qty for p in positions if p.qty != 0}
                    for name, positions in zip(names, found)
                }
                self._exposure_at = time.time()
            except RateLimited as exc:
                await self._sleep(min(exc.retry_in, RATE_LIMIT_WAIT_STEP_SEC))
                continue
            except ExchangeError as exc:
                logger.warning("охотник: снимок позиций не получен: %s", exc)
            await self._sleep(EXPOSURE_REFRESH_SEC)

    async def _prewarm_leverage(self) -> None:
        """Выставляет плечо парам выборки заранее, чтобы вход его не ждал."""
        cfg = self.cfg
        names = (cfg.exchange_a, cfg.exchange_b)
        failed_at: dict[str, float] = {}
        while not self._stop.is_set():
            todo = [
                s for s in sorted(self._targets_now)
                if not all(leverage_is_set(n, s, cfg.leverage) for n in names)
                # Не вышло — повторяем не сразу, иначе долбили бы биржу
                and time.time() - failed_at.get(s, 0.0) > RATE_LIMIT_WAIT_STEP_SEC
            ]
            if not todo:
                await self._sleep(1.0)
                continue
            symbol = todo[0]
            try:
                errors = await ensure_leverage(symbol, names, cfg.leverage)
            except RateLimited as exc:
                await self._sleep(min(exc.retry_in, RATE_LIMIT_WAIT_STEP_SEC))
                continue
            if errors:
                failed_at[symbol] = time.time()
                logger.warning("охотник: плечо %s заранее не выставлено: %s", symbol, errors)
            await self._sleep(LEVERAGE_PREWARM_PAUSE_SEC)

    async def _targets(self) -> list[str]:
        """Пары на этот проход: выборка по фильтру и те, где уже идёт круг.

        Выборка обновляется сама — массовые данные бирж живут минуту, — и пара
        может из неё выпасть. Если на ней в этот момент бумажный круг, его
        всё равно надо досчитать, а для этого её строка должна быть в скане.
        """
        from .universe import normalize_symbol, select

        cfg = self.cfg
        if cfg.symbols:
            picked = list(dict.fromkeys(normalize_symbol(s) for s in cfg.symbols))
            picked += [s for s in map(normalize_symbol, cfg.pinned or []) if s not in picked]
        else:
            picked = (
                await select(
                    cfg.exchange_a,
                    cfg.exchange_b,
                    cfg.universe_filter,
                    cfg.universe_limit,
                    cfg.min_volume_usd,
                    pinned=cfg.pinned,
                    usdt_only=cfg.usdt_only,
                )
            ).symbols
        extra = [s for s in self.hunter.busy if s not in picked]
        return picked + extra

    # --- бюджет ---

    async def _check_budget(self) -> None:
        """Хватает ли свободной маржи на биржах под заявленный план.

        Нехватку на весь план считаем предупреждением: охотник отработает
        меньшим числом позиций. А вот если не хватает даже на одну, заходить
        нечем — это ошибка, и узнать о ней лучше сразу, а не отказом биржи
        посреди входа, когда одна нога уже стоит.
        """
        cfg, hunter = self.cfg, self.hunter
        need_one, need_all = cfg.margin_per_leg, cfg.margin_budget_per_exchange

        for name in (cfg.exchange_a, cfg.exchange_b):
            try:
                free = (await get_adapter(name).balance()).get("USDT", ZERO)
            except ExchangeError as exc:
                # Баланс — проверка удобства, а не условие работы: не смогли
                # спросить, значит идём дальше, биржа откажет сама.
                hunter.note(f"{name}: баланс не проверить ({exc})")
                continue

            if free < need_one:
                raise ValueError(
                    f"{name}: свободно {free:.2f} USDT, на одну ногу нужно "
                    f"{need_one:.2f} — заходить нечем"
                )
            if free < need_all:
                fits = int(free / need_one)
                hunter.note(
                    f"{name}: свободно {free:.2f} USDT — хватит на {fits} позиций "
                    f"из {cfg.max_positions}"
                )

    # --- отбор ---

    def _can_take(self, row: ScanRow) -> bool:
        hunter, cfg = self.hunter, self.cfg
        if row.symbol in hunter.busy:
            return False
        if len(hunter.busy) >= cfg.max_positions:
            return False
        if row.price_mismatch:
            # Молча: такая пара стоит в скане каждый проход, и запись о ней
            # раз в две секунды забила бы журнал. Сканер помечает её сам.
            self._count_skip("разные контракты")
            return False
        if not row.is_fillable:
            # Спред красивый, но стакан не вмещает нужный объём — заходить нечем
            self._note_skip(
                row.symbol, f"{row.symbol}: за круг {row.round_net_pct:.4f}%, но стакан не вмещает объём"
            )
            self._count_skip("стакан")
            return False
        cooling = self._cooling_until.get(row.symbol, 0.0)
        if cooling > time.time():
            self._note_skip(
                row.symbol,
                f"{row.symbol}: {self._losses.get(row.symbol, 0)} убыточных круга подряд — "
                f"пара закрыта ещё на {(cooling - time.time()) / 3600:.1f} ч",
            )
            self._count_skip("пауза после убытков")
            return False
        min_take = self._min_take_pct(row)
        take = self._take_profit_pct(cfg)
        if take is not None and min_take is not None and take < min_take:
            self._note_skip(
                row.symbol,
                f"{row.symbol}: тейк {take}% ниже стоимости выхода {min_take:.2f}% "
                f"(комиссии входа {row.fee_pct / 2:.2f}%, выход {row.exit_cost_pct:.2f}%, "
                f"запас на исполнение {cfg.exit_slippage_buffer_pct}%) — не заходим",
            )
            self._count_skip("тейк ниже издержек")
            return False
        move = self._max_move_15m(row.symbol)
        if cfg.max_move_15m_pct > 0 and move is not None and move > cfg.max_move_15m_pct:
            self._note_skip(
                row.symbol,
                f"{row.symbol}: за сутки был 15-минутный ход {move:.2f}% при пределе "
                f"{cfg.max_move_15m_pct}% — на таком рынке выход дороже спреда",
            )
            self._count_skip("ход цены")
            return False
        if cfg.max_exit_cost_pct is not None and row.exit_cost_pct > cfg.max_exit_cost_pct:
            self._note_skip(
                row.symbol,
                f"{row.symbol}: за круг {row.round_net_pct:.4f}%, но выход стоит "
                f"{row.exit_cost_pct:.4f}% при пределе {cfg.max_exit_cost_pct}%",
            )
            self._count_skip("дорогой выход")
            return False
        return True

    async def _release_finished(self) -> None:
        """Освобождает пары, по которым позиция уже закрыта.

        Занятость снимается по сторожу: он сам останавливается, когда позиции
        не стало. Так не нужно опрашивать биржи отдельно.
        """
        for symbol, shot in list(self.hunter.busy.items()):
            if self._still_busy(shot):
                continue
            self.hunter.busy.pop(symbol, None)
            self.hunter.note(f"{symbol}: позиция закрыта, пара снова свободна")
            await self._close_round(shot)

    async def _close_round(self, shot: HunterShot) -> None:
        """Записывает в журнал, чем кончился круг и сколько он принёс.

        Итог берётся из начислений бирж, а не из наших процентов: процент
        показывает качество входа, а сколько получилось денег после комиссий и
        прохода по стакану, знает только биржа.
        """
        cfg, hunter = self.cfg, self.hunter
        job = get_job(shot.job_id)
        filled = bool(job and job.filled_qty > 0)

        guard = get_guard(shot.guard_id) if shot.guard_id else None
        reason = (
            (guard.reason if guard and guard.reason else None)
            or ("позиция закрыта" if filled else "вход не состоялся")
        )

        net = realized = funding = None
        commissions: dict[str, Decimal] = {}
        if filled:
            try:
                # Секундой раньше входа: комиссия за вход приходит тем же
                # мгновением, и точное равенство отрезало бы её.
                report = await pnl_report(
                    shot.symbol,
                    cfg.exchange_a,
                    cfg.exchange_b,
                    since_ms=int(shot.ts * 1000) - 1000,
                )
                net, realized, funding = report.net, report.realized, report.funding
                commissions = report.commission_by_asset
            except ExchangeError as exc:
                hunter.note(f"{shot.symbol}: итог круга не посчитан ({exc})")

        journal.record_exit(
            round_id=shot.job_id,
            reason=reason,
            filled=filled,
            net_usdt=net,
            realized_usdt=realized,
            funding_usdt=funding,
            commissions=commissions,
            foreign_fees_included=net is not None,
        )
        if net is not None:
            hunter.note(f"{shot.symbol}: круг закрыт, итог {net:.4f} USDT — {reason}")
            self._remember_outcome(shot.symbol, net)

    def _remember_outcome(self, symbol: str, net: Decimal) -> None:
        """Убыточные круги подряд закрывают пару на время.

        Пара, на которой уже дважды потеряли, обычно не «не повезло», а слишком
        дёрганая для нашей скорости: 18.09.2026 восемь минусовых кругов подряд
        были на одной паре.
        """
        if net > 0:
            self._losses.pop(symbol, None)
            return
        losses = self._losses.get(symbol, 0) + 1
        self._losses[symbol] = losses
        if losses >= MAX_LOSSES_BEFORE_COOLDOWN:
            self._cooling_until[symbol] = time.time() + LOSS_COOLDOWN_SEC
            self.hunter.note(
                f"{symbol}: {losses} убыточных круга подряд — не заходим "
                f"{LOSS_COOLDOWN_SEC / 3600:.0f} ч"
            )

    def _still_busy(self, shot: HunterShot) -> bool:
        # Бумажный круг закрывает `_review_paper`, а не таймауты задач: ни
        # задачи, ни сторожа у него нет.
        if shot.dry:
            return True
        guard = get_guard(shot.guard_id) if shot.guard_id else None
        if guard is not None:
            if guard.status in (GuardStatus.WATCHING, GuardStatus.CLOSING):
                return True
            if guard.status is GuardStatus.FAILED:
                # Сторож не подтвердил закрытие или потерял связь с биржей:
                # позиция могла остаться. Раньше пара освобождалась, как только
                # задача закрытия переставала выполняться, — даже упавшая, — и
                # охотник заходил поверх открытой позиции. Теперь пара
                # заблокирована, пока человек не разберётся.
                return True
            if guard.status is GuardStatus.TRIGGERED:
                # Закрытие подтверждено по обеим биржам — пара свободна
                return False

        job = get_job(shot.job_id)
        if job is not None and job.status.value in ("WAITING", "FILLING"):
            return True
        if job is not None and job.unhedged:
            # Перекос между ногами не устранён даже сверкой
            return True

        # Вход не состоялся и сторожа нет — держать пару занятой незачем,
        # но и мгновенно перезаходить не стоит: даём спреду устояться.
        return time.time() - shot.ts < ENTRY_TIMEOUT_SEC

    # --- следопыт ---

    async def _review_paper(self, rows: list[ScanRow]) -> None:
        """Считает, чем кончились бы круги следопыта, по свежему скану.

        Закрытие — это те же сделки, что вход в обратную сторону, поэтому
        результат круга равен спреду входа плюс спред обратной стороны сейчас,
        минус комиссии. Дополнительных запросов к биржам не нужно: всё уже
        принесено сканом.
        """
        cfg, hunter = self.cfg, self.hunter
        open_paper = [s for s in hunter.busy.values() if s.dry]
        if not open_paper:
            return

        by_symbol = {row.symbol: row for row in rows}
        guard_cfg = GuardConfig(
            symbol="",
            take_profit_pct=cfg.take_profit_pct,
            take_profit_usdt=cfg.take_profit_usdt,
            stop_loss_pct=cfg.stop_loss_pct,
            stop_loss_usdt=cfg.stop_loss_usdt,
        )

        for shot in open_paper:
            row = by_symbol.get(shot.symbol)
            if row is None:
                continue
            # Скан всегда показывает лучшую сторону. Если она совпала с нашим
            # входом, закрытие — это обратная сторона; если рынок развернулся,
            # лучшая сторона и есть наше закрытие.
            close_pct = row.reverse_pct if row.direction == shot.direction else row.gross_pct
            round_pct = shot.gross_pct + close_pct - shot.fee_pct
            net_usdt = cfg.leg_notional * round_pct / Decimal(100)

            reason = check_thresholds(guard_cfg, net_usdt, round_pct)
            if reason is None:
                continue

            journal.record_exit(
                round_id=shot.job_id,
                reason=f"вхолостую: {reason}",
                filled=True,
                net_usdt=net_usdt,
                realized_usdt=net_usdt,
                funding_usdt=ZERO,
                commissions={},
            )
            hunter.busy.pop(shot.symbol, None)
            hunter.note(
                f"{shot.symbol}: круг вхолостую закрыт, {net_usdt:.4f} USDT — {reason}"
            )

    def _abandon_paper(self, why: str) -> None:
        """Закрывает недоигранные круги следопыта при остановке.

        Настоящий круг досчитает сверка при старте — по бирже видно, что
        позиции больше нет. Бумажный так не досчитать: позиции по нему не
        существовало, и сверка его намеренно не трогает. Значит, закрыть его
        должен тот, кто его открыл, иначе он навсегда останется «в позиции».

        Итога у такого круга нет: он не выиграл и не проиграл, он не доигран.
        """
        for symbol, shot in list(self.hunter.busy.items()):
            if not shot.dry:
                continue
            journal.record_exit(round_id=shot.job_id, reason=f"{why} — круг не доигран", filled=False)
            self.hunter.busy.pop(symbol, None)

    # --- выстрел ---

    async def _shoot(self, row: ScanRow, signal_ts: float | None = None, source: str = "скан") -> None:
        hunter, cfg = self.hunter, self.cfg
        qty = row.qty
        parts = max(1, cfg.parts)
        signal_ts = signal_ts or time.time()

        if cfg.dry_run:
            self._shoot_dry(row)
            return
        decided = time.time()
        if not await self._pair_is_clear(row.symbol):
            return
        cleared = time.time()

        job = start_job(
            SpreadJobConfig(
                origin="hunter",
                symbol=row.symbol,
                total_qty=qty,
                part_qty=qty / parts,
                exchange_a=cfg.exchange_a,
                exchange_b=cfg.exchange_b,
                # Порог передаём исполнителю: между сканом и ордерами спред мог
                # исчезнуть, и заходить по устаревшему замеру нельзя. Исполнитель
                # сравнивает с валовым спредом, а у охотника порог за круг —
                # поэтому возвращаем обратно и комиссии, и стоимость выхода.
                trigger_spread_pct=cfg.min_round_pct + row.fee_pct + row.exit_cost_pct,
                direction=row.direction,  # type: ignore[arg-type]
                order_style=cfg.order_style,
                first_leg=cfg.first_leg,
                max_slippage_pct=cfg.max_slippage_pct,
                leverage=cfg.leverage,
                protect_pct=DEFAULT_PROTECT_PCT,
                interval_sec=cfg.interval_sec,
                # Спред живёт недолго: не дождались — отпускаем пару
                timeout_sec=ENTRY_TIMEOUT_SEC,
                signal_ts=signal_ts,
                # Позиции по символу нет ни на одной бирже пары — это проверено
                # перед входом (см. _pair_is_clear). Снимок заново стоил бы
                # запроса на пути к ордерам
                baseline={cfg.exchange_a: "0", cfg.exchange_b: "0"},
            )
        )

        shot = HunterShot(
            ts=time.time(),
            symbol=row.symbol,
            net_pct=row.net_pct,
            gross_pct=row.gross_pct,
            qty=qty,
            long_exchange=row.long_exchange,
            short_exchange=row.short_exchange,
            job_id=job.id,
        )
        # Помечаем пару занятой сразу, до того как позиция доедет до биржи
        hunter.busy[row.symbol] = shot
        hunter.shots.append(shot)
        del hunter.shots[:-MAX_EVENTS]

        hunter.note(
            f"{row.symbol}: вход {qty} ({row.long_exchange}→{row.short_exchange}), "
            f"за круг {row.round_net_pct:.4f}% (спред {row.gross_pct:.4f}%, комиссии {row.fee_pct:.4f}%, "
            f"выход {row.exit_cost_pct:.4f}%; стакан {row.source}, возраст {row.book_age_ms} мс, "
            f"опоздание {row.book_lag_ms} мс), задача {job.id[:8]}; "
            f"сигнал: {source}"
            + (
                f", от события на бирже {(signal_ts - row.book_event_ts) * 1000:.0f} мс"
                if row.book_event_ts
                else ""
            )
            + f", решение +{(decided - signal_ts) * 1000:.0f} мс, "
            f"проверка пары +{(cleared - signal_ts) * 1000:.0f} мс"
        )
        journal.record_entry(
            round_id=job.id,
            hunter_id=hunter.id,
            symbol=row.symbol,
            long_exchange=row.long_exchange,
            short_exchange=row.short_exchange,
            qty=qty,
            leg_notional=cfg.leg_notional,
            leverage=cfg.leverage,
            entry_net_pct=row.net_pct,
            entry_gross_pct=row.gross_pct,
            entry_round_pct=row.round_net_pct,
            ts=shot.ts,
        )

        guard = start_guard(
            GuardConfig(
                symbol=row.symbol,
                exchange_a=cfg.exchange_a,
                exchange_b=cfg.exchange_b,
                take_profit_pct=cfg.take_profit_pct,
                take_profit_usdt=cfg.take_profit_usdt,
                stop_loss_pct=cfg.stop_loss_pct,
                stop_loss_usdt=cfg.stop_loss_usdt,
                order_style=cfg.guard_order_style,
            )
        )
        shot.guard_id = guard.id
        hunter.note(f"{row.symbol}: защита {guard.id[:8]} поставлена")

    async def _pair_is_clear(self, symbol: str) -> bool:
        """Нет ли по паре уже чего-то на биржах — перед настоящим входом.

        Занятость охотника живёт в памяти. После перезапуска, ручного входа или
        закрытия, которое не удалось, позиция может стоять, а охотник о ней не
        знать. Заходить поверх — удвоить позицию, которую никто не сторожит.
        """
        cfg = self.cfg
        guarded = next(
            (
                g
                for g in list_guards()
                if g.config.symbol == symbol
                and g.status in (GuardStatus.WATCHING, GuardStatus.CLOSING, GuardStatus.FAILED)
            ),
            None,
        )
        if guarded is not None:
            self._note_blocked(symbol, f"по паре сторож {guarded.id[:8]} ({guarded.status.value})")
            return False
        names = (cfg.exchange_a, cfg.exchange_b)
        if time.time() - self._exposure_at <= EXPOSURE_MAX_AGE_SEC and not any(
            symbol in self._exposure.get(name, {}) for name in names
        ):
            # Свежий снимок: позиции нет. Если снимок её показывает, проверяем
            # по REST — она могла закрыться после снимка.
            return True
        try:
            pos = await spread_position(
                symbol, cfg.exchange_a, cfg.exchange_b, with_funding_history=False
            )
        except ExchangeError as exc:
            self._note_blocked(symbol, f"позицию не проверить ({exc})")
            return False
        if pos.is_open:
            legs = ", ".join(f"{leg.exchange} {leg.qty}" for leg in pos.legs)
            self._note_blocked(symbol, f"на биржах уже есть позиция ({legs})")
            return False
        return True

    def _take_profit_pct(self, cfg: HunterConfig) -> Decimal | None:
        """Тейк в процентах от номинала ноги; заданный в USDT пересчитывается."""
        if cfg.take_profit_pct is not None:
            return cfg.take_profit_pct
        if cfg.take_profit_usdt is not None and cfg.leg_notional > 0:
            return cfg.take_profit_usdt / cfg.leg_notional * HUNDRED
        return None

    def _min_take_pct(self, row: ScanRow) -> Decimal | None:
        """Ниже какого тейка круг не окупается.

        Комиссии входа уже уплачены и в порог сторожа не входят, но круг их
        должен вернуть. Выход — ещё один переход через спред, и он исполняется
        хуже расчёта: на это закладывается запас.
        """
        return row.fee_pct / 2 + row.exit_cost_pct + self.cfg.exit_slippage_buffer_pct

    def _max_move_15m(self, symbol: str) -> Decimal | None:
        """Самый большой ход цены за 15 минут в последние сутки. None — данных нет."""
        import math

        from .basis_history import STEP_SEC, store_for
        from .network import current

        hit = self._move.get(symbol)
        now = time.time()
        if hit is not None and now - hit[1] < MOVE_TTL_SEC:
            return hit[0]
        value: Decimal | None = None
        try:
            closes = store_for(current()).get(self.cfg.exchange_a, symbol)
        except Exception:   # история цен — подсказка, а не условие работы
            closes = None
        if closes is not None:
            points = [v for v in closes.values[-int(86400 / STEP_SEC):] if not math.isnan(v) and v > 0]
            moves = [abs(points[i] / points[i - 1] - 1) * 100 for i in range(1, len(points))]
            if len(moves) >= 24:
                value = Decimal(str(round(max(moves), 4)))
        self._move[symbol] = (value, now)
        return value

    def _count_skip(self, kind: str) -> None:
        self.hunter.skips[kind] = self.hunter.skips.get(kind, 0) + 1

    def _note_skip(self, symbol: str, text: str) -> None:
        # Реакция на стакан проверяет пару много раз в секунду — пишем реже
        now = time.time()
        if now - self._skip_noted.get(symbol, 0.0) < SKIP_NOTE_EVERY_SEC:
            return
        self._skip_noted[symbol] = now
        self.hunter.note(text)

    def _note_blocked(self, symbol: str, why: str) -> None:
        # Пара с хорошим спредом стоит в скане каждый проход — без паузы запись
        # о ней забила бы журнал охотника.
        now = time.time()
        if now - self._blocked_noted.get(symbol, 0.0) < BLOCKED_NOTE_EVERY_SEC:
            return
        self._blocked_noted[symbol] = now
        self.hunter.note(f"{symbol}: {why} — не заходим")

    def _shoot_dry(self, row: ScanRow) -> None:
        """Выстрел следопыта: считаем и записываем, ордеров не ставим."""
        hunter, cfg = self.hunter, self.cfg
        round_id = uuid.uuid4().hex

        shot = HunterShot(
            ts=time.time(),
            symbol=row.symbol,
            net_pct=row.net_pct,
            gross_pct=row.gross_pct,
            qty=row.qty,
            long_exchange=row.long_exchange,
            short_exchange=row.short_exchange,
            job_id=round_id,
            direction=row.direction,
            fee_pct=row.fee_pct,
            dry=True,
        )
        hunter.busy[row.symbol] = shot
        hunter.shots.append(shot)
        del hunter.shots[:-MAX_EVENTS]

        hunter.note(
            f"{row.symbol}: вход вхолостую {row.qty} "
            f"({row.long_exchange}→{row.short_exchange}), за круг {row.round_net_pct:.4f}%"
        )
        journal.record_entry(
            round_id=round_id,
            hunter_id=hunter.id,
            symbol=row.symbol,
            long_exchange=row.long_exchange,
            short_exchange=row.short_exchange,
            qty=row.qty,
            leg_notional=cfg.leg_notional,
            leverage=cfg.leverage,
            entry_net_pct=row.net_pct,
            entry_gross_pct=row.gross_pct,
            entry_round_pct=row.round_net_pct,
            dry=True,
            ts=shot.ts,
        )

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass


async def reconcile_rounds() -> int:
    """Досчитывает круги, оставшиеся открытыми после остановки процесса.

    Круг закрывает живой охотник, а он живёт только пока жив процесс. Если
    бэкенд перезапустили с открытой позицией, запись о закрытии сделать некому,
    и круг навсегда остался бы в истории как «в позиции».

    Поэтому при старте сверяемся с биржей: позиции нет — значит круг давно
    закончился, считаем итог по начислениям и дописываем. Позиция жива — круг
    тоже, трогать нечего.
    """
    closed = 0
    for r in journal.load_rounds():
        if r.is_closed:
            continue
        if r.dry:
            # Круг следопыта закрывается расчётом, а не биржей. Позиции по нему
            # никогда не было, и досчитывать его по начислениям нельзя — вышли
            # бы чужие деньги, если по этой паре в это время шла настоящая
            # торговля.
            continue
        try:
            pos = await spread_position(
                r.symbol, r.long_exchange, r.short_exchange, with_funding_history=False
            )
        except ExchangeError as exc:
            logger.warning("сверка круга %s пропущена: %s", r.symbol, exc)
            continue
        if pos.is_open:
            continue

        report = None
        try:
            report = await pnl_report(
                r.symbol,
                r.long_exchange,
                r.short_exchange,
                since_ms=int(r.entry_ts * 1000) - 1000,
            )
        except ExchangeError as exc:
            logger.warning("итог круга %s не посчитан: %s", r.symbol, exc)

        # Момент закрытия берём у биржи — время последнего начисления по этому
        # инструменту. Время сверки взять было бы проще, но тогда «в позиции»
        # показывало бы не сколько позиция стояла, а сколько бэкенд лежал.
        rows = [row for leg in (report.legs if report else []) for row in leg.rows]
        exit_ts = max((row.time for row in rows), default=0) / 1000 or None

        journal.record_exit(
            round_id=r.id,
            reason="закрыт вне охоты (сверка при старте)",
            filled=bool(report and report.trades),
            net_usdt=report.net if report else None,
            realized_usdt=report.realized if report else None,
            funding_usdt=report.funding if report else None,
            commissions=report.commission_by_asset if report else None,
            foreign_fees_included=report is not None,
            ts=exit_ts,
        )
        closed += 1
    return closed


# --- реестр ---

# Состояние охоты и её рабочий цикл держим врозь: наружу отдаётся первое,
# останавливается второе.
_hunters: dict[str, Hunter] = {}
_loops: dict[str, HunterLoop] = {}


def start_hunter(config: HunterConfig, hunter_id: str | None = None) -> Hunter:
    from .network import ensure_can_start

    ensure_can_start("охотника")
    hunter = Hunter(id=hunter_id or uuid.uuid4().hex, config=config)
    loop = HunterLoop(hunter)
    _hunters[hunter.id] = hunter
    _loops[hunter.id] = loop
    # Охота переживает перезапуск: иначе каждая выкладка требует поднимать её
    # руками, а в промежутке пары никто не ищет
    state.save("hunter", hunter.id, hunter.status.value, config)
    hunter.task = asyncio.create_task(loop.run())
    return hunter


def remember_hunter(hunter: Hunter) -> None:
    """Сохранить настройки охоты — после правки порогов на ходу."""
    if hunter.status is HunterStatus.HUNTING:
        state.save("hunter", hunter.id, hunter.status.value, hunter.config)


def resume_hunters() -> int:
    """Поднимает охоты, прерванные остановкой процесса.

    Занятые пары не восстанавливаются: позиции под сторожами, а сторож не даёт
    зайти в пару повторно. Настройки, которые не проходят проверку (например,
    боевая охота при закрытой торговле), просто пропускаются с записью в лог.
    """
    from .network import current

    restored = 0
    for item in state.saved("hunter", current()):
        if item["id"] in _hunters or item["status"] != HunterStatus.HUNTING.value:
            continue
        try:
            config = state.load_config(HunterConfig, item["config"])
            config.validate()
        except Exception as exc:
            logger.warning("охота %s не восстановлена: %s", item["id"][:8], exc)
            state.forget("hunter", item["id"])
            continue
        hunter = start_hunter(config, hunter_id=item["id"])
        hunter.note("охота восстановлена после перезапуска")
        restored += 1
    return restored


def get_hunter(hunter_id: str) -> Hunter | None:
    return _hunters.get(hunter_id)


def list_hunters() -> list[Hunter]:
    return sorted(_hunters.values(), key=lambda h: h.started_at, reverse=True)


def stop_hunter(hunter_id: str, stop_guards: bool = False) -> bool:
    loop = _loops.get(hunter_id)
    if loop is None:
        return False
    # Остановка руками — это конец охоты, а не пауза: с диска её убираем сразу,
    # чтобы перезапуск не поднял то, что человек только что выключил
    state.forget("hunter", hunter_id)
    loop.stop()
    if stop_guards:
        # Снять защиту вместе с охотой просят редко: обычно позиции остаются
        # под присмотром, даже когда охота закончена.
        for shot in _hunters[hunter_id].shots:
            if shot.guard_id:
                stop_guard(shot.guard_id)
    return True


async def stop_all() -> None:
    for loop in _loops.values():
        loop.stop(shutdown=True)
    tasks = [h.task for h in _hunters.values() if h.task and not h.task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
