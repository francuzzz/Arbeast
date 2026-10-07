"""Aster futures.

Testnet (https://fapi.asterdex-testnet.com) поддерживает только V3: подпись EIP-712
типизированным сообщением от имени API-кошелька, nonce в микросекундах.
Mainnet-V1 с HMAC оставлен отдельным классом на будущее — он полностью
повторяет Binance, поэтому наследуется от него.
"""

from __future__ import annotations

import threading
import time
import urllib.parse
import uuid
from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx

from .base import (
    MARGIN_TYPE_ALREADY,
    UserTrade,
    CloseTrigger,
    trigger_order,
    MARGIN_TYPE_ORDERS_OPEN,
    MARGIN_TYPE_POSITION_OPEN,
    AccountSummary,
    ExchangeAdapter,
    DEFAULT_FEES,
    ExchangeError,
    http_error,
    transport_error,
    Fees,
    Funding,
    Income,
    Market,
    Order,
    OrderBook,
    OrderType,
    Position,
    Side,
    Ticker,
    TimeInForce,
    parse_account,
    parse_balances,
    margin_mode_of,
    parse_markets,
    valid_depth,
)

ZERO_PRICE = Decimal(0)

MAINNET = "https://fapi.asterdex.com"
TESTNET = "https://fapi.asterdex-testnet.com"

# Домен подписи из документации Aster V3
EIP712_TYPED_DATA: dict[str, Any] = {
    "types": {
        "EIP712Domain": [
            {"name": "name", "type": "string"},
            {"name": "version", "type": "string"},
            {"name": "chainId", "type": "uint256"},
            {"name": "verifyingContract", "type": "address"},
        ],
        "Message": [{"name": "msg", "type": "string"}],
    },
    "primaryType": "Message",
    "domain": {
        "name": "AsterSignTransaction",
        "version": "1",
        "chainId": 714,
        "verifyingContract": "0x0000000000000000000000000000000000000000",
    },
    "message": {"msg": ""},
}

# chainId домена подписи у сетей разный: 714 на тестнете, 1666 на бою. С
# тестовым значением боевой Aster отвечает «Signature check failed» (-1000) —
# проверено на субаккаунте 16.09.2026 запросом баланса.
CHAIN_ID_TESTNET = 714
CHAIN_ID_MAINNET = 1666

WS_TESTNET = "wss://fstream.asterdex-testnet.com/stream"
WS_MAINNET = "wss://fstream.asterdex.com/stream"


# «Order does not exist»: ордера с таким номером или clientOrderId у биржи нет
ORDER_DOES_NOT_EXIST = -2013


