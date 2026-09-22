"""История капитала: хранение снимков и результат без переводов."""

from __future__ import annotations

from app.capital_history import CapitalStore, Snapshot, with_result


def snap(ts, equity, flows=0.0):
    return Snapshot(ts, equity, equity, 0.0, equity, 0.0, flows, {"binance": {"equity": equity}})


def test_store_round_trip(tmp_path):
    store = CapitalStore(tmp_path / "c.sqlite")
    store.write(snap(900, 285.5))
    store.write(snap(1800, 286.0, flows=13.0))
    assert store.last_ts() == 1800
    got = store.series(0)
    assert [s.ts for s in got] == [900, 1800]
    assert got[1].flows == 13.0 and got[1].venues == {"binance": {"equity": 286.0}}
    assert [s.ts for s in store.series(1000)] == [1800]


def test_deposit_does_not_look_like_profit():
    """Депозит 20 USDT поднимает капитал, но не результат без переводов."""
    pts = with_result([snap(0, 285.0), snap(900, 306.0, flows=20.0), snap(1800, 304.0)])
    assert [p["equity"] for p in pts] == [285.0, 306.0, 304.0]
    assert [p["result"] for p in pts] == [285.0, 286.0, 284.0]


def test_withdrawal_is_added_back():
    pts = with_result([snap(0, 100.0), snap(900, 60.0, flows=-40.0)])
    assert pts[1]["result"] == 100.0


def test_transfers_before_the_window_do_not_count():
    """Перевод в первом снимке окна случился до окна — точка отсчёта уже с ним."""
    pts = with_result([snap(0, 300.0, flows=50.0), snap(900, 301.0)])
    assert [p["result"] for p in pts] == [300.0, 301.0]


async def test_snapshot_collects_all_exchanges_and_their_transfers(tmp_path):
    """Первый снимок — точка отсчёта без переводов, дальше переводы копятся."""
    from decimal import Decimal

    from fake_exchange import FakeExchange

    from app import capital_history
    from app.exchanges import register_adapter, reset_adapters
    from app.exchanges.base import Income

    reset_adapters()
    capital_history.configure_root(tmp_path)
    try:
        b = FakeExchange("binance", price=Decimal("100"))
        a = FakeExchange("aster", price=Decimal("101"))
        register_adapter("binance", b)
        register_adapter("aster", a)
        first = await capital_history.take_snapshot("mainnet", now=900)
        assert first.equity == 200000 and first.flows == 0
        b.income_rows = [Income("binance", "", "TRANSFER", Decimal("13"), "USDT", 1_000_000)]
        second = await capital_history.take_snapshot("mainnet", now=1800)
        assert second.flows == 13 and second.venues["binance"]["flows"] == 13
        assert [s.ts for s in capital_history.store_for("mainnet").series()] == [900, 1800]
    finally:
        capital_history.configure_root(None)
        reset_adapters()
