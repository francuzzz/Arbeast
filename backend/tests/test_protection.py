"""Проверка сторожа TP/SL."""

from __future__ import annotations

import asyncio
import contextlib
import time
from decimal import Decimal

from fake_exchange import FakeExchange

from app.exchanges import register_adapter, reset_adapters
from app.protection import (
    Guard,
    GuardConfig,
    GuardStatus,
    GuardWatcher,
    check_thresholds,
)

D = Decimal


def setup_function() -> None:
    reset_adapters()


# --- пороги: чистая логика, без сети ---


def test_take_profit_fires_on_percent_and_usdt():
    cfg = GuardConfig(symbol="BTCUSDT", take_profit_pct=D("0.2"))
    assert check_thresholds(cfg, D("5"), D("0.25")) is not None
    assert check_thresholds(cfg, D("5"), D("0.19")) is None

    cfg = GuardConfig(symbol="BTCUSDT", take_profit_usdt=D("10"))
    assert check_thresholds(cfg, D("10"), D("0.01")) is not None
    assert check_thresholds(cfg, D("9.99"), D("5")) is None


def test_stop_loss_takes_positive_magnitude():
    """Стоп задаётся положительным числом — это размер убытка, а не порог со знаком."""
    cfg = GuardConfig(symbol="BTCUSDT", stop_loss_pct=D("0.3"))
    assert check_thresholds(cfg, D("-1"), D("-0.31")) is not None
    assert check_thresholds(cfg, D("-1"), D("-0.29")) is None
    # прибыль стоп не трогает
    assert check_thresholds(cfg, D("100"), D("5")) is None


def test_stop_loss_wins_when_both_would_fire():
    """Если рынок дёрнулся так, что подходят оба порога, выходим по стопу."""
    cfg = GuardConfig(
        symbol="BTCUSDT", take_profit_usdt=D("1"), stop_loss_usdt=D("1")
    )
    reason = check_thresholds(cfg, D("-5"), D("-1"))
    assert reason is not None and "стоп-лосс" in reason


def test_guard_without_thresholds_is_rejected():
    assert GuardConfig(symbol="BTCUSDT").has_any_threshold is False


# --- поведение сторожа на синтетических биржах ---


def make_position(
    binance_qty: str,
    aster_qty: str,
    entry_a: str,
    entry_b: str,
    price_a: str = "100.0",
    price_b: str = "101.0",
):
    """Позиция binance LONG / aster SHORT.

    price_* задают текущий рынок отдельно от цен входа: именно их сближение
    и делает закрытие прибыльным.
    """
    a = FakeExchange("binance", price=D(price_a), open_position_qty=D(binance_qty))
    b = FakeExchange("aster", price=D(price_b), open_position_qty=D(aster_qty))
    a.entry_override, b.entry_override = D(entry_a), D(entry_b)
    register_adapter("binance", a)
    register_adapter("aster", b)
    return a, b


async def run_guard(config: GuardConfig, timeout: float = 2.0) -> Guard:
    guard = Guard(id="guardtest", config=config)
    watcher = GuardWatcher(guard)
    task = asyncio.create_task(watcher.run())
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        watcher.stop()
        await task
    return guard


async def test_guard_gives_up_when_position_never_appears():
    """Вход не состоялся — сторож снимается сам, а не крутится вхолостую."""
    make_position("0", "0", "100", "101")
    guard = await run_guard(
        GuardConfig(
            symbol="BTCUSDT",
            take_profit_pct=D("0.1"),
            poll_interval_sec=0.01,
            arm_timeout_sec=0.05,
        )
    )
    assert guard.status is GuardStatus.STOPPED
    assert any("так и не появилась" in line for line in guard.log)


async def test_guard_waits_for_the_entry_to_fill():
    """Сторож ставится одновременно с входом, а позиция появляется позже.

    Пустой стакан позиций в первые секунды — это ещё не «позиция закрыта».
    Раньше сторож снимал себя на первом же опросе, и позиция, которую охотник
    только что набрал, оставалась без защиты.
    """
    a, b = make_position("0", "0", "100", "101", price_a="100.5", price_b="100.6")

    async def fill_later() -> None:
        await asyncio.sleep(0.08)
        a.open_position_qty, b.open_position_qty = D("1"), D("-1")

    asyncio.create_task(fill_later())
    guard = await run_guard(
        GuardConfig(
            symbol="BTCUSDT",
            take_profit_pct=D("0.1"),
            poll_interval_sec=0.01,
            arm_timeout_sec=5.0,
        )
    )
    assert guard.status is GuardStatus.TRIGGERED, guard.log
    assert any("взята под защиту" in line for line in guard.log)


