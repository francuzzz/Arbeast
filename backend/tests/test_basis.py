"""История спредов и анализатор всплесков."""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from app import basis
from app.basis import Bucket, BasisCollector, BasisStore, BucketRow, Sample, measure
from app.basis_analysis import MIN_Z, analyze_pair, carry

DAY_MS = 86_400_000


def test_measure_signs_and_costs():
    # A: 100.0/100.2, B: 101.0/101.2 — B дороже, выгодно купить на A и продать на B
    mid, long_a, long_b, exit_cost = measure(100.0, 100.2, 101.0, 101.2)
    assert mid == pytest.approx(-0.9950, abs=1e-3)
    assert long_a == pytest.approx((101.0 - 100.2) / 100.2 * 100)
    assert long_b < 0
    assert exit_cost == pytest.approx(0.2 / 100.6 * 100, abs=1e-6)


def test_measure_rejects_crossed_books_and_different_contracts():
    assert measure(100.2, 100.0, 101.0, 101.2) is None, "бид выше аска — мусор, а не цена"
    assert measure(100.0, 100.1, 110.0, 110.1) is None, "10% — это разные контракты"


def test_store_round_trip(tmp_path):
    store = BasisStore(tmp_path / "b.sqlite")
    bucket = Bucket()
    for mid in (1.0, 3.0):
        bucket.add(Sample(0, mid, 0.5, -1.5, 0.05))
    store.write(900, {("LSKUSDT", "bybit", "gate"): bucket})
    store.write(1800, {("LSKUSDT", "bybit", "gate"): bucket})

    rows = store.pair("LSKUSDT", "bybit", "gate", 0)
    assert [r.ts for r in rows] == [900, 1800]
    assert rows[0].mid_mean == 2.0 and rows[0].mid_min == 1.0 and rows[0].mid_max == 3.0
    assert store.prune(1000) == 1
    assert list(store.series(0)) == [("LSKUSDT", "bybit", "gate")]


class TopsAdapter:
    def __init__(self, tops):
        self.tops = tops

    async def book_tickers(self):
        return [{"symbol": s, "bidPrice": str(b), "askPrice": str(a)} for s, (b, a) in self.tops.items()]


async def test_collector_buckets_samples_and_flushes_on_rollover(tmp_path, monkeypatch):
    from app import universe

    basis.configure_root(tmp_path)
    clock = [900.0 * 10 + 1]
    adapters = {
        "bybit": TopsAdapter({"LSKUSDT": (1.035, 1.036)}),
        "gate": TopsAdapter({"LSKUSDT": (1.000, 1.001)}),
    }
    monkeypatch.setattr(basis, "get_adapter", lambda name: adapters[name])

    class Cand:
        def __init__(self, symbol, volume):
            self.symbol, self.volume_usd, self.mismatch = symbol, Decimal(volume), False

    async def candidates(a, b):
        return [Cand("LSKUSDT", 1_000_000), Cand("DEADUSDT", 10)]

    monkeypatch.setattr(universe, "candidates", candidates)
    collector = BasisCollector(("bybit", "gate"), clock=lambda: clock[0])

    await collector.sample()
    clock[0] += 15
    adapters["bybit"].tops["LSKUSDT"] = (1.045, 1.046)
    await collector.sample()
    assert collector.status.pairs == 1, "мёртвый рынок не пишем"
    assert collector.latest[("LSKUSDT", "bybit", "gate")].mid == pytest.approx(4.35, abs=0.05)

    clock[0] = 900.0 * 11 + 1    # следующая корзина
    await collector.sample()
    rows = basis.store_for("testnet").pair("LSKUSDT", "bybit", "gate", 0)
    assert len(rows) == 1 and rows[0].n == 2 and rows[0].ts == 9000
    assert rows[0].mid_max > rows[0].mid_min
    basis.configure_root(None)


