"""Сканер и охотник обходят выборку пар, а не весь рынок."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.universe import Candidate, Selection

D = Decimal
ZERO = D(0)


def selection(symbols: list[str]) -> Selection:
    rows = [Candidate(s, ZERO, ZERO, ZERO, ZERO, ZERO) for s in symbols]
    return Selection("liquidity", 30, 400, len(rows), rows)


async def test_scan_without_a_list_takes_the_selection_not_the_whole_market(monkeypatch):
    """Полный обход 400 боевых пар довёл Aster до 429 — по умолчанию его нет."""
    from app import scanner

    scanned: list[str] = []

    async def fake_select(*args, **kwargs):
        return selection(["AAAUSDT", "BBBUSDT"])

    async def forbidden_shared(*args, **kwargs):
        raise AssertionError("скан без списка не должен запрашивать весь рынок")

    async def fake_scan_one(symbol, *args, **kwargs):
        scanned.append(symbol)
        return None

    monkeypatch.setattr("app.universe.select", fake_select)
    monkeypatch.setattr(scanner, "shared_symbols", forbidden_shared)
    monkeypatch.setattr(scanner, "_scan_one", fake_scan_one)

    await scanner.scan("binance", "aster", D("100"))

    assert sorted(scanned) == ["AAAUSDT", "BBBUSDT"]


async def test_empty_manual_list_scans_nothing(monkeypatch):
    """Пустой свой список — это «ничего», а не «выборка по умолчанию»."""
    from app.routers import scanner as scanner_router

    async def fake_resolve(*args, **kwargs):
        return Selection("manual", 30, 400, 0, [])

    async def forbidden_scan(*args, **kwargs):
        raise AssertionError("скан пустого списка не должен запускаться")

    monkeypatch.setattr(scanner_router, "resolve", fake_resolve)
    monkeypatch.setattr(scanner_router, "scan", forbidden_scan)

    rows = await scanner_router.spreads(
        a="binance", b="aster", notional=D("100"), ref=None,
        filter="manual", limit=30, minVolumeUsd=D("0"), symbols=None,
    )
    assert rows == []


async def test_hunter_scans_the_selection_plus_pairs_with_an_open_round(monkeypatch):
    """Пара могла выпасть из выборки, пока на ней идёт бумажный круг.

    Его всё равно надо досчитать, а для этого её строка должна быть в скане.
    """
    from app.hunter import Hunter, HunterConfig, HunterLoop, HunterShot

    async def fake_select(*args, **kwargs):
        return selection(["BTCUSDT", "ETHUSDT"])

    monkeypatch.setattr("app.universe.select", fake_select)

    hunter = Hunter(id="h", config=HunterConfig(take_profit_pct=D("0.2"), dry_run=True))
    hunter.busy["LSKUSDT"] = HunterShot(
        ts=0.0, symbol="LSKUSDT", net_pct=ZERO, gross_pct=ZERO, qty=D("1"),
        long_exchange="binance", short_exchange="aster", job_id="r", dry=True,
    )
    loop = HunterLoop(hunter)

    assert await loop._targets() == ["BTCUSDT", "ETHUSDT", "LSKUSDT"]


async def test_hunter_with_an_explicit_list_ignores_the_filter(monkeypatch):
    from app.hunter import Hunter, HunterConfig, HunterLoop

    async def forbidden_select(*args, **kwargs):
        raise AssertionError("явный список не должен подменяться выборкой")

    monkeypatch.setattr("app.universe.select", forbidden_select)

    cfg = HunterConfig(take_profit_pct=D("0.2"), symbols=["solusdt"], universe_filter="manual")
    loop = HunterLoop(Hunter(id="h", config=cfg))

    assert await loop._targets() == ["SOLUSDT"]


def test_hunter_refuses_bad_universe_settings():
    from app.hunter import HunterConfig

    with pytest.raises(ValueError, match="фильтр"):
        HunterConfig(take_profit_pct=D("0.2"), universe_filter="moon").validate()
    with pytest.raises(ValueError, match="своего списка"):
        HunterConfig(take_profit_pct=D("0.2"), universe_filter="manual").validate()
    with pytest.raises(ValueError, match="от 1 до"):
        HunterConfig(take_profit_pct=D("0.2"), universe_limit=500).validate()
