"""Приватные данные аккаунта — требуют ключей из .env."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..exchanges import ExchangeError, get_adapter

router = APIRouter(prefix="/api/account", tags=["account"])


def _dec(value) -> str | None:
    return None if value is None else str(value)


@router.get("/capital")
async def capital() -> dict:
    """Капитал по всем биржам с ключами — независимо от выбранной пары."""
    from ..capital import capital as collect

    cap = await collect()
    return {
        "wallet": str(cap.wallet),
        "unrealized": str(cap.unrealized),
        "equity": str(cap.equity),
        "available": str(cap.available),
        "used": str(cap.used),
        "notional": str(cap.notional),
        "leverage": _dec(cap.leverage),
        "venues": [
            {
                "exchange": v.exchange,
                "error": v.error,
                "wallet": _dec(v.account and v.account.wallet),
                "unrealized": _dec(v.account and v.account.unrealized),
                "equity": _dec(v.account and v.account.equity),
                "available": _dec(v.account and v.account.available),
                "used": _dec(v.account and v.account.used),
                "maintenanceMargin": _dec(v.account and v.account.maintenance_margin),
                "maintenanceRatioPct": _dec(v.account and v.account.maintenance_ratio),
                "freePct": _dec(v.free_pct),
                "notional": str(v.notional),
                "leverage": _dec(v.leverage),
                "positions": v.positions,
            }
            for v in cap.venues
        ],
        "warnings": cap.warnings,
        "transfers": [
            {"from": t.source, "to": t.target, "amount": str(t.amount), "reason": t.reason}
            for t in cap.transfers
        ],
    }


@router.get("/capital/history")
async def capital_history(hours: float = 24 * 7) -> dict:
    """Снимки капитала за окно. hours<=0 — вся история."""
    import asyncio
    import time

    from ..capital_history import SNAPSHOT_SEC, store_for, with_result
    from ..network import current

    since = 0 if hours <= 0 else int(time.time() - hours * 3600)
    snaps = await asyncio.to_thread(store_for(current()).series, since)
    return {"stepSec": SNAPSHOT_SEC, "points": with_result(snaps)}


@router.get("/income")
async def income() -> dict:
    """Фандинг, закрытый PnL и комиссии по всем биржам: окна, дни, монеты."""
    from ..income_stats import WINDOWS, income_report

    rep = await income_report()

    def totals(t) -> dict:
        return {
            "funding": str(t.funding),
            "realized": str(t.realized),
            "commission": str(t.commission),
            "net": str(t.net),
        }

    return {
        "windows": {w: {"days": WINDOWS[w], **totals(t)} for w, t in rep.windows.items()},
        "byExchange": {ex: totals(t) for ex, t in rep.by_exchange.items()},
        "bySymbol": sorted(
            ({"symbol": s, **{w: str(v) for w, v in by_w.items()}} for s, by_w in rep.by_symbol.items()),
            key=lambda row: -abs(float(row["30d"])),
        ),
        "pairs": sorted(
            ({"symbol": s, "windows": {w: totals(t) for w, t in by_w.items()}} for s, by_w in rep.pairs.items()),
            key=lambda row: -abs(float(row["windows"]["30d"]["net"])),
        ),
        "daily": [{"day": day, **totals(t)} for day, t in sorted(rep.daily.items())],
        "errors": rep.errors,
        "truncated": rep.truncated,
    }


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