def rows_around(baseline: float, noise: float, count: int = 96 * 7) -> list[BucketRow]:
    out = []
    for i in range(count):
        mid = baseline + (noise if i % 2 else -noise)
        out.append(BucketRow(i * 900, 60, mid, mid - 0.01, mid + 0.01, 0.0, 0.0, 0.05))
    return out


def funding_rows(rate: float, days: int, now_ms: int, interval_h: int = 8) -> list[tuple[int, float]]:
    step = interval_h * 3_600_000
    start = (now_ms // DAY_MS - days) * DAY_MS
    return [(t, rate) for t in range(start, now_ms // DAY_MS * DAY_MS, step)]


def test_spike_over_a_standing_basis_with_paying_funding_is_a_signal():
    """LSK стоит на Bybit на 3.5% выше Gate неделями — это не сигнал. 4.5% — сигнал,
    если шорт Bybit и лонг Gate за это получают фандинг."""
    now_ms = 1_789_632_000_000
    rows = rows_around(3.5, 0.05)
    now = Sample(time.time(), 4.5, long_a=-4.6, long_b=4.4, exit=0.05)
    funding = {
        "bybit": funding_rows(0.0003, 40, now_ms),   # шорт на Bybit получает
        "gate": funding_rows(0.0001, 40, now_ms),    # лонг на Gate платит меньше
    }
    row = analyze_pair(("LSKUSDT", "bybit", "gate"), rows, now, 7, funding, {}, now_ms)

    assert row.baseline_pct == pytest.approx(3.5, abs=0.06)
    assert row.deviation_pct == pytest.approx(1.0, abs=0.06)
    assert row.z >= MIN_Z
    assert (row.short_exchange, row.long_exchange) == ("bybit", "gate")
    assert row.entry_pct == 4.4
    assert row.edge_pct == pytest.approx(1.0 - 0.16 - 0.1, abs=0.06)
    assert row.carry_30d_pct == pytest.approx((0.0003 - 0.0001) * 3 * 100)
    assert row.funding_ok and row.spike_ok and row.signal


def test_standing_basis_alone_is_not_a_signal():
    now_ms = 1_789_632_000_000
    rows = rows_around(3.5, 0.05)
    now = Sample(time.time(), 3.52, long_a=-3.6, long_b=3.4, exit=0.05)
    row = analyze_pair(("LSKUSDT", "bybit", "gate"), rows, now, 7, {}, {}, now_ms)
    assert not row.spike_ok and not row.signal


def test_spike_against_the_funding_is_not_a_signal():
    now_ms = 1_789_632_000_000
    rows = rows_around(0.0, 0.05)
    now = Sample(time.time(), 1.0, long_a=-1.1, long_b=0.9, exit=0.05)
    funding = {"bybit": funding_rows(-0.0005, 40, now_ms), "gate": funding_rows(0.0001, 40, now_ms)}
    row = analyze_pair(("XUSDT", "bybit", "gate"), rows, now, 7, funding, {}, now_ms)
    assert row.spike_ok and not row.funding_ok and not row.signal, "шорт Bybit платит фандинг"


def test_flat_pair_does_not_turn_a_tick_into_a_huge_spike():
    rows = rows_around(0.10, 0.0)
    now = Sample(time.time(), 0.13, long_a=0.0, long_b=0.0, exit=0.01)
    row = analyze_pair(("XUSDT", "bybit", "gate"), rows, now, 7, {}, {}, 1_789_632_000_000)
    assert row.z == pytest.approx(1.5), "сигма не ниже нижней границы"


def test_carry_counts_only_full_common_days():
    now_ms = 10 * DAY_MS + 5 * 3_600_000
    long_rows = funding_rows(0.0001, 5, now_ms)
    short_rows = funding_rows(0.0002, 3, now_ms)
    avg, share = carry(long_rows, short_rows, 7, now_ms)
    assert avg == pytest.approx(0.0001 * 3 * 100)
    assert share == 1.0
