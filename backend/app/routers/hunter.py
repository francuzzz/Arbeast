"""Охотник: автоматический вход по найденному спреду."""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..journal import HuntSummary, Round, load_rounds, summarize
from ..routers.scanner import _row_json
from ..hunter import (
    HARD_MAX_LEVERAGE,
    Hunter,
    HunterConfig,
    get_hunter,
    list_hunters,
    start_hunter,
    stop_hunter,
)
from ..network import SwitchRefused
from ..universe import normalize_symbol

router = APIRouter(prefix="/api/hunter", tags=["hunter"])


class HunterRequest(BaseModel):
    minRoundPct: Decimal = Decimal("0.24")
    notional: Decimal = Field(default=Decimal("100"), gt=0)
    # Если задана — номинал ноги считается от неё и плеча, а notional не нужен
    marginPerPosition: Decimal | None = Field(default=None, gt=0)
    exchangeA: str = "binance"
    exchangeB: str = "aster"
    symbols: list[str] | None = None
    universeFilter: str = "mixed"
    universeLimit: int = Field(default=30, ge=1, le=50)
    minVolumeUsd: Decimal = Field(default=Decimal(200_000), ge=0)
    pinned: list[str] | None = None
    usdtOnly: bool = True
    maxPositions: int = Field(default=3, ge=1, le=20)
    orderStyle: str = "IOC"
    # null — ноги разом; имя биржи — сначала IOC на ней, потом рыночный хедж
    firstLeg: str | None = None
    maxSlippagePct: Decimal = Decimal("0.05")
    dryRun: bool = False
    maxExitCostPct: Decimal | None = Field(default=None, gt=0)
    leverage: int = Field(default=3, ge=1, le=HARD_MAX_LEVERAGE)
    maxLeverage: int = Field(default=10, ge=1, le=HARD_MAX_LEVERAGE)
    parts: int = Field(default=1, ge=1)
    intervalSec: float = Field(default=0.0, ge=0)
    pollIntervalSec: float = Field(default=2.0, gt=0)
    # Пороги выхода — обязателен хотя бы один
    takeProfitPct: Decimal | None = None
    takeProfitUsdt: Decimal | None = None
    stopLossPct: Decimal | None = None
    stopLossUsdt: Decimal | None = None
    guardOrderStyle: str = "IOC"
    # Запас на исполнение выхода поверх комиссий и перехода через спред
    exitSlippageBufferPct: Decimal = Field(default=Decimal("0.2"), ge=0)
    # Пары с большим 15-минутным ходом за сутки пропускаем; 0 — не фильтровать
    maxMove15mPct: Decimal = Field(default=Decimal("3"), ge=0)


def _json(s: Hunter) -> dict:
    cfg = s.config
    return {
        "id": s.id,
        "status": s.status.value,
        "minRoundPct": str(cfg.min_round_pct),
        "notional": str(cfg.notional),
        "legNotional": str(cfg.leg_notional),
        "marginPerPosition": (
            str(cfg.margin_per_position) if cfg.margin_per_position is not None else None
        ),
        "marginPerLeg": str(cfg.margin_per_leg),
        "marginBudgetPerExchange": str(cfg.margin_budget_per_exchange),
        "leverage": cfg.leverage,
        "maxLeverage": cfg.max_leverage,
        "liquidationMovePct": str(cfg.liquidation_move_pct),
        "exchanges": [cfg.exchange_a, cfg.exchange_b],
        "maxPositions": cfg.max_positions,
        "orderStyle": cfg.order_style,
        "firstLeg": cfg.first_leg,
        "exitSlippageBufferPct": str(cfg.exit_slippage_buffer_pct),
        "maxMove15mPct": str(cfg.max_move_15m_pct),
        "skips": dict(sorted(s.skips.items(), key=lambda kv: kv[1], reverse=True)),
        "guardOrderStyle": cfg.guard_order_style,
        "dryRun": cfg.dry_run,
        "universeFilter": cfg.universe_filter,
        "universeLimit": cfg.universe_limit,
        "minVolumeUsd": str(cfg.min_volume_usd),
        "pinned": cfg.pinned or [],
        "usdtOnly": cfg.usdt_only,
        "maxExitCostPct": (
            str(cfg.max_exit_cost_pct) if cfg.max_exit_cost_pct is not None else None
        ),
        "takeProfitPct": str(cfg.take_profit_pct) if cfg.take_profit_pct is not None else None,
        "takeProfitUsdt": str(cfg.take_profit_usdt) if cfg.take_profit_usdt is not None else None,
        "stopLossPct": str(cfg.stop_loss_pct) if cfg.stop_loss_pct is not None else None,
        "stopLossUsdt": str(cfg.stop_loss_usdt) if cfg.stop_loss_usdt is not None else None,
        "scannedAt": s.scanned_at,
        "bestNow": _row_json(s.best_now) if s.best_now else None,
        "busy": sorted(s.busy),
        "error": s.error,
        "startedAt": s.started_at,
        "finishedAt": s.finished_at,
        "shots": [
            {
                "ts": sh.ts,
                "symbol": sh.symbol,
                "netPct": str(sh.net_pct),
                "grossPct": str(sh.gross_pct),
                "qty": str(sh.qty),
                "longExchange": sh.long_exchange,
                "shortExchange": sh.short_exchange,
                "jobId": sh.job_id,
                "guardId": sh.guard_id,
            }
            for sh in s.shots[-40:]
        ],
        "log": s.log[-40:],
    }


