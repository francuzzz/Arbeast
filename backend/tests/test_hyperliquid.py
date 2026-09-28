"""Hyperliquid: подпись действий, числа ордеров, разбор ответов.

Подписи сверяются с векторами, снятыми с официального hyperliquid-python-sdk
0.24.0 (sign_l1_action) на том же ключе и nonce: ошибка в любом байте
msgpack или EIP-712 — и биржа отвергнет ордер.
"""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from app.exchanges.hyperliquid import (
    HyperliquidFutures,
    cloid_for,
    order_price,
    sign_action,
    symbol_for,
    wire,
)

D = Decimal
KEY = "0x0123456789012345678901234567890123456789012345678901234567890123"
ADDRESS = "0x14791697260E4c9A71f18484C9f997B308e59325"
NONCE = 1790000000000

ACTIONS = {
    "order_ioc": {"type": "order", "orders": [{"a": 0, "b": True, "p": "84012", "s": "0.00123", "r": False,
                  "t": {"limit": {"tif": "Ioc"}}, "c": "0x1234567890abcdef1234567890abcdef"}], "grouping": "na"},
    "order_reduce": {"type": "order", "orders": [{"a": 7, "b": False, "p": "0.0089123", "s": "1250", "r": True,
                     "t": {"limit": {"tif": "Ioc"}}}], "grouping": "na"},
    "cancel": {"type": "cancel", "cancels": [{"a": 3, "o": 123456789}]},
    "leverage": {"type": "updateLeverage", "asset": 5, "isCross": True, "leverage": 3},
}
SDK = {
    "order_ioc": {
        True: ("0x4b733b2ff85ff2890108caffe8fe58e9298162ad5a762c14e9cc5ad563a8de4a",
               "0x2e383b1e3c3fc4fd22b6adfd9b9a543c2aa5d8cbdc4c99199e7dcca0415810c3", 28),
        False: ("0x5b8031574f77ed6cba8e124d9aadddee6b2ee8321327ca84a3a42e0e22097ea2",
                "0x6956629271113ce8023c2b729c9dbea52df0e38eb7df01806bb63c96f908e34d", 27),
    },
    "order_reduce": {
        True: ("0x3ca6278cd51ca161c19b4cad57960c2e17a539f66cde1b316559f0e01a3af928",
               "0x232a074f62a68d80c8bcf91c14b47576e5cc30a1b15e1262047043d31c858b73", 27),
        False: ("0xf9c0a13dcf0b5b4ed00c927633c02c8408cfd071c6009d826a226caa4040a3d5",
                "0x350c1fbc549275bc0c162c705bb6272c77ef32fe416d44920181b62238e6e5ce", 28),
    },
    "cancel": {
        True: ("0xab7bf66ca0510d5d64a81400daaff322eb3ca53f2c03e5a4725eefa47fbaacba",
               "0x4ea28f55954a9d5522103f14c444ffce48581a01a1d3e4686be9849a9b531d85", 27),
        False: ("0xe0248f975d79feefa920bc872274cf1f20d4668f2c1ad17ebb2d99da4c74fcf3",
                "0x4359dc4e60913a501805d62224a241aa800822944fd0ca7fa445a08e3374c6a5", 27),
    },
    "leverage": {
        True: ("0x6601ad5e1bd60c8ba9c4cd954ce4f87c2f38e83ea1810f6d23dbd2d0e9d53663",
               "0xdb41837ab85a0edf23c5c828e84735571c9f63f82a1e77f4e57aa04a1ec4057", 28),
        False: ("0xa40d5dd8b7f55698956f8b5ca2a63f0545eab8c463c6e519a01f258287ad31b1",
                "0x24c509a307a3d6f7dbbb1df8f8cbe76704f80d7ac8537f7ef6a7ce308dac9320", 28),
    },
}


