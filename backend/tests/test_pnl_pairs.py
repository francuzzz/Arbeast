"""Итог по связке: обе ноги символа вместе, с открытыми позициями."""

from __future__ import annotations

from decimal import Decimal

from app.exchanges.base import Income
from app.pnl import LegPnl, PnlReport

D = Decimal


def row(exchange: str, symbol: str, kind: str, amount: str, asset: str = "USDT") -> Income:
    return Income(exchange, symbol, kind, D(amount), asset, 0)


def test_average_cost_realization_is_offset_by_the_other_leg():
    """BTWUSDT 20.09.2026: откуп лишней ноги на Binance «реализовал» −7.32
    от средней цены входа. Зеркальная прибыль лежит нереализованной на лонге
    Aster — итог связки положительный, а не минус семь."""
    binance = LegPnl("binance", "USDT", rows=[
        row("binance", "BTWUSDT", "REALIZED_PNL", "-7.3186"),
        row("binance", "BTWUSDT", "COMMISSION", "-0.0720"),
        row("binance", "BTWUSDT", "FUNDING_FEE", "0.1999"),
    ])
    aster = LegPnl("aster", "USDT", rows=[
        row("aster", "BTWUSDT", "COMMISSION", "-0.0288"),
        row("aster", "BTWUSDT", "FUNDING_FEE", "-0.0355"),
        # Комиссия токеном биржи входит в связку по курсу
        row("aster", "BTWUSDT", "COMMISSION", "-0.01", "ASTER"),
    ], rates={"ASTER": D("0.7")})
    report = PnlReport(
        symbol=None,
        since_ms=0,
        legs=[binance, aster],
        open_pnl={("binance", "BTWUSDT"): D("-12.8918"), ("aster", "BTWUSDT"): D("20.3679")},
    )

    [pair] = report.pairs
    assert pair.symbol == "BTWUSDT"
    assert pair.open_legs == 2
    assert pair.commission == D("-0.0720") + D("-0.0288") + D("-0.007")
    assert pair.total > 0, "связка в плюсе, хоть одна нога и «реализовала» минус"
    assert report.total == report.net + D("7.4761")


def test_without_positions_there_is_no_total_with_open():
    """Позиции не пришли — итога «с открытыми» нет, а не ноль вместо него."""
    report = PnlReport(symbol=None, since_ms=0, legs=[LegPnl("binance", "USDT")], open_pnl=None)
    assert report.unrealized is None
    assert report.total is None


def test_pairs_are_sorted_worst_first_and_include_open_only_symbols():
    report = PnlReport(
        symbol=None,
        since_ms=0,
        legs=[LegPnl("binance", "USDT", rows=[row("binance", "AKEUSDT", "REALIZED_PNL", "-0.59")])],
        open_pnl={("binance", "EDGEUSDT"): D("0.1")},
    )
    assert [p.symbol for p in report.pairs] == ["AKEUSDT", "EDGEUSDT"]
