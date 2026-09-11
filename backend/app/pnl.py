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

from .exchanges import ExchangeError, Income, get_adapter, list_adapters

ZERO = Decimal(0)
HOUR_MS = 60 * 60 * 1000

REALIZED = "REALIZED_PNL"
COMMISSION = "COMMISSION"
FUNDING = "FUNDING_FEE"

# Курс токена держим недолгим кэшем: отчёт опрашивается часто, а за несколько
# секунд цена не меняет итог.
PRICE_TTL_SEC = 30.0
_price_cache: dict[str, tuple[float, Decimal]] = {}


async def asset_price(exchange: str | None, asset: str, quote: str) -> Decimal | None:
    """Сколько стоит один `asset` в валюте котировки. None — курса не нашлось.

    Aster списывает комиссию собственным токеном, а не USDT, и без пересчёта
    она не попадала в итог вовсе: за сутки это 7.7 ASTER при цене 0.69, то есть
    5.3 USDT — четверть показанной прибыли.

    Курс берём сначала на той бирже, которая комиссию и списала: её цена ближе
    всего к тому, во что реально обошёлся токен. Не нашлось — спрашиваем
    остальные.
    """
    if asset == quote:
        return Decimal(1)

    symbol = f"{asset}{quote}"
    hit = _price_cache.get(symbol)
    now = time.time()
    if hit and now - hit[0] < PRICE_TTL_SEC:
        return hit[1]

    names = ([exchange] if exchange else []) + [
        n for n in list_adapters() if n != exchange
    ]
    for name in names:
        try:
            price = (await get_adapter(name).ticker(symbol)).price
        except ExchangeError:
            # Инструмента на этой площадке нет — спрашиваем следующую
            continue
        if price > 0:
            _price_cache[symbol] = (now, price)
            return price
    return None


@dataclass
class LegPnl:
    exchange: str
    quote: str                                   # валюта котировки, обычно USDT
    realized: Decimal = ZERO                     # реализованный PnL в валюте котировки
    funding: Decimal = ZERO
    # Комиссии разложены по активам: на Aster они списываются в токене ASTER
    commission: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    # Курс каждого чужого актива к валюте котировки на момент запроса отчёта.
    # Актива без курса здесь не будет — такую комиссию пересчитать не вышло.
    rates: dict[str, Decimal] = field(default_factory=dict)
    rows: list[Income] = field(default_factory=list)

    @property
    def commission_quote(self) -> Decimal:
        """Только та часть комиссий, что списана в валюте котировки."""
        return self.commission.get(self.quote, ZERO)

    @property
    def commission_converted(self) -> Decimal:
        """Комиссии в чужих активах, пересчитанные в валюту котировки.

        Курс берётся текущий, а не тот, что был в момент списания: исторических
        цен у нас нет, а комиссии капают в течение всего периода. Для токена,
        который за сутки ходит на проценты, погрешность мала рядом с тем, что
        было раньше, — а раньше эта статья расходов не учитывалась совсем.
        """
        return sum(
            (
                amount * self.rates[asset]
                for asset, amount in self.commission.items()
                if asset != self.quote and asset in self.rates
            ),
            ZERO,
        )

    @property
    def commission_unpriced(self) -> dict[str, Decimal]:
        """Комиссии, для которых курса не нашлось. В итог они не входят."""
        return {
            asset: amount
            for asset, amount in self.commission.items()
            if asset != self.quote and asset not in self.rates
        }

    @property
    def net_quote(self) -> Decimal:
        """Итог в валюте котировки: PnL + фандинг + все комиссии.

        Комиссия приходит от биржи уже со знаком минус, поэтому её прибавляют,
        а не вычитают. Вычитание давало обратный эффект — расходы увеличивали
        показанную прибыль.
        """
        return self.realized + self.funding + self.commission_quote + self.commission_converted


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
    def commission_converted(self) -> Decimal:
        return sum((leg.commission_converted for leg in self.legs), ZERO)

    @property
    def commission_unpriced(self) -> dict[str, Decimal]:
        total: dict[str, Decimal] = defaultdict(Decimal)
        for leg in self.legs:
            for asset, amount in leg.commission_unpriced.items():
                total[asset] += amount
        return dict(total)

    @property
    def rates(self) -> dict[str, Decimal]:
        """Курсы, по которым пересчитаны чужие комиссии."""
        out: dict[str, Decimal] = {}
        for leg in self.legs:
            out.update(leg.rates)
        return out

    @property
    def net(self) -> Decimal:
        """Итог в валюте котировки, со всеми комиссиями.

        Комиссии в чужих активах пересчитаны по текущему курсу. Раньше они
        просто не входили в итог, и прибыль была завышена: на Aster комиссия
        списывается токеном ASTER, и за сутки это была четверть показанного
        результата. Если курса для актива не нашлось, он остаётся в
        `commission_unpriced` — молча обнулять расход нельзя.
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

    for asset in leg.commission:
        if asset == quote:
            continue
        price = await asset_price(exchange, asset, quote)
        if price is not None:
            leg.rates[asset] = price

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
