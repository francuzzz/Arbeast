"""Общая часть адаптеров Bybit и Gate: HTTP-клиент, ключи, предохранитель.

У каждой из этих бирж свой API, непохожий на Binance, поэтому формат запросов
и подпись — в самих адаптерах. Здесь только то, что у них общее: клиент,
предохранитель от бана и отказ торговать без ключей.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx

from .base import ExchangeAdapter, ExchangeError, transport_error


def decimals(step: Decimal) -> int:
    """Знаков после запятой у шага цены или объёма: 0.001 → 3."""
    exponent = step.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def dec(value: Any) -> Decimal:
    """Decimal из поля ответа; пустая строка и None — ноль."""
    if value in (None, ""):
        return Decimal(0)
    return Decimal(str(value))


class RestAdapter(ExchangeAdapter):
    def __init__(self, testnet: bool, timeout: float, base_url: str, api_key: str = "", api_secret: str = "") -> None:
        super().__init__()
        self._testnet = testnet
        self._key = api_key
        self._secret = api_secret
        self._client = httpx.AsyncClient(
            base_url=base_url, timeout=timeout, headers={"User-Agent": "arbeast/0.1"}
        )

    @property
    def is_testnet(self) -> bool:
        return self._testnet

    @property
    def has_credentials(self) -> bool:
        return bool(self._key and self._secret)

    async def _send(
        self, method: str, path: str, params: dict[str, Any] | None = None,
        content: bytes | None = None, headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        self.rate_limit.check(method)
        try:
            resp = await self._client.request(method, path, params=params or None, content=content, headers=headers)
        except httpx.HTTPError as exc:
            # Таймаут на ордере — не «ордера нет»: см. OutcomeUnknown
            raise transport_error(self.name, method, exc) from exc
        self.rate_limit.observe(resp.status_code, resp.headers, path)
        return resp

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        return await self._send("GET", path, params)

    def _need_keys(self) -> None:
        if not self.has_credentials:
            raise ExchangeError(self.name, "нет API-ключей для приватного запроса")

    async def close(self) -> None:
        await self._client.aclose()