@pytest.mark.parametrize("name", list(ACTIONS))
@pytest.mark.parametrize("mainnet", [True, False])
def test_signature_matches_the_official_sdk(name, mainnet):
    got = sign_action(KEY, ACTIONS[name], NONCE, mainnet)
    assert (got["r"], got["s"], got["v"]) == SDK[name][mainnet]


def test_numbers_are_written_like_float_to_wire():
    assert wire(D("84012.0")) == "84012"
    assert wire(D("0.001230")) == "0.00123"
    assert wire(D("1250")) == "1250"
    assert wire(D("0.0089123")) == "0.0089123"


def test_price_keeps_five_significant_figures_and_rounds_toward_the_fill():
    assert order_price(D("83994.57"), 5, "BUY") == D("83995")
    assert order_price(D("83994.57"), 5, "SELL") == D("83994")
    # Мелкая монета: 5 значащих цифр, но не больше 6 − szDecimals знаков —
    # у kPEPE (szDecimals 0) это шесть знаков, седьмой биржа не примет
    assert order_price(D("0.00891234"), 0, "SELL") == D("0.008912")
    assert order_price(D("0.00891234"), 0, "BUY") == D("0.008913")
    assert order_price(D("0.00891234"), 2, "SELL") == D("0.0089")
    assert order_price(D("1.234567"), 1, "BUY") == D("1.2346")
    # Выше 100 000 — целые, их биржа принимает всегда
    assert order_price(D("123456.7"), 5, "BUY") == D("123457")


def test_symbols_and_client_ids():
    assert symbol_for("BTC") == "BTCUSDT"
    assert symbol_for("kPEPE") == "1000PEPEUSDT"
    assert len(cloid_for("as-1234abcd-2s")) == 34 and cloid_for("x") != cloid_for("y")


META = {"universe": [
    {"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
    {"name": "OLD", "szDecimals": 1, "maxLeverage": 3, "isDelisted": True},
    {"name": "kPEPE", "szDecimals": 0, "maxLeverage": 10},
]}
CTXS = [
    {"funding": "0.0000125", "markPx": "84000.0", "midPx": "83999.5", "oraclePx": "84010.0",
     "prevDayPx": "80000.0", "dayNtlVlm": "4379318605.8", "impactPxs": ["83999.0", "84000.0"], "openInterest": "1"},
    {"funding": "0", "markPx": "1", "midPx": "1", "oraclePx": "1", "prevDayPx": "1", "dayNtlVlm": "0",
     "impactPxs": None, "openInterest": "0"},
    {"funding": "-0.00002", "markPx": "0.0089", "midPx": "0.0089", "oraclePx": "0.0089", "prevDayPx": "0.0090",
     "dayNtlVlm": "1000000", "impactPxs": ["0.008899", "0.008901"], "openInterest": "5"},
]


def adapter(handler, **kw):
    """Адаптер с подменённым транспортом: handler(path, body) → (status, ответ)."""
    seen = []

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        status, payload = handler(request.url.path, body)
        return httpx.Response(status, content=json.dumps(payload).encode())

    hl = HyperliquidFutures(testnet=False, address=ADDRESS, private_key=KEY, **kw)
    hl._client = httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(transport))
    return hl, seen


def info(extra=None):
    def handler(path, body):
        if path == "/info" and body["type"] == "metaAndAssetCtxs":
            return 200, [META, CTXS]
        if extra:
            return extra(path, body)
        raise AssertionError(body)
    return handler


async def test_bulk_tickers_skip_delisted_but_keep_asset_numbering():
    hl, _ = adapter(info())
    rows = await hl.bulk_tickers()
    assert set(rows) == {"BTCUSDT", "1000PEPEUSDT"}
    assert rows["BTCUSDT"]["lastFundingRate"] == "0.0000125" and rows["BTCUSDT"]["fundingIntervalHours"] == 1
    assert (rows["BTCUSDT"]["bidPrice"], rows["BTCUSDT"]["askPrice"]) == ("83999.0", "84000.0")
    # Номер kPEPE — 2: делистинговая монета перед ней тоже считается
    assert (await hl._coin("1000PEPEUSDT"))[0] == 2
    market = (await hl.load_markets())["BTCUSDT"]
    assert (market.step_size, market.tick_size, market.min_notional) == (D("0.00001"), D("0.1"), D("10"))


