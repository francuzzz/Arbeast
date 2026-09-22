"""Одна монета в двух связках с общей биржей: залив отклоняется."""

from __future__ import annotations

from decimal import Decimal

import pytest
from fake_exchange import FakeExchange
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.exchanges import register_adapter, reset_adapters
from app.executor import stop_all
from app.routers import executor as executor_router

D = Decimal


def setup_function() -> None:
    reset_adapters()


def exchanges(**positions: str) -> dict[str, FakeExchange]:
    out = {}
    for name, price in (("binance", "100.0"), ("aster", "101.0"), ("gate", "100.5")):
        ex = FakeExchange(name, price=D(price), open_position_qty=D(positions.get(name, "0")))
        register_adapter(name, ex)
        out[name] = ex
    return out


async def start(a: str, b: str, reduce_only: bool = False):
    app = FastAPI()
    app.include_router(executor_router.router)
    body = {
        "symbol": "BTCUSDT", "totalQty": "1", "partQty": "1", "exchangeA": a, "exchangeB": b,
        "triggerSpreadPct": "50", "reduceOnly": reduce_only, "timeoutSec": 0.05,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/executor/start", json=body)
    await stop_all()
    return resp


async def test_entry_on_a_pair_sharing_an_exchange_with_another_bundle_is_refused():
    """21.09.2026: Binance⇄Aster держит 龙虾, залив Gate⇄Aster по той же монете
    сложил бы шорты на Aster в одну позицию."""
    exs = exchanges(binance="2", aster="-2")
    resp = await start("gate", "aster")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "другая связка" in detail and "aster -2" in detail and "binance 2" in detail
    assert all(ex.orders == [] for ex in exs.values())


async def test_topping_up_the_same_bundle_is_allowed():
    """Доливка в ту же связку — позиции только на биржах этой пары."""
    exchanges(binance="2", aster="-2")
    resp = await start("binance", "aster")
    assert resp.status_code == 200


def test_pair_without_positions_is_free_even_if_the_coin_is_held_elsewhere():
    """Пара без общих бирж со связкой (скажем, Gate⇄Bybit при открытой
    Binance⇄Aster) ничему не мешает: биржи не складывают чужие позиции."""
    from app.positions import shared_leg_problem

    assert shared_leg_problem("BTCUSDT", {}, {"binance": D(2), "aster": D(-2)}) is None


async def test_close_is_not_blocked_but_warned():
    """Закрытие не запираем: выход из позиции важнее, в журнале — предупреждение."""
    exchanges(binance="2", aster="-2", gate="1")
    resp = await start("gate", "aster", reduce_only=True)
    assert resp.status_code == 200
    assert any("другая связка" in line for line in resp.json()["log"])


async def test_positions_are_collected_from_all_exchanges_whatever_pair_is_selected():
    """UAIUSDT 22.09.2026: связка Gate⇄Aster при выбранной паре Binance⇄Aster
    показывалась голой ногой Aster с перекосом −100. Позиции собираются со
    всех бирж с ключами, и связка идёт со своими двумя биржами."""
    from app.positions import all_spread_positions

    exchanges(gate="1", aster="-1")
    [pos] = await all_spread_positions(with_funding_history=False)
    assert {leg.exchange for leg in pos.legs} == {"gate", "aster"}
    assert pos.net_delta == 0


async def test_a_lonely_leg_is_shown_with_its_imbalance():
    """Нога без пары не прячется: видна с перекосом во весь объём."""
    from app.positions import all_spread_positions

    exchanges(aster="-1")
    [pos] = await all_spread_positions(with_funding_history=False)
    assert "aster" in {leg.exchange for leg in pos.legs}
    assert pos.net_delta == D("-1")