@router.post("/start")
async def start(req: HunterRequest) -> dict:
    if req.orderStyle not in ("IOC", "MARKET", "MAKER"):
        raise HTTPException(status_code=400, detail="orderStyle должен быть IOC, MARKET или MAKER")

    config = HunterConfig(
        min_round_pct=req.minRoundPct,
        notional=req.notional,
        margin_per_position=req.marginPerPosition,
        exchange_a=req.exchangeA,
        exchange_b=req.exchangeB,
        symbols=[s.upper() for s in req.symbols] if req.symbols else None,
        universe_filter=req.universeFilter,
        universe_limit=req.universeLimit,
        min_volume_usd=req.minVolumeUsd,
        pinned=[normalize_symbol(s) for s in req.pinned if s.strip()] if req.pinned else None,
        usdt_only=req.usdtOnly,
        max_positions=req.maxPositions,
        order_style=req.orderStyle,  # type: ignore[arg-type]
        first_leg=req.firstLeg or None,
        max_slippage_pct=req.maxSlippagePct,
        dry_run=req.dryRun,
        max_exit_cost_pct=req.maxExitCostPct,
        leverage=req.leverage,
        max_leverage=req.maxLeverage,
        parts=req.parts,
        interval_sec=req.intervalSec,
        poll_interval_sec=req.pollIntervalSec,
        take_profit_pct=req.takeProfitPct,
        take_profit_usdt=req.takeProfitUsdt,
        stop_loss_pct=req.stopLossPct,
        stop_loss_usdt=req.stopLossUsdt,
        guard_order_style=req.guardOrderStyle,  # type: ignore[arg-type]
        exit_slippage_buffer_pct=req.exitSlippageBufferPct,
        max_move_15m_pct=req.maxMove15mPct,
    )
    # Проверяем до запуска: отказ ответом на кнопку понятнее, чем охотник,
    # который появился в списке и тут же упал.
    try:
        config.validate()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        return _json(start_hunter(config))
    except SwitchRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _round_json(r: Round) -> dict:
    return {
        "id": r.id,
        "hunterId": r.hunter_id,
        "symbol": r.symbol,
        "longExchange": r.long_exchange,
        "shortExchange": r.short_exchange,
        "qty": str(r.qty),
        "legNotional": str(r.leg_notional),
        "leverage": r.leverage,
        "entryTs": r.entry_ts,
        "entryNetPct": str(r.entry_net_pct),
        "entryGrossPct": str(r.entry_gross_pct),
        "entryRoundPct": str(r.entry_round_pct) if r.entry_round_pct is not None else None,
        "exitTs": r.exit_ts,
        "exitReason": r.exit_reason,
        "isClosed": r.is_closed,
        "dry": r.dry,
        "filled": r.filled,
        "durationSec": r.duration_sec,
        "netUsdt": str(r.net_usdt) if r.net_usdt is not None else None,
        "realizedUsdt": str(r.realized_usdt) if r.realized_usdt is not None else None,
        "fundingUsdt": str(r.funding_usdt) if r.funding_usdt is not None else None,
        "commissions": {a: str(v) for a, v in r.commissions.items()},
    }