async def test_guard_stops_once_the_position_it_saw_is_gone():
    """А вот исчезновение уже виденной позиции значит, что её закрыли."""
    a, b = make_position("1", "-1", "100", "101", price_a="100.0", price_b="101.0")

    async def close_later() -> None:
        await asyncio.sleep(0.08)
        a.open_position_qty, b.open_position_qty = D("0"), D("0")

    asyncio.create_task(close_later())
    guard = await run_guard(
        GuardConfig(symbol="BTCUSDT", take_profit_pct=D("5"), poll_interval_sec=0.01)
    )
    assert guard.status is GuardStatus.STOPPED
    assert any("позиция закрыта" in line for line in guard.log)


async def test_guard_fires_take_profit_and_starts_close():
    """При достижении цели сторож запускает закрытие reduce-only.

    Вход по спреду 1% (long 100 / short 101), рынок сошёлся к ~100.5 —
    закрытие теперь в плюсе, тейк обязан сработать.
    """
    a, b = make_position("1", "-1", "100", "101", price_a="100.5", price_b="100.6")
    guard = await run_guard(
        GuardConfig(symbol="BTCUSDT", take_profit_pct=D("0.1"), poll_interval_sec=0.01)
    )
    assert guard.status is GuardStatus.TRIGGERED
    assert guard.reason and "тейк-профит" in guard.reason
    assert guard.job_id, "должна быть запущена задача закрытия"

    await asyncio.sleep(0.3)  # даём задаче закрытия дойти до бирж
    assert [o["side"] for o in a.orders] == ["SELL"]
    assert [o["side"] for o in b.orders] == ["BUY"]
    assert all(o["reduce_only"] for o in a.orders + b.orders)


async def test_guard_keeps_watching_while_thresholds_not_met():
    """Пока пороги далеко, сторож просто следит и ничего не закрывает."""
    a, b = make_position("1", "-1", "100", "101")
    guard = await run_guard(
        GuardConfig(
            symbol="BTCUSDT",
            take_profit_usdt=D("1000"),
            stop_loss_usdt=D("1000"),
            poll_interval_sec=0.01,
        ),
        timeout=0.2,
    )
    assert guard.status is GuardStatus.STOPPED  # сняли по таймауту теста
    assert guard.job_id is None
    assert a.orders == [] and b.orders == []


async def test_network_failure_does_not_disarm_the_guard():
    """Сбой связи нельзя принимать за «позиция закрыта» — иначе стоп тихо снимется.

    Биржа отвечает ошибкой несколько раз подряд, потом оживает: сторож обязан
    досидеть до восстановления и остаться на посту.
    """
    a, b = make_position("1", "-1", "100", "101")

    calls = {"n": 0}
    original = a.positions

    async def flaky(symbol=None):
        calls["n"] += 1
        if calls["n"] <= 2:
            from app.exchanges.base import ExchangeError

            raise ExchangeError("binance", "сеть недоступна: ReadTimeout")
        return await original(symbol)

    a.positions = flaky  # type: ignore[assignment]

    guard = await run_guard(
        GuardConfig(
            symbol="BTCUSDT",
            take_profit_usdt=D("1000"),
            stop_loss_usdt=D("1000"),
            poll_interval_sec=0.01,
        ),
        timeout=0.4,
    )
    assert calls["n"] > 2, "сторож должен был повторить запрос после сбоя"
    assert guard.status is not GuardStatus.FAILED
    assert any("попытка" in line for line in guard.log)
    assert guard.job_id is None, "сбой связи не должен приводить к закрытию позиции"


async def test_guard_gives_up_after_persistent_failures():
    """Если биржа недоступна долго, честнее упасть, чем изображать работающий стоп."""
    a, b = make_position("1", "-1", "100", "101")

    async def always_fails(symbol=None):
        from app.exchanges.base import ExchangeError

        raise ExchangeError("binance", "сеть недоступна: ConnectError")

    a.positions = always_fails  # type: ignore[assignment]

    guard = await run_guard(
        GuardConfig(symbol="BTCUSDT", stop_loss_usdt=D("1"), poll_interval_sec=0.01),
        timeout=2.0,
    )
    assert guard.status is GuardStatus.FAILED
    assert guard.error and "сеть недоступна" in guard.error


