"""Общий интерфейс биржи: обе биржи говорят на диалекте Binance USDS-M futures."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any, Literal

Side = Literal["BUY", "SELL"]
OrderType = Literal["LIMIT", "MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"]
TimeInForce = Literal["GTC", "IOC", "FOK", "GTX"]


class ExchangeError(RuntimeError):
    """Ошибка, возвращённая биржей (или транспортом)."""

    def __init__(self, exchange: str, message: str, code: int | None = None):
        self.exchange = exchange
        self.code = code
        super().__init__(f"[{exchange}] {message}" + (f" (code={code})" if code else ""))


class RateLimited(ExchangeError):
    """Запрос не отправлен: биржа держит нас на паузе за частоту запросов.

    Это не поломка, а ожидание: известно, сколько ещё ждать, и повторять раньше
    бессмысленно — предохранитель всё равно откажет.
    """

    def __init__(self, exchange: str, message: str, retry_in: float):
        self.retry_in = retry_in
        super().__init__(exchange, message)


class OutcomeUnknown(ExchangeError):
    """Запрос мог дойти до биржи и исполниться, но ответа нет.

    Таймаут чтения или обрыв посреди ответа не значат «ордера нет»: биржа могла
    его принять и залить. Раньше такие сбои были обычной ошибкой, и исполнитель
    закрывал вторую ногу, хотя первая, возможно, уже стояла в рынке. С этой
    ошибкой ордер сначала ищут по `clientOrderId`, и только потом решают.
    """


# Методы, после сбоя которых на бирже могло что-то измениться
MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE"})
# Код Binance «Timeout waiting for response from backend server. Send status
# unknown»: биржа сама говорит, что не знает, исполнен ли запрос
SEND_STATUS_UNKNOWN_CODE = -1007


def transport_error(exchange: str, method: str, exc: Exception) -> ExchangeError:
    """Ошибка транспорта: точно не отправлено или результат неизвестен."""
    import httpx

    text = f"сеть недоступна: {type(exc).__name__}"
    # Соединение не установлено — запрос до биржи не дошёл
    not_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    if method.upper() in MUTATING_METHODS and not not_sent:
        return OutcomeUnknown(exchange, f"{text} — запрос мог исполниться")
    return ExchangeError(exchange, text)


# Смена режима маржи у Binance и Aster (один и тот же API): «менять нечего»,
# «есть позиция», «есть открытые ордера»
MARGIN_TYPE_ALREADY = -4046
MARGIN_TYPE_POSITION_OPEN = -4048
MARGIN_TYPE_ORDERS_OPEN = -4047


def margin_mode_of(raw: dict[str, Any]) -> str | None:
    """Режим маржи позиции из ответа positionRisk Binance/Aster.

    Aster и старый API Binance отдают marginType; в /fapi/v3 Binance его убрал —
    тогда изолированную позицию выдаёт ненулевой изолированный кошелёк.
    """
    kind = str(raw.get("marginType") or "").lower()
    if kind in ("cross", "crossed"):
        return "cross"
    if kind == "isolated":
        return "isolated"
    try:
        wallet = Decimal(str(raw.get("isolatedWallet") or raw.get("isolatedMargin") or "0"))
    except ArithmeticError:
        return None
    return "isolated" if wallet != 0 else "cross"


def http_error(exchange: str, method: str, status: int, text: str, body: Any) -> ExchangeError:
    """Ошибка по HTTP-ответу. 5xx на меняющем запросе — результат неизвестен."""
    if isinstance(body, dict):
        message, code = body.get("msg", text), body.get("code")
    else:
        message, code = f"HTTP {status}: {text[:200]}", None
    unknown = method.upper() in MUTATING_METHODS and (
        status >= 500 or code == SEND_STATUS_UNKNOWN_CODE
    )
    return (OutcomeUnknown if unknown else ExchangeError)(exchange, message, code)


@dataclass(frozen=True)
class Market:
    """Торговые ограничения по инструменту — из них считаем допустимые цену и объём."""

    symbol: str
    base: str
    quote: str
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal
    price_precision: int
    qty_precision: int

    def round_price(self, price: Decimal | float | str) -> Decimal:
        p = Decimal(str(price))
        return (p / self.tick_size).quantize(Decimal(1), rounding=ROUND_HALF_UP) * self.tick_size

    def round_qty(self, qty: Decimal | float | str) -> Decimal:
        """Объём всегда вниз: округление вверх легко упирается в баланс."""
        q = Decimal(str(qty))
        return (q / self.step_size).quantize(Decimal(1), rounding=ROUND_DOWN) * self.step_size

    def validate(self, price: Decimal, qty: Decimal) -> str | None:
        """Возвращает причину отказа или None, если ордер проходит фильтры."""
        if qty < self.min_qty:
            return f"qty {qty} < minQty {self.min_qty}"
        if self.max_qty and qty > self.max_qty:
            return f"qty {qty} > maxQty {self.max_qty}"
        if price * qty < self.min_notional:
            return f"notional {price * qty} < minNotional {self.min_notional}"
        return None


@dataclass(frozen=True)
class Ticker:
    symbol: str
    price: Decimal


@dataclass(frozen=True)
class OrderBook:
    symbol: str
    bids: list[tuple[Decimal, Decimal]]
    asks: list[tuple[Decimal, Decimal]]

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0][0] if self.asks else None


@dataclass(frozen=True)
class Funding:
    """Ставка фандинга. Интервал у бирж разный (1/3/8 часов), поэтому для
    сравнения приводим к суточной ставке."""

    symbol: str
    rate: Decimal                 # ставка за один интервал, доля (0.0001 = 0.01%)
    interval_hours: int
    next_funding_time: int        # ms
    mark_price: Decimal
    index_price: Decimal

    @property
    def rate_24h(self) -> Decimal:
        return self.rate * (Decimal(24) / Decimal(self.interval_hours or 8))

    @property
    def rate_apr(self) -> Decimal:
        return self.rate_24h * Decimal(365)


@dataclass(frozen=True)
class Fees:
    """Ставки комиссий долей от объёма (0.0004 = 0.04%).

    Aster списывает комиссию в собственном токене, но ставка всё равно
    выражена в доле от номинала сделки.
    """

    symbol: str
    maker: Decimal
    taker: Decimal
    estimated: bool = False   # True, если ставку не удалось запросить и взята типовая


DEFAULT_FEES = (Decimal("0.0002"), Decimal("0.0004"))

BINANCE_BULK_PATHS = ("/fapi/v1/ticker/24hr", "/fapi/v1/ticker/bookTicker", "/fapi/v1/premiumIndex")
# Пауза между страницами истории фандинга: лимиты на неё отдельные и жёсткие
FUNDING_PAGE_PAUSE_SEC = 0.7
KLINE_PAGE_PAUSE_SEC = 0.3


def parse_account(exchange: str, data: dict[str, Any]) -> "AccountSummary":
    """Сводка из `GET /fapi/v3/account` — формат у Binance и Aster общий."""

    def num(key: str) -> Decimal:
        return Decimal(str(data.get(key) or "0"))

    return AccountSummary(
        exchange=exchange,
        wallet=num("totalWalletBalance"),
        unrealized=num("totalUnrealizedProfit"),
        available=num("availableBalance"),
        initial_margin=num("totalPositionInitialMargin") + num("totalOpenOrderInitialMargin"),
        maintenance_margin=num("totalMaintMargin"),
    )


def parse_balances(data: Any) -> dict[str, Decimal]:
    """Доступная маржа по активам из ответа `GET /fapi/v3/balance`.

    В режиме нескольких активов биржа отдаёт `availableBalance` по каждой
    монете — это доступная маржа, пересчитанная в неё, а не сама монета. На
    субаккаунте Aster со 100 USDT ответ показывал 15 084 CDL, 121.8 ASTER и
    0.001256 BTC. Поэтому берутся только активы, которые реально лежат в
    кошельке. USDT остаётся всегда: его «доступно» и есть вся маржа в USDT,
    которую проверяет бюджет охотника.
    """
    out: dict[str, Decimal] = {}
    for item in data if isinstance(data, list) else []:
        asset = item.get("asset")
        if not asset:
            continue
        wallet = Decimal(str(item.get("crossWalletBalance") or item.get("balance") or "0"))
        if wallet == 0 and asset != "USDT":
            continue
        out[asset] = Decimal(str(item.get("availableBalance") or "0"))
    return out


@dataclass(frozen=True)
class Income:
    """Строка истории начислений: фандинг, комиссия, реализованный PnL."""

    exchange: str
    symbol: str
    income_type: str
    amount: Decimal
    asset: str
    time: int


@dataclass(frozen=True)
class UserTrade:
    """Своя сделка из истории биржи — по ним восстанавливаются закрытые связки."""

    exchange: str
    symbol: str
    time: int              # мс
    qty: Decimal           # >0 покупка, <0 продажа, в монетах
    price: Decimal
    # Кто закрыл, если биржа это сообщает: «liq» — ликвидация, «trigger» —
    # условный ордер (стоп/тейк). Пусто — обычная заявка или биржа не говорит
    kind: str = ""


@dataclass(frozen=True)
class Order:
    exchange: str
    symbol: str
    order_id: str
    client_order_id: str
    side: Side
    type: str
    status: str
    price: Decimal
    qty: Decimal
    filled_qty: Decimal
    avg_price: Decimal
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class AccountSummary:
    """Счёт фьючерсов в USDT: сколько денег и сколько из них занято.

    Одного «доступно» мало: у связки прибыль копится на одной бирже, а убыток
    съедает маржу на другой. 22.09.2026 по BTWUSDT на Binance было свободно
    10 USDT из 69 при целой связке — прибыль лежала на Aster.
    """

    exchange: str
    wallet: Decimal                 # кошелёк без нереализованного PnL
    unrealized: Decimal             # нереализованный PnL открытых позиций
    available: Decimal              # свободная маржа под новые позиции
    initial_margin: Decimal | None = None      # занято под позиции и ордера
    maintenance_margin: Decimal | None = None  # ниже этого капитала — ликвидация

    @property
    def equity(self) -> Decimal:
        """Капитал: кошелёк плюс нереализованный PnL."""
        return self.wallet + self.unrealized

    @property
    def used(self) -> Decimal:
        if self.initial_margin is not None:
            return self.initial_margin
        return max(self.equity - self.available, Decimal(0))

    @property
    def maintenance_ratio(self) -> Decimal | None:
        """Доля капитала, которую съела поддерживающая маржа. 100% — ликвидация."""
        if self.maintenance_margin is None or self.equity <= 0:
            return None
        return self.maintenance_margin / self.equity * Decimal(100)


@dataclass(frozen=True)
class Position:
    exchange: str
    symbol: str
    qty: Decimal            # >0 long, <0 short
    entry_price: Decimal
    mark_price: Decimal
    unrealized_pnl: Decimal
    leverage: Decimal
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    # «cross» или «isolated»; None — биржа не сообщает
    margin_mode: str | None = None

    @property
    def side(self) -> str:
        if self.qty > 0:
            return "LONG"
        if self.qty < 0:
            return "SHORT"
        return "FLAT"


@dataclass(frozen=True)
class CloseTrigger:
    """Условный ордер на бирже, закрывающий позицию целиком по марк-цене.

    kind: «sl» — стоп (цена ушла против ноги), «tp» — тейк (в пользу ноги).
    position_side: какую позицию он закрывает, LONG или SHORT.
    """

    exchange: str
    symbol: str
    id: str
    kind: str
    position_side: str
    trigger_price: Decimal


def trigger_order(position_side: str, kind: str) -> tuple[Side, str]:
    """Сторона и тип закрывающего триггера в словаре Binance.

    Лонг закрывается продажей: стоп — при падении, тейк — при росте.
    Шорт — покупкой: стоп при росте, тейк при падении.
    """
    side: Side = "SELL" if position_side == "LONG" else "BUY"
    return side, "STOP_MARKET" if kind == "sl" else "TAKE_PROFIT_MARKET"


class ExchangeAdapter(ABC):
    """Минимальный набор операций, которого хватает для набора и разгрузки позиции."""

    name: str

    def __init__(self) -> None:
        self._markets: dict[str, Market] = {}

    async def get_public(self, path: str, params: dict | None = None):
        """Публичный GET к бирже в обход готовых методов.

        Нужен массовым эндпоинтам, которые одним запросом отдают данные по всем
        инструментам сразу. Идёт через тот же `_request`, а значит — через
        предохранитель от бана.
        """
        return await self._request("GET", path, params)  # type: ignore[attr-defined]

    # --- массовые данные ---
    #
    # Отбор пар, широкий пред-отбор и сборщик фандинга берут данные сразу по
    # всем инструментам. Формат ответа у Binance и Aster общий, поэтому здесь
    # он и реализован; биржи с другим API (Bybit, Gate) переопределяют эти
    # методы и приводят ответ к тем же полям.

    async def bulk_tickers(self) -> dict[str, dict[str, Any]]:
        """Объём, суточное движение, лучшие цены и фандинг по всем инструментам.

        Ключ — символ в виде BASEQUOTE (BTCUSDT). Поля — как у Binance:
        quoteVolume, priceChangePercent, bidPrice, askPrice, lastFundingRate,
        nextFundingTime, markPrice, indexPrice.
        """
        import asyncio

        tickers, books, premiums = await asyncio.gather(
            *(self.get_public(path) for path in BINANCE_BULK_PATHS)
        )
        merged: dict[str, dict[str, Any]] = {}
        for source in (tickers, books, premiums):
            for item in source if isinstance(source, list) else []:
                symbol = item.get("symbol")
                if symbol:
                    merged.setdefault(symbol, {}).update(item)
        return merged

    async def book_tickers(self) -> list[dict[str, Any]]:
        """Лучшие цены по всем инструментам: [{symbol, bidPrice, askPrice}]."""
        data = await self.get_public("/fapi/v1/ticker/bookTicker")
        return data if isinstance(data, list) else []

    async def funding_history(self, symbol: str, since_ms: int) -> list[tuple[int, float]]:
        """Выплаты фандинга с `since_ms`: [(время, мс; ставка за выплату, доля)]."""
        import asyncio

        rows: list[tuple[int, float]] = []
        start = since_ms
        while True:
            data = await self.get_public(
                "/fapi/v1/fundingRate", {"symbol": symbol, "startTime": start, "limit": 1000}
            )
            batch: list[tuple[int, float]] = []
            # Aster на неверные параметры отвечает 200 со словарём ошибки, не списком
            for item in data if isinstance(data, list) else []:
                try:
                    batch.append((int(item["fundingTime"]), float(item["fundingRate"])))
                except (KeyError, TypeError, ValueError):
                    continue
            rows.extend(batch)
            if len(batch) < 1000:
                return rows
            start = batch[-1][0] + 1
            await asyncio.sleep(FUNDING_PAGE_PAUSE_SEC)

    async def funding_intervals(self) -> dict[str, int]:
        """Интервалы выплат в часах. Пар без особых настроек в ответе нет — у них 8."""
        data = await self.get_public("/fapi/v1/fundingInfo")
        parsed: dict[str, int] = {}
        for item in data if isinstance(data, list) else []:
            try:
                parsed[item["symbol"]] = int(item["fundingIntervalHours"])
            except (KeyError, TypeError, ValueError):
                continue
        return parsed

    async def closes_15m(self, symbol: str, since_ts: int) -> list[tuple[int, float]]:
        """Цены закрытия 15-минутных свечей с `since_ts` (секунды): [(начало свечи, цена)]."""
        import asyncio

        out: dict[int, float] = {}
        start = since_ts * 1000
        while True:
            data = await self.get_public(
                "/fapi/v1/klines", {"symbol": symbol, "interval": "15m", "startTime": start, "limit": 1000}
            )
            batch = data if isinstance(data, list) else []
            for k in batch:
                try:
                    out[int(k[0]) // 1000] = float(k[4])
                except (IndexError, TypeError, ValueError):
                    continue
            if len(batch) < 1000:
                break
            start = int(batch[-1][0]) + 1
            await asyncio.sleep(KLINE_PAGE_PAUSE_SEC)
        return sorted(out.items())

    async def funding_interval(self, symbol: str) -> int:
        getter = getattr(self, "_funding_interval", None)
        if getter is not None:
            return await getter(symbol)
        return 8

    @property
    def rate_limit(self):
        """Предохранитель от бана за частоту запросов — свой у каждой биржи.

        Создаётся лениво: так он есть у любого адаптера, даже если подкласс
        не вызвал базовый конструктор.
        """
        breaker = self.__dict__.get("_rate_limit_breaker")
        if breaker is None:
            from .ratelimit import RateLimitBreaker

            breaker = RateLimitBreaker(self.name)
            self.__dict__["_rate_limit_breaker"] = breaker
        return breaker

    # --- public ---

    @abstractmethod
    async def load_markets(self, force: bool = False) -> dict[str, Market]: ...

    @abstractmethod
    async def ticker(self, symbol: str) -> Ticker: ...

    @abstractmethod
    async def order_book(self, symbol: str, limit: int = 20) -> OrderBook: ...

    # --- private ---

    @abstractmethod
    async def funding(self, symbol: str) -> Funding: ...

    @abstractmethod
    async def fees(self, symbol: str) -> "Fees": ...

    @abstractmethod
    async def income(
        self,
        symbol: str | None = None,
        income_type: str | None = None,
        start_time: int | None = None,
        limit: int = 100,
    ) -> list["Income"]: ...

    @abstractmethod
    async def balance(self) -> dict[str, Decimal]: ...

    async def account_summary(self) -> AccountSummary:
        """Сводка счёта. По умолчанию — из одного «доступно»: у биржи без
        сводного эндпоинта капитал и занятая маржа неизвестны."""
        available = (await self.balance()).get("USDT", Decimal(0))
        return AccountSummary(exchange=self.name, wallet=available, unrealized=Decimal(0), available=available)

    @abstractmethod
    async def positions(self, symbol: str | None = None) -> list[Position]: ...

    @abstractmethod
    async def open_orders(self, symbol: str | None = None) -> list[Order]: ...

    @abstractmethod
    async def place_order(
        self,
        symbol: str,
        side: Side,
        qty: Decimal,
        type: OrderType = "LIMIT",
        price: Decimal | None = None,
        time_in_force: TimeInForce = "GTC",
        reduce_only: bool = False,
        client_order_id: str | None = None,
        stop_price: Decimal | None = None,
    ) -> Order: ...

    @abstractmethod
    async def get_order(self, symbol: str, order_id: str) -> Order: ...

    async def find_order(self, symbol: str, client_order_id: str) -> Order | None:
        """Ордер по нашему clientOrderId; None — если биржа такого не знает.

        Нужен после потерянного ответа: ордер мог встать, а номера у нас нет.
        """
        raise ExchangeError(self.name, "поиск ордера по clientOrderId не поддерживается")

    @abstractmethod
    async def cancel_order(self, symbol: str, order_id: str) -> None: ...

    @abstractmethod
    async def cancel_all(self, symbol: str) -> None: ...

    @abstractmethod
    async def set_leverage(self, symbol: str, leverage: int, cross: bool = True) -> None:
        """Плечо. cross — в каком режиме маржи: у Gate плечо и режим ставятся
        одним запросом, остальные биржи флаг игнорируют."""

    async def set_margin_mode(self, symbol: str, cross: bool) -> None:
        """Кросс- или изолированная маржа по символу."""
        raise ExchangeError(self.name, "смена режима маржи не поддерживается")

    # --- закрывающие триггеры (коридор TP/SL) ---

    async def place_close_trigger(
        self, symbol: str, position_side: str, kind: str, trigger_price: Decimal
    ) -> CloseTrigger:
        """Поставить на бирже стоп или тейк, закрывающий позицию целиком
        рыночным ордером, когда марк-цена дойдёт до trigger_price."""
        raise ExchangeError(self.name, "закрывающие триггеры не поддерживаются")

    async def close_triggers(self, symbol: str) -> list[CloseTrigger]:
        """Открытые закрывающие триггеры по символу."""
        raise ExchangeError(self.name, "закрывающие триггеры не поддерживаются")

    async def cancel_close_trigger(self, symbol: str, trigger_id: str) -> None:
        raise ExchangeError(self.name, "закрывающие триггеры не поддерживаются")

    # --- история: свои сделки и ликвидации ---

    async def user_trades(self, symbol: str, start_ms: int, end_ms: int) -> list[UserTrade]:
        """Свои сделки по символу за период, по возрастанию времени."""
        raise ExchangeError(self.name, "история сделок не поддерживается")

    async def liquidations(self, symbol: str, start_ms: int, end_ms: int) -> list[int]:
        """Моменты (мс) принудительных закрытий позиции биржей за период."""
        return []

    @abstractmethod
    async def close(self) -> None: ...

    # --- общее ---

    async def market(self, symbol: str) -> Market:
        if not self._markets:
            await self.load_markets()
        if symbol not in self._markets:
            raise ExchangeError(self.name, f"unknown symbol {symbol}")
        return self._markets[symbol]

    @property
    def has_credentials(self) -> bool:
        return False

    @property
    def is_testnet(self) -> bool:
        return True

    @property
    def read_only(self) -> bool:
        """Площадка только для данных: торговать через неё нельзя.

        Бывают биржи, чьи котировки полезны сканеру, а торгового API нет вовсе.
        Ногой позиции такая площадка быть не может, и исполнитель обязан
        отказать заранее, а не упасть на середине парного входа, оставив
        вторую ногу голой.
        """
        return False

    @property
    def ws_url(self) -> str:
        """Адрес объединённого WebSocket-стрима биржи."""
        return ""


def parse_markets(payload: dict[str, Any]) -> dict[str, Market]:
    """Разбор exchangeInfo. Формат у Binance и Aster совпадает."""
    markets: dict[str, Market] = {}
    for s in payload.get("symbols", []):
        if s.get("status") not in (None, "TRADING"):
            continue
        if s.get("contractType") not in (None, "PERPETUAL"):
            continue
        filters = {f["filterType"]: f for f in s.get("filters", [])}
        price_f = filters.get("PRICE_FILTER", {})
        lot_f = filters.get("LOT_SIZE", {})
        notional_f = filters.get("MIN_NOTIONAL", {})
        try:
            markets[s["symbol"]] = Market(
                symbol=s["symbol"],
                base=s.get("baseAsset", ""),
                quote=s.get("quoteAsset", ""),
                tick_size=Decimal(price_f.get("tickSize", "0.01")),
                step_size=Decimal(lot_f.get("stepSize", "0.001")),
                min_qty=Decimal(lot_f.get("minQty", "0")),
                max_qty=Decimal(lot_f.get("maxQty", "0")),
                min_notional=Decimal(str(notional_f.get("notional", "0"))),
                price_precision=int(s.get("pricePrecision", 2)),
                qty_precision=int(s.get("quantityPrecision", 3)),
            )
        except (KeyError, ValueError):
            continue
    return markets


DEPTH_LIMITS = (5, 10, 20, 50, 100, 500, 1000)


def valid_depth(limit: int) -> int:
    """Обе биржи принимают только фиксированные значения глубины стакана."""
    return next((d for d in DEPTH_LIMITS if d >= limit), DEPTH_LIMITS[-1])
