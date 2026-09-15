"""Фандинг-фарм: суточная разница ставок, стабильность, история на диске."""

from __future__ import annotations

import pytest
from fake_exchange import FakeExchange

from app import funding_farm as ff
from app.exchanges import register_adapter, reset_adapters

DAY, HOUR = ff.DAY_MS, ff.HOUR_MS


def setup_function() -> None:
    reset_adapters()
    ff._intervals.clear()


# --- расчёт ---


def test_daily_sums_make_different_intervals_comparable():
    """8 часов на одной бирже и час на другой: сравниваются суммы за сутки."""
    now = 100 * DAY + 5 * HOUR                                   # текущие сутки неполные
    a = [(t, 0.0001) for t in range(90 * DAY, now, 8 * HOUR)]    # 0.03% в сутки
    b = [(t, 0.00002) for t in range(90 * DAY, now, HOUR)]       # 0.048% в сутки

    series = ff.pair_days(a, b, "binance", "aster", window_days=10, now_ms=now)

    assert series.days == [90 * DAY + i * DAY for i in range(10)], "неполные сутки не берутся"
    assert (series.long_exchange, series.short_exchange) == ("binance", "aster")
    assert series.gap_pct[0] == pytest.approx(0.018)


def test_position_goes_long_where_funding_is_cheaper():
    now = 100 * DAY
    a = [(t, 0.0003) for t in range(90 * DAY, now, 8 * HOUR)]
    b = [(t, 0.0001) for t in range(90 * DAY, now, 8 * HOUR)]

    series = ff.pair_days(a, b, "binance", "aster", window_days=10, now_ms=now)

    assert series.long_exchange == "aster"
    assert all(g == pytest.approx(0.06) for g in series.gap_pct)


def test_only_days_with_payments_on_both_exchanges_count():
    """Общая история начинается с листинга на второй бирже."""
    now = 100 * DAY
    a = [(t, 0.0001) for t in range(80 * DAY, now, 8 * HOUR)]
    b = [(t, 0.0002) for t in range(97 * DAY, now, 8 * HOUR)]

    series = ff.pair_days(a, b, "binance", "aster", window_days=20, now_ms=now)

    assert len(series.days) == 3


def test_stability_metrics():
    series = ff.PairDays(
        "binance", "aster", days=list(range(10)), long_pct=[0.0] * 10, short_pct=[0.0] * 10,
        gap_pct=[0.1, 0.1, -0.05, -0.05, -0.05, 0.1, 0.1, 0.1, 0.1, 0.1],
    )
    row = ff.analyze(
        "BTCUSDT", series, interval_long_h=8, interval_short_h=1,
        now_long_rate=0.0001, now_short_rate=0.00002,
        volume_usd=1e6, exit_cost_pct=0.02, fee_pct=0.16,
    )

    assert row.avg_daily_pct == pytest.approx(0.055)
    assert row.apr_pct == pytest.approx(20.075)
    assert row.positive_share == pytest.approx(0.7)
    assert row.worst_streak_days == 3
    assert row.worst_day_pct == pytest.approx(-0.05)
    assert row.round_cost_pct == pytest.approx(0.2)
    assert row.breakeven_days == pytest.approx(0.2 / 0.055)
    assert row.now_daily_pct == pytest.approx(0.018)
    assert not row.anomaly


def test_extreme_funding_is_flagged_as_anomaly():
    """MTLUSDT: 2.87% в сутки — не фарм, а особый режим рынка."""
    series = ff.PairDays("binance", "aster", [0, 1], [0.0, 0.0], [0.0, 0.0], [2.8, 2.9])
    row = ff.analyze(
        "MTLUSDT", series, interval_long_h=8, interval_short_h=8,
        now_long_rate=None, now_short_rate=None, volume_usd=1e6, exit_cost_pct=0.05,
    )
    assert row.anomaly


# --- хранилище ---


