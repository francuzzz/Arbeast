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


async def test_private_requests_need_keys():
    bybit = BybitFutures(testnet=True)
    assert not bybit.read_only and not bybit.has_credentials
    with pytest.raises(ExchangeError, match="нет API-ключей"):
        await bybit.balance()
    await bybit.close()


# --- торговля ---


def recording(adapter, handler):
    """Как mock, но запоминает запросы целиком: метод, путь, query, заголовки, тело."""
    seen = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content) if request.content else None
        status, payload = handler(request.method, request.url.path, dict(request.url.params), body)
        return httpx.Response(status, content=json.dumps(payload).encode())

    base = str(adapter._client.base_url)
    adapter._client = httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(transport))
    return seen


def test_bybit_signature_is_hmac_of_timestamp_key_window_payload():
    import hashlib
    import hmac as _hmac

    bybit = BybitFutures(testnet=True, api_key="KEY", api_secret="SECRET")
    expected = _hmac.new(b"SECRET", b"1700000000000KEY5000category=linear&symbol=BTCUSDT", hashlib.sha256).hexdigest()
    assert bybit._signature("1700000000000", "category=linear&symbol=BTCUSDT") == expected


async def test_bybit_order_is_placed_signed_and_fill_is_fetched(monkeypatch):
    """Ответ на постановку — только номер. Исполнение Bybit отдаёт в самом ордере."""
    polls = []

    def handler(method, path, params, body):
        if path.endswith("/order/create"):
            assert body == {"category": "linear", "symbol": "BTCUSDT", "side": "Sell", "orderType": "Limit",
                            "qty": "0.002", "positionIdx": 0, "orderLinkId": "as-1234abcd-1s",
                            "price": "76000.5", "timeInForce": "IOC", "reduceOnly": True}
            return 200, {"retCode": 0, "result": {"orderId": "o1", "orderLinkId": "as-1234abcd-1s"}}
        if path.endswith("/order/realtime"):
            polls.append(params)
            status = "New" if len(polls) == 1 else "PartiallyFilledCanceled"
            return 200, {"retCode": 0, "result": {"list": [{
                "orderId": "o1", "orderLinkId": "as-1234abcd-1s", "symbol": "BTCUSDT", "side": "Sell",
                "orderType": "Limit", "orderStatus": status, "price": "76000.5", "qty": "0.002",
                "cumExecQty": "0.001", "avgPrice": "76010"}]}}
        raise AssertionError(path)

    bybit = BybitFutures(testnet=True, api_key="KEY", api_secret="SECRET")
    seen = recording(bybit, handler)
    import app.exchanges.bybit as mod
    monkeypatch.setattr(mod, "FILL_POLL_PAUSE_SEC", 0)
    order = await bybit.place_order("BTCUSDT", "SELL", D("0.002"), type="LIMIT", price=D("76000.5"),
                                    time_in_force="IOC", reduce_only=True, client_order_id="as-1234abcd-1s")

    assert order.status == "CANCELED" and order.filled_qty == D("0.001") and order.avg_price == D("76010")
    assert order.side == "SELL" and order.client_order_id == "as-1234abcd-1s"
    create = seen[0]
    assert create.headers["X-BAPI-API-KEY"] == "KEY"
    assert create.headers["X-BAPI-SIGN"] == bybit._signature(create.headers["X-BAPI-TIMESTAMP"], create.content.decode())


async def test_bybit_positions_and_income_are_signed_to_the_common_format():
    def handler(method, path, params, body):
        if path.endswith("/position/list"):
            return 200, {"retCode": 0, "result": {"list": [
                {"symbol": "LSKUSDT", "side": "Sell", "size": "60", "avgPrice": "0.49", "markPrice": "0.48",
                 "unrealisedPnl": "0.6", "leverage": "3"},
                {"symbol": "BTCUSDT", "side": "", "size": "0"},
            ], "nextPageCursor": ""}}
        if path.endswith("/transaction-log"):
            rows = {
                "TRADE": [{"symbol": "LSKUSDT", "type": "TRADE", "cashFlow": "0.35", "fee": "0.012",
                           "transactionTime": "1789632000000"}],
                "SETTLEMENT": [{"symbol": "LSKUSDT", "type": "SETTLEMENT", "funding": "-0.004",
                                "transactionTime": "1789632001000"}],
            }[params["type"]]
            return 200, {"retCode": 0, "result": {"list": rows, "nextPageCursor": ""}}
        raise AssertionError(path)

    bybit = BybitFutures(testnet=True, api_key="KEY", api_secret="SECRET")
    recording(bybit, handler)
    [pos] = await bybit.positions()
    assert pos.qty == D("-60") and pos.entry_price == D("0.49")

    rows = await bybit.income("LSKUSDT", start_time=int(time.time() * 1000) - 3600_000)
    kinds = {(r.income_type, r.amount) for r in rows}
    assert kinds == {("REALIZED_PNL", D("0.35")), ("COMMISSION", D("-0.012")), ("FUNDING_FEE", D("0.004"))}


def test_gate_signature_follows_the_documented_message():
    import hashlib
    import hmac as _hmac

    gate = GateFutures(testnet=True, api_key="KEY", api_secret="SECRET")
    body = '{"contract":"BTC_USDT","size":-10}'
    message = "\n".join(["POST", "/api/v4/futures/usdt/orders", "", hashlib.sha512(body.encode()).hexdigest(), "1700000000"])
    expected = _hmac.new(b"SECRET", message.encode(), hashlib.sha512).hexdigest()
    assert gate._signature("POST", "/futures/usdt/orders", "", body, "1700000000") == expected


