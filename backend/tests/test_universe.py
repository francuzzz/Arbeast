"""Отбор пар для скана: фильтры поверх массовых данных бирж."""

from __future__ import annotations

from decimal import Decimal

import pytest
from fake_exchange import FakeExchange

from app import universe
from app.exchanges import register_adapter, reset_adapters

D = Decimal

TICKERS = "/fapi/v1/ticker/24hr"
BOOKS = "/fapi/v1/ticker/bookTicker"
PREMIUM = "/fapi/v1/premiumIndex"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    reset_adapters()
    universe._bulk_cache.clear()
    universe._bulk_locks.clear()
    yield
    reset_adapters()
    universe._bulk_cache.clear()
    universe._bulk_locks.clear()


def venue(name: str, markets: dict[str, dict]) -> FakeExchange:
    """Биржа с заданными массовыми ответами.

    markets: symbol -> volume, bid, ask, rate, change
    """
    ex = FakeExchange(name, price=D("100"))
    ex.bulk = {
        TICKERS: [
            {"symbol": s, "quoteVolume": m["volume"], "priceChangePercent": m.get("change", "0")}
            for s, m in markets.items()
        ],
        BOOKS: [
            {"symbol": s, "bidPrice": m["bid"], "askPrice": m["ask"]} for s, m in markets.items()
        ],
        PREMIUM: [
            {"symbol": s, "lastFundingRate": m.get("rate", "0.0001")} for s, m in markets.items()
        ],
    }
    register_adapter(name, ex)
    return ex


def use_shared(monkeypatch, symbols: list[str]) -> None:
    async def shared(a, b):
        return symbols

    monkeypatch.setattr("app.scanner.shared_symbols", shared)


async def test_liquidity_ranks_by_the_thinner_venue(monkeypatch):
    """Торговать можно только тем, что вмещает тонкая сторона."""
    use_shared(monkeypatch, ["AAAUSDT", "BBBUSDT"])
    # У AAA огромный объём на Binance, но на Aster почти пусто — он второй
    venue("binance", {
        "AAAUSDT": {"volume": "900000000", "bid": "1", "ask": "1.001"},
        "BBBUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001"},
    })
    venue("aster", {
        "AAAUSDT": {"volume": "300000", "bid": "1", "ask": "1.001"},
        "BBBUSDT": {"volume": "4000000", "bid": "1", "ask": "1.001"},
    })

    sel = await universe.select(filter="liquidity")

    assert sel.symbols == ["BBBUSDT", "AAAUSDT"]
    assert sel.rows[1].volume_usd == D("300000")


async def test_volume_floor_drops_dead_markets(monkeypatch):
    """Иначе «лучшее расхождение» первым делом находило бы рынки без сделок."""
    use_shared(monkeypatch, ["LIVEUSDT", "DEADUSDT"])
    venue("binance", {
        "LIVEUSDT": {"volume": "5000000", "bid": "100", "ask": "100.01"},
        "DEADUSDT": {"volume": "1000", "bid": "100", "ask": "100.01"},
    })
    venue("aster", {
        "LIVEUSDT": {"volume": "5000000", "bid": "100.2", "ask": "100.21"},
        "DEADUSDT": {"volume": "900", "bid": "120", "ask": "120.01"},   # «20% расхождения»
    })

    sel = await universe.select(filter="divergence")

    assert sel.symbols == ["LIVEUSDT"]
    assert sel.eligible == 1 and sel.total_shared == 2


async def test_divergence_ranks_by_mid_price_gap(monkeypatch):
    use_shared(monkeypatch, ["NEARUSDT", "FARUSDT"])
    venue("binance", {
        "NEARUSDT": {"volume": "5000000", "bid": "100", "ask": "100.02"},
        "FARUSDT": {"volume": "5000000", "bid": "100", "ask": "100.02"},
    })
    venue("aster", {
        "NEARUSDT": {"volume": "5000000", "bid": "100.05", "ask": "100.07"},
        "FARUSDT": {"volume": "5000000", "bid": "100.50", "ask": "100.52"},
    })

    sel = await universe.select(filter="divergence")

    assert sel.symbols == ["FARUSDT", "NEARUSDT"]
    assert abs(sel.rows[0].divergence_pct - D("0.5")) < D("0.01")