def test_store_appends_only_new_payments_and_survives_reload(tmp_path):
    store = ff.FundingStore(tmp_path)
    now = 200 * DAY
    assert store.extend("binance", "BTCUSDT", [(now - 2 * HOUR, 0.0001), (now - HOUR, 0.0002)], now) == 2
    assert store.extend("binance", "BTCUSDT", [(now - HOUR, 0.0002), (now, 0.0003)], now) == 1

    reloaded = ff.FundingStore(tmp_path)
    assert reloaded.load("binance", "BTCUSDT") == [
        (now - 2 * HOUR, 0.0001), (now - HOUR, 0.0002), (now, 0.0003),
    ]


def test_store_drops_rows_older_than_the_retention_window(tmp_path):
    store = ff.FundingStore(tmp_path)
    now = 400 * DAY
    old = now - (ff.HISTORY_DAYS + 30) * DAY
    store.extend("aster", "BTCUSDT", [(old, 0.0001), (now - DAY, 0.0002)], now)

    assert ff.FundingStore(tmp_path).load("aster", "BTCUSDT") == [(now - DAY, 0.0002)]


# --- сборщик ---


def history_exchange(name: str, rows: list[dict], interval_h: int) -> tuple[FakeExchange, list[dict]]:
    """Биржа, которая отдаёт историю фандинга страницами, как настоящая."""
    ex = FakeExchange(name, price=ff.Decimal("100"))
    calls: list[dict] = []

    def handler(path: str, params: dict):
        if path == ff.FUNDING_PATH:
            calls.append(params)
            return [r for r in rows if r["fundingTime"] >= params["startTime"]][: params["limit"]]
        if path == ff.INFO_PATH:
            return [{"symbol": "BTCUSDT", "fundingIntervalHours": interval_h}]
        return []

    ex.public_handler = handler
    register_adapter(name, ex)
    return ex, calls


async def test_collector_pages_through_history_then_asks_only_for_new_payments(tmp_path, monkeypatch):
    from app.network import current

    ff.configure_root(tmp_path)
    monkeypatch.setattr(ff, "REQUEST_PAUSE_SEC", 0)

    async def targets(a, b):
        return ["BTCUSDT"]

    monkeypatch.setattr(ff, "collection_targets", targets)
    now = ff._now_ms()
    start = now - ff.HISTORY_DAYS * DAY + HOUR
    hourly = [{"symbol": "BTCUSDT", "fundingTime": t, "fundingRate": "0.00001"} for t in range(start, now - HOUR, HOUR)]
    eight = [{"symbol": "BTCUSDT", "fundingTime": t, "fundingRate": "0.0001"} for t in range(start, now - HOUR, 8 * HOUR)]
    _, calls_a = history_exchange("binance", hourly, 1)
    _, calls_b = history_exchange("aster", eight, 8)

    collector = ff.FundingCollector()
    await collector.cycle()

    store = ff.store_for(current())
    assert len(store.load("binance", "BTCUSDT")) == len(hourly)
    assert len(calls_a) == 3, "2159 часовых выплат — три страницы по тысяче"
    assert len(store.load("aster", "BTCUSDT")) == len(eight)
    assert collector.status.pairs_ready == 1

    # Второй проход сразу следом: новых выплат быть не может — запросов нет
    before = (len(calls_a), len(calls_b))
    await collector.cycle()
    assert (len(calls_a), len(calls_b)) == before

    ff.configure_root(None)


