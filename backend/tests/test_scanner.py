"""Сканер спредов и алерты по нему."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from fake_exchange import FakeExchange

from app.alerts import Alert, AlertConfig, AlertStatus, AlertWatcher
from app.exchanges import register_adapter, reset_adapters
from app.exchanges.stream import MarketStream
from app.scanner import scan

D = Decimal
ZERO = Decimal(0)


def setup_function() -> None:
    reset_adapters()


def make_pair(spread: str = "1.0"):
    a = FakeExchange("binance", price=D("100.0"))
    b = FakeExchange("aster", price=D("100.0") + D(spread))
    register_adapter("binance", a)
    register_adapter("aster", b)
    return a, b


async def test_scan_sorts_by_net_spread():
    make_pair()
    rows = await scan("binance", "aster", D("100"), symbols=["BTCUSDT"])
    assert len(rows) == 1
    row = rows[0]
    assert row.symbol == "BTCUSDT"
    assert row.net_pct == row.gross_pct - row.fee_pct
    # объём подобран под номинал, а не взят с потолка
    assert row.qty * D("100") <= D("101")


async def test_scan_skips_broken_symbol_without_failing():
    """Одна нерабочая пара не должна ронять весь список."""
    a, b = make_pair()

    async def boom(symbol: str, limit: int = 20):
        raise RuntimeError("стакан недоступен")

    original = a.order_book

    async def selective(symbol: str, limit: int = 20):
        if symbol == "ETHUSDT":
            return await boom(symbol, limit)
        return await original(symbol, limit)

    a.order_book = selective  # type: ignore[assignment]

    # фейк знает только BTCUSDT, поэтому ETHUSDT сломается на market()
    rows = await scan("binance", "aster", D("100"), symbols=["BTCUSDT", "ETHUSDT"])
    assert [r.symbol for r in rows] == ["BTCUSDT"]


async def test_scan_respects_min_notional():
    """Пара, где заданный номинал ниже минимального ордера биржи, пропускается."""
    make_pair()
    rows = await scan("binance", "aster", D("0.01"), symbols=["BTCUSDT"])
    assert rows == []


# --- алерты ---


async def run_alert(config: AlertConfig, timeout: float = 0.6) -> Alert:
    alert = Alert(id="alerttest", config=config)
    watcher = AlertWatcher(alert)
    task = asyncio.create_task(watcher.run())
    await asyncio.sleep(timeout)
    watcher.stop()
    await task
    return alert


async def test_alert_fires_when_spread_is_wide_enough():
    make_pair(spread="1.0")   # ~1% валовый, комиссии 0.16% -> нетто ~0.84%
    alert = await run_alert(
        AlertConfig(min_round_pct=D("0.5"), notional=D("100"), symbols=["BTCUSDT"],
                    poll_interval_sec=0.05, cooldown_sec=0)
    )
    assert alert.hits, "широкий спред обязан дать срабатывание"
    hit = alert.hits[0]
    assert hit.symbol == "BTCUSDT"
    assert hit.net_pct >= D("0.5")


async def test_alert_stays_quiet_below_threshold():
    make_pair(spread="0.05")  # спред заведомо ниже порога
    alert = await run_alert(
        AlertConfig(min_round_pct=D("0.5"), notional=D("100"), symbols=["BTCUSDT"],
                    poll_interval_sec=0.05, cooldown_sec=0)
    )
    assert alert.hits == []
    assert alert.status is AlertStatus.STOPPED


async def test_alert_cooldown_prevents_spam():
    """Один затянувшийся спред не должен сыпать уведомлениями каждый опрос."""
    make_pair(spread="1.0")
    alert = await run_alert(
        AlertConfig(min_round_pct=D("0.5"), notional=D("100"), symbols=["BTCUSDT"],
                    poll_interval_sec=0.02, cooldown_sec=60),
        timeout=0.4,
    )
    assert len(alert.hits) == 1, f"ожидали одно срабатывание, получили {len(alert.hits)}"


# --- подписки стрима ---


async def test_stream_batches_subscriptions():
    """Подписка на много пар уходит одним сообщением.

    По одному сообщению на символ биржа отвечает разрывом соединения
    с 1008 «Too many requests» — на этом падал первый скан.
    """
    stream = MarketStream("test", "wss://example.invalid/stream")
    sent: list[dict] = []

    class FakeWs:
        async def send(self, payload: str) -> None:
            import json

            sent.append(json.loads(payload))

    stream._ws = FakeWs()
    stream._task = asyncio.create_task(asyncio.sleep(5))  # изображаем живой коннект
    try:
        for sym in ("BTCUSDT", "ETHUSDT", "LTCUSDT", "SOLUSDT"):
            await stream.watch(sym)
        await asyncio.sleep(0.4)
    finally:
        stream._task.cancel()

    assert len(sent) == 1, f"ожидали одно сообщение SUBSCRIBE, получили {len(sent)}"
    # четыре пары по два стрима на каждую — всё одним сообщением
    assert len(sent[0]["params"]) == 8
    assert sent[0]["method"] == "SUBSCRIBE"
    assert stream._pending == set(), "очередь подписок должна опустеть"


# --- сведение заработка ---


def test_commission_reduces_profit_not_increases_it():
    """Комиссия приходит с биржи со знаком минус — её прибавляют, а не вычитают.

    Вычитание давало обратный эффект: расходы увеличивали показанную прибыль.
    """
    from app.pnl import LegPnl, PnlReport

    leg = LegPnl(exchange="binance", quote="USDT")
    leg.realized = D("6.00")
    leg.commission["USDT"] = D("-1.80")     # как отдаёт биржа
    assert leg.net_quote == D("4.20")

    report = PnlReport(symbol="NEARUSDT", since_ms=0, legs=[leg])
    assert report.net == D("4.20")
    assert report.commission_by_asset == {"USDT": D("-1.80")}


def test_commission_in_other_asset_is_not_mixed_into_quote_total():
    """Комиссию в токене биржи нельзя складывать с USDT без курса."""
    from app.pnl import LegPnl, PnlReport

    leg = LegPnl(exchange="aster", quote="USDT")
    leg.realized = D("10.00")
    leg.commission["ASTER"] = D("-2.33")

    # в итог по USDT комиссия в ASTER не входит...
    assert leg.net_quote == D("10.00")
    # ...но и не теряется — она видна отдельной строкой
    report = PnlReport(symbol=None, since_ms=0, legs=[leg])
    assert report.commission_by_asset == {"ASTER": D("-2.33")}


# --- справочная третья площадка ---


async def test_reference_venue_adds_column_without_touching_spread():
    """Третья площадка идёт отдельной колонкой и в расчёт спреда не входит."""
    a, b = make_pair(spread="1.0")
    ref = FakeExchange("thirdvenue", price=D("100.5"), funding_rate=D("0.0002"))
    register_adapter("thirdvenue", ref)

    plain = await scan("binance", "aster", D("100"), symbols=["BTCUSDT"])
    withref = await scan("binance", "aster", D("100"), symbols=["BTCUSDT"], reference="thirdvenue")

    assert plain[0].reference is None
    r = withref[0].reference
    assert r is not None and r.exchange == "thirdvenue"
    # спред пары от справочной площадки не зависит
    assert withref[0].net_pct == plain[0].net_pct
    # фандинг справочной площадки приведён к суткам
    assert r.funding_24h_pct == D("0.0002") * 3 * 100


async def test_reference_is_skipped_when_symbol_is_absent_there():
    """Инструмент есть не на всех площадках — это норма, а не ошибка скана."""
    make_pair()
    empty = FakeExchange("thirdvenue", price=D("100"))
    empty._markets = {}  # рынков нет вовсе

    async def no_markets(force: bool = False):
        return {}

    empty.load_markets = no_markets  # type: ignore[assignment]
    register_adapter("thirdvenue", empty)

    rows = await scan("binance", "aster", D("100"), symbols=["BTCUSDT"], reference="thirdvenue")
    assert len(rows) == 1
    assert rows[0].reference is None


async def test_reference_equal_to_a_leg_is_ignored():
    """Справочной не может быть та же площадка, что уже нога пары."""
    make_pair()
    rows = await scan("binance", "aster", D("100"), symbols=["BTCUSDT"], reference="binance")
    assert rows[0].reference is None


# --- разложение стоимости выхода ---


def test_close_estimate_separates_slippage_from_fees():
    """Проскальзывание и комиссии — разные вещи, и путать их нельзя.

    Биржа показывает «нереализованный PnL» по марк-цене, будто весь объём
    продаётся по ней. На тонком стакане реальный выход дороже, и виноваты
    не комиссии, а проход по книге.
    """
    from app.positions import CloseEstimate

    est = CloseEstimate(
        qty=D("900"),
        sell_price=D("2.358"),
        buy_price=D("2.382"),
        fillable_qty=D("900"),
        mark_pnl=D("10.73"),
        slippage_cost=D("23.38"),
        gross_pnl=D("-12.65"),
        fee_cost=D("1.71"),
        net_pnl=D("-14.36"),
        net_pct=D("-0.67"),
    )

    # по марку в плюсе, по факту в минусе — и разницу объясняет стакан
    assert est.mark_pnl > 0 and est.net_pnl < 0
    assert est.slippage_dominates is True, "проскальзывание здесь в разы больше комиссий"
    assert est.mark_pnl - est.slippage_cost == est.gross_pnl


def test_fees_dominate_on_a_deep_book():
    """На глубоком стакане проскальзывание мало, и предупреждать не о чем."""
    from app.positions import CloseEstimate

    est = CloseEstimate(
        qty=D("1"),
        sell_price=D("100"),
        buy_price=D("100"),
        fillable_qty=D("1"),
        mark_pnl=D("1.00"),
        slippage_cost=D("0.02"),
        gross_pnl=D("0.98"),
        fee_cost=D("0.08"),
        net_pnl=D("0.90"),
        net_pct=D("0.9"),
    )
    assert est.slippage_dominates is False


# --- спред за круг ---


async def test_exit_cost_is_half_the_internal_spreads_of_both_venues():
    """Стоимость выхода: чем шире стаканы бирж, тем дороже закрыться.

    Вход считается по исполнимым ценам, поэтому переход через спред на входе
    уже учтён. На выходе придётся перейти его снова, в обратную сторону, — и
    при полном схождении пары это стоит полусуммы внутренних спредов.
    """
    a = FakeExchange("binance", price=D("100.0"), tick=D("0.1"))
    b = FakeExchange("aster", price=D("101.0"), tick=D("0.1"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    row = (await scan("binance", "aster", D("100"), symbols=["BTCUSDT"]))[0]

    # ask 100.05 / bid 99.95 на одной, ask 101.05 / bid 100.95 на другой:
    # внутренний спред 0.1 у каждой, половина суммы — 0.1 от цены входа
    assert row.exit_cost_pct == pytest.approx(D("0.09995"), abs=D("0.0001"))


async def test_round_metric_subtracts_both_fees_and_the_way_out():
    a = FakeExchange("binance", price=D("100.0"))
    b = FakeExchange("aster", price=D("101.0"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    row = (await scan("binance", "aster", D("100"), symbols=["BTCUSDT"]))[0]

    assert row.net_pct == row.gross_pct - row.fee_pct
    assert row.round_net_pct == row.gross_pct - row.fee_pct - row.exit_cost_pct
    assert row.round_net_pct < row.net_pct, "выход не бывает бесплатным"


async def test_wide_book_eats_the_edge_that_net_still_shows():
    """Главный случай, ради которого метрика и заведена.

    Стакан Binance на тестнете бывает шириной в полпроцента. Нетто такой вход
    показывает прибыльным, а выйти дороже, чем зашли, — и позиция открывается
    сразу в минус.
    """
    a = FakeExchange("binance", price=D("100.0"), tick=D("1.0"))   # широкий стакан
    b = FakeExchange("aster", price=D("101.0"), tick=D("0.02"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    row = (await scan("binance", "aster", D("100"), symbols=["BTCUSDT"]))[0]

    assert row.net_pct > 0, "по нетто вход выглядит выгодным"
    assert row.round_net_pct < 0, "а за круг он убыточен"


# --- комиссия в чужом активе ---


async def test_foreign_commission_is_converted_into_the_total():
    """Aster списывает комиссию своим токеном, и раньше она не входила в итог.

    За сутки это было 7.7 ASTER при цене 0.69 — пять с лишним долларов, то
    есть четверть показанной прибыли, которой на самом деле не было.
    """
    from app.exchanges.base import Income
    from app.pnl import _price_cache, pnl_report

    _price_cache.clear()
    a = FakeExchange("binance", price=D("100"))
    b = FakeExchange("aster", price=D("100"))
    # Курс токена: биржа отдаёт его обычным тикером
    b.price_by_symbol = {"ASTERUSDT": D("0.5")}
    register_adapter("binance", a)
    register_adapter("aster", b)

    b.income_rows = [
        Income(
            exchange="aster",
            symbol="BTCUSDT",
            income_type="REALIZED_PNL",
            amount=D("10"),
            asset="USDT",
            time=1,
        ),
        Income(
            exchange="aster",
            symbol="BTCUSDT",
            income_type="COMMISSION",
            amount=D("-4"),
            asset="ASTER",
            time=1,
        ),
    ]

    report = await pnl_report("BTCUSDT", "binance", "aster", hours=1)

    assert report.commission_by_asset["ASTER"] == D("-4"), "сырое значение остаётся как есть"
    assert report.commission_converted == D("-2"), "4 ASTER по 0.5 — это два доллара"
    assert report.net == D("8"), "10 реализованных минус два доллара комиссии"
    assert report.rates["ASTER"] == D("0.5")


async def test_commission_without_a_rate_is_not_silently_dropped():
    """Курса нет — расход остаётся видимым, а не превращается в ноль."""
    from app.exchanges.base import Income
    from app.pnl import _price_cache, pnl_report

    _price_cache.clear()
    a = FakeExchange("binance", price=D("100"))
    b = FakeExchange("aster", price=D("100"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    b.income_rows = [
        Income(
            exchange="aster",
            symbol="BTCUSDT",
            income_type="COMMISSION",
            amount=D("-4"),
            asset="XYZ",
            time=1,
        ),
    ]

    report = await pnl_report("BTCUSDT", "binance", "aster", hours=1)

    assert report.commission_converted == ZERO
    assert report.commission_unpriced == {"XYZ": D("-4")}
    assert report.net == ZERO, "необсчитанный расход не должен подмешиваться в итог"
