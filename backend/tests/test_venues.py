"""Bybit и Gate: разбор ответов и приведение к общему формату.

Ответы — сокращённые настоящие, снятые с боевых сетей 17.09.2026.
"""

from __future__ import annotations

import json
import time
from decimal import Decimal

import httpx
import pytest

from app.exchanges.base import ExchangeError
from app.exchanges.bybit import BybitFutures
from app.exchanges.gate import GateFutures, from_gate, to_gate

D = Decimal


def mock(adapter, handler):
    """Подменяет транспорт адаптера: handler(path, params) → (status, body)."""

    def transport(request: httpx.Request) -> httpx.Response:
        status, body = handler(request.url.path, dict(request.url.params))
        return httpx.Response(status, content=json.dumps(body).encode())

    adapter._client = httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(transport))
    return adapter


BYBIT_INSTRUMENT = {
    "symbol": "BTCUSDT", "contractType": "LinearPerpetual", "status": "Trading",
    "baseCoin": "BTC", "quoteCoin": "USDT", "settleCoin": "USDT", "fundingInterval": 480,
    "priceFilter": {"tickSize": "0.10"},
    "lotSizeFilter": {"maxOrderQty": "1500.000", "minOrderQty": "0.001", "qtyStep": "0.001", "minNotionalValue": "5"},
}


def bybit_handler(path, params):
    ok = lambda result: (200, {"retCode": 0, "retMsg": "OK", "result": result})
    if path.endswith("/instruments-info"):
        usdc = {**BYBIT_INSTRUMENT, "symbol": "BTCPERP", "quoteCoin": "USDC", "settleCoin": "USDC"}
        four_h = {**BYBIT_INSTRUMENT, "symbol": "0GUSDT", "baseCoin": "0G", "fundingInterval": 240}
        return ok({"list": [BYBIT_INSTRUMENT, usdc, four_h], "nextPageCursor": ""})
    if path.endswith("/tickers"):
        return ok({"list": [
            {"symbol": "BTCUSDT", "lastPrice": "76335.6", "turnover24h": "5247230423.34", "price24hPcnt": "0.0123",
             "bid1Price": "76335.60", "ask1Price": "76335.70", "fundingRate": "0.00003926",
             "nextFundingTime": "1789660800000", "markPrice": "76335.6", "indexPrice": "76340", "fundingIntervalHour": "8"},
            {"symbol": "BTC-26DEC25", "lastPrice": "80000", "bid1Price": "1", "ask1Price": "2"},
        ]})
    raise AssertionError(path)


async def test_bybit_bulk_speaks_the_common_format():
    bybit = mock(BybitFutures(testnet=False), bybit_handler)
    bulk = await bybit.bulk_tickers()

    assert set(bulk) == {"BTCUSDT"}, "срочные и USDC-контракты не попадают"
    item = bulk["BTCUSDT"]
    assert item["bidPrice"] == "76335.60" and item["askPrice"] == "76335.70"
    assert item["quoteVolume"] == "5247230423.34"
    assert D(item["priceChangePercent"]) == D("1.23"), "доля переведена в проценты"
    assert (await bybit.funding_intervals()) == {"BTCUSDT": 8, "0GUSDT": 4}


async def test_bybit_error_code_in_body_is_an_error_and_rate_limit_pauses():
    bybit = mock(BybitFutures(testnet=False), lambda p, q: (200, {"retCode": 10006, "retMsg": "Too many visits!"}))
    with pytest.raises(ExchangeError, match="Too many visits"):
        await bybit.ticker("BTCUSDT")
    assert bybit.rate_limit.remaining_sec > 0


