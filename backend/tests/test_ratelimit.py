"""Предохранитель от бана за частоту запросов."""

from __future__ import annotations

import httpx
import pytest

from app.exchanges.base import ExchangeError
from app.exchanges.ratelimit import (
    MAX_PAUSE_SEC,
    PAUSE_418_SEC,
    PAUSE_429_SEC,
    STRIKES_FORGOTTEN_AFTER_SEC,
    RateLimitBreaker,
)


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_429_pauses_every_request_until_retry_after():
    clock = Clock()
    breaker = RateLimitBreaker("aster", clock)

    breaker.observe(429, {"Retry-After": "90"})

    with pytest.raises(ExchangeError, match="429"):
        breaker.check("GET")
    with pytest.raises(ExchangeError, match="429"):
        breaker.check("POST")          # жёсткая пауза держит и ордера

    clock.now += 91
    breaker.check("GET")


def test_repeated_429_grows_the_pause():
    """Долбить после 429 — путь к бану, поэтому каждый повтор ждёт дольше."""
    clock = Clock()
    breaker = RateLimitBreaker("aster", clock)

    breaker.observe(429, {})
    first = breaker.remaining_sec
    clock.now += first + 1
    breaker.observe(429, {})

    assert first == PAUSE_429_SEC
    assert breaker.remaining_sec == PAUSE_429_SEC * 2


def test_418_is_a_long_pause():
    breaker = RateLimitBreaker("binance", Clock())
    breaker.observe(418, {})
    assert breaker.remaining_sec == PAUSE_418_SEC


def test_pause_is_capped():
    clock = Clock()
    breaker = RateLimitBreaker("binance", clock)
    for _ in range(20):
        breaker.observe(418, {})
    assert breaker.remaining_sec == MAX_PAUSE_SEC


def test_strikes_are_forgotten_after_a_quiet_period():
    """Прошлый инцидент не должен раздувать паузу за новый через час."""
    clock = Clock()
    breaker = RateLimitBreaker("aster", clock)
    breaker.observe(429, {})
    breaker.observe(429, {})

    clock.now += STRIKES_FORGOTTEN_AFTER_SEC + 1
    breaker.observe(429, {})
    assert breaker.remaining_sec == PAUSE_429_SEC


def test_soft_brake_on_used_weight_stops_reads_but_lets_orders_through():
    """Тормоз заранее: закрыть позицию он мешать не должен."""
    clock = Clock(now=1_000_040.0)             # 20-я секунда минуты: 1 000 020 — её начало
    breaker = RateLimitBreaker("binance", clock)

    breaker.observe(200, {"x-mbx-used-weight-1m": "2100"})

    with pytest.raises(ExchangeError, match="2100 из 2400"):
        breaker.check("GET")
    breaker.check("POST")
    breaker.check("DELETE")

    clock.now += 42                             # следующая минута
    breaker.check("GET")


def test_low_used_weight_does_nothing():
    breaker = RateLimitBreaker("binance", Clock())
    breaker.observe(200, {"x-mbx-used-weight-1m": "300"})
    breaker.check("GET")


async def test_adapter_stops_sending_after_429():
    """Главное: после 429 запрос не уходит в сеть вовсе."""
    from app.exchanges.binance import BinanceFutures

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(429, json={"code": -1003, "msg": "Too many requests"})

    adapter = BinanceFutures(testnet=True)
    await adapter._client.aclose()
    adapter._client = httpx.AsyncClient(
        base_url="https://example.invalid", transport=httpx.MockTransport(handler)
    )

    with pytest.raises(ExchangeError):
        await adapter.ticker("BTCUSDT")
    with pytest.raises(ExchangeError, match="на паузе"):
        await adapter.ticker("BTCUSDT")

    assert len(calls) == 1, "второй запрос не должен был дойти до биржи"
    await adapter._client.aclose()