async def test_funding_ranks_by_rate_gap(monkeypatch):
    use_shared(monkeypatch, ["SAMEUSDT", "GAPUSDT"])
    venue("binance", {
        "SAMEUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001", "rate": "0.0001"},
        "GAPUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001", "rate": "-0.0005"},
    })
    venue("aster", {
        "SAMEUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001", "rate": "0.0001"},
        "GAPUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001", "rate": "0.0010"},
    })

    sel = await universe.select(filter="funding")

    assert sel.symbols[0] == "GAPUSDT"
    assert sel.rows[0].funding_gap_pct == D("0.15")


async def test_cheap_exit_prefers_narrow_books(monkeypatch):
    """Чем уже спред, тем меньшее расхождение окупает круг."""
    use_shared(monkeypatch, ["WIDEUSDT", "TIGHTUSDT"])
    venue("binance", {
        "WIDEUSDT": {"volume": "5000000", "bid": "100", "ask": "100.40"},
        "TIGHTUSDT": {"volume": "5000000", "bid": "100", "ask": "100.01"},
    })
    venue("aster", {
        "WIDEUSDT": {"volume": "5000000", "bid": "100", "ask": "100.40"},
        "TIGHTUSDT": {"volume": "5000000", "bid": "100", "ask": "100.01"},
    })

    sel = await universe.select(filter="cheap_exit")

    assert sel.symbols == ["TIGHTUSDT", "WIDEUSDT"]


async def test_volatility_takes_the_bigger_move(monkeypatch):
    use_shared(monkeypatch, ["CALMUSDT", "WILDUSDT"])
    venue("binance", {
        "CALMUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001", "change": "0.5"},
        "WILDUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001", "change": "-12"},
    })
    venue("aster", {
        "CALMUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001", "change": "0.4"},
        "WILDUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001", "change": "-11"},
    })

    sel = await universe.select(filter="volatility")

    assert sel.symbols == ["WILDUSDT", "CALMUSDT"]
    assert sel.rows[0].move_pct == D("12")


async def test_limit_is_respected_and_capped(monkeypatch):
    symbols = [f"S{i}USDT" for i in range(80)]
    use_shared(monkeypatch, symbols)
    markets = {s: {"volume": str(1_000_000 + i), "bid": "1", "ask": "1.001"} for i, s in enumerate(symbols)}
    venue("binance", markets)
    venue("aster", markets)

    assert len((await universe.select(limit=30)).rows) == 30
    assert len((await universe.select(limit=500)).rows) == universe.MAX_LIMIT


async def test_non_latin_tickers_compete_like_any_other(monkeypatch):
    """Биржи принимают по ним и REST, и подписку WebSocket — проверено на бою.

    Исключать их по алфавиту значило терять хорошие рынки: 龙虾USDT восьмой по
    объёму на Aster. Слабые отсекаются порогом объёма, как и любые другие.
    """
    use_shared(monkeypatch, ["BTCUSDT", "龙虾USDT", "币安人生USDT"])
    markets = {
        "BTCUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001"},
        "龙虾USDT": {"volume": "9000000", "bid": "1", "ask": "1.001"},
        "币安人生USDT": {"volume": "10000", "bid": "1", "ask": "1.001"},   # мёртвый рынок
    }
    venue("binance", markets)
    venue("aster", markets)

    assert (await universe.select()).symbols == ["龙虾USDT", "BTCUSDT"]
    # Выключатель на случай, если площадка начнёт такие имена отвергать
    assert (await universe.select(ascii_only=True)).symbols == ["BTCUSDT"]


async def test_manual_keeps_order_and_skips_what_is_not_shared(monkeypatch):
    """Свой список — это выбор человека: порог объёма к нему не применяется."""
    use_shared(monkeypatch, ["BTCUSDT", "ETHUSDT", "QUIETUSDT"])
    markets = {
        "BTCUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001"},
        "ETHUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001"},
        "QUIETUSDT": {"volume": "10", "bid": "1", "ask": "1.001"},
    }
    venue("binance", markets)
    venue("aster", markets)

    sel = await universe.select(filter="manual", symbols=["quietusdt", "NOPEUSDT", "BTCUSDT"])

    assert sel.symbols == ["QUIETUSDT", "BTCUSDT"]


async def test_unknown_filter_is_refused(monkeypatch):
    use_shared(monkeypatch, [])
    with pytest.raises(ValueError, match="фильтр"):
        await universe.select(filter="moon")


async def test_bulk_data_is_cached(monkeypatch):
    """Три массовых запроса на биржу раз в минуту, а не на каждый скан."""
    use_shared(monkeypatch, ["BTCUSDT"])
    markets = {"BTCUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001"}}
    a = venue("binance", markets)
    venue("aster", markets)

    await universe.select()
    await universe.select(filter="divergence")

    assert len(a.public_calls) == 3


