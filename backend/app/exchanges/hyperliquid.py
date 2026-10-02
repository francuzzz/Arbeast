"""Hyperliquid, бессрочные контракты (основной DEX, маржа в USDC).

Что отличается от диалекта Binance (проверено 24.09.2026 на боевой сети):

* Всё — через два адреса: публичные и счётные данные `POST /info` с телом
  `{"type": ...}`, торговля `POST /exchange` с подписанным действием. Ключей
  API в привычном смысле нет: счёт — адрес кошелька, а подписывает API-кошелёк
  (agent wallet), которому счёт выдал право торговать. Выводить средства
  агент не может.
* Монеты называются `BTC`, `ETH`; у мелких — `kPEPE`, `kSHIB`: это тысяча
  монет в одной, как `1000PEPEUSDT` у Binance. Наружу отдаём `BTCUSDT` и
  `1000PEPEUSDT`. Номер актива для ордеров — позиция монеты в `meta.universe`,
  включая делистинговые, поэтому список не фильтруется до нумерации.
* Маржа и расчёты — в USDC. У нас они считаются как USDT, один к одному:
  разница курсов стейблов — сотые доли процента, а связки сравнивают цены
  одной монеты, а не стейблы.
* Фандинг начисляется каждый час; в `metaAndAssetCtxs` — часовая ставка.
* `metaAndAssetCtxs` одним запросом отдаёт по всем монетам фандинг, марк,
  оракул, оборот и `impactPxs` — цены входа на небольшой объём. Отдельных
  лучших цен по всем монетам нет, поэтому сканер берёт `impactPxs`, а точный
  стакан — `l2Book` по монете.

Торговля:

* Действие подписывается так же, как в официальном SDK: msgpack действия,
  nonce (8 байт), флаг хранилища → keccak → EIP-712 «phantom agent» с
  доменом Exchange/1337. Тесты сверяют подписи с векторами, снятыми с SDK.
* Цена ордера — не больше 5 значащих цифр и не больше `6 − szDecimals` знаков
  после запятой, целые — всегда можно. Иначе ордер отклоняется.
* Рыночного ордера нет: это IOC по лучшей цене стакана ±5%, как в SDK. IOC
  без исполнения биржа возвращает ошибкой — здесь это обычный EXPIRED с
  нулевым исполнением, как у остальных бирж.
* Свой id ордера — `cloid`, 16 байт. Берём первые 16 байт sha256 нашего
  `as-…`: по нему ордер находится после потерянного ответа.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import deque
from dataclasses import replace
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

import msgpack
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

from .base import (
    AccountSummary,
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
from .rest import RestAdapter, dec

MAINNET = "https://api.hyperliquid.xyz"
TESTNET = "https://api.hyperliquid-testnet.xyz"

# Базовый уровень комиссий Hyperliquid: пока адрес счёта неизвестен, считаем по нему
BASE_FEES = (Decimal("0.00015"), Decimal("0.00045"))
FEES_TTL_SEC = 3600.0
META_TTL_SEC = 600.0
# Контексты монет (фандинг, марк) — один запрос на 70 КБ и 20 единиц веса;
# сканер, анализатор и котировки спрашивают их постоянно
CTX_TTL_SEC = 5.0

# Вес запросов. Hyperliquid даёт 1200 в минуту на IP и заголовка с
# израсходованным весом не присылает — общий предохранитель узнавал о
# превышении только по 429 и ставил на паузу все запросы, включая ордера
# (24.09.2026: догрузка свечей и истории фандинга вместе с анализатором
# вышла за лимит). Поэтому вес считается здесь, по правилам биржи.
WEIGHT_WINDOW_SEC = 60.0
# Фоновая история не тратит больше этого в минуту, остальное — больше;
# до 1200 остаётся запас
BACKGROUND_WEIGHT_PER_MIN = 600
FOREGROUND_WEIGHT_PER_MIN = 1000
LIGHT_TYPES = frozenset({"l2Book", "allMids", "clearinghouseState", "orderStatus", "spotClearinghouseState",
                         "exchangeStatus"})
BACKGROUND_TYPES = frozenset({"candleSnapshot", "fundingHistory", "userFunding", "userFillsByTime",
                              "userNonFundingLedgerUpdates"})
# Сверх базового веса: +1 за столько строк ответа
PER_ITEM = {"candleSnapshot": 60, "fundingHistory": 20, "userFunding": 20, "userFillsByTime": 20,
            "userFills": 20, "userNonFundingLedgerUpdates": 20}
# Рыночный ордер — IOC на столько дальше лучшей цены, как в SDK
MARKET_SLIPPAGE = Decimal("0.05")
# Минимальный номинал ордера на Hyperliquid
MIN_NOTIONAL = Decimal(10)
MAX_PRICE_DECIMALS = 6
SIG_FIGS = 5
HISTORY_PAGE_PAUSE_SEC = 0.3
FUNDING_PAGE = 500
FILLS_PAGE = 2000
CANDLES_PAGE = 5000
# Ответ биржи на IOC, который не нашёл встречных заявок
NO_MATCH = "could not immediately match"

TIF = {"GTC": "Gtc", "IOC": "Ioc", "GTX": "Alo", "FOK": "Ioc"}

EIP712_DOMAIN = {
    "chainId": 1337,
    "name": "Exchange",
    "verifyingContract": "0x0000000000000000000000000000000000000000",
    "version": "1",
}
EIP712_TYPES = {
    "Agent": [{"name": "source", "type": "string"}, {"name": "connectionId", "type": "bytes32"}],
    "EIP712Domain": [
        {"name": "name", "type": "string"},
        {"name": "version", "type": "string"},
        {"name": "chainId", "type": "uint256"},
        {"name": "verifyingContract", "type": "address"},
    ],
}


def symbol_for(coin: str) -> str:
    """BTC → BTCUSDT, kPEPE → 1000PEPEUSDT."""
    if len(coin) > 1 and coin[0] == "k" and coin[1:].isupper():
        return f"1000{coin[1:]}USDT"
    return f"{coin}USDT"


def action_hash(action: dict[str, Any], nonce: int, vault_address: str | None = None) -> bytes:
    data = msgpack.packb(action)
    data += nonce.to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01" + bytes.fromhex(vault_address.removeprefix("0x"))
    return keccak(data)


def sign_action(private_key: str, action: dict[str, Any], nonce: int, mainnet: bool) -> dict[str, Any]:
    """Подпись действия L1 — так же, как `sign_l1_action` в официальном SDK."""
    phantom = {"source": "a" if mainnet else "b", "connectionId": action_hash(action, nonce)}
    message = encode_typed_data(full_message={
        "domain": EIP712_DOMAIN, "types": EIP712_TYPES, "primaryType": "Agent", "message": phantom,
    })
    signed = Account.sign_message(message, private_key)
    # Как to_hex в SDK: без ведущих нулей
    return {"r": hex(signed.r), "s": hex(signed.s), "v": signed.v}


def wire(value: Decimal) -> str:
    """Число для действия: без хвостовых нулей и экспоненты, как float_to_wire в SDK."""
    text = f"{value.normalize():f}"
    return "0" if text in ("-0", "") else text


def order_price(price: Decimal, sz_decimals: int, side: Side) -> Decimal:
    """Цена, которую примет биржа: 5 значащих цифр и не больше 6 − szDecimals
    знаков. Округляем в сторону исполнения — покупку вверх, продажу вниз."""
    if price <= 0:
        raise ExchangeError("hyperliquid", f"цена {price} должна быть больше нуля")
    rounding = ROUND_UP if side == "BUY" else ROUND_DOWN
    if price >= Decimal(10) ** SIG_FIGS:
        # Целые цены биржа принимает при любом числе значащих цифр
        return price.quantize(Decimal(1), rounding=rounding)
    step = Decimal(10) ** (price.adjusted() - SIG_FIGS + 1)
    finest = Decimal(10) ** -(MAX_PRICE_DECIMALS - sz_decimals)
    return price.quantize(max(step, finest), rounding=rounding)


def cloid_for(client_order_id: str) -> str:
    return "0x" + hashlib.sha256(client_order_id.encode()).hexdigest()[:32]


class HyperliquidFutures(RestAdapter):
    name = "hyperliquid"

    def __init__(self, testnet: bool = True, timeout: float = 15.0, address: str = "", private_key: str = "") -> None:
        super().__init__(testnet, timeout, TESTNET if testnet else MAINNET, address, private_key)
        self._address = address.lower()
        self._meta: list[dict[str, Any]] = []
        self._meta_at = 0.0
        self._ctx: tuple[float, list[dict[str, Any]]] | None = None
        self._fees: tuple[float, Fees] | None = None
        self._last_nonce = 0
        self._nonce_lock = asyncio.Lock()
        # (время, вес) запросов за последнюю минуту
        self._spent: deque[tuple[float, int]] = deque()

    # --- транспорт ---

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        try:
            resp = await self._send(
                "POST", path, content=json.dumps(body, separators=(",", ":")).encode(),
                headers={"Content-Type": "application/json"},
            )
        except OutcomeUnknown as exc:
            # Чтение у Hyperliquid — тоже POST, и общий транспорт считает его
            # таймаут «ордер мог встать». Для /info это неправда: исполнитель
            # запустил бы сверку из-за медленного чтения стакана
            if path == "/info":
                raise ExchangeError(self.name, str(exc).split(" — ")[0]) from exc
            raise
        try:
            data = resp.json() if resp.content else None
        except ValueError:
            data = None
        if resp.status_code >= 400:
            message = (data if isinstance(data, str) else None) or resp.text[:200] or str(resp.status_code)
            if path == "/exchange" and resp.status_code >= 500:
                raise OutcomeUnknown(self.name, f"{message} — запрос мог исполниться")
            raise ExchangeError(self.name, message, resp.status_code)
        return data

    def weight_last_min(self) -> int:
        now = time.monotonic()
        while self._spent and now - self._spent[0][0] > WEIGHT_WINDOW_SEC:
            self._spent.popleft()
        return sum(w for _, w in self._spent)

    async def _reserve(self, weight: int, background: bool) -> None:
        """Дождаться, пока запрос влезет в бюджет веса за минуту."""
        limit = BACKGROUND_WEIGHT_PER_MIN if background else FOREGROUND_WEIGHT_PER_MIN
        while True:
            used = self.weight_last_min()
            if used + weight <= limit or not self._spent:
                self._spent.append((time.monotonic(), weight))
                return
            # Ждём, пока из окна выйдет самый старый запрос
            wait = WEIGHT_WINDOW_SEC - (time.monotonic() - self._spent[0][0])
            await asyncio.sleep(max(0.2, min(wait, 5.0)))

    async def _info(self, body: dict[str, Any]) -> Any:
        kind = body.get("type", "")
        await self._reserve(2 if kind in LIGHT_TYPES else 20, background=kind in BACKGROUND_TYPES)
        data = await self._post("/info", body)
        per_item = PER_ITEM.get(kind)
        if per_item and isinstance(data, list) and len(data) >= per_item:
            # Доплата за строки ответа — её тоже считает биржа
            self._spent.append((time.monotonic(), len(data) // per_item))
        return data

    async def _nonce(self) -> int:
        """Nonce строго растёт: два ордера в одну миллисекунду иначе совпали бы."""
        async with self._nonce_lock:
            self._last_nonce = max(int(time.time() * 1000), self._last_nonce + 1)
            return self._last_nonce

    async def _exchange(self, action: dict[str, Any]) -> Any:
        self._need_keys()
        nonce = await self._nonce()
        body = {
            "action": action,
            "nonce": nonce,
            "signature": sign_action(self._secret, action, nonce, mainnet=not self._testnet),
            "vaultAddress": None,
            "expiresAfter": None,
        }
        data = await self._post("/exchange", body)
        if not isinstance(data, dict) or data.get("status") != "ok":
            message = data.get("response") if isinstance(data, dict) else data
            raise ExchangeError(self.name, str(message))
        return data.get("response", {}).get("data", {})

    @property
    def has_credentials(self) -> bool:
        return bool(self._address and self._secret)

    # --- инструменты ---

    async def _universe(self, force: bool = False) -> list[dict[str, Any]]:
        if self._meta and not force and time.time() - self._meta_at < META_TTL_SEC:
            return self._meta
        await self._contexts(force=True)
        return self._meta

    async def _contexts(self, force: bool = False) -> list[dict[str, Any]]:
        """Контексты монет в порядке universe: фандинг, марк, оракул, оборот."""
        if not force and self._ctx and time.time() - self._ctx[0] < CTX_TTL_SEC:
            return self._ctx[1]
        meta, ctxs = await self._info({"type": "metaAndAssetCtxs"})
        self._meta, self._meta_at = list(meta.get("universe", [])), time.time()
        self._ctx = (time.time(), list(ctxs))
        return self._ctx[1]

    async def _coin(self, symbol: str) -> tuple[int, dict[str, Any]]:
        """Номер актива и описание монеты по нашему имени."""
        for index, item in enumerate(await self._universe()):
            if symbol_for(item["name"]) == symbol and not item.get("isDelisted"):
                return index, item
        raise ExchangeError(self.name, f"unknown symbol {symbol}")

    async def load_markets(self, force: bool = False) -> dict[str, Market]:
        if self._markets and not force:
            return self._markets
        markets = {}
        for item in await self._universe(force):
            if item.get("isDelisted"):
                continue
            symbol = symbol_for(item["name"])
            sz = int(item.get("szDecimals") or 0)
            step = Decimal(10) ** -sz
            tick = Decimal(10) ** -(MAX_PRICE_DECIMALS - sz)
            markets[symbol] = Market(
                symbol=symbol,
                base=item["name"],
                quote="USDT",
                tick_size=tick,
                step_size=step,
                min_qty=step,
                max_qty=Decimal(0),
                min_notional=MIN_NOTIONAL,
                price_precision=MAX_PRICE_DECIMALS - sz,
                qty_precision=sz,
            )
        self._markets = markets
        return markets

    async def funding_intervals(self) -> dict[str, int]:
        return {symbol_for(i["name"]): 1 for i in await self._universe() if not i.get("isDelisted")}

    async def funding_interval(self, symbol: str) -> int:
        return 1

    @staticmethod
    def _next_hour_ms() -> int:
        return (int(time.time()) // 3600 + 1) * 3600 * 1000

    # --- котировки ---

    async def ticker(self, symbol: str) -> Ticker:
        _, item = await self._coin(symbol)
        mids = await self._info({"type": "allMids"})
        if item["name"] not in mids:
            raise ExchangeError(self.name, f"unknown symbol {symbol}")
        return Ticker(symbol=symbol, price=Decimal(mids[item["name"]]))

    async def order_book(self, symbol: str, limit: int = 20) -> OrderBook:
        _, item = await self._coin(symbol)
        data = await self._info({"type": "l2Book", "coin": item["name"]})
        bids, asks = (data or {}).get("levels", [[], []])

        def levels(raw: list[dict[str, Any]]) -> list[tuple[Decimal, Decimal]]:
            return [(Decimal(l["px"]), Decimal(l["sz"])) for l in raw[:limit]]

        return OrderBook(symbol=symbol, bids=levels(bids), asks=levels(asks))

    async def funding(self, symbol: str) -> Funding:
        index, _ = await self._coin(symbol)
        ctx = (await self._contexts())[index]
        return Funding(
            symbol=symbol,
            rate=dec(ctx.get("funding")),
            interval_hours=1,
            next_funding_time=self._next_hour_ms(),
            mark_price=dec(ctx.get("markPx")),
            index_price=dec(ctx.get("oraclePx")),
        )

    async def bulk_tickers(self) -> dict[str, dict[str, Any]]:
        ctxs = await self._contexts()
        out: dict[str, dict[str, Any]] = {}
        for item, ctx in zip(self._meta, ctxs):
            if item.get("isDelisted"):
                continue
            symbol = symbol_for(item["name"])
            impact = ctx.get("impactPxs") or [None, None]
            mark, prev = dec(ctx.get("markPx")), dec(ctx.get("prevDayPx"))
            out[symbol] = {
                "symbol": symbol,
                "lastPrice": ctx.get("midPx") or ctx.get("markPx"),
                "quoteVolume": ctx.get("dayNtlVlm"),
                "priceChangePercent": str((mark / prev - 1) * 100) if prev > 0 else "0",
                # Лучших цен по всем монетам нет — берём цены входа на малый объём
                "bidPrice": impact[0],
                "askPrice": impact[1],
                "lastFundingRate": ctx.get("funding"),
                "nextFundingTime": self._next_hour_ms(),
                "markPrice": ctx.get("markPx"),
                "indexPrice": ctx.get("oraclePx"),
                "fundingIntervalHours": 1,
                "openInterest": ctx.get("openInterest"),
            }
        return out

    async def book_tickers(self) -> list[dict[str, Any]]:
        return [
            {"symbol": s, "bidPrice": i["bidPrice"], "askPrice": i["askPrice"]}
            for s, i in (await self.bulk_tickers()).items()
            if i["bidPrice"] and i["askPrice"]
        ]

    async def closes_15m(self, symbol: str, since_ts: int) -> list[tuple[int, float]]:
        _, item = await self._coin(symbol)
        out: dict[int, float] = {}
        start = since_ts * 1000
        now = int(time.time() * 1000)
        while start < now:
            rows = await self._info({
                "type": "candleSnapshot",
                "req": {"coin": item["name"], "interval": "15m", "startTime": start, "endTime": now},
            })
            for k in rows or []:
                try:
                    out[int(k["t"]) // 1000] = float(k["c"])
                except (KeyError, TypeError, ValueError):
                    continue
            if not rows or len(rows) < CANDLES_PAGE:
                break
            start = int(rows[-1]["t"]) + 1
            await asyncio.sleep(HISTORY_PAGE_PAUSE_SEC)
        return sorted(out.items())

    async def funding_history(self, symbol: str, since_ms: int) -> list[tuple[int, float]]:
        _, item = await self._coin(symbol)
        rows: dict[int, float] = {}
        start = since_ms
        while True:
            batch = await self._info({"type": "fundingHistory", "coin": item["name"], "startTime": start})
            for r in batch or []:
                try:
                    rows[int(r["time"])] = float(r["fundingRate"])
                except (KeyError, TypeError, ValueError):
                    continue
            if not batch or len(batch) < FUNDING_PAGE:
                break
            start = int(batch[-1]["time"]) + 1
            await asyncio.sleep(HISTORY_PAGE_PAUSE_SEC)
        return sorted(rows.items())

    # --- счёт ---

    async def _state(self) -> dict[str, Any]:
        if not self._address:
            raise ExchangeError(self.name, "нет адреса счёта Hyperliquid")
        return await self._info({"type": "clearinghouseState", "user": self._address}) or {}

    async def balance(self) -> dict[str, Decimal]:
        return {"USDT": dec((await self._state()).get("withdrawable"))}

    async def account_summary(self) -> AccountSummary:
        state = await self._state()
        summary = state.get("marginSummary") or {}
        unrealized = sum(
            (dec(p.get("position", {}).get("unrealizedPnl")) for p in state.get("assetPositions", [])),
            Decimal(0),
        )
        equity = dec(summary.get("accountValue"))
        return AccountSummary(
            exchange=self.name,
            wallet=equity - unrealized,
            unrealized=unrealized,
            available=dec(state.get("withdrawable")),
            initial_margin=dec(summary.get("totalMarginUsed")),
            maintenance_margin=dec(state.get("crossMaintenanceMarginUsed")),
        )

    async def fees(self, symbol: str) -> Fees:
        if self._fees and time.time() - self._fees[0] < FEES_TTL_SEC:
            cached = self._fees[1]
            return Fees(symbol=symbol, maker=cached.maker, taker=cached.taker, estimated=cached.estimated)
        maker, taker = BASE_FEES
        estimated = True
        if self._address:
            try:
                data = await self._info({"type": "userFees", "user": self._address})
                maker, taker = dec(data["userAddRate"]), dec(data["userCrossRate"])
                estimated = False
            except (ExchangeError, KeyError, TypeError):
                pass
        self._fees = (time.time(), Fees(symbol="*", maker=maker, taker=taker, estimated=estimated))
        return Fees(symbol=symbol, maker=maker, taker=taker, estimated=estimated)

    async def positions(self, symbol: str | None = None) -> list[Position]:
        out = []
        for wrapper in (await self._state()).get("assetPositions", []):
            p = wrapper.get("position", {})
            qty = dec(p.get("szi"))
            if qty == 0:
                continue
            name = symbol_for(p.get("coin", ""))
            if symbol and name != symbol:
                continue
            value = dec(p.get("positionValue"))
            leverage = p.get("leverage") or {}
            out.append(Position(
                exchange=self.name,
                symbol=name,
                qty=qty,
                entry_price=dec(p.get("entryPx")),
                mark_price=value / abs(qty) if qty else Decimal(0),
                unrealized_pnl=dec(p.get("unrealizedPnl")),
                leverage=dec(leverage.get("value")),
                # Поля под имена Binance: их читает панель позиций
                raw={**p, "liquidationPrice": p.get("liquidationPx"), "marginType": leverage.get("type")},
                margin_mode=leverage.get("type"),
            ))
        return out

    async def set_leverage(self, symbol: str, leverage: int, cross: bool = True) -> None:
        index, item = await self._coin(symbol)
        await self._exchange({
            "type": "updateLeverage",
            "asset": index,
            "isCross": cross and not item.get("onlyIsolated", False),
            "leverage": leverage,
        })

    async def set_margin_mode(self, symbol: str, cross: bool) -> None:
        # Режим у Hyperliquid ставится вместе с плечом — берём текущее плечо позиции
        held = await self.positions(symbol)
        leverage = int(held[0].leverage) if held and held[0].leverage else 3
        await self.set_leverage(symbol, leverage, cross)

    async def income(self, symbol: str | None = None, income_type: str | None = None,
                     start_time: int | None = None, limit: int = 100) -> list[Income]:
        """Начисления в словаре Binance: фандинг, закрытый PnL, комиссии, переводы.

        У Hyperliquid это три разных запроса: фандинг — userFunding, PnL и
        комиссии — сделки (userFillsByTime), переводы — userNonFundingLedgerUpdates.
        """
        if not self._address:
            raise ExchangeError(self.name, "нет адреса счёта Hyperliquid")
        start = start_time or int(time.time() * 1000) - 7 * 86_400_000
        coin = None
        if symbol:
            coin = (await self._coin(symbol))[1]["name"]
        want = {income_type} if income_type else {"FUNDING_FEE", "REALIZED_PNL", "COMMISSION", "TRANSFER"}
        out: list[Income] = []

        def add(kind: str, name: str, amount: Decimal, ts: int) -> None:
            if kind in want and (coin is None or name == coin) and amount != 0:
                # USDC считаем как USDT — см. описание модуля
                out.append(Income(self.name, symbol_for(name) if name else "", kind, amount, "USDT", ts))

        if "FUNDING_FEE" in want:
            for row in await self._paged("userFunding", start, FUNDING_PAGE):
                delta = row.get("delta", {})
                add("FUNDING_FEE", delta.get("coin", ""), dec(delta.get("usdc")), int(row["time"]))
        if want & {"REALIZED_PNL", "COMMISSION"}:
            for fill in await self._paged("userFillsByTime", start, FILLS_PAGE):
                ts = int(fill["time"])
                add("REALIZED_PNL", fill.get("coin", ""), dec(fill.get("closedPnl")), ts)
                add("COMMISSION", fill.get("coin", ""), -dec(fill.get("fee")), ts)
        if "TRANSFER" in want and coin is None:
            for row in await self._paged("userNonFundingLedgerUpdates", start, FILLS_PAGE):
                amount = self._transfer_amount(row.get("delta", {}))
                if amount is not None:
                    add("TRANSFER", "", amount, int(row["time"]))
        return sorted(out, key=lambda i: i.time)[:limit] if limit else sorted(out, key=lambda i: i.time)

    def _transfer_amount(self, delta: dict[str, Any]) -> Decimal | None:
        """Сколько перевод принёс на фьючерсный счёт: + пришло, − ушло."""
        kind = delta.get("type")
        usdc = dec(delta.get("usdc"))
        if kind == "deposit":
            return usdc
        if kind == "withdraw":
            return -usdc - dec(delta.get("fee"))
        if kind == "accountClassTransfer":
            return usdc if delta.get("toPerp") else -usdc
        if kind in ("internalTransfer", "subAccountTransfer"):
            incoming = str(delta.get("destination", "")).lower() == self._address
            return usdc if incoming else -usdc - dec(delta.get("fee"))
        return None

    async def _paged(self, kind: str, start: int, page: int) -> list[dict[str, Any]]:
        """Постраничная история от start: страница — до `page` строк по времени."""
        out: list[dict[str, Any]] = []
        cursor = start
        for _ in range(20):
            rows = await self._info({"type": kind, "user": self._address, "startTime": cursor})
            if not rows:
                break
            out.extend(rows)
            if len(rows) < page:
                break
            cursor = max(int(r["time"]) for r in rows) + 1
            await asyncio.sleep(HISTORY_PAGE_PAUSE_SEC)
        return out

    # --- ордера ---

    async def place_order(self, symbol: str, side: Side, qty: Decimal, type: OrderType = "LIMIT",
                          price: Decimal | None = None, time_in_force: TimeInForce = "GTC",
                          reduce_only: bool = False, client_order_id: str | None = None,
                          stop_price: Decimal | None = None) -> Order:
        if type not in ("LIMIT", "MARKET"):
            raise ExchangeError(self.name, f"тип ордера {type} не поддерживается")
        index, item = await self._coin(symbol)
        sz_decimals = int(item.get("szDecimals") or 0)
        size = qty.quantize(Decimal(10) ** -sz_decimals, rounding=ROUND_DOWN)
        if size <= 0 or size != qty:
            raise ExchangeError(self.name, f"объём {qty} не кратен шагу {Decimal(10) ** -sz_decimals}")
        if type == "MARKET":
            book = await self.order_book(symbol, 1)
            best = book.best_ask if side == "BUY" else book.best_bid
            if not best:
                raise ExchangeError(self.name, f"{symbol}: стакан пуст, рыночный ордер не поставить")
            price = best * (1 + MARKET_SLIPPAGE) if side == "BUY" else best * (1 - MARKET_SLIPPAGE)
            tif = "Ioc"
        else:
            if price is None:
                raise ExchangeError(self.name, "у лимитного ордера нет цены")
            tif = TIF.get(time_in_force, "Gtc")
        px = order_price(price, sz_decimals, side)
        order_wire: dict[str, Any] = {
            "a": index,
            "b": side == "BUY",
            "p": wire(px),
            "s": wire(size),
            "r": reduce_only,
            "t": {"limit": {"tif": tif}},
        }
        if client_order_id:
            order_wire["c"] = cloid_for(client_order_id)
        data = await self._exchange({"type": "order", "orders": [order_wire], "grouping": "na"})
        status = (data.get("statuses") or [{}])[0]
        base = dict(
            exchange=self.name, symbol=symbol, client_order_id=client_order_id or "", side=side,
            type=type, price=px, qty=size,
        )
        if "filled" in status:
            filled = dec(status["filled"].get("totalSz"))
            return Order(
                order_id=str(status["filled"].get("oid", "")),
                status="FILLED" if filled >= size else "EXPIRED",
                filled_qty=filled, avg_price=dec(status["filled"].get("avgPx")), raw=status, **base,
            )
        if "resting" in status:
            return Order(order_id=str(status["resting"].get("oid", "")), status="NEW",
                         filled_qty=Decimal(0), avg_price=Decimal(0), raw=status, **base)
        message = str(status.get("error") or status)
        if NO_MATCH in message.lower():
            # IOC не нашёл встречных заявок — не ошибка, а пустое исполнение
            return Order(order_id="", status="EXPIRED", filled_qty=Decimal(0),
                         avg_price=Decimal(0), raw=status, **base)
        raise ExchangeError(self.name, message)

    async def _order_status(self, symbol: str, oid: int | str) -> Order | None:
        data = await self._info({"type": "orderStatus", "user": self._address, "oid": oid})
        if not isinstance(data, dict) or data.get("status") != "order":
            return None
        wrapper = data.get("order", {})
        o = wrapper.get("order", {})
        orig, left = dec(o.get("origSz")), dec(o.get("sz"))
        filled = orig - left
        state = wrapper.get("status", "")
        if state == "open":
            status = "PARTIALLY_FILLED" if filled > 0 else "NEW"
        elif state == "filled":
            status = "FILLED"
        elif state == "rejected":
            status = "REJECTED"
        else:
            status = "EXPIRED" if o.get("tif") == "Ioc" else "CANCELED"
        oid_str = str(o.get("oid", ""))
        avg = await self._avg_fill_price(int(oid_str)) if filled > 0 and oid_str else Decimal(0)
        cloid = o.get("cloid") or ""
        return Order(
            exchange=self.name,
            symbol=symbol,
            order_id=oid_str,
            client_order_id=cloid,
            side="BUY" if o.get("side") == "B" else "SELL",
            type="LIMIT",
            status=status,
            price=dec(o.get("limitPx")),
            qty=orig,
            filled_qty=filled,
            avg_price=avg,
            raw=wrapper,
        )

    async def _avg_fill_price(self, oid: int) -> Decimal:
        """Средняя цена исполнения ордера по его сделкам: в статусе ордера её нет."""
        fills = await self._info({"type": "userFills", "user": self._address})
        mine = [f for f in fills or [] if int(f.get("oid", -1)) == oid]
        qty = sum((dec(f["sz"]) for f in mine), Decimal(0))
        if qty <= 0:
            return Decimal(0)
        return sum((dec(f["sz"]) * dec(f["px"]) for f in mine), Decimal(0)) / qty

    async def get_order(self, symbol: str, order_id: str) -> Order:
        order = await self._order_status(symbol, int(order_id))
        if order is None:
            raise ExchangeError(self.name, f"ордер {order_id} не найден", 404)
        return order

    async def find_order(self, symbol: str, client_order_id: str) -> Order | None:
        order = await self._order_status(symbol, cloid_for(client_order_id))
        return replace(order, client_order_id=client_order_id) if order is not None else None

    async def open_orders(self, symbol: str | None = None) -> list[Order]:
        if not self._address:
            raise ExchangeError(self.name, "нет адреса счёта Hyperliquid")
        rows = await self._info({"type": "frontendOpenOrders", "user": self._address})
        out = []
        for o in rows or []:
            name = symbol_for(o.get("coin", ""))
            if symbol and name != symbol:
                continue
            orig, left = dec(o.get("origSz")), dec(o.get("sz"))
            out.append(Order(
                exchange=self.name, symbol=name, order_id=str(o.get("oid", "")),
                client_order_id=o.get("cloid") or "", side="BUY" if o.get("side") == "B" else "SELL",
                type="LIMIT", status="PARTIALLY_FILLED" if orig > left else "NEW",
                price=dec(o.get("limitPx")), qty=orig, filled_qty=orig - left, avg_price=Decimal(0), raw=o,
            ))
        return out

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        index, _ = await self._coin(symbol)
        data = await self._exchange({"type": "cancel", "cancels": [{"a": index, "o": int(order_id)}]})
        status = (data.get("statuses") or ["success"])[0]
        if isinstance(status, dict) and "error" in status:
            raise ExchangeError(self.name, str(status["error"]))

    async def cancel_all(self, symbol: str) -> None:
        index, _ = await self._coin(symbol)
        orders = await self.open_orders(symbol)
        if orders:
            await self._exchange({
                "type": "cancel", "cancels": [{"a": index, "o": int(o.order_id)} for o in orders]
            })