async def test_gate_order_goes_out_in_contracts_and_comes_back_in_coins():
    def handler(method, path, params, body):
        if path.endswith("/contracts"):
            return 200, [GATE_CONTRACT]
        if method == "POST" and path.endswith("/futures/usdt/orders"):
            assert body == {"contract": "BTC_USDT", "size": -25, "price": "0", "tif": "ioc",
                            "reduce_only": True, "text": "t-as-1234abcd-2s"}
            return 201, {"id": 77, "contract": "BTC_USDT", "size": -25, "left": -5, "price": "0", "tif": "ioc",
                         "status": "finished", "finish_as": "ioc", "fill_price": "76400.1",
                         "text": "t-as-1234abcd-2s"}
        raise AssertionError((method, path))

    gate = GateFutures(testnet=True, api_key="KEY", api_secret="SECRET")
    seen = recording(gate, handler)
    order = await gate.place_order("BTCUSDT", "SELL", D("0.0025"), type="MARKET", reduce_only=True,
                                   client_order_id="as-1234abcd-2s")

    assert order.side == "SELL" and order.type == "MARKET"
    assert order.qty == D("0.0025") and order.filled_qty == D("0.0020")
    assert order.status == "EXPIRED" and order.avg_price == D("76400.1")
    assert order.client_order_id == "as-1234abcd-2s"
    post = seen[-1]
    assert post.url.path == "/api/v4/futures/usdt/orders"
    assert post.headers["SIGN"] == gate._signature("POST", "/futures/usdt/orders", "", post.content.decode(), post.headers["Timestamp"])


async def test_gate_refuses_a_size_that_is_not_whole_contracts():
    gate = GateFutures(testnet=True, api_key="KEY", api_secret="SECRET")
    recording(gate, lambda m, p, q, b: (200, [GATE_CONTRACT]))
    with pytest.raises(ExchangeError, match="не кратен"):
        await gate.place_order("BTCUSDT", "BUY", D("0.00015"), type="MARKET")


async def test_gate_lost_order_is_found_by_its_text_or_known_absent():
    def handler(method, path, params, body):
        if path.endswith("/contracts"):
            return 200, [GATE_CONTRACT]
        if path.endswith("/orders/t-as-found-1l"):
            return 200, {"id": 5, "contract": "BTC_USDT", "size": 10, "left": 0, "price": "76000", "tif": "ioc",
                         "status": "finished", "finish_as": "filled", "fill_price": "75999", "text": "t-as-found-1l"}
        return 404, {"label": "ORDER_NOT_FOUND", "message": "order not found"}

    gate = GateFutures(testnet=True, api_key="KEY", api_secret="SECRET")
    recording(gate, handler)
    found = await gate.find_order("BTCUSDT", "as-found-1l")
    assert found.status == "FILLED" and found.filled_qty == D("0.0010") and found.side == "BUY"
    assert await gate.find_order("BTCUSDT", "as-missing-1l") is None


async def test_gate_fees_come_per_contract_without_wallet_permission():
    """21.09.2026: у боевого ключа нет права на кошелёк, /wallet/fee отвечал 403,
    и расчёт шёл по запасной ставке taker 0.04% вместо настоящих 0.048%.
    Ставки берутся из /futures/usdt/fee — ему хватает права на фьючерсы."""
    calls = []

    def handler(method, path, params, body):
        calls.append(path)
        if path.endswith("/futures/usdt/fee"):
            return 200, {"BTC_USDT": {"taker_fee": "0.00048", "maker_fee": "0.00020", "rpi_maker_fee": ""}}
        if path.endswith("/wallet/fee"):
            return 403, {"label": "FORBIDDEN", "message": "Request API key does not have wallet permission"}
        raise AssertionError((method, path))

    gate = GateFutures(testnet=False, api_key="KEY", api_secret="SECRET")
    recording(gate, handler)
    fees = await gate.fees("BTCUSDT")
    assert (fees.maker, fees.taker, fees.estimated) == (D("0.00020"), D("0.00048"), False)
    # Контракта нет в ответе — честно помечаем ставку как запасную
    assert (await gate.fees("NOPEUSDT")).estimated
    assert not any(p.endswith("/wallet/fee") for p in calls)
    assert sum(p.endswith("/futures/usdt/fee") for p in calls) == 1, "ставки кэшируются"


async def test_gate_fee_failure_is_not_retried_on_every_quote():
    calls = []

    def handler(method, path, params, body):
        calls.append(path)
        return 403, {"label": "FORBIDDEN", "message": "no"}

    gate = GateFutures(testnet=False, api_key="KEY", api_secret="SECRET")
    recording(gate, handler)
    for _ in range(3):
        assert (await gate.fees("BTCUSDT")).estimated
    assert len(calls) == 1


async def test_gate_signs_the_query_unencoded_for_non_latin_contracts():
    """23.09.2026: запросы по 龙虾_USDT получали INVALID_SIGNATURE — подписывалась
    строка с процентным кодированием, а Gate сверяет по раскодированной."""

    def handler(method, path, params, body):
        assert params["contract"] == "龙虾_USDT"
        return 200, []

    gate = GateFutures(testnet=False, api_key="KEY", api_secret="SECRET")
    seen = recording(gate, handler)
    await gate.income(symbol="龙虾USDT", income_type="FUNDING_FEE", start_time=1_790_089_800_000, limit=20)
    req = seen[-1]
    assert "%E9%BE%99" in str(req.url), "в сеть уходит закодированная строка"
    signed = "contract=龙虾_USDT&type=fund&from=1790089800&limit=20"
    expected = gate._signature("GET", "/futures/usdt/account_book", signed, "", req.headers["Timestamp"])
    assert req.headers["SIGN"] == expected