async def test_mixed_takes_liquid_core_and_net_divergence(monkeypatch):
    """Половина по объёму, половина — где разъехалось сильнее с учётом выхода."""
    use_shared(monkeypatch, ["BIGUSDT", "MIDUSDT", "WIDEUSDT", "GAPUSDT", "CALMUSDT"])
    venue("binance", {
        "BIGUSDT": {"volume": "90000000", "bid": "100", "ask": "100.01"},
        "MIDUSDT": {"volume": "50000000", "bid": "100", "ask": "100.01"},
        "WIDEUSDT": {"volume": "300000", "bid": "100", "ask": "100.80"},   # разъехалось, но выход съедает
        "GAPUSDT": {"volume": "300000", "bid": "100", "ask": "100.02"},
        "CALMUSDT": {"volume": "400000", "bid": "100", "ask": "100.02"},
    })
    venue("aster", {
        "BIGUSDT": {"volume": "90000000", "bid": "100", "ask": "100.01"},
        "MIDUSDT": {"volume": "50000000", "bid": "100", "ask": "100.01"},
        "WIDEUSDT": {"volume": "300000", "bid": "100.6", "ask": "101.40"},
        "GAPUSDT": {"volume": "300000", "bid": "100.4", "ask": "100.42"},
        "CALMUSDT": {"volume": "400000", "bid": "100", "ask": "100.02"},
    })

    sel = await universe.select(filter="mixed", limit=3)

    assert sel.symbols == ["BIGUSDT", "MIDUSDT", "GAPUSDT"]


async def test_mismatched_contracts_never_enter_a_filter(monkeypatch):
    """MEMEUSDT на двух биржах — разные контракты: 195% «расхождения»."""
    use_shared(monkeypatch, ["MEMEUSDT", "LSKUSDT"])
    venue("binance", {
        "MEMEUSDT": {"volume": "5000000", "bid": "0.001", "ask": "0.00101"},
        "LSKUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001"},
    })
    venue("aster", {
        "MEMEUSDT": {"volume": "5000000", "bid": "0.1", "ask": "0.101"},
        "LSKUSDT": {"volume": "5000000", "bid": "1.002", "ask": "1.003"},
    })

    for f in ("divergence", "mixed", "liquidity"):
        sel = await universe.select(filter=f)
        assert sel.symbols == ["LSKUSDT"], f
        assert sel.mismatched == ("MEMEUSDT",)


async def test_pinned_pairs_ride_on_top_of_the_limit(monkeypatch):
    """Закреплённые — сверх лимита, без порога объёма, короткие тикеры дополняются."""
    use_shared(monkeypatch, ["BTCUSDT", "ETHUSDT", "ONUSDT", "REZUSDT"])
    markets = {
        "BTCUSDT": {"volume": "9000000", "bid": "1", "ask": "1.001"},
        "ETHUSDT": {"volume": "8000000", "bid": "1", "ask": "1.001"},
        "ONUSDT": {"volume": "1000", "bid": "1", "ask": "1.001"},    # ниже порога
        "REZUSDT": {"volume": "5000000", "bid": "1", "ask": "1.001"},
    }
    venue("binance", markets)
    venue("aster", markets)

    sel = await universe.select(filter="liquidity", limit=2, pinned=["on", "BTC", "nope", "on"])

    assert sel.symbols == ["BTCUSDT", "ETHUSDT", "ONUSDT"]
    assert [r.pinned for r in sel.rows] == [False, False, True]


async def test_usdt_only_drops_other_quotes_unless_switched_off(monkeypatch):
    use_shared(monkeypatch, ["BTCUSDT", "BTCUSD1"])
    markets = {
        "BTCUSDT": {"volume": "9000000", "bid": "1", "ask": "1.001"},
        "BTCUSD1": {"volume": "8000000", "bid": "1", "ask": "1.001"},
    }
    venue("binance", markets)
    venue("aster", markets)

    assert (await universe.select()).symbols == ["BTCUSDT"]
    assert (await universe.select(usdt_only=False)).symbols == ["BTCUSDT", "BTCUSD1"]


def test_normalize_symbol():
    assert universe.normalize_symbol(" rez ") == "REZUSDT"
    assert universe.normalize_symbol("btcusd1") == "BTCUSD1"
    assert universe.normalize_symbol("龙虾") == "龙虾USDT"
