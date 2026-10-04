"""Управление заливкой спреда."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..executor import SpreadJob, SpreadJobConfig, get_job, list_jobs, start_job, stop_job
from ..network import SwitchRefused

router = APIRouter(prefix="/api/executor", tags=["executor"])


class StartRequest(BaseModel):
    symbol: str
    totalQty: Decimal = Field(gt=0)
    partQty: Decimal = Field(gt=0)
    exchangeA: str = "binance"
    exchangeB: str = "aster"
    intervalSec: float = Field(default=1.0, ge=0)
    triggerSpreadPct: Decimal = Decimal("0.05")
    direction: str | None = None
    orderStyle: str = "IOC"
    # null — ноги разом; имя биржи — сначала IOC на ней, потом рыночный хедж
    firstLeg: str | None = None
    maxSlippagePct: Decimal = Decimal("0.02")
    leverage: int | None = None
    # «cross» или «isolated»
    marginMode: Literal["cross", "isolated"] = "cross"
    # Коридор TP/SL на биржах после входа, ±%; null — не ставить
    protectPct: Decimal | None = Field(default=Decimal("35"), gt=0, lt=100)
    pollIntervalSec: float = Field(default=0.05, gt=0)
    timeoutSec: float | None = None
    reduceOnly: bool = False
    makerExchange: str | None = None
    makerTimeoutSec: float = Field(default=30.0, gt=0)
    makerPollSec: float = Field(default=0.3, gt=0)
    repegTicks: int = Field(default=1, ge=0)
    makerImproveTicks: int = Field(default=1, ge=0)
    maxEmptyParts: int = Field(default=3, ge=1)


def _job_json(job: SpreadJob) -> dict:
    cfg = job.config
    return {
        "id": job.id,
        "status": job.status.value,
        "symbol": cfg.symbol,
        "exchanges": [cfg.exchange_a, cfg.exchange_b],
        "totalQty": str(cfg.total_qty),
        "partQty": str(cfg.part_qty),
        "triggerSpreadPct": str(cfg.trigger_spread_pct),
        "orderStyle": cfg.order_style,
        "firstLeg": cfg.first_leg,
        "reduceOnly": cfg.reduce_only,
        "direction": cfg.direction,
        "metricLabel": job.metric_label,
        "lastMetricPct": str(job.last_metric_pct) if job.last_metric_pct is not None else None,
        "lastMetricNetPct": (
            str(job.last_metric_net_pct) if job.last_metric_net_pct is not None else None
        ),
        "makerExchange": cfg.maker_exchange,
        "filledQty": str(job.filled_qty),
        "progressPct": str(
            (job.filled_qty / cfg.total_qty * 100).quantize(Decimal("0.01"))
            if cfg.total_qty
            else 0
        ),
        "avgBuyPrice": str(job.avg_buy_price),
        "avgSellPrice": str(job.avg_sell_price),
        "avgSpreadPct": str(job.avg_spread_pct),
        "avgFeePct": str(job.avg_fee_pct),
        "avgNetSpreadPct": str(job.avg_net_spread_pct),
        "residualDelta": str(job.residual_delta),
        "parts": len(job.fills),
        "error": job.error,
        "unhedged": job.unhedged,
        "startedAt": job.started_at,
        "finishedAt": job.finished_at,
        "fills": [
            {
                "index": f.index,
                "ts": f.ts,
                "direction": f.direction,
                "longExchange": f.long_exchange,
                "shortExchange": f.short_exchange,
                "buyPrice": str(f.buy_price),
                "buyQty": str(f.buy_qty),
                "sellPrice": str(f.sell_price),
                "sellQty": str(f.sell_qty),
                "spreadPct": str(f.spread_pct),
                "realizedSpreadPct": str(f.realized_spread_pct),
                "realizedNetSpreadPct": str(f.realized_net_spread_pct),
                "feePct": str(f.fee_pct),
                "residualDelta": str(f.residual_delta),
            }
            for f in job.fills
        ],
        "log": job.log[-50:],
    }


@router.post("/start")
async def start(req: StartRequest) -> dict:
    if req.partQty > req.totalQty:
        raise HTTPException(status_code=400, detail="partQty больше totalQty")
    if req.orderStyle not in ("IOC", "MARKET", "MAKER"):
        raise HTTPException(
            status_code=400, detail="orderStyle должен быть IOC, MARKET или MAKER"
        )

    config = SpreadJobConfig(
        symbol=req.symbol.upper(),
        total_qty=req.totalQty,
        part_qty=req.partQty,
        exchange_a=req.exchangeA,
        exchange_b=req.exchangeB,
        interval_sec=req.intervalSec,
        trigger_spread_pct=req.triggerSpreadPct,
        direction=req.direction,  # type: ignore[arg-type]
        order_style=req.orderStyle,  # type: ignore[arg-type]
        first_leg=req.firstLeg or None,
        max_slippage_pct=req.maxSlippagePct,
        leverage=req.leverage,
        margin_cross=req.marginMode == "cross",
        protect_pct=req.protectPct,
        poll_interval_sec=req.pollIntervalSec,
        timeout_sec=req.timeoutSec,
        reduce_only=req.reduceOnly,
        maker_exchange=req.makerExchange,
        maker_timeout_sec=req.makerTimeoutSec,
        maker_poll_sec=req.makerPollSec,
        repeg_ticks=req.repegTicks,
        maker_improve_ticks=req.makerImproveTicks,
        max_empty_parts=req.maxEmptyParts,
    )
    # Чужая нога на общей бирже: залив отклоняем, закрытие пускаем с
    # предупреждением — запирать выход из позиции нельзя
    from ..exchanges import ExchangeError
    from ..positions import foreign_legs, shared_leg_problem

    try:
        pair_legs, other_legs = await foreign_legs(config.symbol, config.exchange_a, config.exchange_b)
    except ExchangeError as exc:
        if not config.reduce_only:
            raise HTTPException(status_code=409, detail=f"залив не начат: {exc}") from exc
        pair_legs, other_legs = {}, {}
    problem = shared_leg_problem(config.symbol, pair_legs, other_legs)
    if problem and not config.reduce_only:
        raise HTTPException(status_code=409, detail=f"залив не начат: {problem}")

    try:
        job = start_job(config)
    except SwitchRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if problem:
        job.note(
            f"!! {problem}. Закрытие идёт, но объём по общей бирже может задеть и ту связку — "
            "проверьте позиции после"
        )
    return _job_json(job)


@router.get("/jobs")
async def jobs() -> list[dict]:
    return [_job_json(j) for j in list_jobs()]


@router.get("/jobs/{job_id}")
async def job(job_id: str) -> dict:
    found = get_job(job_id)
    if found is None:
        raise HTTPException(status_code=404, detail="задача не найдена")
    return _job_json(found)


@router.post("/jobs/{job_id}/stop")
async def stop(job_id: str) -> dict:
    if not stop_job(job_id):
        raise HTTPException(status_code=404, detail="задача не найдена")
    return {"stopped": job_id}


@router.get("/fills")
async def fills(symbol: str | None = None, origin: str | None = None, limit: int = 300) -> list[dict]:
    """Исполненные порции из журнала на диске: цены обеих ног по каждому входу.

    Переживает перезапуск и выкладку — в отличие от порций в самих задачах.
    """
    import asyncio

    from .. import fills as fills_journal
    from ..network import current

    rows = await asyncio.to_thread(
        fills_journal.read, current(), symbol.upper() if symbol else None, origin, max(1, min(limit, 2000))
    )
    # Комиссии порций подбираются из истории начислений в фоне: ответ не ждёт
    fills_journal.schedule_enrich(current())
    return [
        {
            "id": r.id,
            "jobId": r.job_id,
            "origin": r.origin,
            "symbol": r.symbol,
            "ts": r.ts,
            "reduceOnly": r.reduce_only,
            "longExchange": r.long_exchange,
            "shortExchange": r.short_exchange,
            "buyQty": str(r.buy_qty),
            "buyPrice": str(r.buy_price),
            "sellQty": str(r.sell_qty),
            "sellPrice": str(r.sell_price),
            "spreadPct": str(r.spread_pct),
            "feePct": str(r.fee_pct),
            "netPct": str(r.net_pct),
            "orderStyle": r.order_style,
            "backfilled": r.backfilled,
            "commissions": {
                ex: {asset: str(v) for asset, v in by_asset.items()} for ex, by_asset in r.commissions.items()
            },
            "commissionUsdt": None if r.commission_usdt is None else str(r.commission_usdt),
            "commissionsReady": r.enriched,
        }
        for r in rows
    ]
