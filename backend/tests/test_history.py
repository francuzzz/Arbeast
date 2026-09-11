"""История спреда: то, из чего рисуется расхождение и схождение."""

from __future__ import annotations

import time
from decimal import Decimal

from fake_exchange import FakeExchange

from app import history
from app.exchanges import register_adapter, reset_adapters
from app.spread import quote_spread

D = Decimal


def setup_function() -> None:
    reset_adapters()
    history.reset()


def make_pair(price_a: str = "100.0", price_b: str = "101.0", tick: str = "0.1"):
    a = FakeExchange("binance", price=D(price_a), tick=D(tick))
    b = FakeExchange("aster", price=D(price_b), tick=D(tick))
    register_adapter("binance", a)
    register_adapter("aster", b)
    return a, b


async def test_quote_writes_a_point_without_extra_requests():
    """История набирается побочным эффектом обычного запроса спреда."""
    make_pair()
    await quote_spread("BTCUSDT", "binance", "aster", D("1"))

    points = history.series("BTCUSDT", "binance", "aster")
    assert len(points) == 1


async def test_divergence_is_signed_by_which_venue_is_dearer():
    """Знак говорит, где дороже: дорогую ногу шортим, дешёвую покупаем."""
    make_pair(price_a="100.0", price_b="101.0")
    await quote_spread("BTCUSDT", "binance", "aster", D("1"))
    assert history.series("BTCUSDT", "binance", "aster")[0].div_pct < 0

    history.reset()
    make_pair(price_a="101.0", price_b="100.0")
    await quote_spread("BTCUSDT", "binance", "aster", D("1"))
    assert history.series("BTCUSDT", "binance", "aster")[0].div_pct > 0


async def test_point_does_not_depend_on_order_size():
    """График рисует рынок, а не заявку.

    Терминал спрашивает спред на одном объёме, сканер на другом. Если бы точка
    зависела от объёма, обе серии писались бы в один ряд и он бы прыгал.
    """
    make_pair()
    await quote_spread("BTCUSDT", "binance", "aster", D("1"))
    await quote_spread("BTCUSDT", "binance", "aster", D("50"))

    small, big = history.series("BTCUSDT", "binance", "aster")
    assert small.div_pct == big.div_pct
    assert small.cost_pct == big.cost_pct


async def test_derived_values_match_the_spread_calculation():
    """Из точки выводится и вход, и круг — арифметикой, без лишнего хранения."""
    make_pair()
    quote = await quote_spread("BTCUSDT", "binance", "aster", D("1"))
    point = history.series("BTCUSDT", "binance", "aster")[0]

    # График считает от общей середины пары, а заявка — от цены своей ноги,
    # поэтому величины сходятся не побитово, а в пределах ширины спреда.
    # Для картинки это доли сотой процента.
    assert abs(point.gross_pct - quote.best.spread_pct) < D("0.01")
    assert abs(point.round_net_pct - quote.best.round_net_pct) < D("0.01")
    assert point.gross_pct > 0 and point.round_net_pct < point.gross_pct


async def test_empty_book_is_skipped_not_written_as_zero():
    """Дырка в графике честнее нуля, которого на рынке не было."""
    a, b = make_pair()
    a.depth_qty = D("0")
    await quote_spread("BTCUSDT", "binance", "aster", D("1"))
    assert history.series("BTCUSDT", "binance", "aster") == []


def test_old_points_fall_out_of_the_window():
    now = time.time()
    key = ("BTCUSDT", "binance", "aster")
    history._series[key] = history.deque(
        [
            history.SpreadPoint(ts=now - 3600, div_pct=D("1"), cost_pct=D("0"), fee_pct=D("0")),
            history.SpreadPoint(ts=now - 10, div_pct=D("2"), cost_pct=D("0"), fee_pct=D("0")),
        ]
    )

    recent = history.series("BTCUSDT", "binance", "aster", minutes=5)
    assert [p.div_pct for p in recent] == [D("2")]


def test_long_window_is_thinned_but_keeps_the_newest_point():
    """Прореживать можно как угодно, кроме как терять «сейчас»."""
    now = time.time()
    key = ("BTCUSDT", "binance", "aster")
    history._series[key] = history.deque(
        history.SpreadPoint(ts=now - (500 - i), div_pct=D(i), cost_pct=D("0"), fee_pct=D("0"))
        for i in range(500)
    )

    thinned = history.series("BTCUSDT", "binance", "aster", minutes=60, limit=50)

    assert len(thinned) == 50
    assert thinned[-1].div_pct == D("499"), "последняя точка обязана остаться последней"
    assert thinned[0].ts < thinned[-1].ts, "порядок по времени сохранён"


async def test_pair_count_is_bounded():
    """Список общих инструментов длиннее, чем нужно графику."""
    make_pair()
    for i in range(history.MAX_PAIRS + 5):
        quote = await quote_spread("BTCUSDT", "binance", "aster", D("1"))
        object.__setattr__(quote, "symbol", f"SYM{i}")
        history.record(quote)

    assert len(history._series) <= history.MAX_PAIRS


def test_incremental_fetch_returns_only_what_is_new():
    """Догрузка: график каждые полторы секунды забирал всё окно заново.

    Двести килобайт на опрос, восемь мегабайт в минуту — вкладка выедала
    память до отказа. Отдаём только то, чего у спрашивающего ещё нет.
    """
    now = time.time()
    key = ("BTCUSDT", "binance", "aster")
    history._series[key] = history.deque(
        history.SpreadPoint(ts=now - 60 + i, div_pct=D(i), cost_pct=D("0"), fee_pct=D("0"))
        for i in range(60)
    )

    whole = history.series("BTCUSDT", "binance", "aster", minutes=5)
    assert len(whole) == 60

    edge_ms = int(whole[-3].ts * 1000)
    tail = history.series("BTCUSDT", "binance", "aster", minutes=5, since_ms=edge_ms)

    assert len(tail) == 2, "ровно то, что появилось после указанной точки"
    assert tail[0].ts > whole[-3].ts, "сама граница повторно не отдаётся"
    assert tail[-1].div_pct == whole[-1].div_pct


def test_incremental_fetch_still_respects_the_window():
    """Догрузка не должна воскрешать точки старше окна."""
    now = time.time()
    key = ("BTCUSDT", "binance", "aster")
    history._series[key] = history.deque(
        [
            history.SpreadPoint(ts=now - 3600, div_pct=D("1"), cost_pct=D("0"), fee_pct=D("0")),
            history.SpreadPoint(ts=now - 5, div_pct=D("2"), cost_pct=D("0"), fee_pct=D("0")),
        ]
    )

    got = history.series("BTCUSDT", "binance", "aster", minutes=1, since_ms=0)
    assert [p.div_pct for p in got] == [D("2")]


async def test_point_json_is_rounded_for_the_wire():
    """Деление Decimal даёт 28 значащих цифр — графику это лишний вес."""
    from app.routers.spread import _point_json

    make_pair()
    await quote_spread("BTCUSDT", "binance", "aster", D("1"))
    point = history.series("BTCUSDT", "binance", "aster")[0]

    wire = _point_json(point)
    assert len(wire["divPct"].split(".")[1]) == 6
    assert len(str(point.div_pct).split(".")[1]) > 6, "в самой точке точность не режем"
