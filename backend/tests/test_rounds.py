"""Закрытые связки: восстановление по сделкам и начислениям бирж."""

from __future__ import annotations

from decimal import Decimal

from app.exchanges.base import Income, UserTrade
from app.rounds import apply_income, classify_exit, group_rounds, leg_from, segments

D = Decimal


def tr(ex, t, qty, price, kind=""):
    return UserTrade(ex, "UAIUSDT", t, D(qty), D(price), kind)


def legs_of(ex, trades, now_qty="0", since=0):
    return [
        (leg_from(ex, o, c or 10**13, ts, start), c is not None, ts)
        for o, c, ts, start in segments(trades, D(now_qty), since)
    ]


def test_uai_liquidation_and_manual_close_make_one_round():
    """UAI 22.09–02.10: лонг Gate ликвидирован в 09:28, шорт Aster закрыт руками в 09:51."""
    gate = legs_of("gate", [tr("gate", 1000, "100", "0.37477"), tr("gate", 9000, "-100", "0.25162", "liq")])
    aster = legs_of("aster", [tr("aster", 1000, "-100", "0.3756"), tr("aster", 9400, "100", "0.2883")])
    [r] = group_rounds("UAIUSDT", [(leg, closed) for leg, closed, _ in gate + aster])
    assert r.opened_ms == 1000 and r.closed_ms == 9400
    assert r.entry_spread == D("0.083")          # 100 × (0.3756 − 0.37477)
    assert r.exit_spread == D("-3.668")          # 100 × (0.25162 − 0.2883)
    g = next(x for x in r.legs if x.exchange == "gate")
    classify_exit(g, "UAIUSDT", gate[0][2], [], [], [])
    assert g.exit == "liquidation"


def test_open_leg_keeps_round_out_and_window_start_is_restored():
    """Позиция открыта до окна: объём в начале — текущий минус сделки окна."""
    [(leg, closed, _)] = legs_of("binance", [tr("binance", 500, "-50", "1.2")], now_qty="0", since=100)
    assert closed and leg.before_window and leg.side == "LONG" and leg.qty == D("50")
    still_open = legs_of("binance", [tr("binance", 500, "10", "1")], now_qty="10")
    assert group_rounds("X", [(l, c) for l, c, _ in still_open]) == []


def test_flip_closes_one_leg_and_opens_another():
    out = segments([tr("aster", 1, "5", "1"), tr("aster", 2, "-8", "2")], D("-3"), 0)
    assert [(o, c) for o, c, _, _ in out] == [(1, 2), (2, None)]
    assert out[0][2][-1].qty == D("-5") and out[1][2][0].qty == D("-3")


def test_income_row_goes_to_one_leg_only():
    """GUSDT 18.09: отрезки одной биржи соприкасаются — комиссия не дважды."""
    a = legs_of("aster", [tr("aster", 0, "-10", "1"), tr("aster", 1000, "10", "1"),
                          tr("aster", 1000, "-10", "1"), tr("aster", 2000, "10", "1")])
    [r] = group_rounds("UAIUSDT", [(l, c) for l, c, _ in a])
    rows = {"aster": [Income("aster", "UAIUSDT", "COMMISSION", D("-0.1"), "USDT", 1000)]}
    apply_income(r, rows, {}, set())
    assert sum(l.fees for l in r.legs) == D("0.1")


def test_exit_by_corridor_and_by_orphan_guard():
    legs = legs_of("binance", [tr("binance", 0, "200", "1.39"), tr("binance", 60_000, "-200", "1.1637")])
    leg = legs[0][0]
    events = [{"ts": 0, "kind": "set", "symbol": "UAIUSDT", "levels": {"binance": {"sl": "1.1615", "tp": "1.74"}}}]
    classify_exit(leg, "UAIUSDT", legs[0][2], [], [], events)
    assert leg.exit == "stop"
    events.append({"ts": 60, "kind": "orphan", "symbol": "UAIUSDT", "exchange": "binance"})
    classify_exit(leg, "UAIUSDT", legs[0][2], [], [], events)
    assert leg.exit == "orphan"
