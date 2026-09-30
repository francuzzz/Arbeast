"""Доходность по начислениям бирж: окна, дни, монеты, чужой актив комиссии."""

from __future__ import annotations

from decimal import Decimal

from app.exchanges.base import Income
from app.income_stats import DAY_MS, build

D = Decimal
NOW = 1_790_000_000_000


def inc(ex, sym, kind, amount, hours_ago, asset="USDT"):
    return Income(ex, sym, kind, D(amount), asset, NOW - int(hours_ago * 3_600_000))


def test_windows_days_and_symbols():
    rows = {
        "binance": [
            inc("binance", "BTWUSDT", "FUNDING_FEE", "0.05", 2),
            inc("binance", "BTWUSDT", "FUNDING_FEE", "0.04", 30),
            inc("binance", "BTWUSDT", "REALIZED_PNL", "-7.3", 30),
            inc("binance", "BTWUSDT", "COMMISSION", "-0.03", 30),
        ],
        "aster": [
            inc("aster", "BTWUSDT", "FUNDING_FEE", "-0.01", 2),
            inc("aster", "BTWUSDT", "COMMISSION", "-0.02", 30, asset="ASTER"),
            inc("aster", "UAIUSDT", "FUNDING_FEE", "0.2", 24 * 10),
        ],
    }
    rep = build(rows, {"ASTER": D("0.7")}, NOW)
    assert rep.windows["24h"].funding == D("0.04")
    assert rep.windows["7d"].funding == D("0.08")
    assert rep.windows["30d"].funding == D("0.28")
    assert rep.windows["7d"].commission == D("-0.03") + D("-0.014")
    assert rep.windows["7d"].net == D("0.08") - D("7.3") - D("0.044")
    assert rep.by_symbol["BTWUSDT"]["30d"] == D("0.08")
    assert rep.by_symbol["UAIUSDT"] == {"24h": 0, "7d": 0, "30d": D("0.2")}
    # Связка — обе ноги символа по всем биржам вместе
    btw = rep.pairs["BTWUSDT"]
    assert btw["24h"].funding == D("0.04")
    assert btw["7d"].realized == D("-7.3")
    assert btw["7d"].commission == D("-0.03") + D("-0.014")
    assert rep.pairs["UAIUSDT"]["7d"].net == 0
    assert rep.pairs["UAIUSDT"]["30d"].net == D("0.2")
    assert len(rep.daily) == 30
    assert sum(t.funding for t in rep.daily.values()) == D("0.28")


def test_duplicate_rows_on_page_boundary_count_once():
    row = inc("binance", "BTWUSDT", "FUNDING_FEE", "0.05", 2)
    rep = build({"binance": [row, row]}, {}, NOW)
    assert rep.windows["24h"].funding == D("0.05")


def test_foreign_asset_without_rate_is_left_out_and_old_rows_ignored():
    rep = build({"aster": [
        inc("aster", "X", "COMMISSION", "-5", 1, asset="WEIRD"),
        inc("aster", "X", "FUNDING_FEE", "1", 24 * 40),
    ]}, {}, NOW)
    assert rep.windows["30d"].net == 0
