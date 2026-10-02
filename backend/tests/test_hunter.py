"""Охотник: отбор кандидатов и ограничители автономного входа."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from fake_exchange import FakeExchange

from app.exchanges.base import Income

from app.exchanges import register_adapter, reset_adapters
from app.hunter import Hunter, HunterConfig, HunterLoop, HunterStatus

D = Decimal


def setup_function() -> None:
    reset_adapters()


def make_pair(spread: str = "1.0"):
    """Пара с широким спредом: нетто выходит около 0.84% при комиссии 0.16%."""
    a = FakeExchange("binance", price=D("100.0"))
    b = FakeExchange("aster", price=D("100.0") + D(spread))
    register_adapter("binance", a)
    register_adapter("aster", b)
    return a, b


def config(**kw) -> HunterConfig:
    base = dict(
        min_round_pct=D("0.5"),
        notional=D("100"),
        symbols=["BTCUSDT"],
        max_positions=3,
        poll_interval_sec=0.02,
        take_profit_usdt=D("1"),      # план выхода обязателен
        stop_loss_usdt=D("1"),
    )
    base.update(kw)
    return HunterConfig(**base)


async def hunt(cfg: HunterConfig, seconds: float = 0.35) -> Hunter:
    hunter = Hunter(id="hunttest", config=cfg)
    loop = HunterLoop(hunter)
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(seconds)
    loop.stop()
    await task
    return hunter


async def test_enters_when_spread_is_above_threshold():
    a, b = make_pair(spread="1.0")
    hunter = await hunt(config())

    assert hunter.shots, f"широкий спред обязан дать вход: {hunter.log}"
    shot = hunter.shots[0]
    assert shot.symbol == "BTCUSDT"
    assert shot.net_pct >= D("0.5")
    assert shot.job_id and shot.guard_id, "к позиции должна быть привязана защита"


async def test_stays_out_when_spread_is_below_threshold():
    make_pair(spread="0.05")   # нетто заведомо ниже порога
    hunter = await hunt(config())
    assert hunter.shots == []


async def test_never_enters_the_same_pair_twice():
    """Главная защита от гонки.

    Вход асинхронный, позиция появляется на бирже через секунды. Без отметки
    «пара занята» каждый следующий тик сканера заходил бы в неё снова.
    """
    make_pair(spread="1.0")
    hunter = await hunt(config(), seconds=0.5)   # десятки тиков по 0.02 с

    symbols = [s.symbol for s in hunter.shots]
    assert symbols == ["BTCUSDT"], f"ожидали один вход, получили {symbols}"


async def test_respects_max_positions():
    """Больше заданного числа пар одновременно охотник не открывает."""
    a = FakeExchange("binance", price=D("100.0"))
    b = FakeExchange("aster", price=D("101.0"))
    # два инструмента с одинаково широким спредом
    for ex in (a, b):
        original = ex.load_markets

        async def two_markets(force: bool = False, _ex=ex, _orig=original):
            markets = await _orig(force)
            second = markets["BTCUSDT"]
            return {**markets, "ETHUSDT": second.__class__(**{**second.__dict__, "symbol": "ETHUSDT"})}

        ex.load_markets = two_markets  # type: ignore[assignment]
    register_adapter("binance", a)
    register_adapter("aster", b)

    hunter = await hunt(config(symbols=["BTCUSDT", "ETHUSDT"], max_positions=1), seconds=0.4)
    assert len(hunter.busy) <= 1
    assert len(hunter.shots) == 1, f"лимит нарушен: {[s.symbol for s in hunter.shots]}"


async def test_refuses_to_hunt_without_exit_plan():
    """Без порогов выхода охотник набирал бы позиции и бросал их."""
    make_pair()
    cfg = config()
    cfg.take_profit_usdt = None
    cfg.stop_loss_usdt = None
    cfg.take_profit_pct = None
    cfg.stop_loss_pct = None

    hunter = await hunt(cfg, seconds=0.15)
    assert hunter.status is HunterStatus.FAILED
    assert "плана закрытия" in (hunter.error or "")
    assert hunter.shots == []


async def test_threshold_is_converted_from_round_to_gross_for_executor():
    """Охотник меряет за круг, исполнитель — в валовом; порог обязан пересчитаться.

    За круг из валового вычтены и комиссии, и обратный переход через спред.
    Отдавая порог исполнителю, оба вычета надо вернуть — иначе он ждал бы
    валовый 0.5% там, где охотник нашёл 0.5% за круг, и вход бы не состоялся.
    """
    from app.executor import get_job
    from app.scanner import scan

    make_pair(spread="1.0")
    hunter = await hunt(config(min_round_pct=D("0.5")))

    assert hunter.shots
    job = get_job(hunter.shots[0].job_id)
    assert job is not None

    row = (await scan("binance", "aster", D("100"), symbols=["BTCUSDT"]))[0]
    assert job.config.trigger_spread_pct == D("0.5") + row.fee_pct + row.exit_cost_pct
    # Порог для исполнителя обязан быть строго выше, чем при старом расчёте
    # по нетто: там стоимость выхода не учитывалась вовсе.
    assert job.config.trigger_spread_pct > D("0.5") + row.fee_pct


# --- размер позиции и плечо ---


def test_margin_sizing_splits_budget_between_two_legs():
    """Маржа задаётся на позицию, а ног у неё две — на разных биржах.

    Половина бюджета работает в лонге, половина в шорте, и каждая половина
    растягивается плечом в номинал своей ноги.
    """
    cfg = config(margin_per_position=D("300"), leverage=5, max_positions=4)

    assert cfg.leg_notional == D("750")           # 300 / 2 * 5
    assert cfg.margin_per_leg == D("150")
    assert cfg.margin_budget_per_exchange == D("600")   # 150 на каждую из 4 позиций
    assert cfg.liquidation_move_pct == D("20")          # 100 / 5


def test_notional_sizing_stays_untouched_without_margin_budget():
    cfg = config(notional=D("100"), leverage=5)
    assert cfg.leg_notional == D("100")
    assert cfg.margin_per_leg == D("20")


def test_leverage_above_own_limit_is_rejected():
    cfg = config(leverage=10, max_leverage=5)
    try:
        cfg.validate()
    except ValueError as exc:
        assert "10x" in str(exc) and "5x" in str(exc)
    else:
        raise AssertionError("плечо выше собственного потолка обязано отклоняться")


def test_own_limit_cannot_exceed_hard_ceiling():
    """Потолок задаётся из интерфейса, поэтому он же и проверяется.

    Иначе ограничение было бы декоративным: достаточно поднять его самому.
    """
    cfg = config(leverage=1, max_leverage=100)
    try:
        cfg.validate()
    except ValueError as exc:
        assert "потолк" in str(exc)
    else:
        raise AssertionError("потолок плеча обязан быть неподнимаемым")


async def test_refuses_to_hunt_when_margin_is_short_for_even_one_leg():
    a, _ = make_pair(spread="1.0")
    a.balance = _fixed_balance(D("5"))            # на ногу нужно 50

    hunter = await hunt(config(margin_per_position=D("100"), leverage=1), seconds=0.2)

    assert hunter.status is HunterStatus.FAILED
    assert hunter.shots == [], "без маржи вход невозможен, ордеров быть не должно"
    assert "заходить нечем" in (hunter.error or "")


async def test_warns_but_hunts_when_margin_covers_only_part_of_the_plan():
    a, _ = make_pair(spread="1.0")
    a.balance = _fixed_balance(D("120"))          # хватит на 2 ноги из 3

    hunter = await hunt(config(margin_per_position=D("100"), leverage=1, max_positions=3))

    assert hunter.shots, "нехватка на весь план не повод не заходить вовсе"
    assert any("хватит на 2 позиций" in line for line in hunter.log)


async def test_scan_uses_size_derived_from_margin():
    make_pair(spread="1.0")
    hunter = await hunt(config(margin_per_position=D("40"), leverage=10))

    assert hunter.shots
    # 40 / 2 * 10 = 200 USDT номинала при цене 100 — две единицы
    assert hunter.shots[0].qty == D("2")


def _fixed_balance(free: Decimal):
    async def balance() -> dict[str, Decimal]:
        return {"USDT": free}

    return balance


# --- журнал охоты ---


async def test_entry_is_written_to_the_journal(tmp_path):
    """Вход попадает в журнал сразу, а не после закрытия круга.

    Иначе перезапуск посреди позиции стёр бы сам факт входа — а именно так
    первая живая охота и потеряла свою историю.
    """
    from app import journal

    journal.configure(tmp_path / "hunts.jsonl")
    make_pair(spread="1.0")

    hunter = await hunt(config(margin_per_position=D("100"), leverage=3))

    assert hunter.shots
    rounds = journal.load_rounds()
    assert len(rounds) == 1
    r = rounds[0]
    assert r.symbol == "BTCUSDT"
    assert r.id == hunter.shots[0].job_id
    assert r.leverage == 3 and r.leg_notional == D("150")
    assert not r.is_closed, "круг закрывается только когда позиции не станет"


def test_pair_is_freed_only_when_the_close_is_confirmed():
    """Сработавший сторож — ещё не свободная пара, но и не занятая навсегда.

    Раньше пара освобождалась, как только задача закрытия переставала
    выполняться — в том числе когда она падала, а позиция оставалась. Теперь
    пара свободна, только когда сторож подтвердил закрытие по обеим биржам.
    """
    import time as time_mod

    from app import executor as executor_mod
    from app import protection as protection_mod
    from app.executor import JobStatus, SpreadJob, SpreadJobConfig
    from app.protection import Guard, GuardConfig, GuardStatus
    from app.hunter import HunterShot

    def job(job_id: str, status: JobStatus) -> SpreadJob:
        j = SpreadJob(
            id=job_id,
            config=SpreadJobConfig(symbol="BTCUSDT", total_qty=D("1"), part_qty=D("1")),
        )
        j.status = status
        return j

    entry, close = job("entry", JobStatus.DONE), job("close", JobStatus.FILLING)
    guard = Guard(id="g", config=GuardConfig(symbol="BTCUSDT"))
    guard.status, guard.job_id = GuardStatus.CLOSING, "close"

    executor_mod._jobs.update({"entry": entry, "close": close})
    protection_mod._guards["g"] = guard
    try:
        loop = HunterLoop(Hunter(id="h", config=config()))
        shot = HunterShot(
            ts=time_mod.time() - 1000,     # таймаут входа давно позади
            symbol="BTCUSDT",
            net_pct=D("1"),
            gross_pct=D("1"),
            qty=D("1"),
            long_exchange="binance",
            short_exchange="aster",
            job_id="entry",
            guard_id="g",
        )

        assert loop._still_busy(shot) is True, "закрытие ещё идёт — пара занята"
        close.status = JobStatus.FAILED
        assert loop._still_busy(shot) is True, "задача упала, а позиция не проверена — пара занята"
        guard.status = GuardStatus.FAILED
        assert loop._still_busy(shot) is True, "сторож не подтвердил закрытие — пара заблокирована"
        guard.status = GuardStatus.TRIGGERED
        assert loop._still_busy(shot) is False, "закрытие подтверждено по биржам — пара свободна"
    finally:
        executor_mod._jobs.pop("entry", None)
        executor_mod._jobs.pop("close", None)
        protection_mod._guards.pop("g", None)


async def test_reconcile_closes_rounds_left_open_by_a_restart(tmp_path):
    """Круг, переживший перезапуск с уже закрытой позицией, досчитывается.

    Иначе он остался бы в истории как «в позиции» навсегда: закрыть его было
    некому — охотник, который это делает, умер вместе с процессом.
    """
    from app import journal
    from app.hunter import reconcile_rounds

    journal.configure(tmp_path / "hunts.jsonl")
    make_pair(spread="1.0")     # позиций у площадок нет — значит круг закрыт

    journal.record_entry(
        round_id="stale",
        hunter_id="s1",
        symbol="BTCUSDT",
        long_exchange="binance",
        short_exchange="aster",
        qty=D("1"),
        leg_notional=D("100"),
        leverage=3,
        entry_net_pct=D("0.5"),
        entry_gross_pct=D("0.66"),
    )

    assert await reconcile_rounds() == 1

    r = journal.load_rounds()[0]
    assert r.is_closed
    assert r.exit_reason and "сверка" in r.exit_reason


async def test_reconcile_leaves_a_live_position_alone():
    """Позиция на месте — круг ещё идёт, дописывать нечего."""
    from app import journal
    from app.hunter import reconcile_rounds

    a = FakeExchange("binance", price=D("100"), open_position_qty=D("1"))
    b = FakeExchange("aster", price=D("101"), open_position_qty=D("-1"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    journal.record_entry(
        round_id="live",
        hunter_id="s1",
        symbol="BTCUSDT",
        long_exchange="binance",
        short_exchange="aster",
        qty=D("1"),
        leg_notional=D("100"),
        leverage=3,
        entry_net_pct=D("0.5"),
        entry_gross_pct=D("0.66"),
    )

    assert await reconcile_rounds() == 0
    assert not journal.load_rounds()[0].is_closed


async def test_reconciled_round_is_dated_by_the_exchange_not_by_the_restart():
    """Длительность круга — сколько стояла позиция, а не сколько лежал бэкенд."""
    from app import journal
    from app.hunter import reconcile_rounds

    a, b = make_pair(spread="1.0")
    entry_ts = time.time() - 3600      # круг был час назад
    closed_ms = int((entry_ts + 120) * 1000)   # позиция простояла две минуты
    a.income_rows = [
        Income(
            exchange="binance",
            symbol="BTCUSDT",
            income_type="REALIZED_PNL",
            amount=D("1"),
            asset="USDT",
            time=closed_ms,
        )
    ]
    journal.record_entry(
        round_id="stale",
        hunter_id="s1",
        symbol="BTCUSDT",
        long_exchange="binance",
        short_exchange="aster",
        qty=D("1"),
        leg_notional=D("100"),
        leverage=3,
        entry_net_pct=D("0.5"),
        entry_gross_pct=D("0.66"),
        ts=entry_ts,
    )

    await reconcile_rounds()
    r = journal.load_rounds()[0]

    # Позиция закрылась тогда же, когда биржа начислила по ней последнее —
    # а не сейчас, в момент сверки.
    assert r.exit_ts == closed_ms / 1000
    assert abs(r.duration_sec - 120) < 0.01


async def test_stays_out_when_the_way_out_costs_more_than_the_edge():
    """Порог охотника — за круг, а не по нетто.

    Широкий стакан одной из бирж съедает преимущество на выходе: по нетто вход
    выглядит выгодным, а закрыться дороже, чем зашли. Раньше охотник в такие
    входы шёл — и получал позицию, сразу стоящую в минусе.
    """
    from app.scanner import scan

    a = FakeExchange("binance", price=D("100.0"), tick=D("1.0"))
    b = FakeExchange("aster", price=D("101.0"), tick=D("0.02"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    row = (await scan("binance", "aster", D("100"), symbols=["BTCUSDT"]))[0]
    assert row.net_pct > D("0.3"), "по старой метрике порог был бы взят"

    hunter = await hunt(config(min_round_pct=D("0.3")))
    assert hunter.shots == [], f"вход, который дороже закрыть, чем открыть: {hunter.log}"


# --- фильтр по стоимости выхода ---


async def test_wide_book_pair_is_skipped_when_exit_cost_is_capped():
    """Стоимость выхода уже вычтена из метрики — дело не в арифметике.

    На широкой книге хуже всего известна именно цена выхода, и позицию по FET
    вынесло стопом через девять секунд после входа не оттого, что рынок ушёл.
    Ограничение отсекает такие пары до входа.
    """
    a = FakeExchange("binance", price=D("100.0"), tick=D("0.4"))   # широкий стакан
    b = FakeExchange("aster", price=D("102.0"), tick=D("0.02"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    from app.scanner import scan

    row = (await scan("binance", "aster", D("100"), symbols=["BTCUSDT"]))[0]
    assert row.round_net_pct > D("0.5"), "без ограничения такой вход был бы взят"

    hunter = await hunt(config(min_round_pct=D("0.5"), max_exit_cost_pct=D("0.05")))

    assert hunter.shots == []
    assert any("выход стоит" in line for line in hunter.log)


async def test_narrow_book_pair_passes_the_same_cap():
    a = FakeExchange("binance", price=D("100.0"), tick=D("0.01"))
    b = FakeExchange("aster", price=D("101.0"), tick=D("0.01"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    hunter = await hunt(config(min_round_pct=D("0.5"), max_exit_cost_pct=D("0.05")))
    assert hunter.shots, f"узкая книга под ограничение попадать не должна: {hunter.log}"


# --- следопыт ---


async def test_tracker_records_the_round_without_placing_orders(tmp_path):
    from app import journal

    journal.configure(tmp_path / "hunts.jsonl")
    a, b = make_pair(spread="1.0")

    hunter = await hunt(config(dry_run=True))

    assert hunter.shots, "следопыт обязан находить входы"
    assert a.orders == [] and b.orders == [], "ордеров быть не должно"

    rounds = journal.load_rounds()
    assert len(rounds) == 1
    assert rounds[0].dry is True


async def test_tracker_needs_no_margin(tmp_path):
    """Следопыт ничего не занимает, поэтому проверка бюджета к нему не относится."""
    from app import journal

    journal.configure(tmp_path / "hunts.jsonl")
    a, _ = make_pair(spread="1.0")

    async def broke() -> dict:
        return {"USDT": D("0")}

    a.balance = broke

    # Тейк задаётся в процентах: в USDT он при ноге 1500 оказался бы ниже
    # стоимости выхода, и охотник справедливо не стал бы заходить
    hunter = await hunt(config(dry_run=True, margin_per_position=D("1000"), take_profit_pct=D("1")))

    assert hunter.status is not HunterStatus.FAILED, hunter.log
    assert hunter.shots


async def test_tracker_closes_the_round_by_calculation(tmp_path):
    """Круг следопыта закрывается схождением спреда, а не биржей.

    Заходим на широком расхождении, потом цены сводим — закрытие обязано дать
    плюс и сработать по тейку.
    """
    from app import journal

    journal.configure(tmp_path / "hunts.jsonl")
    a, b = make_pair(spread="2.0")

    hunter = Hunter(id="tracker", config=config(dry_run=True, take_profit_pct=D("0.5")))
    loop = HunterLoop(hunter)
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(0.2)
    assert hunter.busy, "вход должен был состояться"

    b.price = a.price                       # спред схлопнулся
    await asyncio.sleep(0.2)
    loop.stop()
    await task

    closed = [r for r in journal.load_rounds() if r.is_closed]
    assert closed, f"схождение обязано закрыть круг: {hunter.log}"
    assert closed[0].dry is True
    assert closed[0].net_usdt is not None and closed[0].net_usdt > 0
    assert "вхолостую" in (closed[0].exit_reason or "")
    assert hunter.busy == {}, "пара должна освободиться"


async def test_paper_rounds_are_summed_apart_from_real_money(tmp_path):
    """Смешать бумажные круги с настоящими значило бы приписать себе доход."""
    from app import journal
    from app.routers.hunter import history

    journal.configure(tmp_path / "hunts.jsonl")

    def add(round_id: str, dry: bool, net: str) -> None:
        journal.record_entry(
            round_id=round_id,
            hunter_id="h",
            symbol="BTCUSDT",
            long_exchange="binance",
            short_exchange="aster",
            qty=D("1"),
            leg_notional=D("100"),
            leverage=3,
            entry_net_pct=D("0.3"),
            entry_gross_pct=D("0.46"),
            dry=dry,
        )
        journal.record_exit(round_id=round_id, reason="тейк", filled=True, net_usdt=D(net))

    add("real", False, "1")
    add("paper", True, "50")

    page = await history(limit=10)

    assert page["summary"]["netUsdt"] == "1"
    assert page["paperSummary"]["netUsdt"] == "50"


async def test_stopped_tracker_does_not_leave_rounds_hanging(tmp_path):
    """Бумажный круг некому досчитать, кроме того, кто его открыл.

    Настоящий круг закроет сверка при старте — по бирже видно, что позиции
    нет. Бумажного на бирже никогда не было, и сверка его не трогает.
    """
    from app import journal

    journal.configure(tmp_path / "hunts.jsonl")
    make_pair(spread="1.0")

    hunter = await hunt(config(dry_run=True))

    assert hunter.shots, "вход вхолостую должен был состояться"
    assert hunter.busy == {}, "остановка обязана освободить пары"

    rounds = journal.load_rounds()
    assert all(r.is_closed for r in rounds)
    assert all("не доигран" in (r.exit_reason or "") for r in rounds)
    # Недоигранный круг — не выигрыш и не проигрыш
    s = journal.summarize(rounds)
    assert (s.wins, s.losses) == (0, 0)
    assert s.unfilled == len(rounds)


async def test_rate_limit_pause_is_waited_out_not_counted_as_failures(monkeypatch):
    """Пауза на час — не повод падать после десяти попыток за двадцать секунд."""
    from app import hunter as hunter_mod
    from app.exchanges.base import RateLimited

    make_pair()
    calls = 0

    async def paused_scan(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise RateLimited("aster", "запросы на паузе ещё 3529 с", 0.01)

    monkeypatch.setattr(hunter_mod, "scan", paused_scan)

    hunter = await hunt(config(), seconds=0.5)

    assert calls > hunter_mod.MAX_CONSECUTIVE_FAILURES
    assert hunter.status == HunterStatus.STOPPED
    assert hunter.error is None
    assert any("биржа на паузе" in line for line in hunter.log)


async def test_hunter_does_not_enter_on_top_of_an_existing_position():
    """Занятость охотника живёт в памяти, а позиция — на бирже.

    После перезапуска или неудачного закрытия позиция может стоять, а охотник
    о ней не знать. Заходить поверх — удвоить позицию, которую никто не сторожит.
    """
    a = FakeExchange("binance", price=D("100.0"), open_position_qty=D("1"))
    b = FakeExchange("aster", price=D("101.0"), open_position_qty=D("-1"))
    register_adapter("binance", a)
    register_adapter("aster", b)

    hunter = await hunt(config())

    assert a.orders == [] and b.orders == []
    assert any("уже есть позиция" in line for line in hunter.log)


# --- скорость входа ---


def _stream_pair():
    """Фейковые биржи со стримами, которые никуда не подключаются."""
    import json

    from app.exchanges import registry
    from app.exchanges.stream import MarketStream

    streams = {}
    for name in ("binance", "aster"):
        s = MarketStream(name, "wss://example.invalid/ws")
        s.connected, s.connected_since = True, time.time() - 60
        s.last_message_at = time.time()
        s._symbols.add("BTCUSDT")
        registry._streams[name] = s
        streams[name] = s

    def tick(name: str, bid: str, ask: str) -> None:
        streams[name]._handle(json.dumps({
            "e": "bookTicker", "E": int(time.time() * 1000), "s": "BTCUSDT",
            "b": bid, "B": "1000", "a": ask, "A": "1000",
        }))

    return streams, tick


async def test_hunter_reacts_to_the_book_between_scans():
    """Спред, появившийся между сканами, берётся сразу, а не на следующем скане.

    17.09.2026 на UAIUSDT спред прожил меньше 100 мс, а скан шёл раз в две
    секунды и заметил его через 163 мс после события.
    """
    make_pair(spread="0")
    streams, tick = _stream_pair()
    tick("binance", "100.00", "100.01")
    tick("aster", "100.00", "100.01")

    hunter = Hunter(id="reacttest", config=config(dry_run=True, poll_interval_sec=30))
    loop = HunterLoop(hunter)
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(0.15)
    assert hunter.scanned_at and not hunter.shots, "до спреда входа нет"

    tick("aster", "101.20", "101.21")
    await asyncio.sleep(0.2)
    loop.stop()
    await task

    assert hunter.shots, f"спред между сканами должен дать вход: {hunter.log}"
    assert all(not s._listeners for s in streams.values()), "слушатели сняты при остановке"


async def test_leverage_is_set_once_per_pair():
    from app.executor import ensure_leverage

    a, b = make_pair()
    await ensure_leverage("BTCUSDT", ("binance", "aster"), 3)
    await ensure_leverage("BTCUSDT", ("binance", "aster"), 3)
    assert a.leverage_calls == [("BTCUSDT", 3)] and b.leverage_calls == [("BTCUSDT", 3)]

    await ensure_leverage("BTCUSDT", ("binance", "aster"), 5)
    assert a.leverage_calls[-1] == ("BTCUSDT", 5), "другое плечо выставляется заново"


async def test_margin_mode_goes_with_leverage_and_defaults_to_cross():
    from app.executor import ensure_leverage

    a, b = make_pair()
    await ensure_leverage("BTCUSDT", ("binance", "aster"), 3)
    assert a.margin_calls == [("BTCUSDT", True)] and b.margin_calls == [("BTCUSDT", True)]
    await ensure_leverage("BTCUSDT", ("binance", "aster"), 3, cross=False)
    assert a.margin_calls[-1] == ("BTCUSDT", False), "другой режим выставляется заново"


async def test_fresh_position_snapshot_spares_the_rest_check(monkeypatch):
    from app import hunter as hunter_mod

    make_pair()

    async def boom(*args, **kwargs):
        raise AssertionError("при свежем снимке без позиции REST не нужен")

    monkeypatch.setattr(hunter_mod, "spread_position", boom)
    loop = HunterLoop(Hunter(id="x", config=config()))
    loop._exposure, loop._exposure_at = {"binance": {}, "aster": {}}, time.time()
    assert await loop._pair_is_clear("BTCUSDT")

    # Снимок показывает позицию — перепроверяем по бирже, а не верим снимку
    loop._exposure = {"binance": {"BTCUSDT": D("1")}, "aster": {}}
    called = []

    async def spy(*args, **kwargs):
        called.append(args)
        raise hunter_mod.ExchangeError("binance", "нет связи")

    monkeypatch.setattr(hunter_mod, "spread_position", spy)
    assert not await loop._pair_is_clear("BTCUSDT")
    assert called


async def test_leverage_is_prewarmed_for_the_whole_selection():
    """Плечо стоит заранее у всех пар выборки, а не выставляется после сигнала."""
    a, b = make_pair(spread="0")
    hunter = await hunt(config(leverage=3), seconds=0.3)

    assert not hunter.shots
    assert ("BTCUSDT", 3) in a.leverage_calls and ("BTCUSDT", 3) in b.leverage_calls


# --- чему не давать заходить ---


def row_for(symbol: str = "BTCUSDT", exit_cost: str = "0.05", round_pct: str = "1.0"):
    from app.scanner import ScanRow

    return ScanRow(
        symbol=symbol, direction="A_LONG_B_SHORT", long_exchange="binance", short_exchange="aster",
        qty=D("1"), notional=D("100"), gross_pct=D(round_pct), fee_pct=D("0.16"), net_pct=D(round_pct),
        exit_cost_pct=D(exit_cost), round_net_pct=D(round_pct), reverse_pct=D("-1"),
        funding_24h_pct=ZERO_D, fillable_qty=D("1"), source="ws", book_age_ms=0,
    )


ZERO_D = D("0")


def loop_with(**kw):
    return HunterLoop(Hunter(id="h", config=config(**kw)))


def test_take_below_the_cost_of_getting_out_is_refused():
    """18.09 тейк 0.2% при комиссиях и выходе не покрывал даже издержки."""
    loop = loop_with(take_profit_pct=D("0.2"), take_profit_usdt=None)
    assert not loop._can_take(row_for(exit_cost="0.05"))
    assert any("ниже стоимости выхода" in line for line in loop.hunter.log)

    assert loop_with(take_profit_pct=D("0.6"), take_profit_usdt=None)._can_take(row_for(exit_cost="0.05"))


def test_take_in_usdt_is_compared_in_percent_of_the_leg():
    loop = loop_with(take_profit_pct=None, take_profit_usdt=D("0.1"), notional=D("100"))
    assert not loop._can_take(row_for()), "0.1 USDT на ноге 100 — это 0.1%"
    assert loop_with(take_profit_pct=None, take_profit_usdt=D("1"), notional=D("100"))._can_take(row_for())


def test_jumpy_pair_is_skipped(monkeypatch):
    loop = loop_with(take_profit_pct=D("1"), take_profit_usdt=None)
    monkeypatch.setattr(loop, "_max_move_15m", lambda s: D("3.5"))
    assert not loop._can_take(row_for(symbol="GUSDT"))
    assert any("15-минутный ход" in line for line in loop.hunter.log)

    monkeypatch.setattr(loop, "_max_move_15m", lambda s: D("0.9"))
    assert loop._can_take(row_for(symbol="GUSDT"))


def test_pair_is_closed_after_losing_rounds():
    loop = loop_with(take_profit_pct=D("1"), take_profit_usdt=None)
    loop._remember_outcome("GUSDT", D("-0.1"))
    assert loop._can_take(row_for(symbol="GUSDT")), "один минус — ещё не приговор"
    loop._remember_outcome("GUSDT", D("-0.2"))
    assert not loop._can_take(row_for(symbol="GUSDT"))
    assert any("убыточных круга подряд" in line for line in loop.hunter.log)

    loop._remember_outcome("GUSDT", D("0.3"))
    assert loop._losses.get("GUSDT") is None, "плюсовой круг обнуляет счётчик"


def test_skips_are_counted_by_reason():
    """«Охотник не заходит» должно быть объяснимо цифрами, а не только журналом."""
    loop = loop_with(take_profit_pct=D("1"), take_profit_usdt=None)
    loop._max_move_15m = lambda s: D("5")
    assert not loop._can_take(row_for(symbol="GUSDT"))
    assert not loop._can_take(row_for(symbol="AKEUSDT"))
    assert loop.hunter.skips == {"ход цены": 2}


async def test_thresholds_change_without_stopping_the_hunter():
    from app.routers.hunter import TuneRequest, tune

    make_pair(spread="0")
    hunter = Hunter(id="tune1", config=config(min_round_pct=D("0.5"), max_move_15m_pct=D("3")))
    from app import hunter as hunter_mod

    hunter_mod._hunters[hunter.id] = hunter
    try:
        out = await tune(hunter.id, TuneRequest(minRoundPct=D("0.3"), maxMove15mPct=D("10")))
        assert out["minRoundPct"] == "0.3" and out["maxMove15mPct"] == "10"
        assert hunter.config.min_round_pct == D("0.3")
        assert any("настройки изменены на ходу" in line for line in hunter.log)
    finally:
        hunter_mod._hunters.pop(hunter.id, None)


async def test_hunt_survives_a_restart(tmp_path):
    """Охота переживает перезапуск: иначе каждая выкладка требует поднимать её руками."""
    from app import hunter as hunter_mod
    from app import state

    state.configure(tmp_path / "state.sqlite")
    make_pair(spread="0")
    try:
        started = hunter_mod.start_hunter(config(min_round_pct=D("0.7"), dry_run=True))
        await asyncio.sleep(0.05)

        await hunter_mod.stop_all()          # как при остановке сервера
        hunter_mod._hunters.clear()
        hunter_mod._loops.clear()

        assert hunter_mod.resume_hunters() == 1
        resumed = hunter_mod.get_hunter(started.id)
        assert resumed is not None and resumed.config.min_round_pct == D("0.7")
        assert any("восстановлена после перезапуска" in line for line in resumed.log)

        # Снятая руками охота после перезапуска не поднимается
        hunter_mod.stop_hunter(resumed.id)
        await asyncio.sleep(0.05)
        hunter_mod._hunters.clear()
        hunter_mod._loops.clear()
        assert hunter_mod.resume_hunters() == 0
    finally:
        await hunter_mod.stop_all()
        hunter_mod._hunters.clear()
        hunter_mod._loops.clear()
        state.configure(None)
