"""Защита позиции: take-profit и stop-loss по результату закрытия."""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..network import SwitchRefused
from ..protection import Guard, GuardConfig, get_guard, list_guards, start_guard, stop_guard

router = APIRouter(prefix="/api/protection", tags=["protection"])


class GuardRequest(BaseModel):
    symbol: str
    exchangeA: str = "binance"
    exchangeB: str = "aster"
    takeProfitPct: Decimal | None = None
    takeProfitUsdt: Decimal | None = None
    # Стоп задаётся положительным числом — это размер убытка
    stopLossPct: Decimal | None = None
    stopLossUsdt: Decimal | None = None
    orderStyle: str = "MARKET"
    partQty: Decimal | None = None
    intervalSec: float = Field(default=0.0, ge=0)
    pollIntervalSec: float = Field(default=2.0, gt=0)


def _guard_json(guard: Guard) -> dict:
    cfg = guard.config
    return {
        "id": guard.id,
        "status": guard.status.value,
        "symbol": cfg.symbol,
        "exchanges": [cfg.exchange_a, cfg.exchange_b],
        "takeProfitPct": str(cfg.take_profit_pct) if cfg.take_profit_pct is not None else None,
        "takeProfitUsdt": str(cfg.take_profit_usdt) if cfg.take_profit_usdt is not None else None,
        "stopLossPct": str(cfg.stop_loss_pct) if cfg.stop_loss_pct is not None else None,
        "stopLossUsdt": str(cfg.stop_loss_usdt) if cfg.stop_loss_usdt is not None else None,
        "orderStyle": cfg.order_style,
        "netPnl": str(guard.net_pnl),
        "netPct": str(guard.net_pct),
        "qty": str(guard.qty),
        "reason": guard.reason,
        "jobId": guard.job_id,
        "armed": guard.armed,
        "closeAttempts": guard.close_attempts,
        "error": guard.error,
        "startedAt": guard.started_at,
        "finishedAt": guard.finished_at,
        "log": guard.log[-30:],
    }


@router.post("/start")
async def start(req: GuardRequest) -> dict:
    if req.orderStyle not in ("IOC", "MARKET", "MAKER"):
        raise HTTPException(
            status_code=400, detail="orderStyle должен быть IOC, MARKET или MAKER"
        )
    config = GuardConfig(
        symbol=req.symbol.upper(),
        exchange_a=req.exchangeA,
        exchange_b=req.exchangeB,
        take_profit_pct=req.takeProfitPct,
        take_profit_usdt=req.takeProfitUsdt,
        stop_loss_pct=req.stopLossPct,
        stop_loss_usdt=req.stopLossUsdt,
        order_style=req.orderStyle,  # type: ignore[arg-type]
        part_qty=req.partQty,
        interval_sec=req.intervalSec,
        poll_interval_sec=req.pollIntervalSec,
    )
    if not config.has_any_threshold:
        raise HTTPException(status_code=400, detail="задайте хотя бы один порог: TP или SL")
    try:
        return _guard_json(start_guard(config))
    except SwitchRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/guards")
async def guards() -> list[dict]:
    return [_guard_json(g) for g in list_guards()]


@router.get("/guards/{guard_id}")
async def guard(guard_id: str) -> dict:
    found = get_guard(guard_id)
    if found is None:
        raise HTTPException(status_code=404, detail="сторож не найден")
    return _guard_json(found)


@router.post("/guards/{guard_id}/stop")
async def stop(guard_id: str) -> dict:
    if not stop_guard(guard_id):
        raise HTTPException(status_code=404, detail="сторож не найден")
    return {"stopped": guard_id}
