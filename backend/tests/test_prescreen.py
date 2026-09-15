"""Широкий отбор: оценка по лучшим ценам всех пар и лучшие — в точный скан."""

from __future__ import annotations

from decimal import Decimal

import pytest
from fake_exchange import FakeExchange

from app import prescreen as ps
from app import spread, universe
from app.exchanges import register_adapter, reset_adapters
from app.universe import Candidate

D = Decimal
ZERO = D(0)


def setup_function() -> None:
    reset_adapters()
    universe._bulk_cache.clear()
    spread._funding_cache.clear()


def teardown_function() -> None:
    universe._bulk_cache.clear()
    spread._funding_cache.clear()


# --- оценка ---


def test_estimate_takes_the_better_direction_and_subtracts_costs():
    a = ps.Top(bid=100.00, ask=100.02, at=0)
    b = ps.Top(bid=100.60, ask=100.62, at=0)

    est = ps.estimate("XUSDT", a, b, fee_pct=0.16)

    assert est.direction == "A_LONG_B_SHORT"                   # купить дешевле на A, продать на B
    assert est.gross_pct == pytest.approx((100.60 - 100.02) / 100.02 * 100)
    assert est.exit_cost_pct == pytest.approx(0.02 / 100.31 * 100)
    assert est.round_pct == pytest.approx(est.gross_pct - 0.16 - est.exit_cost_pct)

    flipped = ps.estimate("XUSDT", b, a, fee_pct=0.16)
    assert flipped.direction == "B_LONG_A_SHORT"


def test_prices_apart_by_more_than_five_percent_are_not_a_spread():
    assert ps.estimate("MEMEUSDT", ps.Top(1.0, 1.01, 0), ps.Top(2.0, 2.02, 0)) is None


def test_poller_does_not_pass_off_old_prices_as_current():
    poller = ps.TopPoller("binance")
    poller.apply([{"symbol": "BTCUSDT", "bidPrice": "100", "askPrice": "100.1"}, {"symbol": "BAD"}], now=1000.0)

    assert poller.book("BTCUSDT", now=1000.0 + ps.MAX_BOOK_AGE_SEC - 0.1) is not None
    assert poller.book("BTCUSDT", now=1000.0 + ps.MAX_BOOK_AGE_SEC + 0.1) is None
    assert poller.book("BAD", now=1000.0) is None


# --- выборка ---


def cand(symbol: str, volume: str = "1000000", divergence: str = "0.1") -> Candidate:
    return Candidate(symbol, D(volume), D(divergence), ZERO, D("0.01"), ZERO)


def prepared(monkeypatch, cands: list[Candidate], quotes: dict[str, tuple[float, float]]) -> ps.Prescreen:
    """Прескрин с ценами: для пары — (бид A, бид B), спред стакана 0.01."""
    from app.network import current

    now = 5000.0
    pre = ps.Prescreen(clock=lambda: now)
    pre.network = current()
    monkeypatch.setattr(pre, "ensure_started", lambda: None)

    async def fake_candidates(a, b, usdt_only=True):
        return cands

    monkeypatch.setattr(universe, "candidates", fake_candidates)
    for symbol, (bid_a, bid_b) in quotes.items():
        pre.pollers["binance"].books[symbol] = ps.Top(bid_a, bid_a + 0.01, now)
        pre.pollers["aster"].books[symbol] = ps.Top(bid_b, bid_b + 0.01, now)
    return pre


async def test_whole_market_is_ranked_by_estimate(monkeypatch):
    cands = [cand("AUSDT"), cand("BUSDT"), cand("CUSDT"), cand("THINUSDT", volume="1000"), cand("MEMEUSDT", divergence="195")]
    quotes = {
        "AUSDT": (100.0, 100.1), "BUSDT": (100.0, 100.9), "CUSDT": (100.0, 100.5),
        "THINUSDT": (100.0, 103.0), "MEMEUSDT": (100.0, 100.0),
    }
    pre = prepared(monkeypatch, cands, quotes)

    rows, eligible, mismatched = await pre.top(limit=2, min_volume_usd=D("200000"))

    assert [r.symbol for r in rows] == ["BUSDT", "CUSDT"], "тонкая пара и разные контракты отсеяны"
    assert eligible == 3 and mismatched == ("MEMEUSDT",)
    assert rows[0].estimate_round_pct > rows[1].estimate_round_pct