class _NonceGenerator:
    """Nonce в микросекундах, строго возрастающий: биржа помнит последние 100 и
    отбрасывает повторы."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last = 0

    def next(self) -> int:
        with self._lock:
            now = int(time.time() * 1_000_000)
            self._last = max(now, self._last + 1)
            return self._last


class AsterFutures(ExchangeAdapter):
    name = "aster"

    def __init__(
        self,
        user: str = "",
        signer: str = "",
        private_key: str = "",
        testnet: bool = True,
        timeout: float = 15.0,
    ) -> None:
        super().__init__()
        self._testnet = testnet
        self._funding_intervals: dict[str, int] | None = None
        self._fees: dict[str, Fees] = {}
        self._user = user
        self._signer = signer
        self._private_key = private_key
        self._nonce = _NonceGenerator()
        self._client = httpx.AsyncClient(
            base_url=TESTNET if testnet else MAINNET,
            timeout=timeout,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "arbeast/0.1",
            },
        )

    @property
    def is_testnet(self) -> bool:
        return self._testnet

    @property
    def ws_url(self) -> str:
        return WS_TESTNET if self._testnet else WS_MAINNET

    @property
    def chain_id(self) -> int:
        return CHAIN_ID_TESTNET if self._testnet else CHAIN_ID_MAINNET

    @property
    def has_credentials(self) -> bool:
        return bool(self._signer and self._private_key)

    # --- транспорт ---

    def _sign(self, params: dict[str, Any]) -> str:
        """Подписывает urlencoded-строку параметров и возвращает query с подписью."""
        from eth_account import Account
        from eth_account.messages import encode_typed_data

        params = dict(params)
        params["nonce"] = str(self._nonce.next())
        params["signer"] = self._signer
        query = urllib.parse.urlencode(params)

        typed = {
            **EIP712_TYPED_DATA,
            "domain": {**EIP712_TYPED_DATA["domain"], "chainId": self.chain_id},
            "message": {"msg": query},
        }
        try:
            signed = Account.sign_message(
                encode_typed_data(full_message=typed), private_key=self._private_key
            )
        except Exception as exc:  # некорректный приватный ключ в .env
            raise ExchangeError(self.name, f"не удалось подписать запрос: {exc}") from exc
        return f"{query}&signature=0x{signed.signature.hex().removeprefix('0x')}"

    async def _request(
        self, method: str, path: str, params: dict[str, Any] | None = None, signed: bool = False
    ) -> Any:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        # Пока биржа держит нас на паузе, запрос в сеть не уходит вовсе:
        # долбить после 429 — ровно тот путь, которым приходят к бану.
        self.rate_limit.check(method)
        if signed:
            if not self.has_credentials:
                raise ExchangeError(self.name, "нет signer/privateKey для приватного запроса")
            try:
                resp = await self._client.request(method, f"{path}?{self._sign(params)}")
            except httpx.HTTPError as exc:
                # Транспортные ошибки httpx приходят с пустым текстом — без обёртки
                # задача падала с пустым сообщением и не ловилась как ExchangeError.
                # Таймаут на ордере — не «ордера нет»: см. OutcomeUnknown.
                raise transport_error(self.name, method, exc) from exc
        else:
            try:
                resp = await self._client.request(method, path, params=params)
            except httpx.HTTPError as exc:
                # Транспортные ошибки httpx приходят с пустым текстом — без обёртки
                # задача падала с пустым сообщением и не ловилась как ExchangeError.
                # Таймаут на ордере — не «ордера нет»: см. OutcomeUnknown.
                raise transport_error(self.name, method, exc) from exc

        self.rate_limit.observe(resp.status_code, resp.headers, path)
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = None
            raise http_error(self.name, method, resp.status_code, resp.text, body)
        return resp.json()

    # --- public ---

    async def load_markets(self, force: bool = False) -> dict[str, Market]:
        if self._markets and not force:
            return self._markets
        self._markets = parse_markets(await self._request("GET", "/fapi/v3/exchangeInfo"))
        return self._markets

    async def ticker(self, symbol: str) -> Ticker:
        data = await self._request("GET", "/fapi/v3/ticker/price", {"symbol": symbol})
        if isinstance(data, list):
            data = next(d for d in data if d["symbol"] == symbol)
        return Ticker(symbol=data["symbol"], price=Decimal(data["price"]))

    async def order_book(self, symbol: str, limit: int = 20) -> OrderBook:
        data = await self._request(
            "GET", "/fapi/v3/depth", {"symbol": symbol, "limit": valid_depth(limit)}
        )
        return OrderBook(
            symbol=symbol,
            bids=[(Decimal(p), Decimal(q)) for p, q in data.get("bids", [])],
            asks=[(Decimal(p), Decimal(q)) for p, q in data.get("asks", [])],
        )

    # --- private ---

    async def funding(self, symbol: str) -> Funding:
        data = await self._request("GET", "/fapi/v3/premiumIndex", {"symbol": symbol})
        if isinstance(data, list):
            data = next(d for d in data if d["symbol"] == symbol)
        return Funding(
            symbol=symbol,
            rate=Decimal(data.get("lastFundingRate", "0") or "0"),
            interval_hours=await self._funding_interval(symbol),
            next_funding_time=int(data.get("nextFundingTime", 0) or 0),
            mark_price=Decimal(data.get("markPrice", "0") or "0"),
            index_price=Decimal(data.get("indexPrice", "0") or "0"),
        )

    async def _funding_interval(self, symbol: str) -> int:
        """fundingInfo отдаётся списком по всем парам — кэшируем на процесс."""
        if self._funding_intervals is None:
            try:
                info = await self._request("GET", "/fapi/v3/fundingInfo")
                self._funding_intervals = {
                    i["symbol"]: int(i["fundingIntervalHours"])
                    for i in info
                    if i.get("fundingIntervalHours")
                }
            except ExchangeError:
                self._funding_intervals = {}
        return self._funding_intervals.get(symbol, 8)

    async def balance(self) -> dict[str, Decimal]:
        return parse_balances(await self._request("GET", "/fapi/v3/balance", signed=True))

    async def account_summary(self) -> AccountSummary:
        return parse_account(self.name, await self._request("GET", "/fapi/v3/account", signed=True))

    async def positions(self, symbol: str | None = None) -> list[Position]:
        data = await self._request(
            "GET", "/fapi/v3/positionRisk", {"symbol": symbol}, signed=True
        )
        out = []
        for p in data:
            qty = Decimal(p["positionAmt"])
            if qty == 0:
                continue
            out.append(
                Position(
                    exchange=self.name,
                    symbol=p["symbol"],
                    qty=qty,
                    entry_price=Decimal(p["entryPrice"]),
                    mark_price=Decimal(p.get("markPrice", "0")),
                    unrealized_pnl=Decimal(p.get("unRealizedProfit", "0")),
                    leverage=Decimal(p.get("leverage", "0")),
                    raw=p,
                    margin_mode=margin_mode_of(p),
                )
            )
        return out

    async def open_orders(self, symbol: str | None = None) -> list[Order]:
        data = await self._request("GET", "/fapi/v3/openOrders", {"symbol": symbol}, signed=True)
        return [self._to_order(o) for o in data]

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
    ) -> Order:
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": type,
            "quantity": format(qty, "f"),
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        if type == "LIMIT":
            params["price"] = format(price, "f")
            params["timeInForce"] = time_in_force
        if stop_price is not None:
            params["stopPrice"] = format(stop_price, "f")
        if reduce_only:
            params["reduceOnly"] = "true"
        order = self._to_order(await self._request("POST", "/fapi/v3/order", params, signed=True))
        return await self._with_fill_price(order)

    async def _with_fill_price(self, order: Order) -> Order:
        """Дотягивает реальную цену исполнения.

        Ответ на постановку ордера у Binance приходит без `avgPrice`, поэтому
        по исполненному ордеру делается один доп. запрос. Без него в учёт
        попадала бы расчётная цена вместо фактической, и отчёт о спреде врал бы.
        """
        if order.filled_qty <= 0 or order.avg_price > 0:
            return order
        try:
            data = await self._request(
                "GET",
                "/fapi/v3/order",
                {"symbol": order.symbol, "orderId": order.order_id},
                signed=True,
            )
        except ExchangeError:
            return order
        avg = Decimal(data.get("avgPrice", "0") or "0")
        if avg <= 0:
            quote = Decimal(data.get("cumQuote", "0") or "0")
            filled = Decimal(data.get("executedQty", "0") or "0")
            avg = quote / filled if filled > 0 and quote > 0 else ZERO_PRICE
        if avg <= 0:
            return order
        return replace(order, avg_price=avg, raw={**order.raw, "avgPrice": str(avg)})

    async def get_order(self, symbol: str, order_id: str) -> Order:
        return self._to_order(
            await self._request(
                "GET", "/fapi/v3/order", {"symbol": symbol, "orderId": order_id}, signed=True
            )
        )

    async def find_order(self, symbol: str, client_order_id: str) -> Order | None:
        try:
            data = await self._request(
                "GET",
                "/fapi/v3/order",
                {"symbol": symbol, "origClientOrderId": client_order_id},
                signed=True,
            )
        except ExchangeError as exc:
            if exc.code == ORDER_DOES_NOT_EXIST:
                return None
            raise
        return self._to_order(data)

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        await self._request(
            "DELETE", "/fapi/v3/order", {"symbol": symbol, "orderId": order_id}, signed=True
        )

    async def cancel_all(self, symbol: str) -> None:
        await self._request("DELETE", "/fapi/v3/allOpenOrders", {"symbol": symbol}, signed=True)

    async def place_close_trigger(
        self, symbol: str, position_side: str, kind: str, trigger_price: Decimal
    ) -> CloseTrigger:
        side, order_type = trigger_order(position_side, kind)
        price = (await self.market(symbol)).round_price(trigger_price)
        data = await self._request(
            "POST", "/fapi/v3/order",
            {
                "symbol": symbol,
                "side": side,
                "type": order_type,
                "stopPrice": format(price, "f"),
                "workingType": "MARK_PRICE",
                "closePosition": "true",
                "newClientOrderId": f"arb-{kind}-{uuid.uuid4().hex[:16]}",
            },
            signed=True,
        )
        return CloseTrigger(self.name, symbol, str(data["orderId"]), kind, position_side, price)

    async def close_triggers(self, symbol: str) -> list[CloseTrigger]:
        data = await self._request("GET", "/fapi/v3/openOrders", {"symbol": symbol}, signed=True)
        out = []
        for o in data or []:
            if o.get("type") not in ("STOP_MARKET", "TAKE_PROFIT_MARKET") or not o.get("closePosition"):
                continue
            out.append(CloseTrigger(
                self.name, o["symbol"], str(o["orderId"]),
                "sl" if o["type"] == "STOP_MARKET" else "tp",
                "LONG" if o.get("side") == "SELL" else "SHORT",
                Decimal(str(o.get("stopPrice") or "0")),
            ))
        return out

    async def cancel_close_trigger(self, symbol: str, trigger_id: str) -> None:
        await self._request("DELETE", "/fapi/v3/order", {"symbol": symbol, "orderId": trigger_id}, signed=True)

    async def user_trades(self, symbol: str, start_ms: int, end_ms: int) -> list[UserTrade]:
        # Биржа отдаёт не больше семи дней за запрос и не больше 1000 сделок
        out: list[UserTrade] = []
        week = 7 * 86_400_000 - 1
        start = start_ms
        while start < end_ms:
            stop = min(end_ms, start + week)
            rows = await self._request(
                "GET", "/fapi/v3/userTrades",
                {"symbol": symbol, "startTime": start, "endTime": stop, "limit": 1000}, signed=True,
            )
            for r in rows:
                qty = Decimal(str(r["qty"]))
                out.append(UserTrade(self.name, symbol, int(r["time"]),
                                     qty if r.get("side") == "BUY" else -qty, Decimal(str(r["price"]))))
            if len(rows) >= 1000:
                start = int(rows[-1]["time"]) + 1
            else:
                start = stop + 1
        out.sort(key=lambda t: t.time)
        return out

    async def liquidations(self, symbol: str, start_ms: int, end_ms: int) -> list[int]:
        try:
            rows = await self._request(
                "GET", "/fapi/v3/forceOrders",
                {"symbol": symbol, "startTime": start_ms, "endTime": end_ms, "limit": 100}, signed=True,
            )
        except ExchangeError:
            return []
        return [int(r.get("updateTime") or r.get("time") or 0) for r in rows or []]

    async def set_margin_mode(self, symbol: str, cross: bool) -> None:
        try:
            await self._request(
                "POST", "/fapi/v3/marginType",
                {"symbol": symbol, "marginType": "CROSSED" if cross else "ISOLATED"}, signed=True,
            )
        except ExchangeError as exc:
            if exc.code == MARGIN_TYPE_ALREADY:
                return   # уже стоит такой — это не ошибка
            if exc.code in (MARGIN_TYPE_POSITION_OPEN, MARGIN_TYPE_ORDERS_OPEN):
                raise ExchangeError(
                    self.name, "режим маржи меняется только без позиции и ордеров по паре", exc.code
                ) from exc
            raise

    async def set_leverage(self, symbol: str, leverage: int, cross: bool = True) -> None:
        await self._request(
            "POST", "/fapi/v3/leverage", {"symbol": symbol, "leverage": leverage}, signed=True
        )

    async def income(
        self,
        symbol: str | None = None,
        income_type: str | None = None,
        start_time: int | None = None,
        limit: int = 100,
    ) -> list[Income]:
        data = await self._request(
            "GET",
            "/fapi/v3/income",
            {
                "symbol": symbol,
                "incomeType": income_type,
                "startTime": start_time,
                "limit": limit,
            },
            signed=True,
        )
        return [
            Income(
                exchange=self.name,
                symbol=i.get("symbol") or "",
                income_type=i.get("incomeType", ""),
                amount=Decimal(i.get("income", "0") or "0"),
                asset=i.get("asset", ""),
                time=int(i.get("time", 0) or 0),
            )
            for i in data
        ]

    async def fees(self, symbol: str) -> Fees:
        """Ставки комиссий кэшируются: они меняются редко, а запрос подписанный."""
        if symbol in self._fees:
            return self._fees[symbol]
        try:
            data = await self._request("GET", "/fapi/v3/commissionRate", {"symbol": symbol}, signed=True)
            fees = Fees(
                symbol=symbol,
                maker=Decimal(data["makerCommissionRate"]),
                taker=Decimal(data["takerCommissionRate"]),
            )
        except (ExchangeError, KeyError):
            maker, taker = DEFAULT_FEES
            fees = Fees(symbol=symbol, maker=maker, taker=taker, estimated=True)
        self._fees[symbol] = fees
        return fees

    async def close(self) -> None:
        await self._client.aclose()

    def _to_order(self, o: dict[str, Any]) -> Order:
        return Order(
            exchange=self.name,
            symbol=o["symbol"],
            order_id=str(o.get("orderId", "")),
            client_order_id=o.get("clientOrderId", ""),
            side=o.get("side", "BUY"),
            type=o.get("type", ""),
            status=o.get("status", ""),
            price=Decimal(o.get("price", "0")),
            qty=Decimal(o.get("origQty", "0")),
            filled_qty=Decimal(o.get("executedQty", "0")),
            avg_price=Decimal(o.get("avgPrice", "0") or "0"),
            raw=o,
        )
