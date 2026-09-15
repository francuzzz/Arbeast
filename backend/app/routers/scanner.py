"""Сканер спредов и алерты по нему."""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..alerts import Alert, AlertConfig, get_alert, list_alerts, start_alert, stop_alert
from ..exchanges import ExchangeError
from ..scanner import ScanRow, scan, shared_symbols
from ..universe import DEFAULT_FILTER, DEFAULT_LIMIT, DEFAULT_MIN_VOLUME_USD, MAX_LIMIT
from .universe import resolve

router = APIRouter(prefix="/api/scanner", tags=["scanner"])


def _row_json(r: ScanRow) -> dict:
    return {
        "symbol": r.symbol,
        "direction": r.direction,
        "longExchange": r.long_exchange,
        "shortExchange": r.short_exchange,
        "qty": str(r.qty),
        "notional": str(r.notional),
        "grossPct": str(r.gross_pct),
        "feePct": str(r.fee_pct),
        "netPct": str(r.net_pct),
        "exitCostPct": str(r.exit_cost_pct),
        "roundNetPct": str(r.round_net_pct),
        "reversePct": str(r.reverse_pct),
        "funding24hPct": str(r.funding_24h_pct),
        "fillableQty": str(r.fillable_qty),
        "isFillable": r.is_fillable,
        "priceMismatch": r.price_mismatch,
        "source": r.source,
        "bookAgeMs": r.book_age_ms,
        "reference": (
            {
                "exchange": r.reference.exchange,
                "markPrice": str(r.reference.mark_price),
                "funding24hPct": str(r.reference.funding_24h_pct),
                "fundingRatePct": str(r.reference.funding_rate_pct),
                "fundingIntervalHours": r.reference.funding_interval_hours,
                "priceDiffPct": str(r.reference.price_diff_pct),
            }
            if r.reference
            else None
        ),
    }


@router.get("/symbols")
async def symbols(a: str = "binance", b: str = "aster") -> list[str]:
    try:
        return await shared_symbols(a, b)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/spreads")
async def spreads(
    a: str = "binance",
    b: str = "aster",
    notional: Decimal = Query(default=Decimal("100"), gt=0),
    ref: str | None = None,
    filter: str = Query(default=DEFAULT_FILTER),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    minVolumeUsd: Decimal = Query(default=DEFAULT_MIN_VOLUME_USD, ge=0),
    symbols: str | None = None,
    pinned: str | None = None,
    usdtOnly: bool = True,
) -> list[dict]:
    """Спреды по выборке пар, лучшие сверху.

    Сканируется не весь рынок, а выборка по фильтру: на боевой сети общих пар
    около 400, и полный обход — сотни запросов за проход.
    """
    sel = await resolve(a, b, filter, limit, minVolumeUsd, symbols, pinned, usdtOnly)
    if not sel.symbols:
        # Пустой список нельзя отдавать в scan: там он означал бы «выборку по
        # умолчанию», а человек выбрал свой список и ещё ничего не ввёл.
        return []
    try:
        # Широкий отбор меняет выборку на ходу — стаканы только из стримов, без REST
        rows = await scan(
            a, b, notional, symbols=sel.symbols, reference=ref, allow_rest=filter != "wide"
        )
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return [_row_json(r) for r in rows]


class AlertRequest(BaseModel):
    minRoundPct: Decimal = Decimal("0.05")
    notional: Decimal = Field(default=Decimal("100"), gt=0)
    exchangeA: str = "binance"
    exchangeB: str = "aster"
    symbols: list[str] | None = None
    pollIntervalSec: float = Field(default=5.0, gt=0)
    cooldownSec: float = Field(default=120.0, ge=0)
    requireFillable: bool = True


def _alert_json(a: Alert) -> dict:
    cfg = a.config
    return {
        "id": a.id,
        "status": a.status.value,
        "minRoundPct": str(cfg.min_round_pct),
        "notional": str(cfg.notional),
        "exchanges": [cfg.exchange_a, cfg.exchange_b],
        "cooldownSec": cfg.cooldown_sec,
        "requireFillable": cfg.require_fillable,
        "scannedAt": a.scanned_at,
        "bestNow": _row_json(a.best_now) if a.best_now else None,
        "error": a.error,
        "startedAt": a.started_at,
        "hits": [
            {
                "ts": h.ts,
                "symbol": h.symbol,
                "grossPct": str(h.gross_pct),
                "netPct": str(h.net_pct),
                "roundNetPct": str(h.round_net_pct),
                "qty": str(h.qty),
                "longExchange": h.long_exchange,
                "shortExchange": h.short_exchange,
            }
            for h in a.hits[-40:]
        ],
    }


@router.post("/alerts")
async def create_alert(req: AlertRequest) -> dict:
    config = AlertConfig(
        min_round_pct=req.minRoundPct,
        notional=req.notional,
        exchange_a=req.exchangeA,
        exchange_b=req.exchangeB,
        symbols=[s.upper() for s in req.symbols] if req.symbols else None,
        poll_interval_sec=req.pollIntervalSec,
        cooldown_sec=req.cooldownSec,
        require_fillable=req.requireFillable,
    )
    return _alert_json(start_alert(config))


@router.get("/alerts")
async def alerts() -> list[dict]:
    return [_alert_json(a) for a in list_alerts()]


@router.post("/alerts/{alert_id}/stop")
async def stop(alert_id: str) -> dict:
    if not stop_alert(alert_id):
        raise HTTPException(status_code=404, detail="алерт не найден")
    return {"stopped": alert_id}