async def test_ioc_order_is_signed_with_asset_index_and_cloid():
    def exchange(path, body):
        assert path == "/exchange"
        return 200, {"status": "ok", "response": {"type": "order", "data": {"statuses": [
            {"filled": {"totalSz": "1000", "avgPx": "0.008901", "oid": 77}}]}}}

    hl, seen = adapter(info(exchange))
    order = await hl.place_order("1000PEPEUSDT", "BUY", D("1000"), type="LIMIT", price=D("0.0089012345"),
                                 time_in_force="IOC", client_order_id="as-1234abcd-2l")
    assert (order.status, order.filled_qty, order.avg_price, order.order_id) == ("FILLED", D("1000"), D("0.008901"), "77")
    path, body = seen[-1]
    wire_order = body["action"]["orders"][0]
    assert wire_order == {"a": 2, "b": True, "p": "0.008902", "s": "1000", "r": False,
                          "t": {"limit": {"tif": "Ioc"}}, "c": cloid_for("as-1234abcd-2l")}
    assert body["signature"] == sign_action(KEY, body["action"], body["nonce"], mainnet=True)


async def test_ioc_without_match_is_an_empty_fill_not_an_error():
    def exchange(path, body):
        return 200, {"status": "ok", "response": {"type": "order", "data": {"statuses": [
            {"error": "Order could not immediately match against any resting orders. asset=0"}]}}}

    hl, _ = adapter(info(exchange))
    order = await hl.place_order("BTCUSDT", "SELL", D("0.001"), type="LIMIT", price=D("84000"), time_in_force="IOC")
    assert (order.status, order.filled_qty) == ("EXPIRED", D("0"))


async def test_account_positions_and_income():
    state = {
        "marginSummary": {"accountValue": "120.5", "totalMarginUsed": "30"},
        "crossMaintenanceMarginUsed": "3.5",
        "withdrawable": "90.5",
        "assetPositions": [{"type": "oneWay", "position": {
            "coin": "kPEPE", "szi": "-2000", "entryPx": "0.0090", "positionValue": "17.8",
            "unrealizedPnl": "0.2", "leverage": {"type": "cross", "value": 3}, "liquidationPx": "0.013"}}],
    }

    def extra(path, body):
        t = body["type"]
        if t == "clearinghouseState":
            return 200, state
        if t == "userFunding":
            return 200, [{"time": 1_790_000_000_000, "delta": {"type": "funding", "coin": "kPEPE", "usdc": "0.012"}}]
        if t == "userFillsByTime":
            return 200, [{"time": 1_790_000_100_000, "coin": "kPEPE", "closedPnl": "0.5", "fee": "0.008",
                          "px": "0.0089", "sz": "2000", "oid": 1}]
        if t == "userNonFundingLedgerUpdates":
            return 200, [{"time": 1_790_000_200_000, "delta": {"type": "deposit", "usdc": "100"}},
                         {"time": 1_790_000_300_000, "delta": {"type": "withdraw", "usdc": "10", "fee": "1"}}]
        raise AssertionError(body)

    hl, _ = adapter(info(extra))
    acc = await hl.account_summary()
    assert (acc.equity, acc.wallet, acc.available, acc.used) == (D("120.5"), D("120.3"), D("90.5"), D("30"))
    [pos] = await hl.positions()
    assert (pos.symbol, pos.qty, pos.mark_price, pos.raw["liquidationPrice"]) == ("1000PEPEUSDT", D("-2000"), D("0.0089"), "0.013")
    rows = await hl.income(start_time=1_789_000_000_000, limit=0)
    kinds = [(r.income_type, r.symbol, r.amount) for r in rows]
    assert kinds == [
        ("FUNDING_FEE", "1000PEPEUSDT", D("0.012")),
        ("REALIZED_PNL", "1000PEPEUSDT", D("0.5")),
        ("COMMISSION", "1000PEPEUSDT", D("-0.008")),
        ("TRANSFER", "", D("100")),
        ("TRANSFER", "", D("-11")),
    ]


