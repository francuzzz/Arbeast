"""Анализатор спредов: всплески сверх обычного уровня и фандинг в сторону сделки."""

from __future__ import annotations

import time

from fastapi import APIRouter, Query

from ..basis import BUCKET_SEC, RETENTION_DAYS, SHORT_WINDOW_SEC, collector, store_for
from ..basis_analysis import ENTRY_Z, BasisRow, analyze
from ..basis_history import collector as history_collector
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
        "shortWindowSec": SHORT_WINDOW_SEC,
        "retentionDays": RETENTION_DAYS,
        "history": {
            "running": history_collector.status.running,
            "busy": history_collector.status.busy,
            "seriesTotal": history_collector.status.series_total,
            "seriesReady": history_collector.status.series_ready,
            "requests": history_collector.status.requests,
            "lastCycleAt": history_collector.status.last_cycle_at,
            "errors": history_collector.status.errors,
        },
    }


def _row_json(r: BasisRow) -> dict:
    share = lambda v: _f(v * 100 if v is not None else None, 0)
    return {
        "symbol": r.symbol,
        "exchangeA": r.ex_a,
        "exchangeB": r.ex_b,
        "score": r.score,
        "verdict": r.verdict,
        "parts": {k: round(v, 2) for k, v in r.parts.items()},
        "reasons": list(r.reasons),
        "historyPoints": r.history_points,
        "historySource": r.history_source,
        "baselinePct": _f(r.baseline_pct),
        "sigmaPct": _f(r.sigma_pct),
        "nearZeroSharePct": share(r.near_zero_share),
        "minPct": _f(r.min_pct),
        "maxPct": _f(r.max_pct),
        "nowPct": _f(r.now_pct),
        "deviationPct": _f(r.deviation_pct),
        "z": _f(r.z, 2),
        "shortMeanPct": _f(r.short_mean_pct),
        "shortSigmaPct": _f(r.short_sigma_pct),
        "shortDeviationPct": _f(r.short_deviation_pct),
        "shortZ": _f(r.short_z, 2),
        "shortPoints": r.short_points,
        "corr": _f(r.corr, 3),
        "beta": _f(r.beta, 3),
        "adfT": _f(r.adf_t, 2),
        "halfLifeH": _f(r.half_life_h, 1),
        "meanReverting": r.mean_reverting,
        "shortMeanPct": _f(r.short_mean_pct),
        "shortSigmaPct": _f(r.short_sigma_pct),
        "shortDeviationPct": _f(r.short_deviation_pct),
        "shortZ": _f(r.short_z, 2),
        "shortPoints": r.short_points,
        "longExchange": r.long_exchange,
        "shortExchange": r.short_exchange,
        "entryPct": _f(r.entry_pct),
        "exitCostPct": _f(r.exit_cost_pct),
        "edgePct": _f(r.edge_pct),
        "episodes": r.episodes,
        "revertedSharePct": share(r.reverted_share),
        "medianHoldH": _f(r.median_hold_h, 1),
        "worstHoldH": _f(r.worst_hold_h, 1),
        "worstAdversePct": _f(r.worst_adverse_pct),
        "likeNow": r.like_now,
        "trades": r.trades,
        "winSharePct": share(r.win_share),
        "avgNetPct": _f(r.avg_net_pct),
        "worstNetPct": _f(r.worst_net_pct),
        "carry7dPct": _f(r.carry_7d_pct),
        "carry30dPct": _f(r.carry_30d_pct),
        "positiveShare30dPct": share(r.positive_share_30d),
        "carryNowPct": _f(r.carry_now_pct),
        "volumeUsd": _f(r.volume_usd, 0),
        "fundingOk": r.funding_ok,
        "spikeOk": r.spike_ok,
        "signal": r.signal,
    }


@router.get("/status")
async def status() -> dict:
    return _status_json()


VERDICT_RANK = {"go": 3, "maybe": 2, "wait": 1, "no": 0}


@router.get("/analyze")
async def analyze_endpoint(
    exchanges: str | None = Query(default=None, description="через запятую; пары бирж только из них"),
    minScore: int = Query(default=0, ge=0, le=100),
    minZ: float = Query(default=0, ge=0),
    fundingOnly: bool = False,
    minVolumeUsd: float = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=2000),
) -> dict:
    rows = await analyze()
    wanted = {e.strip() for e in exchanges.split(",")} if exchanges else set(list_adapters())
    picked = [
        r
        for r in rows
        if r.ex_a in wanted
        and r.ex_b in wanted
        and r.score >= minScore
        and abs(r.z) >= minZ
        and (not fundingOnly or r.funding_ok)
        and (r.volume_usd or 0) >= minVolumeUsd
    ]
    return {
        "status": _status_json(),
        "minZ": ENTRY_Z,
        "analyzed": len(rows),
        "verdicts": {v: sum(1 for r in rows if r.verdict == v) for v in VERDICT_RANK},
        "rows": [_row_json(r) for r in picked[:limit]],
    }


@router.get("/pair")
async def pair(
    symbol: str,
    a: str,
    b: str,
    window: int = Query(default=30, ge=1, le=RETENTION_DAYS),
) -> dict:
    """Расхождение по паре для графика: по свечам за окно и по своим корзинам."""
    import asyncio

    from ..basis_analysis import divergence_series
    from ..basis_history import store_for as history_store_for

    symbol = symbol.upper()
    since = int(time.time()) - window * 86400
    network = current()
    rows, closes = await asyncio.gather(
        asyncio.to_thread(store_for(network).pair, symbol, a, b, since),
        asyncio.to_thread(lambda: dict(history_store_for(network).all())),
    )
    ca, cb = closes.get((a, symbol)), closes.get((b, symbol))
    candles = divergence_series(ca, cb) if ca is not None and cb is not None else []
    return {
        "symbol": symbol,
        "exchangeA": a,
        "exchangeB": b,
        "candles": [{"ts": ts, "pct": _f(v)} for ts, v in candles if ts >= since],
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
