"""Портфель ручных позиций: CRUD и расчёт доходности."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from .. import portfolio as pf
from ..exchanges import ExchangeError
from ..portfolio_market import KINDS, TAKER_FEES, market, symbol_of, venues

router = APIRouter(prefix="/api/portfolio", tags=["portfolio"])

LEG_FIELDS = {
    "side": "side", "venue": "venue", "kind": "kind", "qty": "qty", "openPrice": "open_price",
    "leverage": "leverage", "openFee": "open_fee", "yieldApr": "yield_apr",
    "closePrice": "close_price", "closeFee": "close_fee",
}


def _s(value: Any) -> str | None:
    return None if value is None else str(value)


def _leg_in(data: dict[str, Any]) -> dict[str, Any]:
    return {py: data.get(js) for js, py in LEG_FIELDS.items() if js in data}


def _position_in(body: dict[str, Any], pos_id: str, created_at: float | None = None) -> pf.Position:
    try:
        pos = pf.position_from({
            "id": pos_id,
            "base": str(body.get("base", "")).strip().upper().removesuffix("USDT"),
            "opened_at": float(body.get("openedAt") or time.time()),
            "note": str(body.get("note") or ""),
            "status": body.get("status") or "open",
            "closed_at": body.get("closedAt"),
            "created_at": created_at or time.time(),
            "legs": [_leg_in(l) for l in body.get("legs", [])],
        })
    except (ArithmeticError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"неверное число: {exc}") from exc
    problem = pf.validate(pos)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    return pos


def _leg_out(leg: pf.Leg, r: pf.LegResult) -> dict[str, Any]:
    return {
        **{js: _s(getattr(leg, py)) if py not in ("side", "venue", "kind") else getattr(leg, py)
           for js, py in LEG_FIELDS.items()},
        "price": _s(r.price),
        "priceReference": r.price_reference,
        "notional": _s(r.notional),
        "margin": _s(r.margin),
        "pnl": _s(r.pnl),
        "pnlPct": _s(r.pnl_pct),
        "funding": _s(r.funding),
        "fundingEstimated": r.funding_estimated,
        "fundingPayments": r.funding_payments,
        "fundingRateDayPct": _s(r.funding_rate_day_pct),
        "staking": _s(r.staking),
        "fees": _s(r.fees),
        "feesEstimated": r.fees_estimated,
        "error": r.error,
    }


def _position_out(pos: pf.Position, res: pf.Result) -> dict[str, Any]:
    return {
        "id": pos.id,
        "base": pos.base,
        "symbol": pos.symbol,
        "openedAt": pos.opened_at,
        "closedAt": pos.closed_at,
        "status": pos.status,
        "draft": pos.draft,
        "note": pos.note,
        "days": res.days,
        "legs": [_leg_out(leg, r) for leg, r in zip(pos.legs, res.legs)],
        "pnl": _s(res.pnl),
        "funding": _s(res.funding),
        "staking": _s(res.staking),
        "fees": _s(res.fees),
        "margin": _s(res.margin),
        "profit": _s(res.profit),
        "aprPct": _s(res.apr_pct),
        "incomeAprNowPct": _s(res.income_apr_now_pct),
        "entrySpreadPct": _s(res.entry_spread_pct),
        "spreadNowPct": _s(res.spread_now_pct),
        "delta": _s(res.delta),
    }


async def _out(pos: pf.Position) -> dict[str, Any]:
    return _position_out(pos, await pf.evaluate(pos, market))


@router.get("/meta")
async def meta() -> dict:
    return {
        "venues": list(venues()),
        "kinds": list(KINDS),
        "spotVenues": [v for v in venues() if v != "variational"],
        "takerFees": {f"{v}:{k}": str(rate) for (v, k), rate in TAKER_FEES.items()},
    }


@router.get("/price")
async def price(base: str, venue: str, kind: str = "futures") -> dict:
    """Текущая цена — подставить в форму как цену входа."""
    try:
        quote = await market.price(venue, kind, symbol_of(base))
    except (ExchangeError, Exception) as exc:
        raise HTTPException(status_code=502, detail=f"{venue} {kind} {base}: {exc}") from exc
    return {"price": str(quote.price), "reference": quote.reference}


@router.get("")
async def list_positions(status: str = Query(default="open")) -> list[dict]:
    positions = [p for p in await asyncio.to_thread(pf.store().all) if p.status == status]
    positions.sort(key=lambda p: p.opened_at, reverse=True)
    return list(await asyncio.gather(*(_out(p) for p in positions)))


@router.post("")
async def create(body: dict) -> dict:
    pos = _position_in(body, pf.new_id())
    await asyncio.to_thread(pf.store().save, pos)
    return await _out(pos)


def _get(pos_id: str) -> pf.Position:
    pos = pf.store().get(pos_id)
    if pos is None:
        raise HTTPException(status_code=404, detail="позиция не найдена")
    return pos


@router.put("/{pos_id}")
async def update(pos_id: str, body: dict) -> dict:
    old = _get(pos_id)
    pos = _position_in({"status": old.status, "closedAt": old.closed_at, **body}, pos_id, old.created_at)
    await asyncio.to_thread(pf.store().save, pos)
    return await _out(pos)


@router.delete("/{pos_id}")
async def delete(pos_id: str) -> dict:
    if not await asyncio.to_thread(pf.store().delete, pos_id):
        raise HTTPException(status_code=404, detail="позиция не найдена")
    return {"deleted": pos_id}


@router.post("/{pos_id}/duplicate")
async def duplicate(pos_id: str) -> dict:
    """Копия — как черновик для похожей позиции: цены и объёмы переносятся,
    закрытие сбрасывается."""
    old = _get(pos_id)
    copy = pf.Position(
        id=pf.new_id(), base=old.base, opened_at=time.time(), note=old.note,
        legs=[pf.Leg(**{**leg.__dict__, "close_price": None, "close_fee": None}) for leg in old.legs],
    )
    await asyncio.to_thread(pf.store().save, copy)
    return await _out(copy)


@router.post("/{pos_id}/close")
async def close(pos_id: str, body: dict | None = None) -> dict:
    """Закрыть: цены выхода — из тела или текущие рыночные."""
    body = body or {}
    pos = _get(pos_id)
    if pos.draft:
        raise HTTPException(status_code=400, detail="черновик нельзя закрыть — сначала заполните объёмы и цены")
    given = body.get("legs") or [{} for _ in pos.legs]
    for leg, data in zip(pos.legs, given):
        close_price = data.get("closePrice")
        if close_price in (None, ""):
            try:
                close_price = (await market.price(leg.venue, leg.kind, pos.symbol)).price
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"цену выхода {leg.venue} не получить: {exc}") from exc
        leg.close_price = Decimal(str(close_price))
        leg.close_fee = None if data.get("closeFee") in (None, "") else Decimal(str(data["closeFee"]))
    pos.status = "closed"
    pos.closed_at = float(body.get("closedAt") or time.time())
    await asyncio.to_thread(pf.store().save, pos)
    return await _out(pos)


@router.post("/{pos_id}/reopen")
async def reopen(pos_id: str) -> dict:
    pos = _get(pos_id)
    pos.status, pos.closed_at = "open", None
    for leg in pos.legs:
        leg.close_price = leg.close_fee = None
    await asyncio.to_thread(pf.store().save, pos)
    return await _out(pos)