async def test_info_timeout_is_not_an_unknown_order_outcome():
    """Чтение у Hyperliquid — тоже POST, но его таймаут не значит «ордер мог встать»."""
    from app.exchanges.base import ExchangeError, OutcomeUnknown

    def transport(request):
        raise httpx.ReadTimeout("slow")

    hl = HyperliquidFutures(testnet=False)
    hl._client = httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(transport))
    with pytest.raises(ExchangeError) as err:
        await hl.bulk_tickers()
    assert not isinstance(err.value, OutcomeUnknown)


async def test_background_history_waits_when_its_budget_is_spent_but_the_book_does_not():
    """24.09.2026: догрузка свечей и истории фандинга вышла за 1200 в минуту,
    биржа ответила 429, и на паузу встали все запросы, включая ордера. Фоновая
    история теперь ждёт в своём бюджете, а стакан проходит."""
    import asyncio
    import time as _time

    from app.exchanges import hyperliquid as hlmod

    def handler(path, body):
        if body["type"] == "l2Book":
            return 200, {"coin": "BTC", "levels": [[{"px": "1", "sz": "1", "n": 1}], [{"px": "2", "sz": "1", "n": 1}]]}
        if body["type"] == "candleSnapshot":
            return 200, []
        return info()(path, body)

    hl, seen = adapter(handler)
    await hl._contexts(force=True)
    hl._spent.append((_time.monotonic(), hlmod.BACKGROUND_WEIGHT_PER_MIN))

    book = await asyncio.wait_for(hl.order_book("BTCUSDT", 1), timeout=1)
    assert book.best_bid == 1
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(hl.closes_15m("BTCUSDT", 0), timeout=0.5)
    assert not any(b["type"] == "candleSnapshot" for _, b in seen), "фоновый запрос не должен был уйти"


def test_weight_counts_rows_like_the_exchange():
    from app.exchanges import hyperliquid as hlmod

    assert hlmod.PER_ITEM["candleSnapshot"] == 60 and hlmod.PER_ITEM["fundingHistory"] == 20
    assert "l2Book" in hlmod.LIGHT_TYPES and "candleSnapshot" in hlmod.BACKGROUND_TYPES


def test_exchanges_are_switched_by_env_flags(monkeypatch):
    """Флаги <ИМЯ>_ENABLED: Bybit и Hyperliquid выключены по умолчанию, остальные
    включены; флаг возвращает биржу везде, где перечисляются биржи."""
    from app.config import get_settings
    from app.exchanges import registry
    from app.exchanges.base import ExchangeError
    from app.portfolio_market import venues

    settings = get_settings()
    monkeypatch.setattr(settings, "bybit_enabled", False)
    monkeypatch.setattr(settings, "hyperliquid_enabled", False)
    assert registry.list_adapters() == ["binance", "aster", "gate"]
    assert set(venues()) == {"binance", "aster", "gate", "variational"}
    for name in ("bybit", "hyperliquid"):
        registry._adapters.pop(name, None)
        with pytest.raises(ExchangeError, match=f"{name.upper()}_ENABLED"):
            registry.get_adapter(name)

    monkeypatch.setattr(settings, "bybit_enabled", True)
    monkeypatch.setattr(settings, "hyperliquid_enabled", True)
    monkeypatch.setattr(settings, "variational_enabled", False)
    assert registry.list_adapters() == ["binance", "aster", "bybit", "gate", "hyperliquid"]
    assert "variational" not in venues() and "bybit" in venues()
    for name in ("bybit", "hyperliquid"):
        registry._adapters.pop(name, None)
