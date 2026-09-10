"""Приватные данные аккаунта — требуют ключей из .env."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..exchanges import ExchangeError, get_adapter

router = APIRouter(prefix="/api/account", tags=["account"])


@router.get("/{exchange}/balance")
async def balance(exchange: str) -> dict:
    try:
        data = await get_adapter(exchange).balance()
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {k: str(v) for k, v in data.items() if v}


@router.get("/{exchange}/positions")
async def positions(exchange: str, symbol: str | None = None) -> list[dict]:
    try:
        data = await get_adapter(exchange).positions(symbol.upper() if symbol else None)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return [
        {
            "exchange": p.exchange,
            "symbol": p.symbol,
            "side": p.side,
            "qty": str(p.qty),
            "entryPrice": str(p.entry_price),
            "markPrice": str(p.mark_price),
            "unrealizedPnl": str(p.unrealized_pnl),
            "leverage": str(p.leverage),
        }
        for p in data
    ]


@router.get("/{exchange}/orders")
async def open_orders(exchange: str, symbol: str | None = None) -> list[dict]:
    try:
        data = await get_adapter(exchange).open_orders(symbol.upper() if symbol else None)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return [
        {
            "exchange": o.exchange,
            "symbol": o.symbol,
            "orderId": o.order_id,
            "clientOrderId": o.client_order_id,
            "side": o.side,
            "type": o.type,
            "status": o.status,
            "price": str(o.price),
            "qty": str(o.qty),
            "filledQty": str(o.filled_qty),
        }
        for o in data
    ]
