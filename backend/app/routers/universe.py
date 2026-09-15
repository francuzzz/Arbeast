"""Отбор пар: какие инструменты сканировать."""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query

from ..exchanges import ExchangeError
from ..universe import (
    DEFAULT_FILTER,
    DEFAULT_LIMIT,
    DEFAULT_MIN_VOLUME_USD,
    MAX_LIMIT,
    Candidate,
    Selection,
    normalize_symbol,
    select,
)

router = APIRouter(prefix="/api/universe", tags=["universe"])


def parse_symbols(raw: str | None) -> list[str] | None:
    """«btcusdt,rez» → ["BTCUSDT", "REZUSDT"]."""
    if not raw:
        return None
    return [normalize_symbol(s) for s in raw.split(",") if s.strip()]


def _row_json(c: Candidate) -> dict:
    return {
        "symbol": c.symbol,
        "volumeUsd": str(c.volume_usd.quantize(Decimal(1))),
        "divergencePct": str(c.divergence_pct.quantize(Decimal("0.0001"))),
        "fundingGapPct": str(c.funding_gap_pct.quantize(Decimal("0.0001"))),
        "exitCostPct": str(c.exit_cost_pct.quantize(Decimal("0.0001"))),
        "movePct": str(c.move_pct.quantize(Decimal("0.01"))),
        "pinned": c.pinned,
        "mismatch": c.mismatch,
        "estimateRoundPct": (
            str(c.estimate_round_pct.quantize(Decimal("0.0001")))
            if c.estimate_round_pct is not None
            else None
        ),
    }


def selection_json(sel: Selection, a: str = "binance", b: str = "aster") -> dict:
    from ..prescreen import get_prescreen

    return {
        "filter": sel.filter,
        "limit": sel.limit,
        "totalShared": sel.total_shared,
        "eligible": sel.eligible,
        "rows": [_row_json(r) for r in sel.rows],
        "mismatched": list(sel.mismatched),
        "note": sel.note,
        "wide": get_prescreen(a, b).status() if sel.filter == "wide" else None,
    }


async def resolve(
    a: str,
    b: str,
    filter: str,
    limit: int,
    min_volume_usd: Decimal,
    symbols: str | None,
    pinned: str | None = None,
    usdt_only: bool = True,
) -> Selection:
    """Выборка с переводом ошибок в HTTP — общий путь для сканера и этого роутера."""
    try:
        return await select(
            a, b, filter, limit, min_volume_usd, parse_symbols(symbols),
            pinned=parse_symbols(pinned), usdt_only=usdt_only,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("")
async def get_universe(
    a: str = "binance",
    b: str = "aster",
    filter: str = Query(default=DEFAULT_FILTER),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    minVolumeUsd: Decimal = Query(default=DEFAULT_MIN_VOLUME_USD, ge=0),
    symbols: str | None = None,
    pinned: str | None = None,
    usdtOnly: bool = True,
) -> dict:
    sel = await resolve(a, b, filter, limit, minVolumeUsd, symbols, pinned, usdtOnly)
    return selection_json(sel, a, b)
