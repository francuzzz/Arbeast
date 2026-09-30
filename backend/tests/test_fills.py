"""Журнал порций: фактические комиссии из истории начислений."""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from app import fills
from app.exchanges import register_adapter, reset_adapters
from app.exchanges.base import Income

D = Decimal


def test_commission_goes_to_the_nearest_fill_not_before_it():
    """龙虾USDT 19.09: четыре порции через две секунды. Широкое окно посчитало
    бы одну комиссию дважды — каждое начисление достаётся ближайшей порции."""
    fill_times = [100.0, 102.0, 105.0, 107.0]
    rows = [(99.8, "USDT", D("-0.01")), (101.9, "USDT", D("-0.02")),
            (104.7, "USDT", D("-0.03")), (106.9, "USDT", D("-0.04"))]
    got = fills.assign(fill_times, rows)
    assert got == {0: {"USDT": D("-0.01")}, 1: {"USDT": D("-0.02")},
                   2: {"USDT": D("-0.03")}, 3: {"USDT": D("-0.04")}}


def test_commission_far_from_any_fill_is_not_taken():
    """BTWUSDT 20.09: откуп лишней ноги в 17:19 — за пять минут до порции.
    Его комиссия к порции не относится."""
    got = fills.assign([1000.0], [(1000.0 - 283, "USDT", D("-0.036")), (999.5, "USDT", D("-0.024"))])
    assert got == {0: {"USDT": D("-0.024")}}


class IncomeOnly:
    def __init__(self, name: str, rows: list[Income]):
        self.name = name
        self.rows = rows
        self.calls = 0

    async def income(self, symbol=None, income_type=None, start_time=None, limit=100):
        self.calls += 1
        return [r for r in self.rows if r.symbol == symbol and r.time >= (start_time or 0)]

    async def ticker(self, symbol):
        class T:
            price = D("0.7")
        return T()


async def test_enrich_writes_both_legs_and_converts_foreign_asset(tmp_path):
    reset_adapters()
    path = tmp_path / "fills.jsonl"
    fills.configure(path)
    try:
        ts = time.time() - 60
        ms = int(ts * 1000)
        binance = IncomeOnly("binance", [Income("binance", "BTWUSDT", "COMMISSION", D("-0.0361"), "USDT", ms - 400)])
        aster = IncomeOnly("aster", [Income("aster", "BTWUSDT", "COMMISSION", D("-0.02"), "ASTER", ms - 300)])
        register_adapter("binance", binance)
        register_adapter("aster", aster)
        fills.append(fills.FillRecord(
            id="j-1", job_id="j", network="mainnet", origin="manual", symbol="BTWUSDT", ts=ts,
            reduce_only=False, long_exchange="aster", short_exchange="binance",
            buy_qty=D(100), buy_price=D("0.71945"), sell_qty=D(100), sell_price=D("0.721068"),
            spread_pct=D("0.2249"), fee_pct=D("0.18"),
        ))
        assert await fills.enrich("mainnet") == 1
        [row] = fills.read("mainnet")
        assert row.enriched
        assert row.commissions == {"binance": {"USDT": D("-0.0361")}, "aster": {"ASTER": D("-0.02")}}
        assert row.commission_usdt == D("-0.0361") + D("-0.02") * D("0.7")
        # Второй проход биржу не дёргает: всё уже подобрано
        assert await fills.enrich("mainnet") == 0
        assert binance.calls == 1
    finally:
        fills.configure(None)
        reset_adapters()


