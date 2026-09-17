"""Gate, бессрочные контракты к USDT (API v4, /futures/usdt). Пока только данные.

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
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import Any

from .base import ExchangeError, Funding, Market, OrderBook, Ticker, http_error
from .dataonly import DataOnlyAdapter, decimals

MAINNET = "https://api.gateio.ws/api/v4"
TESTNET = "https://fx-api-testnet.gateio.ws/api/v4"

HISTORY_PAGE = 1000
HISTORY_PAUSE_SEC = 0.2
CONTRACTS_TTL_SEC = 600.0


def to_gate(symbol: str) -> str:
    """BTCUSDT → BTC_USDT."""
    return f"{symbol[:-4]}_USDT" if symbol.endswith("USDT") and "_" not in symbol else symbol


def from_gate(contract: str) -> str:
    """BTC_USDT → BTCUSDT."""
    return contract.replace("_", "")


class GateFutures(DataOnlyAdapter):
    name = "gate"

    def __init__(self, testnet: bool = True, timeout: float = 15.0) -> None:
        super().__init__(testnet, timeout, TESTNET if testnet else MAINNET)
        self._contracts: dict[str, dict[str, Any]] = {}
        self._contracts_at = 0.0

    async def _request(self, method: str, path: str, params: dict[str, Any] | None = None,
                       signed: bool = False) -> Any:
        if method != "GET" or signed:
            raise self._no_trading()
        resp = await self._get(path, params)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 400:
            message = body.get("message") if isinstance(body, dict) else None
            raise http_error(self.name, method, resp.status_code, message or resp.text, None)
        return body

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