def test_zero_threshold_is_refused():
    """Ноль в стопе означает не «безубыток», а «выйти при первом же минусе».

    Парная позиция сразу после входа минусовая на стоимость круга, так что
    нулевой стоп выносил бы её мгновенно после каждого входа.
    """
    from app.protection import validate_thresholds

    try:
        validate_thresholds(None, None, D("0"), None)
    except ValueError as exc:
        assert "больше нуля" in str(exc)
    else:
        raise AssertionError("нулевой стоп обязан отклоняться")

    # А пустой порог — это просто «порога нет», и он законен
    validate_thresholds(D("0.2"), None, None, None)


async def test_guards_saved_by_an_older_version_restore_with_defaults(tmp_path):
    """В сохранённом файле может не быть полей, появившихся позже."""
    import json

    from app import protection
    from app.protection import GuardStatus, list_guards, restore_guards

    store = tmp_path / "guards.json"
    store.write_text(json.dumps([{
        "id": "old1", "network": "mainnet", "status": "WATCHING", "armed": True, "reason": None,
        "closeAttempts": 0,
        "config": {"symbol": "GUSDT", "exchange_a": "binance", "exchange_b": "aster",
                   "take_profit_pct": "0.2", "take_profit_usdt": None, "stop_loss_pct": None,
                   "stop_loss_usdt": None, "order_style": "MARKET", "part_qty": None,
                   "interval_sec": 0.0, "poll_interval_sec": 2.0, "arm_timeout_sec": 90.0},
    }]), encoding="utf-8")
    protection.configure_store(store)
    try:
        assert restore_guards() == 1
        guard = next(g for g in list_guards() if g.id == "old1")
        assert guard.config.close_slippage_pct == Decimal("0.05")
        assert guard.status is GuardStatus.WATCHING
        await asyncio.sleep(0)
    finally:
        for g in list_guards():
            protection.stop_guard(g.id)
        protection._guards.clear()
        protection._watchers.clear()


async def test_rate_limit_pause_does_not_kill_the_guard(monkeypatch):
    """Пауза за частоту запросов — ожидание, а не поломка.

    19.09.2026 открытая вкладка терминала выбрала вес Binance, сторожа получили
    паузу пять раз подряд, упали в FAILED и оставили две позиции без защиты.
    """
    import asyncio

    from app import protection
    from app.exchanges.base import RateLimited
    from app.protection import Guard, GuardConfig, GuardStatus, GuardWatcher

    register_adapter("binance", FakeExchange("binance", price=D("100"), open_position_qty=D("1")))
    register_adapter("aster", FakeExchange("aster", price=D("101"), open_position_qty=D("-1")))
    calls = []

    async def flaky(symbol, a, b, **kw):
        calls.append(time.time())
        if len(calls) <= 6:
            raise RateLimited("binance", "запросы на паузе ещё 6 с", 6.0)
        raise asyncio.CancelledError

    monkeypatch.setattr(protection, "spread_position", flaky)
    monkeypatch.setattr(protection, "RATE_LIMIT_WAIT_MAX_SEC", 0)

    guard = Guard(id="g-rate", config=GuardConfig(symbol="BTCUSDT", take_profit_pct=D("0.5")))
    watcher = GuardWatcher(guard)
    with contextlib.suppress(asyncio.CancelledError):
        await watcher.run()

    assert len(calls) > 5, "после паузы сторож обязан продолжать проверять позицию"
    assert guard.status is not GuardStatus.FAILED
    assert any("биржа на паузе" in line for line in guard.log)


def test_funding_is_counted_from_the_entry_when_it_is_known(tmp_path, monkeypatch):
    """Фандинг за фиксированные 7 дней приписывал позиции чужие выплаты."""
    import time as _time

    from app import journal, positions

    journal.configure(tmp_path / "hunts.jsonl")
    entry_ts = _time.time() - 3600
    journal.record_entry(
        round_id="r1", hunter_id="h1", symbol="PLAYUSDT", long_exchange="binance",
        short_exchange="aster", qty=D("10"), leg_notional=D("30"), leverage=3,
        entry_net_pct=D("0.5"), entry_gross_pct=D("0.7"), ts=entry_ts,
    )
    positions._entry_cache = (0.0, {})
    assert positions.entry_time_ms("PLAYUSDT") == int(entry_ts * 1000)

    journal.record_exit(round_id="r1", reason="тейк", filled=True, net_usdt=D("0.2"))
    positions._entry_cache = (0.0, {})
    assert positions.entry_time_ms("PLAYUSDT") is None, "закрытый круг не задаёт окно"
    assert positions.entry_time_ms("EDGEUSDT") is None
