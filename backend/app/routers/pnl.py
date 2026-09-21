"""Фактический заработок по данным бирж."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from ..exchanges import ExchangeError
from ..pnl import LegPnl, PnlReport, pnl_report

router = APIRouter(prefix="/api/pnl", tags=["pnl"])


def _opt(value) -> str | None:
    return None if value is None else str(value)


def _leg_json(leg: LegPnl) -> dict:
    return {
        "exchange": leg.exchange,
        "quote": leg.quote,
        "realized": str(leg.realized),
        "funding": str(leg.funding),
        "commissionByAsset": {a: str(v) for a, v in leg.commission.items()},
        "commissionConverted": str(leg.commission_converted),
        "netQuote": str(leg.net_quote),
        "rows": [
            {
                "ts": r.time,
                "exchange": r.exchange,
                "symbol": r.symbol,
                "type": r.income_type,
                "amount": str(r.amount),
                "asset": r.asset,
            }
            for r in leg.rows[:60]
        ],
    }


def _json(report: PnlReport) -> dict:
    return {
        "symbol": report.symbol,
        "sinceMs": report.since_ms,
        "realized": str(report.realized),
        "funding": str(report.funding),
        "commissionByAsset": {a: str(v) for a, v in report.commission_by_asset.items()},
        # Комиссии в чужих активах, приведённые к валюте котировки, и курсы,
        # по которым это сделано: цифру должно быть видно, а не только итог.
        "commissionConverted": str(report.commission_converted),
        "commissionUnpriced": {a: str(v) for a, v in report.commission_unpriced.items()},
        "rates": {a: str(v) for a, v in report.rates.items()},
        "net": str(report.net),
        # С открытыми позициями: реализованное за период плюс нереализованное
        # сейчас. null — позиции узнать не удалось
        "unrealized": _opt(report.unrealized),
        "total": _opt(report.total),
        "pairs": [
            {
                "symbol": x.symbol,
                "realized": str(x.realized),
                "funding": str(x.funding),
                "commission": str(x.commission),
                "unrealized": str(x.unrealized),
                "openLegs": x.open_legs,
                "closedNet": str(x.closed_net),
                "total": str(x.total),
            }
            for x in report.pairs
        ],
        "trades": report.trades,
        "legs": [_leg_json(leg) for leg in report.legs],
    }


@router.get("")
async def pnl(
    symbol: str | None = None,
    a: str = "binance",
    b: str = "aster",
    hours: float = Query(default=24.0, gt=0, le=720),
) -> dict:
    try:
        report = await pnl_report(symbol.upper() if symbol else None, a, b, hours, with_open=True)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return _json(report)
