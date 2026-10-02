"""Bybit, бессрочные контракты к USDT (V5, category=linear).

Что отличается от диалекта Binance (проверено 17.09.2026 на боевой сети):

* Ответ всегда HTTP 200 с `retCode`; ошибка — ненулевой код, 10006 — превышена
  частота запросов.
* `GET /v5/market/tickers` одним запросом отдаёт по всем инструментам лучшие
  цены, оборот за сутки, фандинг и его интервал. Это ~650 КБ: 877 инструментов,
  из них 769 бессрочных к USDT. Туда же попадают контракты к USDC и срочные
  (`BTC-26DEC25`) — их отсекаем по списку инструментов.
* Интервалы выплат бывают 1, 2, 4 и 8 часов.
* История фандинга отдаётся от новых к старым, до 200 строк; листается назад по
  `endTime`.

Торговля (по документации V5, проверяется на тестнете api-testnet.bybit.com):

* Подпись — HMAC-SHA256 от `timestamp + ключ + recvWindow + (query | JSON-тело)`
  в заголовках `X-BAPI-*`. Query подписывается ровно в том виде, в каком уходит,
  поэтому строка собирается здесь, а не клиентом.
* Ответ на постановку ордера — только его номер, без исполнения. Исполненный
  объём и цена дотягиваются запросом ордера, пока у IOC и рыночного не
  появится конечный статус.
* Позиция — в режиме одной позиции на сторону (positionIdx 0).
* Статусы приводятся к словарю Binance: Filled → FILLED, Cancelled и
  PartiallyFilledCanceled → CANCELED и так далее — исполнитель ждёт именно их.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import urllib.parse
from decimal import Decimal
from typing import Any

from .base import (
    AccountSummary,
    DEFAULT_FEES,
    MUTATING_METHODS,
    ExchangeError,
    Fees,
    Funding,
    Income,
    Market,
    Order,
    OrderBook,
    OrderType,
    OutcomeUnknown,
    Position,
    Side,
    Ticker,
    TimeInForce,
    http_error,
)
from .rest import RestAdapter, dec, decimals

MAINNET = "https://api.bybit.com"
TESTNET = "https://api-testnet.bybit.com"

RATE_LIMIT_CODE = 10006
RECV_WINDOW = "5000"
# Коды, при которых биржа сама не знает, принят ли запрос
UNKNOWN_CODES = {10016}
ORDER_NOT_FOUND_CODES = {110001, 170213}
LEVERAGE_NOT_MODIFIED = 110043
# Сколько ждём конечного статуса IOC и рыночного ордера после постановки
FILL_POLL_ATTEMPTS = 10
FILL_POLL_PAUSE_SEC = 0.15
INCOME_WINDOW_MS = 7 * 86_400_000

STATUS = {
    "New": "NEW",
    "Untriggered": "NEW",
    "Triggered": "NEW",
    "PartiallyFilled": "PARTIALLY_FILLED",
    "Filled": "FILLED",
    "Cancelled": "CANCELED",
    "PartiallyFilledCanceled": "CANCELED",
    "Rejected": "REJECTED",
    "Deactivated": "EXPIRED",
}
TIF = {"GTC": "GTC", "IOC": "IOC", "FOK": "FOK", "GTX": "PostOnly"}
HISTORY_PAGE = 200
HISTORY_PAUSE_SEC = 0.2


class BybitFutures(RestAdapter):
    name = "bybit"

    def __init__(self, testnet: bool = True, timeout: float = 15.0, api_key: str = "", api_secret: str = "") -> None:
        super().__init__(testnet, timeout, TESTNET if testnet else MAINNET, api_key, api_secret)
        self._intervals: dict[str, int] = {}
        self._fees: dict[str, Fees] = {}
        self._account_type: str | None = None

    def _signature(self, timestamp: str, payload: str) -> str:
        return hmac.new(
            self._secret.encode(), f"{timestamp}{self._key}{RECV_WINDOW}{payload}".encode(), hashlib.sha256
        ).hexdigest()

    async def _request(self, method: str, path: str, params: dict[str, Any] | None = None,
                       signed: bool = False) -> Any:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        headers: dict[str, str] = {}
        content: bytes | None = None
        url = path
        if method == "GET":
            query = urllib.parse.urlencode(params)
            url = f"{path}?{query}" if query else path
            payload = query
        else:
            payload = json.dumps(params, separators=(",", ":"))
            content = payload.encode()
            headers["Content-Type"] = "application/json"
        if signed:
            self._need_keys()
            timestamp = str(int(time.time() * 1000))
            headers.update({
                "X-BAPI-API-KEY": self._key,
                "X-BAPI-TIMESTAMP": timestamp,
                "X-BAPI-RECV-WINDOW": RECV_WINDOW,
                "X-BAPI-SIGN": self._signature(timestamp, payload),
            })
        resp = await self._send(method, url, None, content=content, headers=headers)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 400 or not isinstance(body, dict):
            raise http_error(self.name, method, resp.status_code, resp.text, None)
        code = body.get("retCode", 0)
        if code == RATE_LIMIT_CODE:
            # Bybit говорит о частоте кодом в теле, а не статусом: ставим ту же паузу
            self.rate_limit.observe(429, resp.headers, path)
        if code:
            message = body.get("retMsg", "ошибка")
            if method in MUTATING_METHODS and code in UNKNOWN_CODES:
                raise OutcomeUnknown(self.name, f"{message} — запрос мог исполниться", code)
            raise ExchangeError(self.name, message, code)
        return body.get("result") or {}

    # --- инструменты ---

    async def load_markets(self, force: bool = False) -> dict[str, Market]:
        if self._markets and not force:
            return self._markets
        markets: dict[str, Market] = {}
        intervals: dict[str, int] = {}
        cursor = None
        while True:
            result = await self._request(
                "GET", "/v5/market/instruments-info",
                {"category": "linear", "limit": 1000, "cursor": cursor},
            )
            for item in result.get("list", []):
                market = _market(item)
                if market is None:
                    continue
                markets[market.symbol] = market
                minutes = int(item.get("fundingInterval") or 480)
                intervals[market.symbol] = max(1, minutes // 60)
            cursor = result.get("nextPageCursor")
            if not cursor:
                break
        self._markets, self._intervals = markets, intervals
        return markets

    async def funding_intervals(self) -> dict[str, int]:
        await self.load_markets()
        return dict(self._intervals)

    async def _funding_interval(self, symbol: str) -> int:
        await self.load_markets()
        return self._intervals.get(symbol, 8)

    # --- котировки ---

    async def _tickers(self, symbol: str | None = None) -> list[dict[str, Any]]:
        result = await self._request(
            "GET", "/v5/market/tickers", {"category": "linear", "symbol": symbol}
        )
        return result.get("list", [])

    async def ticker(self, symbol: str) -> Ticker:
        items = await self._tickers(symbol)
        if not items:
            raise ExchangeError(self.name, f"unknown symbol {symbol}")
        return Ticker(symbol=symbol, price=Decimal(items[0]["lastPrice"]))

    async def order_book(self, symbol: str, limit: int = 20) -> OrderBook:
        result = await self._request(
            "GET", "/v5/market/orderbook",
            {"category": "linear", "symbol": symbol, "limit": min(max(limit, 1), 500)},
        )
        return OrderBook(
            symbol=symbol,
            bids=[(Decimal(p), Decimal(q)) for p, q in result.get("b", [])],
            asks=[(Decimal(p), Decimal(q)) for p, q in result.get("a", [])],
        )

    async def funding(self, symbol: str) -> Funding:
        items = await self._tickers(symbol)
        if not items:
            raise ExchangeError(self.name, f"unknown symbol {symbol}")
        item = items[0]
        return Funding(
            symbol=symbol,
            rate=Decimal(item.get("fundingRate") or "0"),
            interval_hours=int(item.get("fundingIntervalHour") or await self._funding_interval(symbol)),
            next_funding_time=int(item.get("nextFundingTime") or 0),
            mark_price=Decimal(item.get("markPrice") or "0"),
            index_price=Decimal(item.get("indexPrice") or "0"),
        )

    async def bulk_tickers(self) -> dict[str, dict[str, Any]]:
        markets, items = await asyncio.gather(self.load_markets(), self._tickers())
        out: dict[str, dict[str, Any]] = {}
        for item in items:
            symbol = item.get("symbol")
            if symbol not in markets:
                continue
            change = item.get("price24hPcnt")
            out[symbol] = {
                "symbol": symbol,
                "lastPrice": item.get("lastPrice"),
                "quoteVolume": item.get("turnover24h"),
                # У Bybit доля, у Binance проценты
                "priceChangePercent": str(Decimal(change) * 100) if change else "0",
                "bidPrice": item.get("bid1Price"),
                "askPrice": item.get("ask1Price"),
                "lastFundingRate": item.get("fundingRate"),
                "nextFundingTime": item.get("nextFundingTime"),
                "markPrice": item.get("markPrice"),
                "indexPrice": item.get("indexPrice"),
                "fundingIntervalHours": item.get("fundingIntervalHour"),
            }
        return out

    async def book_tickers(self) -> list[dict[str, Any]]:
        return [
            {"symbol": s, "bidPrice": i["bidPrice"], "askPrice": i["askPrice"]}
            for s, i in (await self.bulk_tickers()).items()
        ]

    async def closes_15m(self, symbol: str, since_ts: int) -> list[tuple[int, float]]:
        # Свечи отдаются от новых к старым, до 1000 за запрос — листаем назад по
        # end. С заданным start Bybit отдаёт первые 1000 свечей окна, а не
        # последние, поэтому начало окна отсекаем сами
        out: dict[int, float] = {}
        end: int | None = None
        while True:
            result = await self._request(
                "GET", "/v5/market/kline",
                {"category": "linear", "symbol": symbol, "interval": "15", "limit": 1000, "end": end},
            )
            batch = result.get("list", [])
            for k in batch:
                try:
                    out[int(k[0]) // 1000] = float(k[4])
                except (IndexError, TypeError, ValueError):
                    continue
            if len(batch) < 1000:
                break
            oldest = min(int(k[0]) for k in batch)
            if oldest // 1000 <= since_ts:
                break
            end = oldest - 1
            await asyncio.sleep(HISTORY_PAUSE_SEC)
        return sorted((t, c) for t, c in out.items() if t >= since_ts)

    async def funding_history(self, symbol: str, since_ms: int) -> list[tuple[int, float]]:
        rows: list[tuple[int, float]] = []
        end: int | None = None
        while True:
            result = await self._request(
                "GET", "/v5/market/funding/history",
                {"category": "linear", "symbol": symbol, "limit": HISTORY_PAGE, "endTime": end},
            )
            batch = []
            for item in result.get("list", []):
                try:
                    batch.append((int(item["fundingRateTimestamp"]), float(item["fundingRate"])))
                except (KeyError, TypeError, ValueError):
                    continue
            rows.extend(r for r in batch if r[0] >= since_ms)
            if len(batch) < HISTORY_PAGE or not batch:
                break
            oldest = min(r[0] for r in batch)
            if oldest <= since_ms:
                break
            end = oldest - 1
            await asyncio.sleep(HISTORY_PAUSE_SEC)
        return sorted(set(rows))


    # --- счёт ---

    async def _accounts(self) -> list[str]:
        # Единый торговый счёт у новых аккаунтов, классический — у старых
        return [self._account_type] if self._account_type else ["UNIFIED", "CONTRACT"]

    async def balance(self) -> dict[str, Decimal]:
        last: ExchangeError | None = None
        for account in await self._accounts():
            try:
                result = await self._request(
                    "GET", "/v5/account/wallet-balance", {"accountType": account, "coin": "USDT"}, signed=True
                )
            except ExchangeError as exc:
                last = exc
                continue
            self._account_type = account
            wallet = (result.get("list") or [{}])[0]
            coin = next((c for c in wallet.get("coin", []) if c.get("coin") == "USDT"), {})
            available = wallet.get("totalAvailableBalance") if account == "UNIFIED" else None
            if available in (None, ""):
                available = coin.get("availableToWithdraw") or coin.get("walletBalance")
            return {"USDT": dec(available)}
        raise last or ExchangeError(self.name, "баланс не получен")

    async def account_summary(self) -> AccountSummary:
        await self.balance()   # заодно выясняет тип счёта
        result = await self._request(
            "GET", "/v5/account/wallet-balance", {"accountType": self._account_type, "coin": "USDT"}, signed=True
        )
        wallet = (result.get("list") or [{}])[0]
        if self._account_type == "UNIFIED":
            return AccountSummary(
                exchange=self.name,
                wallet=dec(wallet.get("totalWalletBalance")),
                unrealized=dec(wallet.get("totalPerpUPL")),
                available=dec(wallet.get("totalAvailableBalance")),
                initial_margin=dec(wallet.get("totalInitialMargin")),
                maintenance_margin=dec(wallet.get("totalMaintenanceMargin")),
            )
        coin = next((c for c in wallet.get("coin", []) if c.get("coin") == "USDT"), {})
        return AccountSummary(
            exchange=self.name,
            wallet=dec(coin.get("walletBalance")),
            unrealized=dec(coin.get("unrealisedPnl")),
            available=dec(coin.get("availableToWithdraw") or coin.get("walletBalance")),
            initial_margin=dec(coin.get("totalPositionIM")) + dec(coin.get("totalOrderIM")),
            maintenance_margin=dec(coin.get("totalPositionMM")),
        )

    async def fees(self, symbol: str) -> Fees:
        if symbol in self._fees:
            return self._fees[symbol]
        try:
            result = await self._request(
                "GET", "/v5/account/fee-rate", {"category": "linear", "symbol": symbol}, signed=True
            )
            item = (result.get("list") or [{}])[0]
            fees = Fees(symbol=symbol, maker=dec(item["makerFeeRate"]), taker=dec(item["takerFeeRate"]))
        except (ExchangeError, KeyError):
            maker, taker = DEFAULT_FEES
            fees = Fees(symbol=symbol, maker=maker, taker=taker, estimated=True)
        self._fees[symbol] = fees
        return fees

    async def positions(self, symbol: str | None = None) -> list[Position]:
        params = {"category": "linear", "symbol": symbol, "settleCoin": None if symbol else "USDT", "limit": 200}
        out: list[Position] = []
        cursor = None
        while True:
            result = await self._request("GET", "/v5/position/list", {**params, "cursor": cursor}, signed=True)
            for p in result.get("list", []):
                size = dec(p.get("size"))
                if size == 0:
                    continue
                out.append(Position(
                    exchange=self.name,
                    symbol=p["symbol"],
                    qty=size if p.get("side") == "Buy" else -size,
                    entry_price=dec(p.get("avgPrice")),
                    mark_price=dec(p.get("markPrice")),
                    unrealized_pnl=dec(p.get("unrealisedPnl")),
                    leverage=dec(p.get("leverage")),
                    raw=p,
                ))
            cursor = result.get("nextPageCursor")
            if not cursor:
                return out

    async def set_leverage(self, symbol: str, leverage: int, cross: bool = True) -> None:
        try:
            await self._request(
                "POST", "/v5/position/set-leverage",
                {"category": "linear", "symbol": symbol, "buyLeverage": str(leverage), "sellLeverage": str(leverage)},
                signed=True,
            )
        except ExchangeError as exc:
            if exc.code != LEVERAGE_NOT_MODIFIED:   # уже стоит такое — это не ошибка
                raise

    async def income(self, symbol: str | None = None, income_type: str | None = None,
                     start_time: int | None = None, limit: int = 100) -> list[Income]:
        """Начисления из журнала операций: сделки дают PnL и комиссию, расчёты — фандинг.

        Журнал отдаёт не больше 7 дней за запрос — окно листается неделями.
        """
        now = int(time.time() * 1000)
        start = start_time or now - INCOME_WINDOW_MS
        wanted = {"TRADE": ("REALIZED_PNL", "COMMISSION"), "SETTLEMENT": ("FUNDING_FEE",)}
        types = [t for t, kinds in wanted.items() if income_type is None or income_type in kinds]
        account = (await self._accounts())[0]
        out: list[Income] = []
        window_start = start
        while window_start < now and len(out) < limit:
            window_end = min(window_start + INCOME_WINDOW_MS - 1, now)
            for kind in types:
                cursor = None
                while True:
                    result = await self._request(
                        "GET", "/v5/account/transaction-log",
                        {"accountType": account, "category": "linear", "currency": "USDT", "symbol": symbol,
                         "type": kind, "startTime": window_start, "endTime": window_end, "limit": 50,
                         "cursor": cursor},
                        signed=True,
                    )
                    for row in result.get("list", []):
                        out.extend(_income_rows(self.name, row, income_type))
                    cursor = result.get("nextPageCursor")
                    if not cursor or len(out) >= limit:
                        break
            window_start = window_end + 1
        return sorted(out, key=lambda i: i.time)[:limit]

    # --- ордера ---

    async def place_order(self, symbol: str, side: Side, qty: Decimal, type: OrderType = "LIMIT",
                          price: Decimal | None = None, time_in_force: TimeInForce = "GTC",
                          reduce_only: bool = False, client_order_id: str | None = None,
                          stop_price: Decimal | None = None) -> Order:
        if type not in ("LIMIT", "MARKET"):
            raise ExchangeError(self.name, f"тип ордера {type} не поддерживается")
        body: dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "side": "Buy" if side == "BUY" else "Sell",
            "orderType": "Market" if type == "MARKET" else "Limit",
            "qty": format(qty, "f"),
            "positionIdx": 0,
            "orderLinkId": client_order_id,
        }
        if type == "LIMIT":
            body["price"] = format(price, "f")
            body["timeInForce"] = TIF.get(time_in_force, "GTC")
        if reduce_only:
            body["reduceOnly"] = True
        result = await self._request("POST", "/v5/order/create", body, signed=True)
        order_id = result.get("orderId", "")
        placed = Order(
            exchange=self.name, symbol=symbol, order_id=order_id,
            client_order_id=result.get("orderLinkId") or client_order_id or "",
            side=side, type=type, status="NEW", price=price or Decimal(0), qty=qty,
            filled_qty=Decimal(0), avg_price=Decimal(0), raw=result,
        )
        resting = type == "LIMIT" and time_in_force in ("GTC", "GTX")
        # Исполнение приходит не в ответе, а в самом ордере чуть позже
        for attempt in range(1 if resting else FILL_POLL_ATTEMPTS):
            try:
                found = await self._order_by(symbol, {"orderId": order_id})
            except ExchangeError:
                found = None
            if found is not None:
                placed = found
                if resting or found.status in ("FILLED", "CANCELED", "EXPIRED", "REJECTED"):
                    break
            await asyncio.sleep(FILL_POLL_PAUSE_SEC)
        return placed

    async def _order_by(self, symbol: str, key: dict[str, str]) -> Order | None:
        """Ордер по номеру или своему id: среди открытых, недавних закрытых, затем в истории."""
        for path, extra in (
            ("/v5/order/realtime", {"openOnly": 0}),
            ("/v5/order/realtime", {"openOnly": 1}),
            ("/v5/order/history", {}),
        ):
            try:
                result = await self._request(
                    "GET", path, {"category": "linear", "symbol": symbol, **key, **extra}, signed=True
                )
            except ExchangeError as exc:
                if exc.code in ORDER_NOT_FOUND_CODES:
                    continue
                raise
            items = result.get("list", [])
            if items:
                return self._to_order(items[0])
        return None

    async def get_order(self, symbol: str, order_id: str) -> Order:
        found = await self._order_by(symbol, {"orderId": order_id})
        if found is None:
            raise ExchangeError(self.name, f"ордер {order_id} не найден", 110001)
        return found

    async def find_order(self, symbol: str, client_order_id: str) -> Order | None:
        return await self._order_by(symbol, {"orderLinkId": client_order_id})

    async def open_orders(self, symbol: str | None = None) -> list[Order]:
        result = await self._request(
            "GET", "/v5/order/realtime",
            {"category": "linear", "symbol": symbol, "settleCoin": None if symbol else "USDT", "openOnly": 0,
             "limit": 50},
            signed=True,
        )
        return [self._to_order(o) for o in result.get("list", [])]

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        await self._request(
            "POST", "/v5/order/cancel", {"category": "linear", "symbol": symbol, "orderId": order_id}, signed=True
        )

    async def cancel_all(self, symbol: str) -> None:
        await self._request("POST", "/v5/order/cancel-all", {"category": "linear", "symbol": symbol}, signed=True)

    def _to_order(self, o: dict[str, Any]) -> Order:
        return Order(
            exchange=self.name,
            symbol=o.get("symbol", ""),
            order_id=str(o.get("orderId", "")),
            client_order_id=o.get("orderLinkId", ""),
            side="BUY" if o.get("side") == "Buy" else "SELL",
            type="MARKET" if o.get("orderType") == "Market" else "LIMIT",
            status=STATUS.get(o.get("orderStatus", ""), o.get("orderStatus", "")),
            price=dec(o.get("price")),
            qty=dec(o.get("qty")),
            filled_qty=dec(o.get("cumExecQty")),
            avg_price=dec(o.get("avgPrice")),
            raw=o,
        )


def _income_rows(exchange: str, row: dict[str, Any], wanted: str | None) -> list[Income]:
    symbol = row.get("symbol", "")
    stamp = int(row.get("transactionTime") or 0)
    rows = []
    if row.get("type") == "TRADE":
        pnl, fee = dec(row.get("cashFlow")), dec(row.get("fee"))
        if pnl:
            rows.append(Income(exchange, symbol, "REALIZED_PNL", pnl, "USDT", stamp))
        if fee:
            # Положительная комиссия у Bybit — расход, в начислениях он с минусом
            rows.append(Income(exchange, symbol, "COMMISSION", -fee, "USDT", stamp))
    elif row.get("type") == "SETTLEMENT":
        funding = dec(row.get("funding"))
        if funding:
            # Как и комиссия: положительное — заплатили
            rows.append(Income(exchange, symbol, "FUNDING_FEE", -funding, "USDT", stamp))
    return [r for r in rows if wanted is None or r.income_type == wanted]


def _market(item: dict[str, Any]) -> Market | None:
    if item.get("status") != "Trading" or item.get("contractType") != "LinearPerpetual":
        return None
    if item.get("quoteCoin") != "USDT" or item.get("settleCoin") != "USDT":
        return None
    try:
        price_f, lot_f = item["priceFilter"], item["lotSizeFilter"]
        tick, step = Decimal(price_f["tickSize"]), Decimal(lot_f["qtyStep"])
        return Market(
            symbol=item["symbol"],
            base=item.get("baseCoin", ""),
            quote=item.get("quoteCoin", ""),
            tick_size=tick,
            step_size=step,
            min_qty=Decimal(lot_f.get("minOrderQty") or "0"),
            max_qty=Decimal(lot_f.get("maxOrderQty") or "0"),
            min_notional=Decimal(lot_f.get("minNotionalValue") or "0"),
            price_precision=decimals(tick),
            qty_precision=decimals(step),
        )
    except (KeyError, ArithmeticError, ValueError):
        return None
