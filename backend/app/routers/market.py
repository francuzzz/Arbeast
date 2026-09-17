"""Публичные рыночные данные — работают без ключей."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from ..exchanges import ExchangeError, get_adapter, get_stream, list_adapters

router = APIRouter(prefix="/api/market", tags=["market"])


@router.get("/exchanges")
async def exchanges() -> list[dict]:
    out = []
    for name in list_adapters():
        adapter = get_adapter(name)
        out.append(
            {
                "name": name,
                "hasCredentials": adapter.has_credentials,
                "readOnly": adapter.read_only,
                "testnet": adapter.is_testnet,
            }
        )
    return out


@router.get("/limits")
async def limits() -> list[dict]:
    """Своя частота запросов к биржам и паузы предохранителя."""
    out = []
    for name in list_adapters():
        breaker = get_adapter(name).rate_limit
        out.append(
            {
                "exchange": name,
                "requestsLastMin": breaker.requests_last_min,
                "usedWeight1m": breaker.last_used_weight,
                "pausedSec": round(breaker.remaining_sec),
                "hard": breaker.hard,
                "strikes": breaker.strikes,
                "reason": breaker.reason if breaker.remaining_sec > 0 else None,
                "topPaths": dict(list(breaker.requests_by_path().items())[:8]),
            }
        )
    return out


@router.get("/streams")
async def streams() -> list[dict]:
    """Состояние WebSocket-стримов: подключены ли и насколько свежи данные."""
    out = []
    for name in list_adapters():
        stream = get_stream(name)
        if stream is None:
            out.append({"exchange": name, "supported": False})
            continue
        out.append(
            {
                "exchange": name,
                "supported": True,
                "connected": stream.connected,
                "url": stream.ws_url,
                "symbols": sorted(stream._symbols),
                "lagMs": int(stream.lag_sec * 1000),
                "maxLagMs1m": int(stream.max_lag_sec_1m * 1000),
                "books": {
                    sym: {"ageMs": int(snap.age_sec * 1000), "lagMs": int(snap.lag_sec * 1000),
                          "bid": str(snap.best_bid or 0), "ask": str(snap.best_ask or 0)}
                    for sym, snap in stream._books.items()
                },
                "lastError": stream.last_error,
            }
        )
    return out


@router.get("/{exchange}/symbols")
async def symbols(exchange: str) -> list[dict]:
    try:
        markets = await get_adapter(exchange).load_markets()
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return [
        {
            "symbol": m.symbol,
            "base": m.base,
            "quote": m.quote,
            "tickSize": str(m.tick_size),
            "stepSize": str(m.step_size),
            "minQty": str(m.min_qty),
            "minNotional": str(m.min_notional),
        }
        for m in sorted(markets.values(), key=lambda m: m.symbol)
    ]


@router.get("/{exchange}/ticker")
async def ticker(exchange: str, symbol: str = Query(...)) -> dict:
    try:
        t = await get_adapter(exchange).ticker(symbol.upper())
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"exchange": exchange, "symbol": t.symbol, "price": str(t.price)}


@router.get("/{exchange}/depth")
async def depth(exchange: str, symbol: str = Query(...), limit: int = 20) -> dict:
    try:
        book = await get_adapter(exchange).order_book(symbol.upper(), limit)
    except ExchangeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "exchange": exchange,
        "symbol": book.symbol,
        "bids": [[str(p), str(q)] for p, q in book.bids],
        "asks": [[str(p), str(q)] for p, q in book.asks],
    }
