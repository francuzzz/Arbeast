"""Журнал охоты: запись кругов и сводка по ним."""

from __future__ import annotations

from decimal import Decimal

from app import journal

D = Decimal


def use_tmp(tmp_path) -> None:
    journal.configure(tmp_path / "hunts.jsonl")


def entry(round_id: str, symbol: str = "BTCUSDT", ts: float = 1000.0) -> None:
    journal.record_entry(
        round_id=round_id,
        hunter_id="s1",
        symbol=symbol,
        long_exchange="binance",
        short_exchange="aster",
        qty=D("2"),
        leg_notional=D("150"),
        leverage=3,
        entry_net_pct=D("0.3"),
        entry_gross_pct=D("0.46"),
        ts=ts,
    )


def test_entry_and_exit_fold_into_one_round(tmp_path):
    use_tmp(tmp_path)
    entry("r1")
    journal.record_exit(
        round_id="r1",
        reason="тейк-профит 0.20%",
        filled=True,
        net_usdt=D("0.33"),
        realized_usdt=D("0.48"),
        funding_usdt=D("0"),
        commissions={"USDT": D("-0.15"), "ASTER": D("-0.14")},
        ts=1180.0,
    )

    rounds = journal.load_rounds()
    assert len(rounds) == 1
    r = rounds[0]
    assert r.symbol == "BTCUSDT" and r.is_closed and r.filled
    assert r.net_usdt == D("0.33")
    assert r.duration_sec == 180.0
    assert r.commissions["ASTER"] == D("-0.14")


def test_history_survives_a_restart(tmp_path):
    """Ради этого журнал и заведён: состояние охотника умирает с процессом."""
    use_tmp(tmp_path)
    entry("r1")
    journal.record_exit(round_id="r1", reason="закрыт", filled=True, net_usdt=D("1"))

    # «Перезапуск»: модуль ничего не помнит, читает только файл
    journal.configure(tmp_path / "hunts.jsonl")
    assert len(journal.load_rounds()) == 1


def test_newest_rounds_come_first(tmp_path):
    use_tmp(tmp_path)
    entry("r1", "BTCUSDT", ts=100.0)
    entry("r2", "ETHUSDT", ts=200.0)
    assert [r.symbol for r in journal.load_rounds()] == ["ETHUSDT", "BTCUSDT"]


def test_broken_line_does_not_lose_the_rest(tmp_path):
    """Оборванная запись портит одну строку, а не всю историю."""
    use_tmp(tmp_path)
    entry("r1")
    path = tmp_path / "hunts.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"event": "entry", "id": "broke\n')
    entry("r2", "ETHUSDT")

    assert len(journal.load_rounds()) == 2


def test_exit_without_entry_is_ignored(tmp_path):
    use_tmp(tmp_path)
    journal.record_exit(round_id="unknown", reason="закрыт", filled=True, net_usdt=D("5"))
    assert journal.load_rounds() == []


def test_summary_counts_only_closed_and_filled_rounds(tmp_path):
    use_tmp(tmp_path)
    entry("win", "BTCUSDT", ts=100.0)
    journal.record_exit(round_id="win", reason="тейк", filled=True, net_usdt=D("1.5"), ts=160.0)
    entry("loss", "ETHUSDT", ts=200.0)
    journal.record_exit(round_id="loss", reason="стоп", filled=True, net_usdt=D("-0.5"), ts=320.0)
    entry("empty", "SOLUSDT", ts=300.0)
    journal.record_exit(round_id="empty", reason="вход не состоялся", filled=False, ts=360.0)
    entry("still_open", "ADAUSDT", ts=400.0)

    s = journal.summarize(journal.load_rounds())

    assert s.rounds == 4
    assert s.closed == 3
    assert s.unfilled == 1, "несостоявшийся вход — не выигрыш и не проигрыш"
    assert (s.wins, s.losses) == (1, 1)
    assert s.net_usdt == D("1.0")
    assert s.best_usdt == D("1.5") and s.worst_usdt == D("-0.5")
    assert s.win_rate_pct == D("50")
    assert s.avg_duration_sec == 90.0     # 60 и 120, несостоявшийся не в счёт


def test_summary_of_empty_journal_is_zero_not_an_error(tmp_path):
    use_tmp(tmp_path)
    s = journal.summarize(journal.load_rounds())
    assert s.rounds == 0 and s.net_usdt == D("0") and s.win_rate_pct == D("0")


def test_commissions_add_up_per_asset(tmp_path):
    """Складывать ASTER с USDT нельзя — Aster берёт комиссию своим токеном."""
    use_tmp(tmp_path)
    for i in (1, 2):
        entry(f"r{i}", ts=float(i))
        journal.record_exit(
            round_id=f"r{i}",
            reason="тейк",
            filled=True,
            net_usdt=D("1"),
            commissions={"USDT": D("-0.15"), "ASTER": D("-0.14")},
        )

    s = journal.summarize(journal.load_rounds())
    assert s.commissions == {"USDT": D("-0.30"), "ASTER": D("-0.28")}


def test_round_metric_is_stored_and_old_records_stay_readable(tmp_path):
    """Метрика круга появилась позже журнала — старые записи её не знают.

    Дописывать её задним числом нельзя: там её никто не считал. Поэтому у
    старых кругов честный None, а не выдуманное число.
    """
    use_tmp(tmp_path)
    journal.record_entry(
        round_id="new",
        hunter_id="s1",
        symbol="BTCUSDT",
        long_exchange="binance",
        short_exchange="aster",
        qty=D("1"),
        leg_notional=D("150"),
        leverage=3,
        entry_net_pct=D("0.5"),
        entry_gross_pct=D("0.66"),
        entry_round_pct=D("0.2"),
        ts=200.0,
    )
    entry("old", ts=100.0)      # запись без метрики круга

    new, old = journal.load_rounds()
    assert new.entry_round_pct == D("0.2")
    assert old.entry_round_pct is None


def test_summary_covers_the_whole_journal_not_just_the_page(tmp_path):
    """Список отдаётся страницей, сводка — по всей истории.

    Иначе «итог всех кругов» означал бы «итог последних N» и врал бы тем
    сильнее, чем длиннее история.
    """
    from app.routers.hunter import history

    use_tmp(tmp_path)
    for i in range(5):
        entry(f"r{i}", ts=float(i))
        journal.record_exit(round_id=f"r{i}", reason="тейк", filled=True, net_usdt=D("1"))

    import asyncio

    page = asyncio.run(history(limit=2))

    assert len(page["rounds"]) == 2, "список ограничен страницей"
    assert page["summary"]["rounds"] == 5, "а сводка — по всем кругам"
    assert page["summary"]["netUsdt"] == "5"
