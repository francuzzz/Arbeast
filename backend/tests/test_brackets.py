"""Коридор TP/SL: триггеры на биржах и сторож висящей ноги."""

from __future__ import annotations

from decimal import Decimal

from app import brackets
from app.exchanges import register_adapter

from fake_exchange import FakeExchange

D = Decimal


def pair(long_qty="10", short_qty="-10"):
    a = FakeExchange("binance", price=D("100"), open_position_qty=D(long_qty))
    b = FakeExchange("aster", price=D("101"), open_position_qty=D(short_qty))
    register_adapter("binance", a)
    register_adapter("aster", b)
    return a, b


async def test_protect_puts_stop_and_take_on_both_sides_of_each_leg():
    """Лонг: стоп снизу, тейк сверху; шорт наоборот — пролив вниз закрывает
    обе ноги на одной высоте."""
    a, b = pair()
    br = await brackets.protect("BTCUSDT", ["binance", "aster"], D("20"))
    assert br.base == "entry"
    assert not br.errors
    long_ = {t.kind: t for t in a.triggers.values()}
    short = {t.kind: t for t in b.triggers.values()}
    assert long_["sl"].trigger_price == D("80") and long_["tp"].trigger_price == D("120")
    assert long_["sl"].position_side == "LONG"
    assert short["sl"].trigger_price == D("121.2") and short["tp"].trigger_price == D("80.8")
    assert short["sl"].position_side == "SHORT"


async def test_protect_again_replaces_old_triggers():
    a, b = pair()
    await brackets.protect("BTCUSDT", ["binance", "aster"], D("20"))
    a.entry_override = D("110")   # долив сдвинул среднюю
    await brackets.protect("BTCUSDT", ["binance", "aster"], D("20"))
    assert len(a.triggers) == 2 and len(b.triggers) == 2, "старые сняты"
    assert {t.trigger_price for t in a.triggers.values()} == {D("88"), D("132")}


async def test_corridor_counts_from_entry_not_from_current_price():
    """US 03.10: коридор от цены после роста закрыл связку откатом к входу."""
    a, b = pair()
    a.entry_override, b.entry_override = D("80"), D("80.5")
    await brackets.protect("BTCUSDT", ["binance", "aster"], D("35"))
    assert {t.trigger_price for t in a.triggers.values()} == {D("52"), D("108")}


async def test_corridor_falls_back_to_marks_when_price_already_at_the_edge():
    """龙虾: цена ушла от входа на 73 % — коридор от входа сработал бы сразу."""
    a, b = pair()
    a.entry_override, b.entry_override = D("300"), D("301")
    br = await brackets.protect("BTCUSDT", ["binance", "aster"], D("35"))
    assert br.base == "mark"
    assert {t.trigger_price for t in a.triggers.values()} == {D("65"), D("135")}


async def test_protect_needs_both_legs():
    pair(short_qty="0")
    try:
        await brackets.protect("BTCUSDT", ["binance", "aster"], D("20"))
    except Exception as exc:
        assert "обе ноги" in str(exc)
    else:
        raise AssertionError("без второй ноги коридор не ставится")


async def test_orphan_leg_is_closed_after_two_checks():
    """UAI 02.10.2026: длинную ногу ликвидировало, короткая осталась висеть."""
    a, b = pair()
    await brackets.protect("BTCUSDT", ["binance", "aster"], D("20"))
    a.open_position_qty = D("0")   # лонг закрыт триггером или ликвидацией
    watcher = brackets.BracketWatcher()
    br = brackets.get("BTCUSDT")
    await watcher.check(br)
    assert not b.orders, "сразу не закрываем: тейк второй ноги может сработать сам"
    watcher._orphan_since["BTCUSDT"] -= brackets.ORPHAN_GRACE_SEC
    await watcher.check(br)
    [order] = b.orders
    assert order["side"] == "BUY" and order["reduce_only"] and order["qty"] == D("10")
    assert brackets.get("BTCUSDT") is None and not b.triggers, "коридор снят, триггеры убраны"


async def test_closed_pair_drops_bracket():
    a, b = pair()
    await brackets.protect("BTCUSDT", ["binance", "aster"], D("20"))
    a.open_position_qty = b.open_position_qty = D("0")
    await brackets.BracketWatcher().check(brackets.get("BTCUSDT"))
    assert brackets.get("BTCUSDT") is None and not a.triggers and not b.triggers
