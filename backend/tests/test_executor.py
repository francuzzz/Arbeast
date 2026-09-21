"""Проверка исполнителя спреда на синтетических биржах."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from fake_exchange import FakeExchange

from app.exchanges import register_adapter, reset_adapters
from app.executor import JobStatus, SpreadExecutor, SpreadJob, SpreadJobConfig

D = Decimal


def setup_function() -> None:
    reset_adapters()


def make_pair(**kwargs) -> tuple[FakeExchange, FakeExchange]:
    """Биржа A дешевле биржи B — значит выгодно купить на A и продать на B."""
    a = FakeExchange("binance", price=D("100.0"), **kwargs.pop("a", {}))
    b = FakeExchange("aster", price=D("101.0"), **kwargs.pop("b", {}))
    register_adapter("binance", a)
    register_adapter("aster", b)
    return a, b


async def run(config: SpreadJobConfig) -> SpreadJob:
    job = SpreadJob(id="test1234", config=config)
    await SpreadExecutor(job).run()
    return job


async def test_fills_in_parts():
    """Объём набирается порциями, а не одной заявкой."""
    a, b = make_pair()
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1.0"),
            part_qty=D("0.25"),
            trigger_spread_pct=D("0.5"),
            interval_sec=0,
            poll_interval_sec=0.01,
        )
    )
    assert job.status is JobStatus.DONE
    assert job.filled_qty == D("1.0")
    assert len(job.fills) == 4
    assert len(a.orders) == 4 and len(b.orders) == 4
    # покупаем на дешёвой бирже, продаём на дорогой
    assert {o["side"] for o in a.orders} == {"BUY"}
    assert {o["side"] for o in b.orders} == {"SELL"}


async def test_waits_for_trigger():
    """Пока спред ниже триггера, ордера не ставятся."""
    a, b = make_pair()
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1.0"),
            part_qty=D("1.0"),
            trigger_spread_pct=D("5.0"),   # спред всего ~1%
            poll_interval_sec=0.01,
            timeout_sec=0.15,
        )
    )
    assert job.status is JobStatus.STOPPED
    assert job.filled_qty == 0
    assert a.orders == [] and b.orders == []


async def test_trigger_fires_when_spread_appears():
    """Как только спред дорастает до триггера — заливаемся."""
    a, b = make_pair()
    b.price = D("100.1")  # спред ~0.1%, ниже триггера 0.5%

    async def widen() -> None:
        await asyncio.sleep(0.05)
        b.price = D("101.0")  # спред ~1%

    task = asyncio.create_task(widen())
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.5"),
            part_qty=D("0.5"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
            timeout_sec=2.0,
        )
    )
    await task
    assert job.status is JobStatus.DONE
    assert job.filled_qty == D("0.5")


async def test_quantizes_to_coarser_step():
    """Ноги равняются по более грубому шагу лота, иначе позиции разъедутся."""
    a, b = make_pair(a={"step": D("0.0001")}, b={"step": D("0.001")})
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.01"),
            part_qty=D("0.0034"),
            trigger_spread_pct=D("0.5"),
            interval_sec=0,
            poll_interval_sec=0.01,
        )
    )
    # 0.0034 -> 0.003 по шагу Aster; обе ноги получают одинаковый объём
    for order_a, order_b in zip(a.orders, b.orders):
        assert order_a["qty"] == order_b["qty"]
    assert a.orders[0]["qty"] == D("0.003")


async def test_partial_fill_is_trimmed():
    """Если одна нога залилась не полностью, перекос срезается reduce-only ордером."""
    a, b = make_pair(b={"fill_ratio": D("0.5")})
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1.0"),
            part_qty=D("1.0"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
        )
    )
    # длинная нога набрала 1.0, короткая 0.5 -> лишние 0.5 срезаем продажей на A
    trims = [o for o in a.orders if o["reduce_only"]]
    assert trims, "перекос должен срезаться"
    assert trims[0]["side"] == "SELL"
    assert trims[0]["qty"] == D("0.5")
    assert trims[0]["type"] == "MARKET"

    # фактический перекос между ногами должен совпадать с тем, что отчитывает задача
    bought = sum(o["filled"] for o in a.orders if not o["reduce_only"])
    trimmed = sum(o["filled"] for o in a.orders if o["reduce_only"])
    sold = sum(o["filled"] for o in b.orders)
    imbalance = bought - trimmed - sold
    assert abs(imbalance - job.residual_delta) <= D("0.001")


async def test_trimmed_qty_excluded_from_average_price():
    """Срезанный объём в позиции не остаётся, значит и в среднюю цену входить не должен.

    Иначе средний спред задачи расходится с тем, что показывают сами биржи.
    """
    a, b = make_pair(b={"fill_ratio": D("0.5")})
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1.0"),
            part_qty=D("1.0"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
        )
    )
    bought = sum(f.buy_qty for f in job.fills)
    sold = sum(f.sell_qty for f in job.fills)
    # расхождение ног в учёте допустимо ровно на несрезаемый хвост — и ни на грамм больше
    assert bought - sold == job.residual_delta
    # первая порция срезается целиком, значит в учёте от неё ничего не остаётся
    assert job.fills[0].buy_qty == job.fills[0].sell_qty
    assert job.avg_spread_pct > 0


async def test_untrimmable_residual_is_reported():
    """Перекос меньше минимального ордера срезать нельзя — он должен быть виден в отчёте."""
    a, b = make_pair(b={"fill_ratio": D("0.5")})
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.08"),
            part_qty=D("0.08"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
        )
    )
    # 0.08 куплено / 0.04 продано -> срез 0.04 * 100 = 4 USDT < minNotional 5
    assert not [o for o in a.orders if o["reduce_only"]]
    assert job.residual_delta != 0
    assert any("минимального ордера" in line for line in job.log)


async def test_failed_leg_unwinds_the_other():
    """Если вторая нога не встала, первую немедленно закрываем — голой позиции быть не должно."""
    a, b = make_pair(b={"fail_on_side": "SELL"})
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1.0"),
            part_qty=D("1.0"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
        )
    )
    assert job.status is JobStatus.FAILED
    unwind = [o for o in a.orders if o["reduce_only"]]
    assert len(unwind) == 1
    assert unwind[0]["side"] == "SELL" and unwind[0]["type"] == "MARKET"
    assert job.filled_qty == 0


async def test_ioc_price_has_slippage_room():
    """IOC ставится с допуском к цене, иначе заявка не исполнится."""
    a, b = make_pair()
    await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.5"),
            part_qty=D("0.5"),
            trigger_spread_pct=D("0.5"),
            order_style="IOC",
            max_slippage_pct=D("0.1"),
            poll_interval_sec=0.01,
        )
    )
    buy = a.orders[0]
    assert buy["tif"] == "IOC"
    # покупка выставляется выше расчётной цены, продажа — ниже
    assert buy["price"] > D("100.0")
    assert b.orders[0]["price"] < D("101.0")


async def test_leverage_applied_to_both_legs():
    a, b = make_pair()
    await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.5"),
            part_qty=D("0.5"),
            trigger_spread_pct=D("0.5"),
            leverage=5,
            poll_interval_sec=0.01,
        )
    )
    assert a.leverage_calls == [("BTCUSDT", 5)]
    assert b.leverage_calls == [("BTCUSDT", 5)]


async def test_stop_halts_the_job():
    """Ручная остановка прерывает набор между порциями."""
    a, b = make_pair()
    config = SpreadJobConfig(
        symbol="BTCUSDT",
        total_qty=D("10"),
        part_qty=D("0.5"),
        trigger_spread_pct=D("0.5"),
        interval_sec=0.05,
        poll_interval_sec=0.01,
    )
    job = SpreadJob(id="stoptest", config=config)
    executor = SpreadExecutor(job)
    task = asyncio.create_task(executor.run())
    await asyncio.sleep(0.12)
    executor.stop()
    await task
    assert job.status is JobStatus.STOPPED
    assert 0 < job.filled_qty < D("10")


async def test_net_spread_subtracts_round_trip_fees():
    """Нетто-спред вычитает комиссии за круг: четыре тейкерские сделки."""
    a, b = make_pair(a={"taker_fee": D("0.0004")}, b={"taker_fee": D("0.0004")})
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.5"),
            part_qty=D("0.5"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
        )
    )
    # (0.04% + 0.04%) на вход и столько же на выход = 0.16%
    assert job.avg_fee_pct == D("0.16")
    assert job.avg_net_spread_pct == job.avg_spread_pct - D("0.16")
    fill = job.fills[0]
    assert fill.realized_net_spread_pct == fill.realized_spread_pct - D("0.16")


async def test_trigger_stays_gross():
    """Триггер сравнивается с валовым спредом — комиссии его не сдвигают."""
    a, b = make_pair(a={"taker_fee": D("0.005")}, b={"taker_fee": D("0.005")})
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.5"),
            part_qty=D("0.5"),
            trigger_spread_pct=D("0.5"),   # валовый спред ~1% -> заходим
            poll_interval_sec=0.01,
            timeout_sec=1.0,
        )
    )
    # комиссия круга 2% делает сделку убыточной, но триггер валовый — вход состоялся
    assert job.status is JobStatus.DONE
    assert job.avg_net_spread_pct < 0


def test_poll_pause_slows_down_without_stream():
    """Без стрима каждый опрос — четыре HTTP-запроса, поэтому шаг не меньше секунды."""
    from app.executor import poll_pause

    assert poll_pause(0.05, streaming=True) == 0.05
    assert poll_pause(0.05, streaming=False) == 1.0
    # явно заданный медленный шаг уважается в обоих режимах
    assert poll_pause(3.0, streaming=True) == 3.0
    assert poll_pause(3.0, streaming=False) == 3.0


def maker_config(**kw) -> SpreadJobConfig:
    base = dict(
        symbol="BTCUSDT",
        total_qty=D("1.0"),
        part_qty=D("1.0"),
        trigger_spread_pct=D("0.5"),
        order_style="MAKER",
        poll_interval_sec=0.01,
        maker_poll_sec=0.01,
        maker_timeout_sec=2.0,
        interval_sec=0,
        timeout_sec=5.0,
    )
    base.update(kw)
    return SpreadJobConfig(**base)


async def test_maker_quotes_on_cheaper_leg_and_hedges_on_the_other():
    """Лимитка встаёт там, где мейкерская комиссия ниже; вторая нога хеджируется рынком."""
    a, b = make_pair(a={"maker_fee": D("0.00005")}, b={"maker_fee": D("0.0005")})
    job = await run(maker_config())

    assert job.status is JobStatus.DONE
    # binance дешевле по мейкеру -> там лимитка GTX на покупку
    maker_orders = [o for o in a.orders if o["tif"] == "GTX"]
    assert len(maker_orders) == 1
    assert maker_orders[0]["side"] == "BUY"
    # aster хеджирует по рынку
    assert [o["type"] for o in b.orders] == ["MARKET"]
    assert b.orders[0]["side"] == "SELL"
    assert job.residual_delta == 0


async def test_maker_fee_is_cheaper_than_taker_round_trip():
    """Мейкер+тейкер дешевле, чем тейкер по обеим ногам."""
    a, b = make_pair(
        a={"maker_fee": D("0.00005"), "taker_fee": D("0.0004")},
        b={"maker_fee": D("0.0005"), "taker_fee": D("0.0004")},
    )
    job = await run(maker_config())
    # (мейкер 0.005% + тейкер 0.04%) * 2 = 0.09% против 0.16% у тейкер/тейкер
    assert job.avg_fee_pct == D("0.09")
    assert job.avg_fee_pct < D("0.16")


async def test_maker_leg_can_be_forced():
    """Ногу под лимитку можно задать явно."""
    a, b = make_pair(a={"maker_fee": D("0.00005")}, b={"maker_fee": D("0.0005")})
    await run(maker_config(maker_exchange="aster"))
    assert [o["tif"] for o in b.orders] == ["GTX"]
    assert b.orders[0]["side"] == "SELL"
    assert [o["type"] for o in a.orders] == ["MARKET"]


async def test_maker_retries_when_post_only_rejected():
    """GTX отклоняется, если заявка встала бы тейкером — пробуем снова, а не падаем."""
    a, b = make_pair(a={"reject_gtx": 2})
    job = await run(maker_config())
    assert job.status is JobStatus.DONE
    assert any("отклонена" in line for line in job.log)
    assert job.filled_qty == D("1.0")


async def test_maker_repegs_when_price_moves():
    """Когда цена уходит, заявка снимается и переставляется."""
    a, b = make_pair(a={"maker_fills_after": None})   # лимитка не исполняется

    async def move() -> None:
        # сдвигаем цену так, чтобы заявку пришлось переставить, но спред остался выше триггера
        await asyncio.sleep(0.05)
        a.price = D("100.2")

    task = asyncio.create_task(move())
    job = await run(maker_config(maker_timeout_sec=0.4))
    await task
    assert a.cancels, "заявку должны были снять при уходе цены"
    assert len([o for o in a.orders if o["tif"] == "GTX"]) > 1


async def test_maker_timeout_leaves_nothing_naked():
    """Если лимитка так и не исполнилась, ни позиции, ни хеджа быть не должно."""
    a, b = make_pair(a={"maker_fills_after": None})
    job = await run(maker_config(maker_timeout_sec=0.3))
    assert job.filled_qty == 0
    assert [o for o in b.orders] == [], "хеджировать нечего"
    assert job.residual_delta == 0
    assert any("не исполнилась" in line for line in job.log)


async def test_close_sells_the_long_leg_and_buys_the_short_leg():
    """Закрытие бьёт в направлении реальной позиции, а не по выгодности спреда.

    Раньше при reduce_only=True направление выбиралось так же, как при
    открытии — по тому, какая сторона спреда выгоднее сейчас. Если она не
    совпадала с реальной позицией, биржа отклоняла ордер как reduceOnly
    (именно так и произошло при первом живом прогоне через интерфейс).
    Здесь триггер специально выставлен так, что "открывающая" логика выбрала
    бы противоположное направление — фикс должен её игнорировать.
    """
    a = FakeExchange("binance", price=D("100.0"), open_position_qty=D("0.01"))
    b = FakeExchange("aster", price=D("101.0"), open_position_qty=D("-0.01"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.01"),
            part_qty=D("0.01"),
            trigger_spread_pct=D("-100"),  # закрытие не должно зависеть от величины спреда
            reduce_only=True,
            interval_sec=0,
            poll_interval_sec=0.01,
        )
    )

    assert job.status is JobStatus.DONE
    assert job.error is None
    assert [o["side"] for o in a.orders] == ["SELL"]
    assert [o["side"] for o in b.orders] == ["BUY"]
    assert all(o["reduce_only"] for o in a.orders + b.orders)


async def test_close_without_open_position_fails_clearly():
    a, b = make_pair()  # обе флэт
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.01"),
            part_qty=D("0.01"),
            trigger_spread_pct=D("0.5"),
            reduce_only=True,
            poll_interval_sec=0.01,
        )
    )
    assert job.status is JobStatus.FAILED
    assert "закрывать нечего" in (job.error or "")
    assert a.orders == [] and b.orders == []


async def test_close_trigger_uses_captured_spread_not_reverse_spread():
    """Триггер закрытия сравнивается со спредом, захваченным за круг.

    Позиция набрана по широкому спреду, он сошёлся — закрываться выгодно.
    Спред обратного входа при этом отрицательный, и если сравнивать триггер
    с ним (как было раньше), задача висит вечно, пока прибыль ждёт рядом.
    """
    # binance LONG по 100, aster SHORT по 101 -> спред входа ~1%
    a = FakeExchange("binance", price=D("100.5"), open_position_qty=D("1"))
    b = FakeExchange("aster", price=D("100.6"), open_position_qty=D("-1"))
    a.entry_override, b.entry_override = D("100"), D("101")
    register_adapter("binance", a)
    register_adapter("aster", b)

    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1"),
            part_qty=D("1"),
            # обратный спред здесь около -0.1%, но за круг захвачено ~0.9%
            trigger_spread_pct=D("0.5"),
            reduce_only=True,
            interval_sec=0,
            poll_interval_sec=0.01,
            timeout_sec=2.0,
        )
    )

    assert job.status is JobStatus.DONE, f"закрытие должно сработать, а не ждать: {job.log}"
    assert job.filled_qty == D("1")
    # ноги закрылись в нужные стороны
    assert [o["side"] for o in a.orders] == ["SELL"]
    assert [o["side"] for o in b.orders] == ["BUY"]


def test_trigger_metric_switches_between_open_and_close():
    """Метрика триггера: при наборе — спред входа, при закрытии — спред за круг."""
    from decimal import Decimal as Dec

    from app.executor import SpreadExecutor, SpreadJob, SpreadJobConfig as Cfg
    from app.spread import SpreadSide

    side = SpreadSide(
        direction="A_LONG_B_SHORT",
        long_exchange="binance",
        short_exchange="aster",
        buy_price=Dec("100"),
        sell_price=Dec("100"),
        fillable_qty=Dec("1"),
        spread_pct=Dec("-0.1"),      # закрываться "невыгодно" как самостоятельный вход
        funding_24h_pct=Dec("0"),
        fee_pct=Dec("0.16"),
        exit_cost_pct=Dec("0"),
        fees_estimated=False,
    )

    def executor(reduce_only: bool, entry: Dec | None) -> SpreadExecutor:
        cfg = Cfg(symbol="BTCUSDT", total_qty=Dec("1"), part_qty=Dec("1"), reduce_only=reduce_only)
        ex = SpreadExecutor(SpreadJob(id="x", config=cfg))
        ex._entry_spread_pct = entry
        return ex

    # набор: метрика — сам спред
    value, net, label = executor(False, None)._trigger_metric(side)
    assert value == Dec("-0.1") and label == "спред"
    assert net == Dec("-0.1") - Dec("0.16")

    # закрытие: метрика — спред входа плюс спред закрытия
    value, net, label = executor(True, Dec("1.0"))._trigger_metric(side)
    assert value == Dec("0.9"), "0.9% захвачено за круг, хотя обратный спред отрицательный"
    assert net == Dec("0.9") - Dec("0.16")
    assert label == "спред за круг"


async def test_open_trigger_still_uses_plain_spread():
    """При наборе метрика прежняя — спред текущего входа."""
    a, b = make_pair()
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("0.5"),
            part_qty=D("0.5"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
        )
    )
    assert job.status is JobStatus.DONE
    assert not any("спред за круг" in line for line in job.log)


def test_maker_price_steps_inside_the_spread():
    """Лимитка встаёт впереди очереди, а не в её хвост.

    Встать по лучшей цене — значит попасть за всю очередь на уровне; на
    тестнете там десятки тысяч контрактов, и заявка не исполняется вовсе.
    """
    from app.executor import maker_price

    tick = D("0.01")
    bid, ask = D("50.30"), D("50.33")  # спред 3 тика — место для улучшения есть

    assert maker_price(bid, ask, tick, "BUY", 1) == D("50.31")
    assert maker_price(bid, ask, tick, "SELL", 1) == D("50.32")


def test_maker_price_never_crosses_the_book():
    """Улучшение цены не должно пересекать противоположную сторону — иначе post-only отклонят."""
    from app.executor import maker_price

    tick = D("0.01")

    # спред ровно 1 тик: улучшать некуда, встаём по своей лучшей цене
    bid, ask = D("50.30"), D("50.31")
    assert maker_price(bid, ask, tick, "BUY", 1) == bid
    assert maker_price(bid, ask, tick, "SELL", 1) == ask

    # запрошено улучшение больше спреда — упираемся в тик от чужой стороны
    wide_bid, wide_ask = D("50.30"), D("50.34")
    assert maker_price(wide_bid, wide_ask, tick, "BUY", 10) == D("50.33")
    assert maker_price(wide_bid, wide_ask, tick, "SELL", 10) == D("50.31")


def test_maker_improve_can_be_disabled():
    """С improve_ticks=0 поведение прежнее — встаём по лучшей цене."""
    from app.executor import maker_price

    bid, ask = D("50.30"), D("50.33")
    assert maker_price(bid, ask, D("0.01"), "BUY", 0) == bid
    assert maker_price(bid, ask, D("0.01"), "SELL", 0) == ask


async def test_stopping_the_server_is_written_into_the_job_log():
    """Задача живёт в памяти: при остановке сервера она должна сказать об этом.

    Иначе со стороны выглядит так, будто её кто-то снял: 19.09.2026 ручной
    залив на 龙虾USDT пропал после выкладки без единой строки в журнале. Та,
    что ещё ждала триггер, после перезапуска продолжится сама.
    """
    from app import executor as ex

    job = ex.SpreadJob(id="shutdown1", config=ex.SpreadJobConfig(
        symbol="龙虾USDT", total_qty=D("100"), part_qty=D("25")))
    job.status = ex.JobStatus.WAITING
    ex._jobs[job.id] = job
    try:
        await ex.stop_all()
        assert any("продолжит ждать триггер" in line for line in job.log)
    finally:
        ex._jobs.pop(job.id, None)


async def test_waiting_job_survives_a_restart_and_filling_one_does_not(tmp_path):
    """Ждущая задача поднимается сама; прерванная посреди залива — нет."""
    from app import executor as ex
    from app import state

    state.configure(tmp_path / "state.sqlite")
    make_pair()

    def waiting_config(symbol: str) -> SpreadJobConfig:
        # Триггер недостижим — задача так и останется в ожидании
        return SpreadJobConfig(symbol=symbol, total_qty=D("1"), part_qty=D("1"),
                               trigger_spread_pct=D("500"), poll_interval_sec=0.01)

    try:
        waiting = ex.start_job(waiting_config("BTCUSDT"))
        filling = ex.start_job(waiting_config("ETHUSDT"))
        await asyncio.sleep(0.05)
        filling.status = ex.JobStatus.FILLING
        state.save("job", filling.id, filling.status.value, filling.config)

        await ex.stop_all()
        ids = {waiting.id, filling.id}
        for jid in ids:
            ex._jobs.pop(jid, None)
            ex._executors.pop(jid, None)

        assert ex.resume_jobs() == 1
        resumed = ex.get_job(waiting.id)
        assert resumed is not None and resumed.config.symbol == "BTCUSDT"
        assert any("восстановлена после перезапуска" in line for line in resumed.log)
        assert ex.get_job(filling.id) is None, "задачу посреди залива не продолжаем"
    finally:
        await ex.stop_all()
        ex._jobs.clear()
        ex._executors.clear()
        state.configure(None)


def stale_aster(monkeypatch, on_confirm=None):
    """Стрим отдаёт Aster полуторасекундной давности; перепроверка идёт по REST.

    `on_confirm` вызывается перед перепроверкой: так рынок «уходит» к моменту,
    когда мы смотрим на свежий стакан.
    """
    import dataclasses

    from app import executor as executor_mod
    from app.spread import quote_spread as real_quote

    confirms = []

    async def fake(*args, max_age_ms=None, **kwargs):
        if max_age_ms is not None:
            confirms.append(max_age_ms)
            if on_confirm:
                on_confirm()
            return await real_quote(*args, **kwargs)
        quote = await real_quote(*args, **kwargs)
        return dataclasses.replace(quote, b=dataclasses.replace(quote.b, source="ws", book_age_ms=1726))

    monkeypatch.setattr(executor_mod, "quote_spread", fake)
    return confirms


async def test_trigger_on_stale_book_is_rechecked_and_dropped(monkeypatch):
    """BTWUSDT 20.09.2026: спред был только на старом стакане Aster.

    По свежему стакану его нет — ордеров быть не должно, ни одной ноги.
    """
    a, b = make_pair()
    confirms = stale_aster(monkeypatch, on_confirm=lambda: setattr(b, "price", D("100.05")))
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1.0"),
            part_qty=D("1.0"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
            timeout_sec=0.3,
        )
    )
    assert confirms, "старый стакан должен перепроверяться по REST"
    assert a.orders == [] and b.orders == []
    assert job.filled_qty == 0
    assert any("старом стакане" in line for line in job.log)


async def test_trigger_on_stale_book_fires_when_fresh_book_agrees(monkeypatch):
    """Тихий стакан — не повод не входить: свежий подтвердил спред, заливаемся."""
    a, b = make_pair()
    confirms = stale_aster(monkeypatch)
    job = await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1.0"),
            part_qty=D("1.0"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
        )
    )
    assert confirms == [500]
    assert job.status is JobStatus.DONE
    assert job.filled_qty == D("1.0")


async def test_stale_confirmation_is_throttled(monkeypatch):
    """На стоячем фантомном спреде REST дёргается не чаще раза в секунду."""
    a, b = make_pair()
    confirms = stale_aster(monkeypatch, on_confirm=lambda: setattr(b, "price", D("100.05")))

    # Цена возвращается после каждой перепроверки: стрим опять рисует спред
    from app import executor as executor_mod

    inner = executor_mod.quote_spread

    async def flapping(*args, max_age_ms=None, **kwargs):
        if max_age_ms is None:
            b.price = D("101.0")
        return await inner(*args, max_age_ms=max_age_ms, **kwargs)

    monkeypatch.setattr(executor_mod, "quote_spread", flapping)
    await run(
        SpreadJobConfig(
            symbol="BTCUSDT",
            total_qty=D("1.0"),
            part_qty=D("1.0"),
            trigger_spread_pct=D("0.5"),
            poll_interval_sec=0.01,
            timeout_sec=0.5,
        )
    )
    assert len(confirms) == 1
    assert a.orders == [] and b.orders == []


async def test_each_fill_is_journaled_with_both_leg_prices(tmp_path):
    """Цены обеих ног по каждой порции — на диске: задача в памяти стирается
    выкладкой, а по ним считают вход и среднюю ручного залива."""
    from app import fills

    fills.configure(tmp_path / "fills.jsonl")
    try:
        make_pair()
        job = await run(
            SpreadJobConfig(
                symbol="BTCUSDT",
                total_qty=D("1.0"),
                part_qty=D("0.5"),
                trigger_spread_pct=D("0.5"),
                interval_sec=0,
                poll_interval_sec=0.01,
            )
        )
        rows = fills.read(job.network)
        assert len(rows) == 2
        first = rows[-1]
        assert first.origin == "manual" and not first.reduce_only
        assert (first.long_exchange, first.short_exchange) == ("binance", "aster")
        assert first.buy_qty == D("0.5") and first.sell_qty == D("0.5")
        assert first.buy_price > 0 and first.sell_price > first.buy_price
        assert first.ts > 0
        assert fills.read(job.network, origin="hunter") == []
        assert fills.read("testnet" if job.network == "mainnet" else "mainnet") == []
    finally:
        fills.configure(None)


def test_journal_skips_broken_lines_and_keeps_the_latest_copy(tmp_path):
    from app import fills

    path = tmp_path / "fills.jsonl"
    fills.configure(path)
    try:
        base = dict(job_id="j", network="mainnet", origin="manual", symbol="BTWUSDT", reduce_only=False,
                    long_exchange="aster", short_exchange="binance", buy_qty=D(100), sell_qty=D(100),
                    spread_pct=D("0.2"), fee_pct=D("0.18"))
        fills.append(fills.FillRecord(id="j-1", ts=1.0, buy_price=D("0.5"), sell_price=D("0.51"),
                                      backfilled=True, **base))
        with path.open("a", encoding="utf-8") as fh:
            fh.write('{"id": "обрыв\n')
        fills.append(fills.FillRecord(id="j-1", ts=1.0, buy_price=D("0.5727300"), sell_price=D("0.5741000"), **base))
        [row] = fills.read("mainnet")
        assert row.buy_price == D("0.5727300") and not row.backfilled
    finally:
        fills.configure(None)