def _summary_json(s: HuntSummary) -> dict:
    return {
        "rounds": s.rounds,
        "closed": s.closed,
        "unfilled": s.unfilled,
        "wins": s.wins,
        "losses": s.losses,
        "winRatePct": str(s.win_rate_pct),
        "netUsdt": str(s.net_usdt),
        "bestUsdt": str(s.best_usdt) if s.best_usdt is not None else None,
        "worstUsdt": str(s.worst_usdt) if s.worst_usdt is not None else None,
        "commissions": {a: str(v) for a, v in s.commissions.items()},
        "avgDurationSec": s.avg_duration_sec,
    }


class TuneRequest(BaseModel):
    """Что можно поменять у работающего охотника, не останавливая его."""

    minRoundPct: Decimal | None = Field(default=None, gt=0)
    maxMove15mPct: Decimal | None = Field(default=None, ge=0)
    maxExitCostPct: Decimal | None = Field(default=None, gt=0)
    minVolumeUsd: Decimal | None = Field(default=None, ge=0)


@router.post("/{hunter_id}/settings")
async def tune(hunter_id: str, req: TuneRequest) -> dict:
    """Подправить пороги на ходу: остановка охотника ради этого не нужна.

    Меняются только условия отбора. Размер позиции, плечо и план выхода
    остаются прежними: они уже записаны в открытые позиции и сторожей.
    """
    found = get_hunter(hunter_id)
    if found is None:
        raise HTTPException(status_code=404, detail="охотник не найден")
    cfg = found.config
    changes = []
    for field_name, value, label in (
        ("min_round_pct", req.minRoundPct, "порог за круг"),
        ("max_move_15m_pct", req.maxMove15mPct, "предел хода за 15 мин"),
        ("max_exit_cost_pct", req.maxExitCostPct, "предел стоимости выхода"),
        ("min_volume_usd", req.minVolumeUsd, "порог объёма"),
    ):
        if value is None or getattr(cfg, field_name) == value:
            continue
        changes.append(f"{label}: {getattr(cfg, field_name)} → {value}")
        setattr(cfg, field_name, value)
    if changes:
        from ..hunter import remember_hunter

        remember_hunter(found)   # чтобы перезапуск поднял новые пороги, а не старые
        found.note("настройки изменены на ходу — " + "; ".join(changes))
    return _json(found)


@router.get("/history")
async def history(limit: int = Query(default=100, ge=1, le=1000)) -> dict:
    """История кругов из журнала — она переживает перезапуск, в отличие от
    состояния охотника в памяти."""
    # Сводка считается по всей истории, а список отдаётся страницей: иначе
    # «итог всех кругов» в интерфейсе означал бы «итог последних limit кругов»
    # и молча начал бы врать, как только кругов станет больше страницы.
    rounds = load_rounds()
    # Круги следопыта считаются отдельно: сложить их с настоящими значило бы
    # приписать себе деньги, которых не было.
    s = summarize([r for r in rounds if not r.dry])
    paper = summarize([r for r in rounds if r.dry])
    return {
        "rounds": [_round_json(r) for r in rounds[:limit]],
        "summary": _summary_json(s),
        "paperSummary": _summary_json(paper),
    }


@router.get("/list")
async def hunters() -> list[dict]:
    return [_json(s) for s in list_hunters()]


@router.get("/{hunter_id}")
async def one(hunter_id: str) -> dict:
    found = get_hunter(hunter_id)
    if found is None:
        raise HTTPException(status_code=404, detail="охотник не найден")
    return _json(found)


@router.post("/{hunter_id}/stop")
async def stop(
    hunter_id: str,
    stopGuards: bool = Query(default=False, description="снять ли защиту с открытых позиций"),
) -> dict:
    if not stop_hunter(hunter_id, stop_guards=stopGuards):
        raise HTTPException(status_code=404, detail="охотник не найден")
    return {"stopped": hunter_id, "guardsStopped": stopGuards}