async def test_bybit_history_pages_back_until_the_window_start(monkeypatch):
    now = 1_789_632_000_000
    step = 8 * 3_600_000
    calls = []

    def handler(path, params):
        calls.append(params)
        end = int(params.get("endTime") or now) // step * step   # выплаты кратны интервалу
        page = [{"symbol": "BTCUSDT", "fundingRate": "0.0001", "fundingRateTimestamp": str(end - i * step)}
                for i in range(200)]
        return 200, {"retCode": 0, "result": {"list": page}}

    bybit = mock(BybitFutures(testnet=False), handler)
    import app.exchanges.bybit as mod
    monkeypatch.setattr(mod, "HISTORY_PAUSE_SEC", 0)
    since = now - 250 * step
    rows = await bybit.funding_history("BTCUSDT", since)

    assert len(calls) == 2
    assert rows[0][0] == since and rows[-1][0] == now and len(rows) == 251
    assert rows == sorted(rows)


GATE_CONTRACT = {
    "name": "BTC_USDT", "quanto_multiplier": "0.0001", "order_price_round": "0.1", "order_size_min": 1,
    "order_size_max": 12000000, "funding_interval": 28800, "funding_next_apply": 1789660800, "status": "trading",
}


def gate_handler(path, params):
    if path.endswith("/contracts"):
        delisting = {**GATE_CONTRACT, "name": "OLD_USDT", "in_delisting": True}
        return 200, [GATE_CONTRACT, delisting, {**GATE_CONTRACT, "name": "BTC_USD"}]
    if path.endswith("/order_book"):
        assert params["contract"] == "BTC_USDT"
        return 200, {"asks": [{"s": 10791, "p": "76405.4"}], "bids": [{"s": 6709, "p": "76405.3"}]}
    if path.endswith("/tickers"):
        return 200, [
            {"contract": "BTC_USDT", "last": "76405.4", "volume_24h_quote": "5055560701", "change_percentage": "-0.5",
             "highest_bid": "76405.3", "lowest_ask": "76405.4", "funding_rate": "0.000046",
             "mark_price": "76405.4", "index_price": "76432.9"},
            {"contract": "OLD_USDT", "highest_bid": "1", "lowest_ask": "2"},
        ]
    raise AssertionError(path)


def test_gate_symbol_names_round_trip():
    assert to_gate("BTCUSDT") == "BTC_USDT"
    assert from_gate("1000PEPE_USDT") == "1000PEPEUSDT"


async def test_gate_book_is_in_coins_not_contracts():
    """10 791 контракт по 0.0001 BTC — это 1.0791 BTC, а не 10 791 BTC."""
    gate = mock(GateFutures(testnet=False), gate_handler)
    book = await gate.order_book("BTCUSDT", 5)
    assert book.asks == [(D("76405.4"), D("1.0791"))]
    assert book.bids == [(D("76405.3"), D("0.6709"))]

    market = await gate.market("BTCUSDT")
    assert market.step_size == D("0.0001") and market.min_qty == D("0.0001")


async def test_gate_bulk_speaks_the_common_format_and_rolls_next_funding():
    gate = mock(GateFutures(testnet=False), gate_handler)
    bulk = await gate.bulk_tickers()

    assert set(bulk) == {"BTCUSDT"}, "контракты в делистинге не попадают"
    item = bulk["BTCUSDT"]
    assert item["bidPrice"] == "76405.3" and item["lastFundingRate"] == "0.000046"
    assert item["nextFundingTime"] > time.time() * 1000, "прошедшая выплата сдвинута вперёд"
    assert item["nextFundingTime"] % (8 * 3_600_000) == 0


async def test_gate_history_always_sends_an_upper_bound():
    """Без `to` Gate отдаёт только 30 дней после `from`."""
    seen = []

    def handler(path, params):
        seen.append(params)
        return 200, [{"r": "0.0001", "t": 1789632001}]

    gate = mock(GateFutures(testnet=False), handler)
    rows = await gate.funding_history("BTCUSDT", 1781884800000)

    assert "to" in seen[0] and int(seen[0]["to"]) >= 1789632001
    assert rows == [(1789632001000, 0.0001)]


async def test_data_only_venues_refuse_to_trade():
    bybit = BybitFutures(testnet=False)
    assert bybit.read_only
    with pytest.raises(ExchangeError, match="только данные"):
        await bybit.place_order("BTCUSDT", "BUY", D("1"))
    await bybit.close()