async def test_farm_endpoint_keeps_only_stable_covered_liquid_pairs(monkeypatch):
    from app.routers import funding as router

    def row(symbol, days=30, avg=0.05, share=0.9, volume=1e6, anomaly=False):
        return ff.FarmRow(
            symbol=symbol, long_exchange="binance", short_exchange="aster", days=days,
            avg_daily_pct=avg, positive_share=share, stdev_daily_pct=0.01, worst_day_pct=-0.01,
            worst_streak_days=1, total_pct=avg * days, now_daily_pct=avg, round_cost_pct=0.2,
            breakeven_days=0.2 / avg, interval_long_h=8, interval_short_h=8, volume_usd=volume,
            exit_cost_pct=0.02, anomaly=anomaly,
        )

    async def fake_farm(a, b, window, now_ms=None):
        return [
            row("GOODUSDT"), row("BESTUSDT", avg=0.2), row("YOUNGUSDT", days=10),
            row("FLIPUSDT", share=0.5), row("THINUSDT", volume=1000), row("MTLUSDT", avg=2.8, anomaly=True),
        ]

    monkeypatch.setattr(router, "farm", fake_farm)
    common = dict(a="binance", b="aster", window=30, minSharePct=80, minVolumeUsd=200_000, limit=100)

    res = await router.farm_endpoint(anomalies=False, **common)
    assert [r["symbol"] for r in res["rows"]] == ["BESTUSDT", "GOODUSDT"]
    assert res["minDays"] == 27 and res["analyzed"] == 6

    with_anomalies = await router.farm_endpoint(anomalies=True, **common)
    assert [r["symbol"] for r in with_anomalies["rows"]] == ["MTLUSDT", "BESTUSDT", "GOODUSDT"]


async def test_wake_during_a_cycle_starts_the_next_one_right_away(monkeypatch):
    """Сеть сменили посреди прохода: история новой сети не должна ждать 10 минут."""
    import asyncio

    collector = ff.FundingCollector()
    calls = 0

    async def cycle():
        nonlocal calls
        calls += 1
        if calls == 1:
            collector.wake()     # как network.switch во время прохода

    monkeypatch.setattr(collector, "cycle", cycle)
    collector.start()
    await asyncio.sleep(0.05)
    await collector.stop()

    assert calls == 2


def test_entry_spread_is_short_bid_against_long_ask():
    long_item = {"bidPrice": "99.9", "askPrice": "100"}
    short_item = {"bidPrice": "100.3", "askPrice": "100.4"}

    assert ff.entry_spread_pct(long_item, short_item) == pytest.approx(0.3)
    assert ff.entry_spread_pct(long_item, {"bidPrice": "0"}) is None
    assert ff.entry_spread_pct(None, short_item) is None


def test_round_cost_and_breakeven_use_the_current_price_spread():
    """Шорт дороже лонга — вход сам окупает часть круга; дешевле — добавляет к стоимости."""
    series = ff.PairDays("binance", "aster", [0, 1], [0.0, 0.0], [0.0, 0.0], [0.1, 0.1])
    common = dict(
        interval_long_h=8, interval_short_h=8, now_long_rate=None, now_short_rate=None,
        volume_usd=1e6, exit_cost_pct=0.02, fee_pct=0.16,
    )

    flat = ff.analyze("X", series, **common)
    favorable = ff.analyze("X", series, entry_spread_pct=0.1, **common)
    costly = ff.analyze("X", series, entry_spread_pct=-0.2, **common)
    free = ff.analyze("X", series, entry_spread_pct=0.5, **common)

    assert flat.round_cost_pct == pytest.approx(0.2)            # цен нет: два перехода
    assert favorable.round_cost_pct == pytest.approx(0.08)      # 0.16 + 0.02 − 0.1
    assert costly.round_cost_pct == pytest.approx(0.38)
    assert costly.breakeven_days == pytest.approx(3.8)
    assert free.breakeven_days == 0, "круг, окупившийся на входе, окупается сразу"


def test_prices_apart_by_more_than_five_percent_are_an_anomaly():
    series = ff.PairDays("binance", "aster", [0, 1], [0.0, 0.0], [0.0, 0.0], [0.1, 0.1])
    row = ff.analyze(
        "MEMEUSDT", series, interval_long_h=8, interval_short_h=8, now_long_rate=None,
        now_short_rate=None, volume_usd=1e6, exit_cost_pct=0.02, entry_spread_pct=195.0,
    )
    assert row.anomaly
