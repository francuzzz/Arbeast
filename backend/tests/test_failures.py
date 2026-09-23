"""Сбои бирж: неизвестный результат ордера, перекосы, неподтверждённое закрытие.

Каждый тест — сценарий, в котором раньше оставалась голая или непокрытая
позиция. Позиции фейковых бирж меняются от исполненных ордеров, поэтому
проверяется итог на биржах, а не только отчёт задачи.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from fake_exchange import FakeExchange

from app import protection
from app.exchanges import register_adapter, reset_adapters
from app.executor import JobStatus, SpreadExecutor, SpreadJob, SpreadJobConfig, start_job
from app.protection import Guard, GuardConfig, GuardStatus, GuardWatcher

D = Decimal


def setup_function() -> None:
    reset_adapters()


def pair(a: dict | None = None, b: dict | None = None, a_pos: str = "0", b_pos: str = "0"):
    """Биржа A дешевле B на 1% — выгодно купить на A и продать на B."""
    ex_a = FakeExchange("binance", price=D("100.0"), open_position_qty=D(a_pos), **(a or {}))
    ex_b = FakeExchange("aster", price=D("101.0"), open_position_qty=D(b_pos), **(b or {}))
    register_adapter("binance", ex_a)
    register_adapter("aster", ex_b)
    return ex_a, ex_b


def entry(**kw) -> SpreadJobConfig:
    base = dict(
        symbol="BTCUSDT",
        total_qty=D("1"),
        part_qty=D("1"),
        trigger_spread_pct=D("0.5"),
        poll_interval_sec=0.01,
        interval_sec=0,
    )
    base.update(kw)
    return SpreadJobConfig(**base)


def maker(**kw) -> SpreadJobConfig:
    base = dict(order_style="MAKER", maker_poll_sec=0.01, maker_timeout_sec=1.0, timeout_sec=3.0)
    base.update(kw)
    return entry(**base)


async def run(config: SpreadJobConfig) -> SpreadJob:
    job = SpreadJob(id="failtest", config=config)
    await SpreadExecutor(job).run()
    return job


def reduce_orders(ex: FakeExchange) -> list[dict]:
    return [o for o in ex.orders if o["reduce_only"]]


# --- мейкер ---


async def test_maker_stops_quoting_when_the_hedge_fails():
    """Хедж не встал — новых лимиток нет, непокрытую ногу снимает сверка.

    Раньше мейкер продолжал набирать объём: при цели 1 выходило 3 на одной
    бирже и 0 на другой.
    """
    a, b = pair(
        a={"maker_fee": D("0.00005")},
        b={"maker_fee": D("0.0005"), "fail_on_side": "SELL"},
    )
    job = await run(maker(part_qty=D("0.5")))

    assert job.status is JobStatus.FAILED
    assert len([o for o in a.orders if o["tif"] == "GTX"]) == 1, "после отказа хеджа заявок быть не должно"
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))
    assert not job.unhedged


async def test_maker_does_not_requote_until_cancel_is_confirmed(monkeypatch):
    """Отмена не подтверждена — новая заявка не ставится: иначе исполнятся обе."""
    from app import executor

    monkeypatch.setattr(executor, "CANCEL_CONFIRM_ATTEMPTS", 3)
    a, b = pair(
        a={"maker_fee": D("0.00005"), "maker_fills_after": None, "cancel_failures": 1000},
        b={"maker_fee": D("0.0005")},
    )

    async def move() -> None:
        await asyncio.sleep(0.05)
        a.price = D("100.2")

    mover = asyncio.create_task(move())
    job = await run(maker(maker_timeout_sec=0.5))
    await mover

    assert len([o for o in a.orders if o["tif"] == "GTX"]) == 1
    assert job.status is JobStatus.FAILED
    assert "не подтверждена" in (job.error or "")


# --- компенсация ---


async def test_close_completes_the_lagging_leg_instead_of_reopening():
    """На выходе перекос устраняется дозакрытием отстающей ноги.

    Раньше компенсация шла как на входе: SELL reduce-only на бирже шорта,
    который биржа отклонит, а оставшийся лонг никто не трогал.
    """
    a, b = pair(a={"fill_script": [D("0.5")]}, a_pos="1", b_pos="-1")
    job = await run(entry(reduce_only=True, trigger_spread_pct=D("-100")))

    assert job.status is JobStatus.DONE
    assert [o["side"] for o in a.orders] == ["SELL", "SELL"]
    assert [o["side"] for o in b.orders] == ["BUY"]
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))


async def test_close_retries_the_leg_that_failed_instead_of_reopening_the_other():
    """Одна нога закрытия отклонена — повторяем её, а не откатываем закрывшуюся."""
    a, b = pair(a={"fill_script": [D("0")]}, a_pos="1", b_pos="-1")
    job = await run(entry(reduce_only=True, trigger_spread_pct=D("-100"), order_style="MARKET"))

    assert not [o for o in b.orders if o["side"] == "SELL"], "шорт на B открывать заново нельзя"
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))
    assert job.status is JobStatus.DONE


async def test_partial_compensation_is_counted_by_what_actually_filled():
    """Запросили срезать 0.5, исполнилось 0.25 — учёт это видит, сверка дорезает."""
    a, b = pair(a={"fill_script": [D("1"), D("0.5")]}, b={"fill_script": [D("0.5")]})
    job = await run(entry())

    assert job.fills[0].residual_delta == D("0.25")
    assert any("частично" in line for line in job.log)
    assert a.open_position_qty + b.open_position_qty == 0, "ноги на биржах должны сойтись"
    assert not job.unhedged


async def test_unfixable_imbalance_marks_the_job_unhedged():
    a, b = pair(b={"fill_script": [D("0.5")]})
    a.fail_on_side = None

    original = a.place_order

    async def no_reduce(symbol, side, qty, **kw):
        if kw.get("reduce_only"):
            from app.exchanges.base import ExchangeError

            raise ExchangeError("binance", "биржа недоступна")
        return await original(symbol, side, qty, **kw)

    a.place_order = no_reduce  # type: ignore[assignment]
    job = await run(entry(total_qty=D("0.5"), part_qty=D("0.5")))

    assert job.unhedged
    assert job.status is JobStatus.FAILED


# --- потерянный ответ ---


async def test_lost_response_after_fill_is_found_not_unwound():
    """Ответ потерян, а ордер исполнился: вторую ногу закрывать нельзя."""
    a, b = pair(b={"lose_response_on": "SELL"})
    job = await run(entry())

    assert job.status is JobStatus.DONE
    assert not reduce_orders(a), "первую ногу откатывать было нельзя: вторая стоит"
    assert (a.open_position_qty, b.open_position_qty) == (D("1"), D("-1"))
    assert any("найден" in line for line in job.log)


async def test_order_that_never_reached_the_exchange_unwinds_the_other_leg():
    """Ответа нет, и ордера на бирже нет — это отказ, первую ногу закрываем."""
    a, b = pair(b={"drop_request_on": "SELL"})
    job = await run(entry())

    assert job.status is JobStatus.FAILED
    assert [o["side"] for o in reduce_orders(a)] == ["SELL"]
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))


async def test_unknown_outcome_is_not_compensated_blindly():
    """Выяснить судьбу ордера не удалось — решает сверка по позициям, не догадка."""
    a, b = pair(b={"lose_response_on": "SELL", "lookup_failures": 100})
    job = await run(entry())

    assert job.status is JobStatus.FAILED
    assert "неизвестен" in (job.error or "")
    assert not reduce_orders(a), "ноги на биржах ровные — закрывать было нечего"
    assert (a.open_position_qty, b.open_position_qty) == (D("1"), D("-1"))


async def test_unknown_outcome_with_a_naked_leg_is_settled_by_positions():
    a, b = pair(b={"drop_request_on": "SELL", "lookup_failures": 100})
    job = await run(entry())

    assert job.status is JobStatus.FAILED
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))


# --- сторож ---


async def run_guard(guard: Guard, timeout: float = 3.0) -> Guard:
    watcher = GuardWatcher(guard)
    task = asyncio.create_task(watcher.run())
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        watcher.stop()
        await task
    return guard


def converged(a_kw: dict | None = None) -> tuple[FakeExchange, FakeExchange]:
    """Позиция binance LONG @100 / aster SHORT @101, рынок сошёлся — тейк в плюсе."""
    a = FakeExchange("binance", price=D("100.5"), open_position_qty=D("1"), **(a_kw or {}))
    b = FakeExchange("aster", price=D("100.6"), open_position_qty=D("-1"))
    a.entry_override, b.entry_override = D("100"), D("101")
    register_adapter("binance", a)
    register_adapter("aster", b)
    return a, b


async def test_guard_confirms_the_close_on_both_exchanges():
    a, b = converged()
    guard = await run_guard(
        Guard(id="g1", config=GuardConfig(symbol="BTCUSDT", take_profit_pct=D("0.1"), poll_interval_sec=0.01))
    )

    assert guard.status is GuardStatus.TRIGGERED
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))
    assert any("подтверждено" in line for line in guard.log)


async def test_guard_does_not_let_go_until_both_exchanges_are_flat(monkeypatch):
    """Закрытие не удалось — сторож не отпускает пару, а падает в FAILED."""
    monkeypatch.setattr(protection, "MAX_CLOSE_ATTEMPTS", 2)
    a, b = converged(a_kw={"fail_on_side": "SELL"})
    guard = await run_guard(
        Guard(id="g2", config=GuardConfig(symbol="BTCUSDT", take_profit_pct=D("0.1"), poll_interval_sec=0.01))
    )

    assert guard.status is GuardStatus.FAILED
    assert "не закрыта" in (guard.error or "")
    assert a.open_position_qty == D("1")


async def test_guard_closes_a_naked_leg():
    """Одна нога пустая — стоп по спреду не посчитать, но оставлять голую ногу нельзя."""
    a = FakeExchange("binance", price=D("100"), open_position_qty=D("1"))
    b = FakeExchange("aster", price=D("101"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    guard = Guard(id="g3", config=GuardConfig(symbol="BTCUSDT", stop_loss_usdt=D("5"), poll_interval_sec=0.01))
    guard.armed = True
    await run_guard(guard)

    assert guard.status is GuardStatus.TRIGGERED
    assert a.open_position_qty == 0


async def test_guard_survives_a_restart(tmp_path):
    """Сторож живёт в памяти, но его состояние — на диске и поднимается при старте."""
    a = FakeExchange("binance", price=D("100"), open_position_qty=D("1"))
    b = FakeExchange("aster", price=D("101"), open_position_qty=D("-1"))
    register_adapter("binance", a)
    register_adapter("aster", b)
    protection.configure_store(tmp_path / "guards.json")

    guard = protection.start_guard(
        GuardConfig(symbol="BTCUSDT", stop_loss_usdt=D("1000"), poll_interval_sec=0.01)
    )
    for _ in range(100):
        if guard.armed:
            break
        await asyncio.sleep(0.01)
    assert guard.armed

    await protection.stop_all()                   # процесс остановился
    protection._guards.clear()                    # новый процесс: в памяти пусто
    protection._watchers.clear()

    assert protection.restore_guards() == 1
    restored = protection.get_guard(guard.id)
    assert restored is not None
    assert restored.status is GuardStatus.WATCHING and restored.armed
    assert restored.config.stop_loss_usdt == D("1000")
    await protection.stop_all()


async def test_restart_in_the_middle_of_a_close_finishes_it(tmp_path):
    a, b = converged()
    protection.configure_store(tmp_path / "guards.json")
    guard = Guard(
        id="g4",
        config=GuardConfig(symbol="BTCUSDT", take_profit_pct=D("0.1"), poll_interval_sec=0.01),
        status=GuardStatus.CLOSING,
        armed=True,
    )
    await run_guard(guard)

    assert guard.status is GuardStatus.TRIGGERED
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))


# --- переключение сети ---


async def test_nothing_starts_while_the_network_is_switching(monkeypatch, tmp_path):
    from app import network

    monkeypatch.setattr(network, "_current", "testnet")
    monkeypatch.setattr(network, "journal_path", lambda net: tmp_path / f"hunts-{net}.jsonl")
    gate, entered = asyncio.Event(), asyncio.Event()

    async def slow_close_all() -> None:
        entered.set()
        await gate.wait()

    monkeypatch.setattr("app.exchanges.close_all", slow_close_all)
    switching = asyncio.create_task(network.switch("mainnet"))
    await entered.wait()

    with pytest.raises(network.SwitchRefused):
        start_job(SpreadJobConfig(symbol="BTCUSDT", total_qty=D("1"), part_qty=D("1")))
    with pytest.raises(network.SwitchRefused):
        protection.start_guard(GuardConfig(symbol="BTCUSDT", stop_loss_usdt=D("1")))

    gate.set()
    assert await switching == "mainnet"


async def test_job_refuses_to_trade_in_a_network_it_was_not_started_in(monkeypatch):
    from app import network

    pair()
    monkeypatch.setattr(network, "_current", "testnet")
    job = SpreadJob(id="nettest1", config=entry(), network="mainnet")
    await SpreadExecutor(job).run()

    assert job.status is JobStatus.FAILED
    assert "сеть переключилась" in (job.error or "")


# --- разбор промахов ---


async def test_missed_ioc_is_explained_with_the_real_price():
    """IOC не исполнился — в логе задачи видно, где на бирже была цена.

    16–17.09.2026 шесть боевых входов не состоялись, и по логу задачи нельзя
    было понять, ушла цена за время ордера или стакан уже тогда был не тот.
    """
    a, b = pair(a={"fill_script": [D("0")]})
    job = await run(entry(max_empty_parts=1, timeout_sec=1.0))

    assert any(line.split(" ", 1)[1].startswith("триггер:") for line in job.log)
    missed = [line for line in job.log if "binance: BUY IOC" in line]
    assert missed, job.log
    assert "исполнен на 0.000 из 1.000" in missed[0] and "на бирже сейчас ask 100.05" in missed[0]
    assert not any("aster: SELL IOC" in line for line in job.log), "исполненную ногу не разбираем"


# --- ноги по очереди ---


async def test_sequential_miss_on_the_first_leg_costs_nothing():
    """IOC на отстающей бирже не исполнился — вторая нога не ставится вовсе.

    Разом в этом случае исполнялась опережающая биржа, и её ногу приходилось
    срезать с убытком (17.09.2026, BULLAUSDT).
    """
    a, b = pair(b={"fill_script": [D("0")]})
    job = await run(entry(first_leg="aster", max_empty_parts=1, timeout_sec=1.0))

    assert a.orders == [], "хеджировать было нечего"
    assert len(b.orders) == 1 and b.orders[0]["tif"] == "IOC"
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))
    assert any("aster: SELL IOC" in line for line in job.log)


async def test_sequential_hedges_by_market_what_the_first_leg_filled():
    a, b = pair(b={"fill_script": [D("0.5")]})
    job = await run(entry(first_leg="aster", max_empty_parts=1, timeout_sec=1.0))

    first_hedge = a.orders[0]
    assert first_hedge["type"] == "MARKET" and first_hedge["side"] == "BUY"
    assert first_hedge["qty"] == D("0.5")
    assert a.open_position_qty + b.open_position_qty == 0, "ноги сходятся"
    assert job.filled_qty >= D("0.5")


async def test_sequential_failed_hedge_closes_the_first_leg():
    a, b = pair(a={"fail_on_side": "BUY"})
    job = await run(entry(first_leg="aster"))

    assert job.status is JobStatus.FAILED
    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0")), "голой ноги не осталось"


def test_first_leg_must_be_one_of_the_pair():
    from app.hunter import HunterConfig

    with pytest.raises(ValueError, match="первая нога"):
        HunterConfig(take_profit_pct=D("0.2"), first_leg="okx").validate()
    with pytest.raises(ValueError, match="мейкер"):
        HunterConfig(take_profit_pct=D("0.2"), first_leg="aster", order_style="MAKER").validate()
    HunterConfig(take_profit_pct=D("0.2"), first_leg="aster").validate()


# --- сверка не трогает чужие позиции ---


async def test_settle_leaves_positions_that_were_there_before_the_job(monkeypatch):
    """龙虾USDT 21.09.2026: задача Gate⇄Aster упёрлась в лимит Aster (-5018) и
    ничего не исполнила. Сверка увидела на Aster шорт 200 — хедж связки
    Binance⇄Aster — приняла его за перекос и откупила, оставив лонг на
    Binance голым. Позиции, бывшие до задачи, сверка трогать не должна."""
    from app import executor

    monkeypatch.setattr(executor, "SETTLE_DELAY_SEC", 0)
    a, b = pair(b={"fail_on_side": "SELL"}, b_pos="-2")
    job = await run(entry(first_leg="aster"))

    assert job.status is JobStatus.FAILED
    assert b.open_position_qty == D("-2"), "шорт другой связки должен остаться"
    assert a.open_position_qty == D("0")
    assert reduce_orders(b) == [], "на Aster не должно быть ни одного откупа"
    assert any("позиции до задачи" in line for line in job.log)


async def test_settle_removes_only_what_the_job_added(monkeypatch):
    """Ноги разом: Binance купил, Aster отказал. Лишнюю ногу на Binance сверка
    снимает, а чужой шорт на Aster оставляет как был."""
    from app import executor

    monkeypatch.setattr(executor, "SETTLE_DELAY_SEC", 0)
    a, b = pair(b={"fail_on_side": "SELL"}, b_pos="-2")
    job = await run(entry())

    assert job.status is JobStatus.FAILED
    assert a.open_position_qty == D("0"), "купленное задачей снято"
    assert b.open_position_qty == D("-2"), "чужой шорт не тронут"
    assert reduce_orders(b) == []
    assert not job.unhedged


async def test_settle_needs_a_baseline_before_any_order(monkeypatch):
    """Позиции до задачи не получить — задача не ставит ни одного ордера:
    разобрать сбой потом было бы не по чему."""
    from app import executor

    monkeypatch.setattr(executor, "SETTLE_DELAY_SEC", 0)
    a, b = pair()

    async def broken(symbol=None):
        raise executor.ExchangeError("aster", "позиции недоступны")

    monkeypatch.setattr(b, "positions", broken)
    job = await run(entry())
    assert job.status is JobStatus.FAILED
    assert a.orders == [] and b.orders == []
    assert "до задачи не получены" in (job.error or "")


# --- цена ноги с учётом компенсации ---


async def test_close_records_the_market_price_of_the_top_up_not_the_quote(monkeypatch):
    """龙虾USDT 23.09.2026: IOC на Binance не исполнился, остаток дозакрыт рынком
    по 0.20064, а в журнал попала котировка 0.1994 — и выход выглядел
    прибыльнее, чем был."""
    from app import executor

    monkeypatch.setattr(executor, "SETTLE_DELAY_SEC", 0)
    a, b = pair(a={"fill_script": [D("0")]}, a_pos="-1", b_pos="1")
    real_place = a.place_order

    async def market_moves(symbol, side, qty, type="LIMIT", **kw):
        if type == "MARKET":
            a.price = D("101.5")      # пока IOC промахивался, цена ушла
        return await real_place(symbol, side, qty, type=type, **kw)

    monkeypatch.setattr(a, "place_order", market_moves)
    job = await run(entry(reduce_only=True, trigger_spread_pct=D("-1000"), total_qty=D("1"), part_qty=D("1")))

    assert (a.open_position_qty, b.open_position_qty) == (D("0"), D("0"))
    [fill] = job.fills
    assert fill.buy_qty == D("1")
    assert fill.buy_price == D("101.5"), "в порции цена добора, а не котировка"
    assert any("дозакрыт на binance по 101.5" in line for line in job.log)


def test_leg_price_blends_order_and_compensation():
    from app.exchanges.base import Order
    from app.executor import SpreadExecutor, SpreadJob

    ex = SpreadExecutor(SpreadJob(id="p", config=entry()))

    def order(filled, px):
        return Order("binance", "BTCUSDT", "1", "", "BUY", "LIMIT", "FILLED", D(px), D(filled), D(filled), D(px))

    # Дозакрытие: 60 по 100 и добор 40 по 101 — средневзвешенная
    assert ex._leg_price(order("60", "100"), D("40"), D("101"), D("99")) == D("100.4")
    # Срез на входе: купили 100 по 100, лишние 40 продали по 99 — чистая стоимость 60
    assert ex._leg_price(order("100", "100"), D("-40"), D("99"), D("98")) == (D("10000") - D("3960")) / 60
    # Без компенсации — цена ордера
    assert ex._leg_price(order("1", "100"), D("0"), D("0"), D("98")) == D("100")
