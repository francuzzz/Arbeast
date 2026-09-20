"""История спредов и анализатор всплесков."""

from __future__ import annotations

import math
import time
from decimal import Decimal

import pytest

from app import basis
from app.basis import collector as collector_mod
from app.basis import Bucket, BasisCollector, BasisStore, BucketRow, Sample, measure
from app.basis_analysis import carry, pair_stats, pair_stats_from, score_pair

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


def wave(baseline: float, noise: float, spikes: list[tuple[int, float, int]], count: int = 96 * 30) -> list[tuple[int, float]]:
    """Ряд расхождения: шум вокруг уровня и всплески (начало, высота, длительность в свечах)."""
    series = []
    for i in range(count):
        value = baseline + (noise if i % 2 else -noise)
        for start, height, length in spikes:
            if start <= i < start + length:
                value = baseline + height
        series.append((i * 900, value))
    return series


def funding_rows(rate: float, days: int, now_ms: int, interval_h: int = 8) -> list[tuple[int, float]]:
    step = interval_h * 3_600_000
    start = (now_ms // DAY_MS - days) * DAY_MS
    return [(t, rate) for t in range(start, now_ms // DAY_MS * DAY_MS, step)]


NOW_MS = 1_789_632_000_000


def test_episodes_measure_revert_time_and_widening():
    series = wave(0.0, 0.05, [(100, 1.0, 4), (104, 2.5, 2), (500, -1.0, 2)])
    stats = pair_stats(series)
    eps = stats.episodes

    assert [e.sign for e in eps] == [1, -1]
    first = eps[0]
    assert first.reverted and first.hold_h == pytest.approx(1.5)
    assert first.adverse == pytest.approx(1.5), "после входа на 1% расхождение дошло до 2.5%"
    assert first.gross == pytest.approx(1.05, abs=0.01)


def test_episode_without_return_exits_by_time():
    series = wave(0.0, 0.05, [(100, 1.0, 96 * 3)])
    eps = pair_stats(series).episodes
    assert len(eps) == 1 and not eps[0].reverted and eps[0].hold_h == pytest.approx(48.0)


def paying_funding():
    return {"bybit": funding_rows(0.0003, 40, NOW_MS), "gate": funding_rows(0.0001, 40, NOW_MS)}


def test_pair_that_always_snaps_back_scores_green():
    """AVA: всплески от 3σ каждый раз возвращаются за полчаса — входить."""
    spikes = [(200 + 150 * k, 1.2, 2) for k in range(15)]
    stats = pair_stats(wave(0.0, 0.05, spikes))
    now = Sample(time.time(), 1.2, long_a=-1.3, long_b=1.1, exit=0.03)
    row = score_pair(("AVAUSDT", "bybit", "gate"), stats, "candles", now, paying_funding(), {}, 5_000_000, NOW_MS)

    assert row.episodes == 15 and row.reverted_share == 1.0
    assert row.median_hold_h == pytest.approx(0.5)
    assert (row.short_exchange, row.long_exchange) == ("bybit", "gate")
    assert row.win_share == 1.0 and row.avg_net_pct > 0
    assert row.verdict == "go", (row.score, row.parts, row.reasons)


def test_pair_that_runs_away_after_entry_scores_red():
    """LSK: после входа на 3σ уходило на 12% и возвращалось сутками — не входить."""
    spikes = [(200 + 400 * k, 1.2, 1) for k in range(5)]
    runaways = [(201 + 400 * k, 12.0, 150) for k in range(5)]
    stats = pair_stats(wave(0.0, 0.05, spikes + runaways))
    now = Sample(time.time(), 1.2, long_a=-1.3, long_b=1.1, exit=0.03)
    against = {"bybit": funding_rows(-0.0003, 40, NOW_MS), "gate": funding_rows(0.0001, 40, NOW_MS)}
    row = score_pair(("LSKUSDT", "bybit", "gate"), stats, "candles", now, against, {}, 5_000_000, NOW_MS)

    assert row.worst_adverse_pct == pytest.approx(10.8, abs=0.1)
    assert row.verdict in ("wait", "no"), (row.score, row.parts)
    assert any("уходило" in r for r in row.reasons)


def test_spike_that_does_not_cover_costs_is_capped():
    spikes = [(200 + 150 * k, 1.2, 2) for k in range(15)]
    stats = pair_stats(wave(0.0, 0.05, spikes))
    now = Sample(time.time(), 0.25, long_a=-0.3, long_b=0.2, exit=0.03)
    row = score_pair(("AVAUSDT", "bybit", "gate"), stats, "candles", now, paying_funding(), {}, 5_000_000, NOW_MS)
    assert row.edge_pct < 0 and row.score < 40 and row.verdict == "no"


def test_without_candle_history_the_score_stays_cautious():
    spikes = [(200 + 150 * k, 1.2, 2) for k in range(15)]
    stats = pair_stats(wave(0.0, 0.05, spikes))
    now = Sample(time.time(), 1.2, long_a=-1.3, long_b=1.1, exit=0.03)
    row = score_pair(("AVAUSDT", "bybit", "gate"), stats, "buckets", now, paying_funding(), {}, 5_000_000, NOW_MS)
    assert row.score <= 54


def test_standing_basis_is_the_level_not_a_spike():
    stats = pair_stats(wave(3.5, 0.05, []))
    now = Sample(time.time(), 3.52, long_a=-3.6, long_b=3.4, exit=0.05)
    row = score_pair(("LSKUSDT", "bybit", "gate"), stats, "candles", now, {}, {}, 5_000_000, NOW_MS)
    assert row.baseline_pct == pytest.approx(3.5, abs=0.06)
    assert abs(row.z) < 3 and row.verdict == "no"


def test_carry_counts_only_full_common_days():
    now_ms = 10 * DAY_MS + 5 * 3_600_000
    avg, share = carry(funding_rows(0.0001, 5, now_ms), funding_rows(0.0002, 3, now_ms), 7, now_ms)
    assert avg == pytest.approx(0.0001 * 3 * 100)
    assert share == 1.0


def test_closes_grid_and_alignment(tmp_path):
    from app.basis_history import Closes, HistoryStore, aligned

    a = Closes.from_points([(900, 1.0), (2700, 1.2)])
    assert len(a.values) == 3 and a.last_ts() == 2700
    merged = a.merged([(3600, 1.3)], keep_from=1800)
    assert merged.start == 2700 and list(merged.values) == [1.2, 1.3]

    store = HistoryStore(tmp_path / "p.sqlite")
    store.put("gate", "LSKUSDT", merged)
    assert list(HistoryStore(tmp_path / "p.sqlite").get("gate", "LSKUSDT").values) == [1.2, 1.3]

    b = Closes.from_points([(1800, 2.0), (2700, 2.2), (3600, 2.4)])
    assert aligned(a, b) == [(2700, 1.2, 2.2)]


def test_backtest_in_the_red_keeps_the_pair_out_of_green():
    """LIT 17.09: разброс 0.05%, всплески по 0.2% возвращались всегда — но
    ни один не покрывал комиссии, и «входить» по нему было ошибкой."""
    spikes = [(200 + 150 * k, 0.22, 2) for k in range(15)]
    stats = pair_stats(wave(0.0, 0.01, spikes))
    now = Sample(time.time(), 0.40, long_a=-0.45, long_b=0.35, exit=0.03)
    row = score_pair(("LITUSDT", "bybit", "gate"), stats, "candles", now, paying_funding(), {}, 5_000_000, NOW_MS)

    assert row.trades == 0 or (row.avg_net_pct or 0) <= 0 or row.verdict != "go"
    assert row.verdict != "go", (row.score, row.parts, row.reasons)


def test_single_past_spike_is_not_enough_for_green():
    stats = pair_stats(wave(0.0, 0.05, [(1000, 1.2, 2)]))
    now = Sample(time.time(), 1.2, long_a=-1.3, long_b=1.1, exit=0.03)
    row = score_pair(("BTWUSDT", "bybit", "gate"), stats, "candles", now, paying_funding(), {}, 5_000_000, NOW_MS)
    assert row.episodes == 1 and row.verdict != "go"
    assert any("мало истории" in r for r in row.reasons)


async def test_candle_backfill_waits_when_the_weight_is_almost_spent(monkeypatch, tmp_path):
    """Фоновая догрузка уступает дорогу сторожам и торговле."""
    from app import basis_history as bh

    basis.configure_root(tmp_path)
    bh.configure_root(tmp_path)
    monkeypatch.setattr(bh, "WEIGHT_BACKOFF_SLEEP_SEC", 0)

    waited = []

    class Adapter:
        name = "binance"

        class rate_limit:
            last_used_weight = 2000

        async def closes_15m(self, symbol, since):
            waited.append(Adapter.rate_limit.last_used_weight)
            return [(int(time.time()) // 900 * 900, 1.0)]

    adapter = Adapter()

    async def sleep(_):
        # Второй заход по кругу ожидания уже видит освободившийся вес
        Adapter.rate_limit.last_used_weight = 100

    monkeypatch.setattr(bh.asyncio, "sleep", sleep)
    monkeypatch.setattr(bh, "get_adapter", lambda name: adapter)
    monkeypatch.setattr(bh.HistoryCollector, "targets", lambda self: {"binance": ["BTCUSDT"]})

    collector = bh.HistoryCollector()
    await collector.cycle()

    assert waited == [100], "запрос уходит только после того, как вес освободился"
    bh.configure_root(None)
    basis.configure_root(None)


def test_short_window_catches_a_spike_the_month_smooths_out(monkeypatch):
    """Расхождение, живущее минуты, в 15-минутных корзинах почти незаметно.

    Именно такие движения показывают чужие терминалы как rolling z-score, и
    без короткого окна оценка их пропускала.
    """
    from app.basis import Ring

    stats = pair_stats(wave(0.0, 0.5, []))          # месячный разброс широкий
    ring = Ring()
    for _ in range(Ring().values.__len__() // 4):   # два часа стояло ровно
        ring.add(0.0)
    monkeypatch.setattr(collector_mod, "recent", {("XUSDT", "bybit", "gate"): ring}, raising=False)

    now = Sample(time.time(), 0.9, long_a=-1.0, long_b=0.8, exit=0.03)
    row = score_pair(("XUSDT", "bybit", "gate"), stats, "candles", now, paying_funding(), {}, 5_000_000, NOW_MS)

    assert abs(row.z) < 2, "по месячному окну это обычное дело"
    assert row.short_z is not None and row.short_z > 10, "по двухчасовому — резкий всплеск"
    assert row.parts["spike"] == 1.0


def test_short_window_needs_enough_points():
    from app.basis import MIN_SHORT_POINTS, Ring

    ring = Ring()
    for _ in range(MIN_SHORT_POINTS - 1):
        ring.add(1.0)
    assert ring.stats() is None
    ring.add(1.0)
    mean, sigma, n = ring.stats()
    assert n == MIN_SHORT_POINTS and mean == 1.0 and sigma == 0.0


def closes_from(prices: list[float], start: int = 0):
    from app.basis_history import Closes

    return Closes.from_points([(start + i * 900, p) for i, p in enumerate(prices)])


def test_same_asset_on_two_exchanges_walks_one_to_one():
    """Одна монета на двух биржах: связь около единицы, бета около единицы."""
    import random

    random.seed(7)
    a, b = [100.0], [100.0]
    for _ in range(400):
        step = random.gauss(0, 0.004)
        a.append(a[-1] * (1 + step))
        b.append(b[-1] * (1 + step + random.gauss(0, 0.0002)))
    stats = pair_stats_from(closes_from(a), closes_from(b))

    assert stats.corr > 0.95 and 0.9 < stats.beta < 1.1


def test_different_contract_size_is_caught_by_beta():
    """Под одним тикером разные контракты: шаг ноги отличается в разы."""
    import random

    random.seed(9)
    a, b = [100.0], [100.0]
    for _ in range(400):
        step = random.gauss(0, 0.004)
        a.append(a[-1] * (1 + step * 2))      # одна нога ходит вдвое сильнее
        b.append(b[-1] * (1 + step))
    stats = pair_stats_from(closes_from(a), closes_from(b))
    assert stats.beta > 1.5

    now = Sample(time.time(), 1.2, long_a=-1.3, long_b=1.1, exit=0.03)
    row = score_pair(("FAKEUSDT", "bybit", "gate"), stats, "candles", now, paying_funding(), {}, 5_000_000, NOW_MS)
    assert row.verdict == "no"
    assert any("бета" in r for r in row.reasons)


def test_legs_that_walk_apart_are_not_a_pair():
    import random

    random.seed(11)
    a = [100.0]
    b = [100.0]
    for _ in range(400):
        a.append(a[-1] * (1 + random.gauss(0, 0.004)))
        b.append(b[-1] * (1 + random.gauss(0, 0.004)))   # независимое движение
    stats = pair_stats_from(closes_from(a), closes_from(b))
    assert abs(stats.corr) < 0.5

    now = Sample(time.time(), 1.2, long_a=-1.3, long_b=1.1, exit=0.03)
    row = score_pair(("XUSDT", "bybit", "gate"), stats, "candles", now, paying_funding(), {}, 5_000_000, NOW_MS)
    assert row.verdict == "no" and any("вразнобой" in r for r in row.reasons)


def test_mean_reverting_series_is_recognised_with_its_half_life():
    """Ряд, который тянет к своему уровню, тест находит, и полураспад совпадает."""
    import random

    from app.basis_analysis import mean_reversion

    random.seed(3)
    rho = -0.2                       # за шаг возвращается пятая часть отклонения
    values, x = [], 0.0
    for _ in range(2000):
        x += rho * x + random.gauss(0, 0.05)
        values.append(x)
    t_stat, half_life = mean_reversion(values)

    assert t_stat < -10, "возврат должен быть уверенным"
    expected = -0.693 / math.log(1 + rho) * 0.25
    assert abs(half_life - expected) < 0.1


def test_random_walk_is_not_mean_reverting():
    import random

    from app.basis_analysis import mean_reversion

    random.seed(5)
    values, x = [], 0.0
    for _ in range(2000):
        x += random.gauss(0, 0.05)   # блуждание без возврата
        values.append(x)
    t_stat, half_life = mean_reversion(values)

    assert t_stat > -2.57, "у блуждания возврат не подтверждается"


def test_verdict_says_when_the_series_just_wanders():
    import random

    random.seed(13)
    a, b = [100.0], [100.0]
    drift = 0.0
    for _ in range(400):
        step = random.gauss(0, 0.004)
        drift += random.gauss(0, 0.0015)      # расхождение уходит, не возвращаясь
        a.append(a[-1] * (1 + step + drift / 400))
        b.append(b[-1] * (1 + step))
    stats = pair_stats_from(closes_from(a), closes_from(b))
    now = Sample(time.time(), 1.5, long_a=-1.6, long_b=1.4, exit=0.03)
    row = score_pair(("XUSDT", "bybit", "gate"), stats, "candles", now, paying_funding(), {}, 5_000_000, NOW_MS)

    assert row.mean_reverting in ("нет", "слабо", "обычно", "уверенно")
    if row.mean_reverting == "нет":
        assert any("бродит свободно" in r for r in row.reasons)


def test_growing_candles_do_not_pile_up_pair_statistics():
    """19.09.2026: прод-машину убило ядро — бэкенд набрал 2.9 ГБ.

    Кэш статистики был устроен по версии ряда, а версия менялась каждый раз,
    когда сборщик дописывал свечу. Старые версии оставались в памяти навсегда,
    и каждая держала ряд расхождения за 30 дней целиком.
    """
    from app.basis_analysis import _stats_cache, candle_stats, forget_stats
    from app.basis_history import Closes

    forget_stats()
    key = ("LSKUSDT", "binance", "aster")
    a = [(i * 900, 100.0 + (0.1 if i % 2 else -0.1)) for i in range(96 * 30)]
    b = [(ts, price * 1.01) for ts, price in a]
    for extra in range(5):
        end = a[-1][0] + (extra + 1) * 900
        closes = {
            ("binance", "LSKUSDT"): Closes.from_points(a + [(end, 100.0)]),
            ("aster", "LSKUSDT"): Closes.from_points(b + [(end, 101.0)]),
        }
        assert candle_stats(key, closes) is not None
        assert len(_stats_cache) == 1, "на пару должен оставаться один слот"

    forget_stats(keep=set())
    assert not _stats_cache, "пары, пропавшей из замеров, в кэше быть не должно"


def test_entry_thresholds_do_not_pile_up_inside_pair_statistics():
    """Порог входа плывёт вместе со спредом: словарь эпизодов держим коротким."""
    from app.basis_analysis import MAX_EPISODE_THRESHOLDS, pair_stats

    stats = pair_stats(wave(0.0, 0.05, [(100, 0.6, 4), (400, 0.7, 4)]))
    for i in range(MAX_EPISODE_THRESHOLDS * 3):
        stats.episodes_at(0.20 + i * 0.01)
    assert len(stats._episodes) <= MAX_EPISODE_THRESHOLDS


def test_pair_series_is_stored_as_a_compact_array():
    """Ряд за 30 дней — массив чисел: список кортежей весил в пятнадцать раз больше."""
    from array import array

    from app.basis_analysis import pair_stats

    points = wave(0.0, 0.05, [])
    stats = pair_stats(points)
    assert isinstance(stats.series.values, array)
    assert stats.series.points() == points
