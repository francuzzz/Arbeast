"""Анализатор спредов: всплески сверх обычного уровня и фандинг в сторону сделки."""

from __future__ import annotations

import time

from fastapi import APIRouter, Query

from ..basis import BUCKET_SEC, RETENTION_DAYS, collector, store_for
from ..basis_analysis import MIN_Z, BasisRow, analyze
from ..exchanges.registry import list_adapters
from ..network import current

router = APIRouter(prefix="/api/basis", tags=["basis"])


def _f(value: float | None, digits: int = 4) -> str | None:
    return None if value is None else f"{value:.{digits}f}"


def _status_json() -> dict:
    st = collector.status
    return {
        "network": st.network or current(),
        "running": st.running,
        "samples": st.samples,
        "lastSampleAt": st.last_sample_at,
        "pairs": st.pairs,
        "bucketsWritten": st.buckets_written,
        "lastError": st.last_error,
        "exchangeErrors": {k: v for k, v in st.exchanges.items() if v},
        "exchanges": list(collector.exchanges),
        "bucketSec": BUCKET_SEC,
        "retentionDays": RETENTION_DAYS,
    }


def _row_json(r: BasisRow) -> dict:
    return {
        "symbol": r.symbol,
        "exchangeA": r.ex_a,
        "exchangeB": r.ex_b,
        "buckets": r.buckets,
        "coveragePct": _f(r.coverage * 100, 0),
        "baselinePct": _f(r.baseline_pct),
        "sigmaPct": _f(r.sigma_pct),
        "p10Pct": _f(r.p10_pct),
        "p90Pct": _f(r.p90_pct),
        "nowPct": _f(r.now_pct),
        "deviationPct": _f(r.deviation_pct),
        "z": _f(r.z, 2),
        "longExchange": r.long_exchange,
        "shortExchange": r.short_exchange,
        "entryPct": _f(r.entry_pct),
        "exitCostPct": _f(r.exit_cost_pct),
        "edgePct": _f(r.edge_pct),
        "spikesLikeNow": r.spikes_like_now,
        "maxDeviationPct": _f(r.max_deviation_pct),
        "carry7dPct": _f(r.carry_7d_pct),
        "carry30dPct": _f(r.carry_30d_pct),
        "positiveShare30dPct": _f(r.positive_share_30d * 100 if r.positive_share_30d is not None else None, 0),
        "carryNowPct": _f(r.carry_now_pct),
        "fundingOk": r.funding_ok,
        "spikeOk": r.spike_ok,
        "signal": r.signal,
    }


@router.get("/status")
async def status() -> dict:
    return _status_json()


@router.get("/analyze")
async def analyze_endpoint(
    window: int = Query(default=7, ge=1, le=30),
    exchanges: str | None = Query(default=None, description="через запятую; пары бирж только из них"),
    minZ: float = Query(default=0, ge=0),
    signalsOnly: bool = False,
    fundingOnly: bool = False,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict:
    rows = await analyze(window)
    wanted = {e.strip() for e in exchanges.split(",")} if exchanges else set(list_adapters())
    picked = [
        r
        for r in rows
        if r.ex_a in wanted
        and r.ex_b in wanted
        and abs(r.z) >= minZ
        and (not signalsOnly or r.signal)
        and (not fundingOnly or r.funding_ok)
    ]
    return {
        "status": _status_json(),
        "window": window,
        "minZ": MIN_Z,
        "analyzed": len(rows),
        "signals": sum(1 for r in rows if r.signal),
        "rows": [_row_json(r) for r in picked[:limit]],
    }


@router.get("/pair")
async def pair(
    symbol: str,
    a: str,
    b: str,
    window: int = Query(default=7, ge=1, le=RETENTION_DAYS),
) -> dict:
    """Корзины расхождения по паре — для графика."""
    since = int(time.time()) - window * 86400
    import asyncio

    rows = await asyncio.to_thread(store_for(current()).pair, symbol.upper(), a, b, since)
    return {
        "symbol": symbol.upper(),
        "exchangeA": a,
        "exchangeB": b,
        "buckets": [
            {
                "ts": r.ts,
                "midPct": _f(r.mid_mean),
                "minPct": _f(r.mid_min),
                "maxPct": _f(r.mid_max),
                "longAMaxPct": _f(r.long_a_max),
                "longBMaxPct": _f(r.long_b_max),
                "exitPct": _f(r.exit_mean),
            }
            for r in rows
        ],
    }
