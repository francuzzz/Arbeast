"""Сводная позиция по спреду."""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query

from ..exchanges import ExchangeError
from ..positions import (
    all_spread_positions,
    CloseEstimate,
    LegPosition,
    SpreadPosition,
    spread_position,
    spread_positions,
)

router = APIRouter(prefix="/api/position", tags=["position"])


def _opt(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _leg_json(leg: LegPosition) -> dict:
    p = leg.position
    return {
        "exchange": leg.exchange,
        "side": p.side if p else "FLAT",
        "qty": str(leg.qty),
        "entryPrice": str(leg.entry_price),
        "markPrice": str(leg.mark_price),
        "notional": str(leg.notional),
        "unrealizedPnl": str(leg.unrealized_pnl),
        "fundingPaid": str(leg.funding_paid),
        "fundingNext": str(leg.funding_next),
        "funding24h": str(leg.funding_24h),
        "fundingRatePct": str(leg.funding.rate * 100),
        "fundingIntervalHours": leg.funding.interval_hours,
        "leverage": str(p.leverage) if p else "0",
        # Ниже — поля из сырого ответа биржи, набор у Binance и Aster разный,
        # поэтому каждое может быть null.
        "liquidationPrice": _opt(leg.liquidation_price),
        "liquidationDistancePct": _opt(leg.liquidation_distance_pct),
        "breakEvenPrice": _opt(leg.break_even_price),
        "marginType": leg.margin_type,
        "updateTime": leg.update_time,
    }


def _close_json(close: CloseEstimate) -> dict:
    return {
        "qty": str(close.qty),
        "sellPrice": str(close.sell_price),
        "buyPrice": str(close.buy_price),
        "fillableQty": str(close.fillable_qty),
        "isPartial": close.is_partial,
        "markPnl": str(close.mark_pnl),
        "slippageCost": str(close.slippage_cost),
        "slippageDominates": close.slippage_dominates,
        "grossPnl": str(close.gross_pnl),
        "feeCost": str(close.fee_cost),
        "netPnl": str(close.net_pnl),
        "netPct": str(close.net_pct),
    }


def _json(pos: SpreadPosition) -> dict:
    return {
        "symbol": pos.symbol,
        "isOpen": pos.is_open,
        "legs": [_leg_json(leg) for leg in pos.legs],
        "netDelta": str(pos.net_delta),
        "notional": str(pos.notional),
        "pricePnl": str(pos.price_pnl),
        "fundingPnl": str(pos.funding_pnl),
        "totalPnl": str(pos.total_pnl),
        "fundingNext": str(pos.funding_next),
        "funding24hForecast": str(pos.funding_24h_forecast),
        "nextFundingTime": pos.next_funding_time,
        "entrySpreadPct": str(pos.entry_spread_pct),
        "exitSpreadPct": str(pos.exit_spread_pct),
        "hoursToFundingBreakeven": _opt(pos.hours_to_funding_breakeven),
        "openedAt": pos.opened_at,
        "fundingSinceMs": pos.since_ms,
        "fundingFromEntry": pos.funding_from_entry,
        "close": _close_json(pos.close) if pos.close else None,
    }


@router.get("/list")
async def positions(a: str | None = None, b: str | None = None) -> dict:
    """Все открытые парные позиции сразу, со сводкой.

    Без a и b — по всем биржам с ключами, каждая связка со своими биржами:
    верхний переключатель пары на то, что лежит на счетах, не влияет.
    """
    try:
        found = await (spread_positions(a, b) if a and b else all_spread_positions())
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return {
        "count": len(found),
        "totalNotional": str(sum((p.notional for p in found), Decimal(0))),
        "totalPnl": str(sum((p.total_pnl for p in found), Decimal(0))),
        "totalCloseNow": str(
            sum((p.close.net_pnl for p in found if p.close), Decimal(0))
        ),
        "positions": [_json(p) for p in found],
    }


@router.get("/spread")
async def spread(
    symbol: str = Query(...),
    a: str = "binance",
    b: str = "aster",
    sinceMs: int | None = None,
) -> dict:
    try:
        pos = await spread_position(symbol.upper(), a, b, sinceMs)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return _json(pos)
