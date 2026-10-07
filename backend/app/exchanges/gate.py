"""Gate, бессрочные контракты к USDT (API v4, /futures/usdt).

Что отличается от диалекта Binance (проверено 17.09.2026 на боевой сети):

* Инструменты называются `BTC_USDT`. Наружу отдаём общее имя `BTCUSDT`, внутри
  ходим с именем Gate.
* Объём в стакане и ордерах — в контрактах. Сколько монет в контракте, пишет
  `quanto_multiplier`: у BTC_USDT это 0.0001 BTC. Всё, что уходит наружу,
  пересчитано в монеты, иначе стакан в 10 791 контракт выглядел бы как 10 791 BTC.
* `GET /futures/usdt/tickers` одним запросом отдаёт по всем контрактам лучшие
  цены, оборот в USDT и ставку фандинга — 989 контрактов, ~470 КБ. Время
  следующей выплаты и интервал есть только в списке контрактов.
* История фандинга: от новых к старым, до 1000 строк, время в секундах,
  листается по `to`. Без `to` при заданном `from` отдаёт только 30 дней после
  `from`, поэтому верхняя граница передаётся всегда.

Торговля (по документации v4, проверяется на тестнете api-testnet.gateapi.io —
старый хост fx-api-testnet.gateio.ws 17.09.2026 отвечал 502):

* Подпись — HMAC-SHA512 от `метод\nпуть\nquery\nsha512(тело)\nвремя`, путь —
  вместе с `/api/v4`. Заголовки KEY, Timestamp (секунды), SIGN.
* Ордер ставится в контрактах, сторона — знак объёма: +10 — купить, −10 —
  продать. Объём в монетах переводится делением на множитель, и не целое число
  контрактов — ошибка, а не округление: округлять должен тот, кто считает.
* Рыночный ордер — цена "0" и `tif: ioc`. Post-only — `tif: poc`.
* Свой id ордера — поле `text`, обязательно с префиксом `t-`. По нему же
  ордер находится после потерянного ответа: `GET /orders/t-...`.
* Статусы приводятся к словарю Binance: finished/filled → FILLED,
  finished/ioc → EXPIRED, прочие finished → CANCELED.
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
    CloseTrigger,
    UserTrade,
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
)
from .rest import RestAdapter, dec, decimals

MAINNET = "https://api.gateio.ws/api/v4"
# Ставки комиссий меняются с уровнем аккаунта, не чаще раза в сутки
FEES_TTL_SEC = 3600.0
TESTNET = "https://api-testnet.gateapi.io/api/v4"
TEXT_PREFIX = "t-"
TIF = {"GTC": "gtc", "IOC": "ioc", "FOK": "fok", "GTX": "poc"}
# dnw — депозиты и выводы на фьючерсный счёт: нужны истории капитала, чтобы
# отличать заработок от переводов
INCOME_TYPES = {"fund": "FUNDING_FEE", "fee": "COMMISSION", "pnl": "REALIZED_PNL", "dnw": "TRANSFER"}

HISTORY_PAGE = 1000
HISTORY_PAUSE_SEC = 0.2
CONTRACTS_TTL_SEC = 600.0


def to_gate(symbol: str) -> str:
    """BTCUSDT → BTC_USDT."""
    return f"{symbol[:-4]}_USDT" if symbol.endswith("USDT") and "_" not in symbol else symbol


def from_gate(contract: str) -> str:
    """BTC_USDT → BTCUSDT."""
    return contract.replace("_", "")


class GateFutures(RestAdapter):
    name = "gate"

    def __init__(self, testnet: bool = True, timeout: float = 15.0, api_key: str = "", api_secret: str = "") -> None:
        base = TESTNET if testnet else MAINNET
        super().__init__(testnet, timeout, base, api_key, api_secret)
        self._prefix = urllib.parse.urlparse(base).path
        self._contracts: dict[str, dict[str, Any]] = {}
        self._contracts_at = 0.0
        # Ставки по контрактам: символ → (maker, taker). {} — не получены,
        # пробуем снова через FEES_TTL_SEC
        self._fees: dict[str, tuple[Decimal, Decimal]] | None = None
        self._fees_at = 0.0

    def _signature(self, method: str, path: str, query: str, body: str, timestamp: str) -> str:
        hashed = hashlib.sha512(body.encode()).hexdigest()
        message = f"{method}\n{self._prefix}{path}\n{query}\n{hashed}\n{timestamp}"
        return hmac.new(self._secret.encode(), message.encode(), hashlib.sha512).hexdigest()

    async def _request(self, method: str, path: str, params: dict[str, Any] | None = None,
                       signed: bool = False, body: dict[str, Any] | None = None) -> Any:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        query = urllib.parse.urlencode(params)
        url = f"{path}?{query}" if query else path
        # Подписывается строка запроса в исходном виде, без процентного
        # кодирования: Gate сверяет подпись по раскодированной строке. Пока
        # подписывалась закодированная, любой запрос с монетой-иероглифами
        # (контракт 龙虾_USDT) получал INVALID_SIGNATURE, и начисления по ней
        # не приходили вовсе (23.09.2026). Латинские контракты это не задевало:
        # у них обе строки совпадают
        signed_query = "&".join(f"{k}={v}" for k, v in params.items())
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if signed:
            self._need_keys()
            timestamp = str(int(time.time()))
            headers.update({
                "KEY": self._key,
                "Timestamp": timestamp,
                "SIGN": self._signature(method, path, signed_query, payload, timestamp),
            })
        resp = await self._send(method, url, None, content=payload.encode() if payload else None, headers=headers)
        try:
            data = resp.json() if resp.content else None
        except ValueError:
            data = None
        if resp.status_code >= 400:
            label = data.get("label") if isinstance(data, dict) else None
            message = (data.get("message") if isinstance(data, dict) else None) or resp.text[:200]
            if method in MUTATING_METHODS and resp.status_code >= 500:
                raise OutcomeUnknown(self.name, f"{message} — запрос мог исполниться")
            error = ExchangeError(self.name, f"{label}: {message}" if label else message, resp.status_code)
            error.label = label  # type: ignore[attr-defined]
            raise error
        return data

    # --- инструменты ---

    async def _load_contracts(self, force: bool = False) -> dict[str, dict[str, Any]]:
        if self._contracts and not force and time.time() - self._contracts_at < CONTRACTS_TTL_SEC:
            return self._contracts
        data = await self._request("GET", "/futures/usdt/contracts")
        contracts = {}
        for item in data if isinstance(data, list) else []:
            name = item.get("name", "")
            if not name.endswith("_USDT") or item.get("in_delisting"):
                continue
            if item.get("status") not in (None, "trading"):
                continue
            contracts[from_gate(name)] = item
        self._contracts, self._contracts_at = contracts, time.time()
        return contracts

    async def load_markets(self, force: bool = False) -> dict[str, Market]:
        if self._markets and not force:
            return self._markets
        markets = {}
        for symbol, item in (await self._load_contracts(force)).items():
            market = _market(symbol, item)
            if market is not None:
                markets[symbol] = market
        self._markets = markets
        return markets

    async def _multiplier(self, symbol: str) -> Decimal:
        item = (await self._load_contracts()).get(symbol)
        if item is None:
            raise ExchangeError(self.name, f"unknown symbol {symbol}")
        return Decimal(item.get("quanto_multiplier") or "1")

    async def funding_intervals(self) -> dict[str, int]:
        return {
            symbol: max(1, int(item.get("funding_interval") or 28800) // 3600)
            for symbol, item in (await self._load_contracts()).items()
        }

    async def _funding_interval(self, symbol: str) -> int:
        return (await self.funding_intervals()).get(symbol, 8)

    def _next_funding_ms(self, item: dict[str, Any]) -> int:
        """Следующая выплата по списку контрактов; прошедшая — сдвигается на интервалы."""
        apply = int(item.get("funding_next_apply") or 0)
        interval = int(item.get("funding_interval") or 28800)
        now = time.time()
        while apply and apply < now:
            apply += interval
        return apply * 1000

    # --- котировки ---

    async def ticker(self, symbol: str) -> Ticker:
        data = await self._request("GET", "/futures/usdt/tickers", {"contract": to_gate(symbol)})
        if not data:
            raise ExchangeError(self.name, f"unknown symbol {symbol}")
        return Ticker(symbol=symbol, price=Decimal(data[0]["last"]))

    async def order_book(self, symbol: str, limit: int = 20) -> OrderBook:
        mult = await self._multiplier(symbol)
        data = await self._request(
            "GET", "/futures/usdt/order_book",
            {"contract": to_gate(symbol), "limit": min(max(limit, 1), 300)},
        )

        def levels(raw: Any) -> list[tuple[Decimal, Decimal]]:
            return [(Decimal(str(l["p"])), Decimal(str(l["s"])) * mult) for l in raw or []]

        return OrderBook(symbol=symbol, bids=levels(data.get("bids")), asks=levels(data.get("asks")))

    async def funding(self, symbol: str) -> Funding:
        data = await self._request("GET", "/futures/usdt/tickers", {"contract": to_gate(symbol)})
        if not data:
            raise ExchangeError(self.name, f"unknown symbol {symbol}")
        item = data[0]
        contract = (await self._load_contracts()).get(symbol, {})
        return Funding(
            symbol=symbol,
            rate=Decimal(item.get("funding_rate") or "0"),
            interval_hours=max(1, int(contract.get("funding_interval") or 28800) // 3600),
            next_funding_time=self._next_funding_ms(contract),
            mark_price=Decimal(item.get("mark_price") or "0"),
            index_price=Decimal(item.get("index_price") or "0"),
        )

    async def bulk_tickers(self) -> dict[str, dict[str, Any]]:
        contracts, data = await asyncio.gather(
            self._load_contracts(), self._request("GET", "/futures/usdt/tickers")
        )
        out: dict[str, dict[str, Any]] = {}
        for item in data if isinstance(data, list) else []:
            symbol = from_gate(item.get("contract", ""))
            contract = contracts.get(symbol)
            if contract is None:
                continue
            out[symbol] = {
                "symbol": symbol,
                "lastPrice": item.get("last"),
                "quoteVolume": item.get("volume_24h_quote"),
                "priceChangePercent": item.get("change_percentage"),
                "bidPrice": item.get("highest_bid"),
                "askPrice": item.get("lowest_ask"),
                "lastFundingRate": item.get("funding_rate"),
                "nextFundingTime": self._next_funding_ms(contract),
                "markPrice": item.get("mark_price"),
                "indexPrice": item.get("index_price"),
                "fundingIntervalHours": max(1, int(contract.get("funding_interval") or 28800) // 3600),
            }
        return out

    async def book_tickers(self) -> list[dict[str, Any]]:
        return [
            {"symbol": s, "bidPrice": i["bidPrice"], "askPrice": i["askPrice"]}
            for s, i in (await self.bulk_tickers()).items()
        ]

    async def closes_15m(self, symbol: str, since_ts: int) -> list[tuple[int, float]]:
        # До 2000 свечей за запрос; окно задаётся парой from/to
        out: dict[int, float] = {}
        now = int(time.time())
        start = since_ts
        while start < now:
            to = min(start + 1999 * 900, now)
            data = await self._request(
                "GET", "/futures/usdt/candlesticks",
                {"contract": to_gate(symbol), "interval": "15m", "from": start, "to": to},
            )
            for k in data if isinstance(data, list) else []:
                try:
                    out[int(k["t"])] = float(k["c"])
                except (KeyError, TypeError, ValueError):
                    continue
            start = to + 900
            if start < now:
                await asyncio.sleep(HISTORY_PAUSE_SEC)
        return sorted(out.items())

    async def funding_history(self, symbol: str, since_ms: int) -> list[tuple[int, float]]:
        rows: list[tuple[int, float]] = []
        since = since_ms // 1000
        # Без `to` Gate отдаёт только 30 дней после `from`, а не всё до сейчас
        to = int(time.time())
        while True:
            data = await self._request(
                "GET", "/futures/usdt/funding_rate",
                {"contract": to_gate(symbol), "limit": HISTORY_PAGE, "from": since, "to": to},
            )
            batch = []
            for item in data if isinstance(data, list) else []:
                try:
                    batch.append((int(item["t"]) * 1000, float(item["r"])))
                except (KeyError, TypeError, ValueError):
                    continue
            rows.extend(r for r in batch if r[0] >= since_ms)
            if len(batch) < HISTORY_PAGE:
                break
            oldest = min(r[0] for r in batch) // 1000
            if oldest <= since:
                break
            to = oldest - 1
            await asyncio.sleep(HISTORY_PAUSE_SEC)
        return sorted(set(rows))


    # --- счёт ---

    async def balance(self) -> dict[str, Decimal]:
        data = await self._request("GET", "/futures/usdt/accounts", signed=True)
        return {"USDT": dec(data.get("available"))}

    async def account_summary(self) -> AccountSummary:
        # total — кошелёк без нереализованного PnL. Занятую маржу Gate отдаёт
        # по-разному для изолированных и кросс-позиций, поэтому она считается
        # как капитал минус свободное
        data = await self._request("GET", "/futures/usdt/accounts", signed=True)
        return AccountSummary(
            exchange=self.name,
            wallet=dec(data.get("total")),
            unrealized=dec(data.get("unrealised_pnl")),
            available=dec(data.get("available")),
            maintenance_margin=dec(data.get("maintenance_margin")),
        )

    async def fees(self, symbol: str) -> Fees:
        """Ставки по контракту из /futures/usdt/fee.

        /wallet/fee требует у ключа права на кошелёк, а торговому ключу оно
        ни к чему: 21.09.2026 боевой ключ получил 403, и расчёты шли по
        запасной ставке taker 0.04% вместо настоящих 0.048%. Фьючерсный
        эндпоинт отдаёт ставки по каждому контракту с одним правом на фьючерсы.
        """
        if self._fees is None or time.time() - self._fees_at > FEES_TTL_SEC:
            try:
                data = await self._request("GET", "/futures/usdt/fee", signed=True)
                self._fees = {
                    from_gate(contract): (dec(item["maker_fee"]), dec(item["taker_fee"]))
                    for contract, item in (data or {}).items()
                    if item.get("maker_fee") and item.get("taker_fee")
                }
                self._fees_at = time.time()
            except (ExchangeError, KeyError, TypeError, AttributeError):
                # Не спрашиваем на каждом расчёте: расчёт идёт по запасной ставке
                self._fees, self._fees_at = {}, time.time()
        rates = (self._fees or {}).get(symbol)
        if rates is None:
            maker, taker = DEFAULT_FEES
            return Fees(symbol=symbol, maker=maker, taker=taker, estimated=True)
        return Fees(symbol=symbol, maker=rates[0], taker=rates[1])

    async def positions(self, symbol: str | None = None) -> list[Position]:
        if symbol:
            try:
                items = [await self._request("GET", f"/futures/usdt/positions/{to_gate(symbol)}", signed=True)]
            except ExchangeError as exc:
                if getattr(exc, "label", None) == "POSITION_NOT_FOUND":
                    return []
                raise
        else:
            items = await self._request("GET", "/futures/usdt/positions", {"holding": "true"}, signed=True)
        out = []
        for p in items or []:
            size = int(p.get("size") or 0)
            if size == 0:
                continue
            symbol_name = from_gate(p.get("contract", ""))
            mult = await self._multiplier(symbol_name)
            out.append(Position(
                exchange=self.name,
                symbol=symbol_name,
                qty=Decimal(size) * mult,
                entry_price=dec(p.get("entry_price")),
                mark_price=dec(p.get("mark_price")),
                unrealized_pnl=dec(p.get("unrealised_pnl")),
                # У Gate плечо 0 — это кросс-маржа, само плечо тогда в
                # cross_leverage_limit
                leverage=dec(p.get("leverage")) or dec(p.get("cross_leverage_limit")),
                raw={**p, "liquidationPrice": p.get("liq_price")},
                margin_mode="cross" if dec(p.get("leverage")) == 0 else "isolated",
            ))
        return out

    async def set_leverage(self, symbol: str, leverage: int, cross: bool = True) -> None:
        # Положительное leverage у Gate включает изолированную маржу: так
        # 02.10.2026 ногу UAI на 12 USDT ликвидировало проливом на 33 %, хотя на
        # счёте лежало 80 свободных. Кросс — leverage=0 и плечо в cross_leverage_limit
        params = {"leverage": "0", "cross_leverage_limit": str(leverage)} if cross else {"leverage": str(leverage)}
        await self._request(
            "POST", f"/futures/usdt/positions/{to_gate(symbol)}/leverage", params, signed=True
        )

    async def place_close_trigger(
        self, symbol: str, position_side: str, kind: str, trigger_price: Decimal
    ) -> CloseTrigger:
        price = (await self.market(symbol)).round_price(trigger_price)
        # Правило 1 — сработать при цене ≥ триггера, 2 — при ≤. Стоп лонга и
        # тейк шорта ждут падения, остальные — роста
        falls = (position_side == "LONG") == (kind == "sl")
        data = await self._request(
            "POST", "/futures/usdt/price_orders", signed=True,
            body={
                # size=0 и close=true — закрыть позицию целиком, по рынку (price=0, ioc)
                "initial": {"contract": to_gate(symbol), "size": 0, "price": "0", "tif": "ioc", "close": True},
                "trigger": {"strategy_type": 0, "price_type": 1, "price": format(price, "f"), "rule": 2 if falls else 1},
                "order_type": "close-long-position" if position_side == "LONG" else "close-short-position",
            },
        )
        return CloseTrigger(self.name, symbol, str(data["id"]), kind, position_side, price)

    async def close_triggers(self, symbol: str) -> list[CloseTrigger]:
        data = await self._request(
            "GET", "/futures/usdt/price_orders", {"status": "open", "contract": to_gate(symbol)}, signed=True
        )
        out = []
        for o in data or []:
            order_type = o.get("order_type") or ""
            if order_type not in ("close-long-position", "close-short-position"):
                continue
            side = "LONG" if order_type == "close-long-position" else "SHORT"
            falls = (o.get("trigger") or {}).get("rule") == 2
            out.append(CloseTrigger(
                self.name, symbol, str(o["id"]),
                "sl" if falls == (side == "LONG") else "tp",
                side, dec((o.get("trigger") or {}).get("price")),
            ))
        return out

    async def cancel_close_trigger(self, symbol: str, trigger_id: str) -> None:
        await self._request("DELETE", f"/futures/usdt/price_orders/{trigger_id}", signed=True)

    async def user_trades(self, symbol: str, start_ms: int, end_ms: int) -> list[UserTrade]:
        mult = await self._multiplier(symbol)
        out: list[UserTrade] = []
        offset = 0
        while True:
            rows = await self._request(
                "GET", "/futures/usdt/my_trades_timerange",
                {"contract": to_gate(symbol), "from": start_ms // 1000, "to": end_ms // 1000 + 1,
                 "limit": 1000, "offset": offset},
                signed=True,
            )
            for r in rows or []:
                # text сделки: «liq-…» — ликвидация, «ao-…» — сработавший условный ордер
                text = str(r.get("text") or "")
                kind = "liq" if text.startswith("liq") else "trigger" if text.startswith("ao-") else ""
                out.append(UserTrade(self.name, symbol, int(float(r["create_time"]) * 1000),
                                     Decimal(int(r["size"])) * mult, dec(r.get("price")), kind))
            if not rows or len(rows) < 1000:
                break
            offset += len(rows)
        out.sort(key=lambda t: t.time)
        return out

    async def set_margin_mode(self, symbol: str, cross: bool) -> None:
        held = await self.positions(symbol)
        if not held:
            return   # позиции нет — режим выставит set_leverage
        if held[0].margin_mode == ("cross" if cross else "isolated"):
            return
        await self._request(
            "POST", "/futures/usdt/positions/cross_mode", signed=True,
            body={"mode": "CROSS" if cross else "ISOLATED", "contract": to_gate(symbol)},
        )

    async def income(self, symbol: str | None = None, income_type: str | None = None,
                     start_time: int | None = None, limit: int = 100) -> list[Income]:
        kinds = [k for k, v in INCOME_TYPES.items() if income_type is None or v == income_type]
        out: list[Income] = []
        for kind in kinds:
            data = await self._request(
                "GET", "/futures/usdt/account_book",
                {"contract": to_gate(symbol) if symbol else None, "type": kind,
                 "from": start_time // 1000 if start_time else None, "limit": min(limit, 1000)},
                signed=True,
            )
            for row in data or []:
                out.append(Income(
                    exchange=self.name,
                    symbol=from_gate(row.get("contract", "")),
                    income_type=INCOME_TYPES[kind],
                    amount=dec(row.get("change")),
                    asset="USDT",
                    time=int(float(row.get("time") or 0) * 1000),
                ))
        return sorted(out, key=lambda i: i.time)[:limit]

    # --- ордера ---

    async def place_order(self, symbol: str, side: Side, qty: Decimal, type: OrderType = "LIMIT",
                          price: Decimal | None = None, time_in_force: TimeInForce = "GTC",
                          reduce_only: bool = False, client_order_id: str | None = None,
                          stop_price: Decimal | None = None) -> Order:
        if type not in ("LIMIT", "MARKET"):
            raise ExchangeError(self.name, f"тип ордера {type} не поддерживается")
        mult = await self._multiplier(symbol)
        contracts = qty / mult
        if contracts != contracts.to_integral_value() or contracts <= 0:
            raise ExchangeError(self.name, f"объём {qty} не кратен контракту {mult}")
        body: dict[str, Any] = {
            "contract": to_gate(symbol),
            "size": int(contracts) if side == "BUY" else -int(contracts),
            "price": "0" if type == "MARKET" else format(price, "f"),
            "tif": "ioc" if type == "MARKET" else TIF.get(time_in_force, "gtc"),
        }
        if reduce_only:
            body["reduce_only"] = True
        if client_order_id:
            body["text"] = TEXT_PREFIX + client_order_id
        data = await self._request("POST", "/futures/usdt/orders", signed=True, body=body)
        return await self._to_order(data)

    async def get_order(self, symbol: str, order_id: str) -> Order:
        return await self._to_order(await self._request("GET", f"/futures/usdt/orders/{order_id}", signed=True))

    async def find_order(self, symbol: str, client_order_id: str) -> Order | None:
        try:
            data = await self._request(
                "GET", f"/futures/usdt/orders/{TEXT_PREFIX}{client_order_id}", signed=True
            )
        except ExchangeError as exc:
            if getattr(exc, "label", None) == "ORDER_NOT_FOUND" or exc.code == 404:
                return None
            raise
        return await self._to_order(data)

    async def open_orders(self, symbol: str | None = None) -> list[Order]:
        data = await self._request(
            "GET", "/futures/usdt/orders",
            {"contract": to_gate(symbol) if symbol else None, "status": "open"},
            signed=True,
        )
        return [await self._to_order(o) for o in data or []]

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        await self._request("DELETE", f"/futures/usdt/orders/{order_id}", signed=True)

    async def cancel_all(self, symbol: str) -> None:
        await self._request("DELETE", "/futures/usdt/orders", {"contract": to_gate(symbol)}, signed=True)

    async def _to_order(self, o: dict[str, Any]) -> Order:
        symbol = from_gate(o.get("contract", ""))
        mult = await self._multiplier(symbol)
        size = int(o.get("size") or 0)
        left = int(o.get("left") or 0)
        filled = abs(size) - abs(left)
        if o.get("status") == "open":
            status = "PARTIALLY_FILLED" if filled else "NEW"
        else:
            finish = o.get("finish_as")
            status = "FILLED" if finish == "filled" else "EXPIRED" if finish == "ioc" else "CANCELED"
        price = dec(o.get("price"))
        text = o.get("text") or ""
        return Order(
            exchange=self.name,
            symbol=symbol,
            order_id=str(o.get("id", "")),
            client_order_id=text[len(TEXT_PREFIX):] if text.startswith(TEXT_PREFIX) else "",
            side="BUY" if size > 0 else "SELL",
            type="MARKET" if price == 0 and o.get("tif") == "ioc" else "LIMIT",
            status=status,
            price=price,
            qty=Decimal(abs(size)) * mult,
            filled_qty=Decimal(filled) * mult,
            avg_price=dec(o.get("fill_price")),
            raw=o,
        )


def _market(symbol: str, item: dict[str, Any]) -> Market | None:
    try:
        mult = Decimal(item.get("quanto_multiplier") or "1")
        tick = Decimal(item["order_price_round"])
        return Market(
            symbol=symbol,
            base=symbol[:-4],
            quote="USDT",
            tick_size=tick,
            # Объём кратен контракту — шаг в монетах равен множителю
            step_size=mult,
            min_qty=Decimal(item.get("order_size_min") or 1) * mult,
            max_qty=Decimal(item.get("order_size_max") or 0) * mult,
            min_notional=Decimal(0),
            price_precision=decimals(tick),
            qty_precision=decimals(mult),
        )
    except (KeyError, ArithmeticError, ValueError):
        return None
