"""Площадка, подключённая пока только для рыночных данных.

Bybit и Gate сначала приходят как источник котировок, стаканов и фандинга:
для анализа спредов торговый API не нужен. Торговые методы отказывают сразу и
с понятной причиной, а `read_only` не пускает такую площадку ногой в позицию.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx

from .base import (
    ExchangeAdapter,
    ExchangeError,
    Fees,
    DEFAULT_FEES,
    Income,
    Order,
    OrderType,
    Position,
    Side,
    TimeInForce,
    transport_error,
)


def decimals(step: Decimal) -> int:
    """Знаков после запятой у шага цены или объёма: 0.001 → 3."""
    exponent = step.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


class DataOnlyAdapter(ExchangeAdapter):
    base_url: str = ""

    def __init__(self, testnet: bool, timeout: float, base_url: str) -> None:
        super().__init__()
        self._testnet = testnet
        self._client = httpx.AsyncClient(
            base_url=base_url, timeout=timeout, headers={"User-Agent": "arbeast/0.1"}
        )

    @property
    def is_testnet(self) -> bool:
        return self._testnet

    @property
    def read_only(self) -> bool:
        return True

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        self.rate_limit.check("GET")
        try:
            resp = await self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise transport_error(self.name, "GET", exc) from exc
        self.rate_limit.observe(resp.status_code, resp.headers, path)
        return resp

    def _no_trading(self) -> ExchangeError:
        return ExchangeError(self.name, "торговля через эту биржу ещё не подключена — только данные")

    # --- торговля: пока нет ---

    async def fees(self, symbol: str) -> Fees:
        # Без ключей ставку не узнать; для оценок хватает типовой
        maker, taker = DEFAULT_FEES
        return Fees(symbol=symbol, maker=maker, taker=taker, estimated=True)

    async def income(self, symbol: str | None = None, income_type: str | None = None,
                     start_time: int | None = None, limit: int = 100) -> list[Income]:
        raise self._no_trading()

    async def balance(self) -> dict[str, Decimal]:
        raise self._no_trading()

    async def positions(self, symbol: str | None = None) -> list[Position]:
        raise self._no_trading()

    async def open_orders(self, symbol: str | None = None) -> list[Order]:
        raise self._no_trading()

    async def place_order(self, symbol: str, side: Side, qty: Decimal, type: OrderType = "LIMIT",
                          price: Decimal | None = None, time_in_force: TimeInForce = "GTC",
                          reduce_only: bool = False, client_order_id: str | None = None,
                          stop_price: Decimal | None = None) -> Order:
        raise self._no_trading()

    async def get_order(self, symbol: str, order_id: str) -> Order:
        raise self._no_trading()

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        raise self._no_trading()

    async def cancel_all(self, symbol: str) -> None:
        raise self._no_trading()

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        raise self._no_trading()

    async def close(self) -> None:
        await self._client.aclose()