async def test_recent_pick_stays_while_near_the_top(monkeypatch):
    """Хвост выборки не должен меняться каждую секунду — с ним менялись бы подписки."""
    cands = [cand(s) for s in ("AUSDT", "BUSDT", "CUSDT", "DUSDT", "EUSDT")]
    quotes = {"AUSDT": (100, 100.9), "BUSDT": (100, 100.8), "CUSDT": (100, 100.7), "DUSDT": (100, 100.6), "EUSDT": (100, 100.1)}
    pre = prepared(monkeypatch, cands, quotes)
    first, _, _ = await pre.top(limit=2, min_volume_usd=ZERO)
    assert [r.symbol for r in first] == ["AUSDT", "BUSDT"]

    # C обогнал B, но B всё ещё в верхних 2×2 — остаётся; E вне окна не попадает
    now = pre._clock()
    pre.pollers["aster"].books["CUSDT"] = ps.Top(100.95, 100.96, now)
    second, _, _ = await pre.top(limit=2, min_volume_usd=ZERO)
    assert [r.symbol for r in second] == ["CUSDT", "AUSDT", "BUSDT"]


async def test_not_ready_until_most_pairs_have_prices(monkeypatch):
    cands = [cand(s) for s in ("AUSDT", "BUSDT", "CUSDT")]
    pre = prepared(monkeypatch, cands, {"AUSDT": (100, 100.5)})

    assert await pre.top(limit=2, min_volume_usd=ZERO) is None


async def test_selection_falls_back_to_mixed_while_warming_up(monkeypatch):
    from app import prescreen

    async def shared(a, b):
        return ["BTCUSDT"]

    monkeypatch.setattr("app.scanner.shared_symbols", shared)
    ex = FakeExchange("binance", price=D("100"))
    ex.bulk = {
        "/fapi/v1/ticker/24hr": [{"symbol": "BTCUSDT", "quoteVolume": "5000000"}],
        "/fapi/v1/ticker/bookTicker": [{"symbol": "BTCUSDT", "bidPrice": "100", "askPrice": "100.1"}],
    }
    register_adapter("binance", ex)
    register_adapter("aster", ex)

    class Warming:
        async def top(self, *args, **kwargs):
            return None

    monkeypatch.setattr(prescreen, "get_prescreen", lambda a, b: Warming())
    sel = await universe.select(filter="wide")

    assert sel.filter == "wide" and sel.symbols == ["BTCUSDT"]
    assert sel.note and "прогревается" in sel.note


# --- точный скан без REST ---


async def test_scan_without_rest_skips_pairs_that_have_no_live_book():
    """Иначе каждая смена выборки стоила бы по четыре REST-запроса на пару."""
    from app import scanner

    a = FakeExchange("binance", price=D("100"))
    b = FakeExchange("aster", price=D("101"))
    register_adapter("binance", a)
    register_adapter("aster", b)
    rest_calls: list[str] = []
    for ex in (a, b):
        original = ex.order_book

        async def counted(symbol, limit=20, _orig=original, _name=ex.name):
            rest_calls.append(_name)
            return await _orig(symbol, limit)

        ex.order_book = counted  # type: ignore[assignment]

    assert await scanner.scan("binance", "aster", D("100"), symbols=["BTCUSDT"], allow_rest=False) == []
    assert rest_calls == []

    rows = await scanner.scan("binance", "aster", D("100"), symbols=["BTCUSDT"])
    assert len(rows) == 1 and rest_calls, "обычный скан по-прежнему откатывается на REST"


# --- фандинг ---


async def test_funding_comes_from_the_bulk_premium_index():
    """Запрос фандинга по каждой паре был основным расходом REST."""
    ex = FakeExchange("binance", price=D("100"))
    ex.bulk = {
        "/fapi/v1/premiumIndex": [
            {"symbol": "BTCUSDT", "lastFundingRate": "0.00031", "markPrice": "100.5", "indexPrice": "100.4", "nextFundingTime": 123}
        ]
    }

    async def forbidden(symbol):
        raise AssertionError("фандинг по отдельной паре запрашиваться не должен")

    ex.funding = forbidden  # type: ignore[assignment]
    register_adapter("binance", ex)

    funding = await spread.cached_funding(ex, "BTCUSDT")

    assert funding.rate == D("0.00031")
    assert funding.mark_price == D("100.5")
    assert funding.interval_hours == 8
