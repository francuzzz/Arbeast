"""Режим маржи: кросс по умолчанию, у каждой биржи свой способ."""

from __future__ import annotations

from decimal import Decimal

from app.exchanges.base import margin_mode_of
from app.exchanges.gate import GateFutures


def test_binance_v3_isolated_is_seen_by_isolated_wallet():
    """В /fapi/v3/positionRisk поля marginType нет."""
    assert margin_mode_of({"isolatedWallet": "0", "isolatedMargin": "0"}) == "cross"
    assert margin_mode_of({"isolatedWallet": "12.4", "isolatedMargin": "12.1"}) == "isolated"
    assert margin_mode_of({"marginType": "cross"}) == "cross"
    assert margin_mode_of({"marginType": "isolated"}) == "isolated"


async def test_gate_cross_leverage_is_zero_with_limit(monkeypatch):
    """UAI 02.10.2026: leverage=3 у Gate — это изолированная маржа."""
    gate = GateFutures(testnet=True)
    sent = []

    async def fake(method, path, params=None, signed=False, body=None):
        sent.append((method, path, params, body))
        return {}

    monkeypatch.setattr(gate, "_request", fake)
    await gate.set_leverage("UAIUSDT", 3)
    await gate.set_leverage("UAIUSDT", 3, cross=False)
    assert sent[0][2] == {"leverage": "0", "cross_leverage_limit": "3"}
    assert sent[1][2] == {"leverage": "3"}


async def test_gate_switches_open_isolated_position_to_cross(monkeypatch):
    gate = GateFutures(testnet=True)
    sent = []
    position = {"contract": "BTW_USDT", "size": 2, "leverage": "3", "cross_leverage_limit": "10",
                "entry_price": "1.39", "mark_price": "1.45", "unrealised_pnl": "13", "liq_price": "1.0088"}

    async def fake(method, path, params=None, signed=False, body=None):
        sent.append((method, path, body))
        if path.startswith("/futures/usdt/positions/BTW_USDT") and method == "GET":
            return position
        if method == "GET":
            return [position]
        return {}

    async def mult(symbol):
        return Decimal(100)

    monkeypatch.setattr(gate, "_request", fake)
    monkeypatch.setattr(gate, "_multiplier", mult)
    [held] = await gate.positions("BTWUSDT")
    assert held.margin_mode == "isolated" and held.raw["liquidationPrice"] == "1.0088"
    await gate.set_margin_mode("BTWUSDT", cross=True)
    assert ("POST", "/futures/usdt/positions/cross_mode", {"mode": "CROSS", "contract": "BTW_USDT"}) in sent

    position["leverage"] = "0"
    sent.clear()
    await gate.set_margin_mode("BTWUSDT", cross=True)
    assert all(m == "GET" for m, _, _ in sent), "уже в кроссе — менять нечего"
