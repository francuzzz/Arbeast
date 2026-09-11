"""Спред между биржами — то, по чему принимается решение о входе."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, HTTPException, Query

from ..exchanges import ExchangeError
from ..history import SpreadPoint, series
from ..spread import LegQuote, SpreadSide, quote_spread

router = APIRouter(prefix="/api/spread", tags=["spread"])


def _leg_json(leg: LegQuote) -> dict:
    f = leg.funding
    return {
        "exchange": leg.exchange,
        "source": leg.source,
        "bookAgeMs": leg.book_age_ms,
        "last": str(leg.last),
        "bestBid": str(leg.book.best_bid or 0),
        "bestAsk": str(leg.book.best_ask or 0),
        "markPrice": str(f.mark_price),
        "indexPrice": str(f.index_price),
        "fees": {
            "makerPct": str(leg.fees.maker * 100),
            "takerPct": str(leg.fees.taker * 100),
            "estimated": leg.fees.estimated,
        },
        "funding": {
            "ratePct": str(f.rate * 100),
            "intervalHours": f.interval_hours,
            "nextFundingTime": f.next_funding_time,
            "rate24hPct": str(f.rate_24h * 100),
            "aprPct": str(f.rate_apr * 100),
        },
    }


def _side_json(side: SpreadSide) -> dict:
    return {
        "direction": side.direction,
        "longExchange": side.long_exchange,
        "shortExchange": side.short_exchange,
        "buyPrice": str(side.buy_price),
        "sellPrice": str(side.sell_price),
        "fillableQty": str(side.fillable_qty),
        "spreadPct": str(side.spread_pct),
        "feePct": str(side.fee_pct),
        "netSpreadPct": str(side.net_spread_pct),
        "exitCostPct": str(side.exit_cost_pct),
        "roundNetSpreadPct": str(side.round_net_pct),
        "feesEstimated": side.fees_estimated,
        "funding24hPct": str(side.funding_24h_pct),
    }


@router.get("/quote")
async def quote(
    symbol: str = Query(...),
    a: str = "binance",
    b: str = "aster",
    qty: str | None = None,
    depth: int = 20,
) -> dict:
    try:
        parsed_qty = Decimal(qty) if qty else None
    except InvalidOperation as exc:
        raise HTTPException(status_code=400, detail=f"некорректный qty: {qty}") from exc

    try:
        q = await quote_spread(symbol.upper(), a, b, parsed_qty, depth)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return {
        "symbol": q.symbol,
        "qty": str(q.qty),
        "midSpreadPct": str(q.mid_spread_pct),
        "legs": {"a": _leg_json(q.a), "b": _leg_json(q.b)},
        "sides": [_side_json(s) for s in q.sides],
        "best": _side_json(q.best),
    }


# Деление Decimal даёт 28 значащих цифр, и точка весила 232 байта вместо
# восьмидесяти. Графику хватает шести знаков после запятой: на оси всё равно
# три, а решение о входе принимается не по этим числам.
_PLACES = Decimal("0.000001")


def _num(value: Decimal) -> str:
    return str(value.quantize(_PLACES))


def _point_json(p: SpreadPoint) -> dict:
    return {
        "t": int(p.ts * 1000),
        "divPct": _num(p.div_pct),
        "costPct": _num(p.cost_pct),
        "feePct": _num(p.fee_pct),
        "grossPct": _num(p.gross_pct),
        "roundNetPct": _num(p.round_net_pct),
    }


@router.get("/history")
async def history(
    symbol: str = Query(...),
    a: str = "binance",
    b: str = "aster",
    minutes: float = Query(default=15.0, gt=0, le=360),
    sinceMs: int | None = Query(default=None, ge=0),
) -> dict:
    """Как расходился и сходился спред по паре.

    Величины по лучшим ценам стакана и потому не зависят от объёма: график
    показывает рынок, а не конкретную заявку.

    `sinceMs` — догрузка: отдаём только точки свежее указанной. Первый запрос
    забирает окно целиком, дальше идут считаные точки.
    """
    points = series(symbol.upper(), a, b, minutes, since_ms=sinceMs)
    return {
        "symbol": symbol.upper(),
        "exchanges": [a, b],
        "minutes": minutes,
        "points": [_point_json(p) for p in points],
    }
