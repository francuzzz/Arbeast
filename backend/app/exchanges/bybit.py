"""Bybit, бессрочные контракты к USDT (V5, category=linear). Пока только данные.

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
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from .base import ExchangeError, Funding, Market, OrderBook, Ticker, http_error
from .dataonly import DataOnlyAdapter, decimals

MAINNET = "https://api.bybit.com"
TESTNET = "https://api-testnet.bybit.com"

RATE_LIMIT_CODE = 10006
HISTORY_PAGE = 200
HISTORY_PAUSE_SEC = 0.2


class BybitFutures(DataOnlyAdapter):
    name = "bybit"

    def __init__(self, testnet: bool = True, timeout: float = 15.0) -> None:
        super().__init__(testnet, timeout, TESTNET if testnet else MAINNET)
        self._intervals: dict[str, int] = {}

    async def _request(self, method: str, path: str, params: dict[str, Any] | None = None,
                       signed: bool = False) -> Any:
        if method != "GET" or signed:
            raise self._no_trading()
        resp = await self._get(path, params)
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
            raise ExchangeError(self.name, body.get("retMsg", "ошибка"), code)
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
