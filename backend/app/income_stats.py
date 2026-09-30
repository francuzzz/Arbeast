"""Доходность счёта по данным бирж: фандинг, закрытый PnL, комиссии.

Счёт в основном фармит фандинг, и главный вопрос — сколько он принёс и
сколько это к капиталу. История капитала идёт только с первого снимка, а
биржи помнят начисления на месяцы назад, поэтому доходность считается по
их истории начислений: за сутки, неделю и 30 дней, по дням и по монетам.

Нереализованный PnL сюда не входит: у связки он почти нулевой, а его
изменение за прошлые дни биржи не хранят.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from decimal import Decimal

from .exchanges import ExchangeError, Income, get_adapter, list_adapters

ZERO = Decimal(0)
DAY_MS = 86_400_000
HISTORY_DAYS = 30
PAGE = 1000
# Страниц не больше этого: 30 дней активной охоты — это тысячи строк
# комиссий, дальше просто обрываем, а не висим минутами
MAX_PAGES = 10
# Отчёт опрашивается интерфейсом, а история начислений на Binance стоит 30
# единиц веса — пересчитываем не чаще раза в пять минут
CACHE_SEC = 300.0

FUNDING = "FUNDING_FEE"
REALIZED = "REALIZED_PNL"
COMMISSION = "COMMISSION"

WINDOWS = {"24h": 1, "7d": 7, "30d": 30}


@dataclass
class Totals:
    funding: Decimal = ZERO
    realized: Decimal = ZERO
    commission: Decimal = ZERO          # в USDT, со знаком минус; чужой актив — по курсу

    @property
    def net(self) -> Decimal:
        return self.funding + self.realized + self.commission

    def add(self, kind: str, amount: Decimal) -> None:
        if kind == FUNDING:
            self.funding += amount
        elif kind == REALIZED:
            self.realized += amount
        elif kind == COMMISSION:
            self.commission += amount


@dataclass
class IncomeReport:
    now_ms: int
    windows: dict[str, Totals] = field(default_factory=dict)
    by_exchange: dict[str, Totals] = field(default_factory=dict)       # за 30 дней
    by_symbol: dict[str, dict[str, Decimal]] = field(default_factory=dict)  # монета → окно → фандинг
    # Связки: монета → окно → все статьи. Обе ноги символа вместе, по всем биржам
    pairs: dict[str, dict[str, Totals]] = field(default_factory=dict)
    daily: dict[int, Totals] = field(default_factory=dict)             # начало дня UTC, мс → итоги
    errors: dict[str, str] = field(default_factory=dict)
    truncated: list[str] = field(default_factory=list)


async def _history(exchange: str, since_ms: int) -> tuple[list[Income], bool]:
    """Все начисления с since_ms, постранично. Второе значение — обрезано ли."""
    adapter = get_adapter(exchange)
    out: list[Income] = []
    start = since_ms
    for _ in range(MAX_PAGES):
        rows = await adapter.income(start_time=start, limit=PAGE)
        out.extend(rows)
        if len(rows) < PAGE:
            return out, False
        start = max(r.time for r in rows) + 1
    return out, True


def build(rows_by_exchange: dict[str, list[Income]], rates: dict[str, Decimal], now_ms: int) -> IncomeReport:
    """Свернуть начисления в итоги. rates — курс чужих активов к USDT."""
    rep = IncomeReport(now_ms=now_ms)
    rep.windows = {w: Totals() for w in WINDOWS}
    today = now_ms // DAY_MS * DAY_MS
    for day in range(HISTORY_DAYS):
        rep.daily[today - day * DAY_MS] = Totals()
    for exchange, rows in rows_by_exchange.items():
        ex_totals = rep.by_exchange.setdefault(exchange, Totals())
        seen: set[tuple] = set()
        for r in rows:
            key = (r.time, r.symbol, r.income_type, r.amount, r.asset)
            if key in seen:
                continue   # страницы Gate и Binance могут перекрываться на границе
            seen.add(key)
            if r.income_type not in (FUNDING, REALIZED, COMMISSION):
                continue
            if r.asset in ("USDT", "USDC"):
                amount = r.amount
            elif r.asset in rates:
                amount = r.amount * rates[r.asset]
            else:
                continue
            age_ms = now_ms - r.time
            if age_ms > HISTORY_DAYS * DAY_MS or age_ms < 0:
                continue
            ex_totals.add(r.income_type, amount)
            for window, days in WINDOWS.items():
                if age_ms <= days * DAY_MS:
                    rep.windows[window].add(r.income_type, amount)
            day = r.time // DAY_MS * DAY_MS
            if day in rep.daily:
                rep.daily[day].add(r.income_type, amount)
            if r.symbol:
                pair = rep.pairs.setdefault(r.symbol, {w: Totals() for w in WINDOWS})
                for window, days in WINDOWS.items():
                    if age_ms <= days * DAY_MS:
                        pair[window].add(r.income_type, amount)
            if r.income_type == FUNDING and r.symbol:
                sym = rep.by_symbol.setdefault(r.symbol, {w: ZERO for w in WINDOWS})
                for window, days in WINDOWS.items():
                    if age_ms <= days * DAY_MS:
                        sym[window] += amount
    return rep


_cache: tuple[float, IncomeReport] | None = None
_lock = asyncio.Lock()


async def income_report() -> IncomeReport:
    global _cache
    async with _lock:
        if _cache and time.time() - _cache[0] < CACHE_SEC:
            return _cache[1]
        from .pnl import asset_price

        now_ms = int(time.time() * 1000)
        since = now_ms - HISTORY_DAYS * DAY_MS
        names = [n for n in list_adapters() if get_adapter(n).has_credentials and not get_adapter(n).read_only]
        results = await asyncio.gather(*(_history(n, since) for n in names), return_exceptions=True)
        rows_by_exchange: dict[str, list[Income]] = {}
        errors: dict[str, str] = {}
        truncated: list[str] = []
        for name, res in zip(names, results):
            if isinstance(res, Exception):
                errors[name] = str(res)
                continue
            rows_by_exchange[name], cut = res
            if cut:
                truncated.append(name)
        rates: dict[str, Decimal] = {}
        for name, rows in rows_by_exchange.items():
            for asset in {r.asset for r in rows if r.asset not in ("USDT", "USDC", "")}:
                if asset not in rates:
                    price = await asset_price(name, asset, "USDT")
                    if price is not None:
                        rates[asset] = price
        rep = build(rows_by_exchange, rates, now_ms)
        rep.errors, rep.truncated = errors, truncated
        _cache = (time.time(), rep)
        return rep