async def test_enrich_waits_while_exchange_has_not_shown_commission_yet(tmp_path):
    reset_adapters()
    fills.configure(tmp_path / "fills.jsonl")
    try:
        register_adapter("binance", IncomeOnly("binance", []))
        register_adapter("aster", IncomeOnly("aster", []))
        fills.append(fills.FillRecord(
            id="j-1", job_id="j", network="mainnet", origin="manual", symbol="BTWUSDT", ts=time.time() - 60,
            reduce_only=False, long_exchange="aster", short_exchange="binance",
            buy_qty=D(1), buy_price=D(1), sell_qty=D(1), sell_price=D(1), spread_pct=D(0), fee_pct=D(0),
        ))
        assert await fills.enrich("mainnet") == 0
        assert not fills.read("mainnet")[0].enriched
    finally:
        fills.configure(None)
        reset_adapters()


def test_entry_fees_sum_entries_since_open_and_estimate_missing(tmp_path):
    """Комиссии входа позиции с бирж: заливы с момента входа. Выходы и
    прошлые круги не в счёт; у порции без подобранных комиссий — оценка по
    половине ставки круга."""
    fills.configure(tmp_path / "fills.jsonl")

    def rec(i: int, ts: float, reduce_only=False, commission=None):
        return fills.FillRecord(
            id=f"j-{i}", job_id="j", network="mainnet", origin="manual", symbol="ATOMUSDT",
            ts=ts, reduce_only=reduce_only, long_exchange="binance", short_exchange="aster",
            buy_qty=D("10"), buy_price=D("4"), sell_qty=D("10"), sell_price=D("4"),
            spread_pct=D("0.3"), fee_pct=D("0.2"),
            commission_usdt=commission, enriched=commission is not None,
        )

    try:
        fills.append(rec(1, 100.0, commission=D("-1")))                  # прошлый круг
        fills.append(rec(2, 150.0, reduce_only=True, commission=D("-1")))  # его выход
        fills.append(rec(3, 200.0, commission=D("-0.05")))
        fills.append(rec(4, 210.0))                                       # без комиссий: 40 × 0.1 %
        total, estimated = fills.entry_fees("mainnet", "ATOMUSDT", 199.0)
        assert total == D("0.09")
        assert estimated
        total, estimated = fills.entry_fees("mainnet", "ATOMUSDT", 205.0)
        assert (total, estimated) == (D("0.04"), True)
    finally:
        fills.configure(None)


def test_open_since_starts_after_the_last_full_exit(tmp_path):
    """Вход ручного залива — первая порция серии, начатой после полного выхода."""
    fills.configure(tmp_path / "fills.jsonl")

    def rec(i: int, ts: float, qty: str, reduce_only=False, symbol="ATOMUSDT"):
        return fills.FillRecord(
            id=f"j-{i}", job_id="j", network="mainnet", origin="manual", symbol=symbol,
            ts=ts, reduce_only=reduce_only, long_exchange="binance", short_exchange="aster",
            buy_qty=D(qty), buy_price=D("4"), sell_qty=D(qty), sell_price=D("4"),
            spread_pct=D("0.3"), fee_pct=D("0.2"),
        )

    try:
        fills.append(rec(1, 100.0, "10"))
        fills.append(rec(2, 110.0, "10", reduce_only=True))   # круг закрыт
        fills.append(rec(3, 200.0, "10"))
        fills.append(rec(4, 210.0, "5", reduce_only=True))    # частичный выход — вход прежний
        fills.append(rec(5, 220.0, "10"))
        fills.append(rec(6, 300.0, "7", symbol="EDGEUSDT"))
        fills.append(rec(7, 310.0, "7", reduce_only=True, symbol="EDGEUSDT"))
        assert fills.open_since("mainnet") == {"ATOMUSDT": 200.0}
    finally:
        fills.configure(None)


def test_binance_leverage_comes_from_initial_margin_in_v3():
    """/fapi/v3/positionRisk без поля leverage: 龙虾 показывал «фьюч 0×»."""
    from app.exchanges.binance import _leverage

    assert _leverage({"notional": "-69.67", "positionInitialMargin": "23.2233"}) == D(3)
    assert _leverage({"leverage": "5"}) == D(5)
    assert _leverage({"notional": "0", "initialMargin": "0"}) == D(0)
