"""Фандинг-фарм: кандидаты со стабильной разницей ставок и история по паре."""

from __future__ import annotations

import math
from itertools import accumulate

from fastapi import APIRouter, HTTPException, Query

from ..exchanges import ExchangeError
from ..funding_farm import (
    HISTORY_DAYS,
    MIN_COVERAGE,
    FarmRow,
    _now_ms,
    collector,
    farm,
    pair_days,
    store_for,
)
from ..network import current

router = APIRouter(prefix="/api/funding", tags=["funding"])


def _f(value: float | None, digits: int = 4) -> str | None:
    return None if value is None else f"{value:.{digits}f}"


def _status_json() -> dict:
    st = collector.status
    return {
        "network": st.network or current(),
        "running": st.running,
        "busy": st.busy,
        "pairsTotal": st.pairs_total,
        "pairsReady": st.pairs_ready,
        "requests": st.requests,
        "lastCycleAt": st.last_cycle_at,
        "lastError": st.last_error,
        "historyDays": HISTORY_DAYS,
    }


def _row_json(r: FarmRow) -> dict:
    return {
        "symbol": r.symbol,
        "longExchange": r.long_exchange,
        "shortExchange": r.short_exchange,
        "days": r.days,
        "avgDailyPct": _f(r.avg_daily_pct),
        "aprPct": _f(r.apr_pct, 2),
        "positiveSharePct": _f(r.positive_share * 100, 1),
        "stdevDailyPct": _f(r.stdev_daily_pct),
        "worstDayPct": _f(r.worst_day_pct),
        "worstStreakDays": r.worst_streak_days,
        "totalPct": _f(r.total_pct),
        "nowDailyPct": _f(r.now_daily_pct),
        "roundCostPct": _f(r.round_cost_pct),
        "breakevenDays": _f(r.breakeven_days, 1),
        "intervalLongH": r.interval_long_h,
        "intervalShortH": r.interval_short_h,
        "volumeUsd": _f(r.volume_usd, 0),
        "exitCostPct": _f(r.exit_cost_pct),
        "entrySpreadPct": _f(r.entry_spread_pct),
        "anomaly": r.anomaly,
    }


@router.get("/status")
async def status() -> dict:
    return _status_json()


@router.get("/farm")
async def farm_endpoint(
    a: str = "binance",
    b: str = "aster",
    window: int = Query(default=30, ge=3, le=HISTORY_DAYS),
    minSharePct: float = Query(default=80, ge=0, le=100),
    minVolumeUsd: float = Query(default=200_000, ge=0),
    anomalies: bool = False,
    limit: int = Query(default=100, ge=1, le=300),
) -> dict:
    """Пары со стабильной разницей фандинга, самые доходные сверху."""
    try:
        rows = await farm(a, b, window)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # Пара с тремя днями общей истории не «стабильная», а неизвестная
    min_days = max(3, math.ceil(window * MIN_COVERAGE))
    eligible = [
        r
        for r in rows
        if r.days >= min_days
        and r.avg_daily_pct > 0
        and r.positive_share * 100 >= minSharePct
        and r.volume_usd >= minVolumeUsd
        and (anomalies or not r.anomaly)
    ]
    eligible.sort(key=lambda r: r.avg_daily_pct, reverse=True)
    return {
        "status": _status_json(),
        "window": window,
        "minDays": min_days,
        "analyzed": len(rows),
        "eligible": len(eligible),
        "rows": [_row_json(r) for r in eligible[:limit]],
    }


@router.get("/pair")
async def pair(
    symbol: str,
    a: str = "binance",
    b: str = "aster",
    days: int = Query(default=30, ge=3, le=HISTORY_DAYS),
) -> dict:
    """Суточная разница ставок по паре — для графика."""
    symbol = symbol.upper()
    store = store_for(current())
    series = pair_days(store.load(a, symbol), store.load(b, symbol), a, b, days, _now_ms())
    if series is None:
        return {"symbol": symbol, "longExchange": a, "shortExchange": b, "days": []}
    return {
        "symbol": symbol,
        "longExchange": series.long_exchange,
        "shortExchange": series.short_exchange,
        "days": [
            {
                "day": day,
                "longPct": _f(lp, 5),
                "shortPct": _f(sp, 5),
                "gapPct": _f(gap, 5),
                "cumPct": _f(cum, 5),
            }
            for day, lp, sp, gap, cum in zip(
                series.days,
                series.long_pct,
                series.short_pct,
                series.gap_pct,
                accumulate(series.gap_pct),
            )
        ],
    }
