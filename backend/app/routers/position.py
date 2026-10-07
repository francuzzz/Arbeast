"""Сводная позиция по спреду."""

from __future__ import annotations

import time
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


# Панель опрашивает список раз в три секунды, а журнал порций читается с
# диска целиком — кэш на полминуты
ENTRY_FEES_TTL_SEC = 30.0
_entry_fees_cache: dict[tuple[str, int], tuple[float, tuple[str, bool]]] = {}


def _entry_fees(pos: SpreadPosition) -> tuple[str | None, bool]:
    """Комиссии входа по журналу порций — только когда вход известен."""
    if not pos.funding_from_entry:
        return None, False
    key = (pos.symbol, pos.since_ms)
    hit = _entry_fees_cache.get(key)
    if hit and time.time() - hit[0] < ENTRY_FEES_TTL_SEC:
        return hit[1]
    from .. import fills as fills_journal
    from ..network import current

    # since_ms — секундой раньше входа (см. spread_position)
    total, estimated = fills_journal.entry_fees(current(), pos.symbol, pos.since_ms / 1000 - 5)
    if len(_entry_fees_cache) > 200:
        _entry_fees_cache.clear()
    _entry_fees_cache[key] = (time.time(), (str(total), estimated))
    return str(total), estimated


def _bracket_json(symbol: str) -> dict | None:
    from .. import brackets

    br = brackets.get(symbol)
    if br is None:
        return None
    return {"pct": br.pct, "base": br.base, "levels": br.levels, "errors": br.errors, "updatedAt": br.updated_at}


def _json(pos: SpreadPosition) -> dict:
    entry_fees, entry_fees_estimated = _entry_fees(pos)
    return {
        "bracket": _bracket_json(pos.symbol),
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
        "entryFees": entry_fees,
        "entryFeesEstimated": entry_fees_estimated,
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


@router.post("/margin-mode")
async def margin_mode(body: dict) -> dict:
    """Перевести ногу открытой позиции в кросс или изолированную маржу."""
    from ..exchanges import get_adapter

    exchange = str(body.get("exchange") or "")
    symbol = str(body.get("symbol") or "").upper()
    mode = body.get("mode")
    if not exchange or not symbol or mode not in ("cross", "isolated"):
        raise HTTPException(status_code=400, detail="нужны exchange, symbol и mode: cross или isolated")
    adapter = get_adapter(exchange)
    try:
        await adapter.set_margin_mode(symbol, mode == "cross")
        held = await adapter.positions(symbol)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"exchange": exchange, "symbol": symbol, "mode": held[0].margin_mode if held else mode}


@router.post("/bracket")
async def set_bracket(body: dict) -> dict:
    """Поставить или переставить коридор TP/SL связки — от цен входа ног."""
    from .. import brackets

    symbol = str(body.get("symbol") or "").upper()
    exchanges = [str(x) for x in body.get("exchanges") or []]
    try:
        pct = Decimal(str(body.get("pct") or brackets.DEFAULT_PCT))
    except ArithmeticError as exc:
        raise HTTPException(status_code=400, detail="pct — число") from exc
    if not symbol or len(exchanges) != 2 or not 0 < pct < 100:
        raise HTTPException(status_code=400, detail="нужны symbol, две биржи и pct от 0 до 100")
    try:
        await brackets.protect(symbol, exchanges, pct)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return _bracket_json(symbol) or {}


@router.delete("/bracket/{symbol}")
async def drop_bracket(symbol: str) -> dict:
    from .. import brackets

    if not await brackets.unprotect(symbol.upper(), "снят вручную"):
        raise HTTPException(status_code=404, detail="коридора нет")
    return {"removed": symbol.upper()}



def _round_json(r) -> dict:
    days = r.days
    net = r.net
    notional = r.notional
    pct = net / notional * 100 if notional else None
    return {
        "symbol": r.symbol,
        "openedMs": r.opened_ms,
        "closedMs": r.closed_ms,
        "days": days,
        "legs": [
            {
                "exchange": leg.exchange,
                "side": leg.side,
                "qty": str(leg.qty),
                "entryPrice": str(leg.entry_price),
                "exitPrice": str(leg.exit_price),
                "openedMs": leg.opened_ms,
                "closedMs": leg.closed_ms,
                "beforeWindow": leg.before_window,
                "realized": str(leg.realized),
                "funding": str(leg.funding),
                "fees": str(leg.fees),
                "net": str(leg.net),
                "exit": leg.exit,
                "exitNote": leg.exit_note,
            }
            for leg in r.legs
        ],
        "realized": str(r.realized),
        "funding": str(r.funding),
        "fees": str(r.fees),
        "net": str(net),
        "entrySpread": _opt(r.entry_spread),
        "exitSpread": _opt(r.exit_spread),
        "notional": str(notional),
        "pct": _opt(pct),
        # Годовые — только от суток: итог за час, растянутый на год, бессмыслен
        "aprPct": _opt(pct * Decimal(365) / Decimal(str(days))) if pct is not None and days >= 1 else None,
    }


@router.get("/closed")
async def closed(refresh: bool = False) -> dict:
    """Закрытые связки за 30 дней с раскладом — по истории сделок и начислений бирж."""
    from ..rounds import WINDOW_DAYS, closed_rounds

    result = await closed_rounds(force=refresh)
    return {
        "windowDays": WINDOW_DAYS,
        "rounds": [_round_json(r) for r in result["rounds"]],
        "errors": result["errors"],
    }
