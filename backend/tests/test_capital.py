"""Капитал по биржам: суммы, предупреждения, подсказка по переводу маржи."""

from __future__ import annotations

from decimal import Decimal

from app.capital import VenueCapital, assess
from app.exchanges.base import AccountSummary, parse_account

D = Decimal


def venue(name, wallet, unrealized, available, maint="0", notional="0", positions=1):
    return VenueCapital(
        exchange=name,
        account=AccountSummary(name, D(wallet), D(unrealized), D(available), maintenance_margin=D(maint)),
        notional=D(notional),
        positions=positions,
    )


def btw_22_09():
    """Счета 22.09.2026: BTW вырос, Binance-шорт съел маржу, прибыль — на Aster."""
    return [
        venue("binance", "106.78", "-38.12", "10.34", maint="8.75", notional="164"),
        venue("aster", "84.81", "40.68", "52.85", maint="21.76", notional="164"),
        venue("gate", "86.33", "5.11", "73.81", maint="0.46", notional="37"),
    ]


def test_totals_add_up_across_exchanges():
    cap = assess(btw_22_09())
    assert cap.equity == D("106.78") - D("38.12") + D("84.81") + D("40.68") + D("86.33") + D("5.11")
    assert cap.unrealized == D("7.67"), "у связок убыток одной ноги почти гасит прибыль другой"
    assert cap.notional == D("365")
    assert cap.leverage == cap.notional / cap.equity


def test_tight_exchange_is_warned_and_gets_a_transfer_suggestion():
    cap = assess(btw_22_09())
    assert any("binance" in w and "свободно 10.34" in w for w in cap.warnings)
    assert cap.transfers, "должна быть подсказка, откуда перевести"
    total = sum(t.amount for t in cap.transfers)
    assert all(t.target == "binance" for t in cap.transfers)
    # После перевода у Binance свободно не меньше 35% капитала
    equity = D("106.78") - D("38.12")
    assert D("10.34") + total >= equity * D("0.35") - 1
    # Донор сам не опускается ниже 35% свободного
    for t in cap.transfers:
        donor = next(v for v in btw_22_09() if v.exchange == t.source).account
        assert donor.available - t.amount >= donor.equity * D("0.35") - 1


def test_exchange_without_positions_is_not_warned_for_low_free_margin():
    cap = assess([venue("gate", "10", "0", "1", positions=0), venue("aster", "100", "0", "90")])
    assert cap.warnings == [] and cap.transfers == []


def test_maintenance_close_to_liquidation_is_warned():
    cap = assess([venue("binance", "100", "-60", "5", maint="25")])
    assert any("ликвидации" in w for w in cap.warnings)


def test_account_endpoint_is_parsed_with_margins():
    a = parse_account("binance", {
        "totalWalletBalance": "106.78362954", "totalUnrealizedProfit": "-38.12320200",
        "availableBalance": "10.34042637", "totalPositionInitialMargin": "58.32000117",
        "totalOpenOrderInitialMargin": "0", "totalMaintMargin": "8.748",
    })
    assert a.equity == D("68.66042754")
    assert a.used == D("58.32000117")
    assert round(a.maintenance_ratio, 1) == D("12.7")
