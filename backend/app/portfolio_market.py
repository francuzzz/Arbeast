"""Рыночные данные для портфеля: цены спота и фьючерсов, фандинг — всегда с боевой сети.

Портфель — это настоящие позиции, часть которых по API не подключить: спот в
стейкинге, Variational без торгового API. Стенд при этом может работать в
тестнете, где цены свои и к этим позициям отношения не имеют. Поэтому здесь
свои клиенты боевой сети — только публичные данные, без ключей и в обход
переключателя сети.

* Фьючерсы Binance, Aster, Gate, Bybit, Hyperliquid — через их адаптеры:
  цена — марк, фандинг — текущая ставка и история выплат.
* Variational — публичная статистика `/metadata/stats`: марк и **годовая**
  ставка фандинга. Истории ставок площадка не публикует, поэтому накопленный
  фандинг по ней — оценка по текущей ставке, и так и помечается.
* Спот — публичные тикеры бирж. У биржи без своего спота берётся цена
  Binance как ориентир, и это тоже помечается.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from .exchanges import ExchangeAdapter, ExchangeError

ALL_VENUES = ("binance", "aster", "gate", "bybit", "hyperliquid", "variational")


def venues() -> tuple[str, ...]:
    """Площадки портфеля — по тем же флагам <ИМЯ>_ENABLED, что и биржи."""
    from .config import get_settings

    settings = get_settings()
    return tuple(v for v in ALL_VENUES if getattr(settings, f"{v}_enabled", False))
KINDS = ("spot", "futures")

VARIATIONAL_STATS = "https://omni-client-api.prod.ap-northeast-1.variational.io/metadata/stats"
SPOT_URLS = {
    "binance": ("https://api.binance.com/api/v3/ticker/price", lambda s: {"symbol": s}),
    "aster": ("https://sapi.asterdex.com/api/v1/ticker/price", lambda s: {"symbol": s}),
    "gate": ("https://api.gateio.ws/api/v4/spot/tickers", lambda s: {"currency_pair": f"{s[:-4]}_USDT"}),
    "bybit": ("https://api.bybit.com/v5/market/tickers", lambda s: {"category": "spot", "symbol": s}),
}

PRICE_TTL_SEC = 10.0
FUNDING_NOW_TTL_SEC = 60.0
HISTORY_TTL_SEC = 600.0
VARIATIONAL_TTL_SEC = 30.0

# Тейкерские комиссии по умолчанию, доля. Портфель считает вход без ключей,
# поэтому ставки — публичные базовые; у ноги их можно заменить суммой в $
TAKER_FEES = {
    ("binance", "futures"): Decimal("0.0005"),
    ("aster", "futures"): Decimal("0.0004"),
    ("gate", "futures"): Decimal("0.00048"),
    ("bybit", "futures"): Decimal("0.00055"),
    ("hyperliquid", "futures"): Decimal("0.00045"),
    # Variational зарабатывает спредом котировки, комиссии нет
    ("variational", "futures"): Decimal("0"),
    ("binance", "spot"): Decimal("0.001"),
    ("aster", "spot"): Decimal("0.001"),
    ("gate", "spot"): Decimal("0.001"),
    ("bybit", "spot"): Decimal("0.001"),
}


@dataclass(frozen=True)
class Quote:
    price: Decimal
    # Цена не с этой площадки, а ориентир (спот Binance вместо недоступного)
    reference: str | None = None


@dataclass(frozen=True)
class FundingNow:
    rate: Decimal              # доля за интервал
    interval_hours: int

    @property
    def per_day(self) -> Decimal:
        return self.rate * Decimal(24) / Decimal(self.interval_hours or 8)


@dataclass(frozen=True)
class FundingSeries:
    rows: list[tuple[int, float]]  # (время выплаты, мс; ставка за интервал)
    estimated: bool = False         # истории нет — оценка по текущей ставке


def symbol_of(base: str) -> str:
    """ATOM → ATOMUSDT."""
    base = base.strip().upper()
    return base if base.endswith("USDT") else f"{base}USDT"


class PortfolioMarket:
    def __init__(self) -> None:
        self._adapters: dict[str, ExchangeAdapter] = {}
        self._http = httpx.AsyncClient(timeout=15, headers={"User-Agent": "arbeast/0.1"})
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self._variational: tuple[float, dict[str, dict[str, Any]]] | None = None

    @staticmethod
    def _check(venue: str) -> None:
        if venue not in venues():
            raise ExchangeError(venue, f"{venue} выключен — {venue.upper()}_ENABLED=true в .env")

    def _adapter(self, venue: str) -> ExchangeAdapter:
        self._check(venue)
        if venue not in self._adapters:
            if venue == "binance":
                from .exchanges.binance import BinanceFutures

                self._adapters[venue] = BinanceFutures(testnet=False)
            elif venue == "aster":
                from .exchanges.aster import AsterFutures

                self._adapters[venue] = AsterFutures(testnet=False)
            elif venue == "gate":
                from .exchanges.gate import GateFutures

                self._adapters[venue] = GateFutures(testnet=False)
            elif venue == "bybit":
                from .exchanges.bybit import BybitFutures

                self._adapters[venue] = BybitFutures(testnet=False)
            elif venue == "hyperliquid":
                from .exchanges.hyperliquid import HyperliquidFutures

                self._adapters[venue] = HyperliquidFutures(testnet=False)
            else:
                raise ExchangeError(venue, "площадка не поддерживается")
        return self._adapters[venue]

    async def _cached(self, key: tuple, ttl: float, make):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        value = await make()
        self._cache[key] = (time.time(), value)
        return value

    async def _variational_listing(self, symbol: str) -> dict[str, Any]:
        if self._variational is None or time.time() - self._variational[0] > VARIATIONAL_TTL_SEC:
            resp = await self._http.get(VARIATIONAL_STATS)
            resp.raise_for_status()
            listings = {f"{x['ticker']}USDT": x for x in resp.json().get("listings", [])}
            self._variational = (time.time(), listings)
        item = self._variational[1].get(symbol)
        if item is None:
            raise ExchangeError("variational", f"unknown symbol {symbol}")
        return item

    async def price(self, venue: str, kind: str, symbol: str) -> Quote:
        self._check(venue)
        async def make() -> Quote:
            if kind == "futures":
                if venue == "variational":
                    return Quote(Decimal(str((await self._variational_listing(symbol))["mark_price"])))
                return Quote((await self._adapter(venue).funding(symbol)).mark_price)
            return await self._spot(venue, symbol)

        return await self._cached(("price", venue, kind, symbol), PRICE_TTL_SEC, make)

    async def _spot(self, venue: str, symbol: str) -> Quote:
        if venue not in SPOT_URLS:
            # Своего спота нет (Variational, Hyperliquid) — ориентир по Binance
            return Quote((await self._spot("binance", symbol)).price, reference="binance")
        try:
            return await self._spot_at(venue, symbol)
        except ExchangeError:
            if venue == "binance":
                raise
            # Монеты нет на споте этой биржи (ATOM на Aster) — ориентир по Binance
            return Quote((await self._spot_at("binance", symbol)).price, reference="binance")

    async def _spot_at(self, venue: str, symbol: str) -> Quote:
        url, params = SPOT_URLS[venue]
        resp = await self._http.get(url, params=params(symbol))
        if resp.status_code >= 400:
            raise ExchangeError(venue, f"спот {symbol}: {resp.text[:120]}", resp.status_code)
        data = resp.json()
        if venue == "gate":
            return Quote(Decimal(data[0]["last"]))
        if venue == "bybit":
            items = data.get("result", {}).get("list") or []
            if not items:
                raise ExchangeError(venue, f"unknown symbol {symbol}")
            return Quote(Decimal(items[0]["lastPrice"]))
        return Quote(Decimal(str(data["price"])))

    async def funding_now(self, venue: str, symbol: str) -> FundingNow:
        self._check(venue)
        async def make() -> FundingNow:
            if venue == "variational":
                item = await self._variational_listing(symbol)
                hours = max(1, int(item.get("funding_interval_s") or 28800) // 3600)
                # Variational публикует годовую ставку — приводим к интервалу
                annual = Decimal(str(item.get("funding_rate") or "0"))
                return FundingNow(annual / (Decimal(365 * 24) / Decimal(hours)), hours)
            f = await self._adapter(venue).funding(symbol)
            return FundingNow(f.rate, f.interval_hours)

        return await self._cached(("funding", venue, symbol), FUNDING_NOW_TTL_SEC, make)

    async def funding_history(self, venue: str, symbol: str, since_ms: int, until_ms: int) -> FundingSeries:
        """Выплаты фандинга в (since, until]. Без истории — оценка по текущей ставке."""
        self._check(venue)
        if venue == "variational":
            now = await self.funding_now(venue, symbol)
            step = now.interval_hours * 3_600_000
            first = (since_ms // step + 1) * step
            rows = [(t, float(now.rate)) for t in range(first, until_ms + 1, step)]
            return FundingSeries(rows, estimated=True)

        async def make() -> list[tuple[int, float]]:
            # Кэш по часу начала: соседние запросы с разницей в секунды не
            # должны качать историю заново
            return await self._adapter(venue).funding_history(symbol, since_ms)

        rows = await self._cached(("history", venue, symbol, since_ms // 3_600_000), HISTORY_TTL_SEC, make)
        return FundingSeries([(t, r) for t, r in rows if since_ms < t <= until_ms])

    async def closes(self, venue: str, symbol: str, since_s: int) -> list[tuple[int, float]]:
        """Цены закрытия 15-минутных свечей фьючерса с since_s — для номинала
        каждой выплаты фандинга. У Variational свечей нет — пустой список."""
        if venue == "variational":
            return []

        async def make() -> list[tuple[int, float]]:
            return await self._adapter(venue).closes_15m(symbol, since_s)

        return await self._cached(("closes", venue, symbol, since_s // 3600), HISTORY_TTL_SEC, make)

    async def close(self) -> None:
        await self._http.aclose()
        await asyncio.gather(*(a.close() for a in self._adapters.values()), return_exceptions=True)


market = PortfolioMarket()
