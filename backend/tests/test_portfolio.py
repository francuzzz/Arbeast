"""Портфель ручных позиций: расчёт доходности и хранилище."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app import portfolio as pf
from app.portfolio_market import FundingNow, FundingSeries, Quote

D = Decimal
DAY = 86_400
OPENED = 1_790_000_000.0


class FakeMarket:
    """Цены и фандинг по (площадка, тип): без сети."""

    def __init__(self, prices, funding_rate=None, payments=0, interval=8, estimated=False):
        self.prices = prices
        self.funding_rate = funding_rate or {}
        self.payments = payments
        self.interval = interval
        self.estimated = estimated

    async def price(self, venue, kind, symbol):
        return Quote(D(self.prices[(venue, kind)]))

    async def funding_now(self, venue, symbol):
        return FundingNow(D(self.funding_rate.get(venue, "0")), self.interval)

    async def closes(self, venue, symbol, since_s):
        return getattr(self, "candles", [])

    async def funding_history(self, venue, symbol, since_ms, until_ms):
        rate = float(self.funding_rate.get(venue, "0"))
        return FundingSeries([(since_ms + i + 1, rate) for i in range(self.payments)], self.estimated)


def atom(**over):
    """ATOM: спот на Binance в стейкинге под 20% и шорт на Aster с плечом 5."""
    legs = [
        pf.Leg(side="long", venue="binance", kind="spot", qty=D(100), open_price=D("2.00"), yield_apr=D(20)),
        pf.Leg(side="short", venue="aster", kind="futures", qty=D(100), open_price=D("2.01"), leverage=D(5)),
    ]
    return pf.Position(id="p1", base="ATOM", opened_at=OPENED, legs=legs, **over)


async def test_spot_staking_plus_short_futures():
    market = FakeMarket({("binance", "spot"): "2.10", ("aster", "futures"): "2.11"},
                        funding_rate={"aster": "0.0001"}, payments=30)
    res = await pf.evaluate(atom(), market, now=OPENED + 10 * DAY)
    spot, fut = res.legs
    # Цена: спот +10, шорт −10
    assert spot.pnl == D("10.00") and fut.pnl == D("-10.00")
    # Маржа: спот целиком, фьючерс — номинал / плечо
    assert spot.margin == D("200.00") and fut.margin == D("40.2")
    # Стейкинг: 100 × 2.10 × 20% × 10 / 365
    assert spot.staking == pytest.approx(D(100) * D("2.10") * D("0.2") * 10 / 365)
    # Фандинг шорта: получает 30 × 0.01% × номинал входа
    assert fut.funding == pytest.approx(D("201") * D("0.0001") * 30)
    # Комиссии входа по ставкам площадок: спот Binance 0.1%, Aster 0.04%
    assert spot.fees == D("0.2") and fut.fees == pytest.approx(D("201") * D("0.0004"))
    assert res.entry_spread_pct == pytest.approx(D("0.5"))
    assert res.delta == 0
    assert res.profit == res.pnl + res.funding + res.staking - res.fees
    assert res.apr_pct == pytest.approx(res.profit / res.margin * 365 / 10 * 100)
    # Доход сейчас: стейкинг и фандинг за сутки — к марже, в годовых
    daily = D(100) * D("2.10") * D("0.2") / 365 + D(100) * D("2.11") * D("0.0001") * 3
    assert res.income_apr_now_pct == pytest.approx(daily / res.margin * 365 * 100)


async def test_long_futures_pays_funding_and_manual_fee_wins():
    pos = atom()
    pos.legs[0] = pf.Leg(side="long", venue="variational", kind="futures", qty=D(100), open_price=D("2.00"),
                         leverage=D(5), open_fee=D("0.5"))
    market = FakeMarket({("variational", "futures"): "2.0", ("aster", "futures"): "2.01"},
                        funding_rate={"variational": "0.0001", "aster": "0.0001"}, payments=3, estimated=True)
    res = await pf.evaluate(pos, market, now=OPENED + DAY)
    long_leg, short_leg = res.legs
    assert long_leg.funding < 0 < short_leg.funding, "лонг платит, шорт получает"
    assert long_leg.funding_estimated
    assert long_leg.fees == D("0.5") and not long_leg.fees_estimated


async def test_closed_position_uses_close_prices_and_close_fees():
    pos = atom(status="closed", closed_at=OPENED + 5 * DAY)
    pos.legs[0].close_price, pos.legs[1].close_price = D("2.20"), D("2.21")
    market = FakeMarket({}, funding_rate={"aster": "0.0001"}, payments=15)
    res = await pf.evaluate(pos, market, now=OPENED + 50 * DAY)
    assert res.days == 5, "дни — до закрытия, а не до сейчас"
    assert res.legs[0].pnl == D("20.00") and res.legs[1].pnl == D("-20.00")
    assert res.legs[0].fees == D("0.2") + D("0.220"), "вход и выход"
    assert res.income_apr_now_pct == 0


async def test_draft_is_not_evaluated():
    pos = atom()
    pos.legs[1].qty = None
    assert pos.draft
    res = await pf.evaluate(pos, FakeMarket({}), now=OPENED + DAY)
    assert res.profit == 0 and res.apr_pct is None


def test_validation():
    assert pf.validate(atom()) is None
    bad = atom()
    bad.legs[1] = pf.Leg(side="short", venue="binance", kind="spot", qty=D(1), open_price=D(1))
    assert "шортить нельзя" in pf.validate(bad)
    bad = atom()
    bad.legs[1].side = "long"
    assert "лонг" in pf.validate(bad)
    bad = atom()
    bad.legs[0] = pf.Leg(side="long", venue="variational", kind="spot")
    assert "нет спота" in pf.validate(bad)


def test_store_round_trip(tmp_path):
    st = pf.PortfolioStore(tmp_path / "p.sqlite")
    pos = atom(note="стейкинг Keplr")
    st.save(pos)
    got = st.get("p1")
    assert got.legs[0].yield_apr == D(20) and got.legs[1].leverage == D(5) and got.note == "стейкинг Keplr"
    assert [p.id for p in st.all()] == ["p1"]
    assert st.delete("p1") and st.get("p1") is None


async def test_funding_notional_follows_the_price_at_each_payment():
    """BTW вырос за неделю вдвое: номинал выплаты — по цене на её момент, а не
    по цене входа, иначе фандинг выходит на треть меньше начисленного."""
    market = FakeMarket({("binance", "spot"): "2.10", ("aster", "futures"): "4.00"},
                        funding_rate={"aster": "0.0001"}, payments=2)
    t0 = int(OPENED)
    # Первая выплата — при цене 2.0, вторая — при цене 4.0
    market.candles = [(t0 - 900, 2.0), (t0, 2.0), (t0 + 3600, 4.0)]

    async def history(venue, symbol, since_ms, until_ms):
        return FundingSeries([(t0 * 1000 + 1000, 0.0001), (t0 * 1000 + 7_200_000, 0.0001)])

    market.funding_history = history
    res = await pf.evaluate(atom(), market, now=OPENED + DAY)
    # Шорт 100: 0.0001 × 100 × 2.0 + 0.0001 × 100 × 4.0
    assert res.legs[1].funding == pytest.approx(D("0.06"))


def test_price_at_takes_the_last_candle_not_after():
    closes = [(0, 1.0), (900, 2.0), (1800, 3.0)]
    assert pf.price_at(closes, 1799, 9.0) == 2.0
    assert pf.price_at(closes, 1800, 9.0) == 3.0
    assert pf.price_at(closes, -1, 9.0) == 9.0
    assert pf.price_at([], 100, 9.0) == 9.0


async def test_apr_is_hidden_for_positions_younger_than_a_day():
    """Итог за час, растянутый на год, давал «+2475%» у только что внесённой позиции."""
    market = FakeMarket({("binance", "spot"): "2.10", ("aster", "futures"): "2.11"})
    res = await pf.evaluate(atom(), market, now=OPENED + 3600)
    assert res.apr_pct is None
