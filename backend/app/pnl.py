"""Фактический заработок по данным бирж.

Проценты спреда показывают качество входа, но не отвечают на вопрос «сколько
я заработал». Ответ есть только у биржи: реализованный PnL, комиссии и фандинг
из истории начислений. Здесь они собираются с обеих ног и сводятся вместе.

Складывать активы нельзя: Aster списывает комиссию в собственном токене ASTER,
а не в USDT. Поэтому суммы разложены по валютам, а итог в USDT считается только
по строкам в USDT.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from .exchanges import ExchangeError, Income, get_adapter

ZERO = Decimal(0)
HOUR_MS = 60 * 60 * 1000

REALIZED = "REALIZED_PNL"
COMMISSION = "COMMISSION"
FUNDING = "FUNDING_FEE"


@dataclass
class LegPnl:
    exchange: str
    quote: str                                   # валюта котировки, обычно USDT
    realized: Decimal = ZERO                     # реализованный PnL в валюте котировки
    funding: Decimal = ZERO
    # Комиссии разложены по активам: на Aster они списываются в токене ASTER
    commission: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    rows: list[Income] = field(default_factory=list)

    @property
    def commission_quote(self) -> Decimal:
        """Только та часть комиссий, что списана в валюте котировки."""
        return self.commission.get(self.quote, ZERO)

    @property
    def net_quote(self) -> Decimal:
        """Итог в валюте котировки: PnL + фандинг + комиссии.

        Комиссия приходит от биржи уже со знаком минус, поэтому её прибавляют,
        а не вычитают. Вычитание давало обратный эффект — расходы увеличивали
        показанную прибыль.
        """
        return self.realized + self.funding + self.commission_quote


@dataclass
class PnlReport:
    symbol: str | None
    since_ms: int
    legs: list[LegPnl]

    @property
    def realized(self) -> Decimal:
        return sum((leg.realized for leg in self.legs), ZERO)

    @property
    def funding(self) -> Decimal:
        return sum((leg.funding for leg in self.legs), ZERO)

    @property
    def commission_by_asset(self) -> dict[str, Decimal]:
        total: dict[str, Decimal] = defaultdict(Decimal)
        for leg in self.legs:
            for asset, amount in leg.commission.items():
                total[asset] += amount
        return dict(total)

    @property
    def net(self) -> Decimal:
        """Итог в валюте котировки.

        Комиссии, списанные в других активах, сюда не входят — их нельзя
        сложить с USDT без курса. Они отдаются отдельно, чтобы цифра не врала.
        """
        return sum((leg.net_quote for leg in self.legs), ZERO)

    @property
    def trades(self) -> int:
        return sum(1 for leg in self.legs for r in leg.rows if r.income_type == REALIZED)


async def _leg_pnl(exchange: str, symbol: str | None, since_ms: int) -> LegPnl:
    adapter = get_adapter(exchange)
    quote = "USDT"
    if symbol:
        try:
            quote = (await adapter.market(symbol)).quote
        except ExchangeError:
            pass

    leg = LegPnl(exchange=exchange, quote=quote)
    try:
        rows = await adapter.income(symbol=symbol, start_time=since_ms, limit=1000)
    except ExchangeError:
        return leg

    for r in rows:
        leg.rows.append(r)
        if r.income_type == REALIZED and r.asset == quote:
            leg.realized += r.amount
        elif r.income_type == FUNDING and r.asset == quote:
            leg.funding += r.amount
        elif r.income_type == COMMISSION:
            leg.commission[r.asset] += r.amount

    leg.rows.sort(key=lambda r: r.time, reverse=True)
    return leg


async def pnl_report(
    symbol: str | None = None,
    exchange_a: str = "binance",
    exchange_b: str = "aster",
    hours: float = 24.0,
    since_ms: int | None = None,
) -> PnlReport:
    """Итог по начислениям бирж за период.

    `since_ms` задаёт начало точно — это нужно журналу охоты, где период
    считается от момента входа, а не круглым числом часов назад.
    """
    if since_ms is None:
        since_ms = int(time.time() * 1000) - int(hours * HOUR_MS)
    legs = await asyncio.gather(
        _leg_pnl(exchange_a, symbol, since_ms),
        _leg_pnl(exchange_b, symbol, since_ms),
    )
    return PnlReport(symbol=symbol, since_ms=since_ms, legs=list(legs))
