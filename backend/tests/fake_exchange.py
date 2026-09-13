"""Синтетическая биржа для тестов исполнителя: управляемый стакан и исполнение."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.exchanges.base import (
    ExchangeAdapter,
    ExchangeError,
    Fees,
    Funding,
    Income,
    Market,
    Order,
    OrderBook,
    Position,
    Ticker,
)

D = Decimal


class FakeExchange(ExchangeAdapter):
    def __init__(
        self,
        name: str,
        price: Decimal,
        step: Decimal = D("0.001"),
        tick: Decimal = D("0.1"),
        depth_qty: Decimal = D("100"),
        fill_ratio: Decimal = D("1"),
        fail_on_side: str | None = None,
        funding_rate: Decimal = D("0.0001"),
        taker_fee: Decimal = D("0.0004"),
        maker_fee: Decimal | None = None,
        maker_fills_after: int | None = 1,
        reject_gtx: int = 0,
        open_position_qty: Decimal = D("0"),
    ) -> None:
        super().__init__()
        self.name = name
        self.price = price
        self.step = step
        self.tick = tick
        self.depth_qty = depth_qty
        self.fill_ratio = fill_ratio      # какая доля заявки исполняется
        self.fail_on_side = fail_on_side  # сторона, на которой биржа отдаёт ошибку
        self.funding_rate = funding_rate
        self.taker_fee = taker_fee
        self.maker_fee = taker_fee / 2 if maker_fee is None else maker_fee
        # через сколько опросов лимитка "исполняется"; None — не исполняется никогда
        self.maker_fills_after = maker_fills_after
        self.reject_gtx = reject_gtx      # сколько первых GTX-заявок отклонить
        self.cancels: list[str] = []
        self._polls: dict[str, int] = {}
        # >0 long, <0 short, 0 flat — имитирует уже открытую позицию для теста закрытия
        self.open_position_qty = open_position_qty
        # цена входа позиции, если она отличается от текущей рыночной
        self.entry_override: Decimal | None = None
        self.orders: list[dict[str, Any]] = []
        self.leverage_calls: list[tuple[str, int]] = []
        # Начисления биржи: реализованный PnL, комиссии, фандинг
        self.income_rows: list[Income] = []
        # Цены других инструментов — например курс токена, которым биржа
        # списывает комиссию. Чего здесь нет, того на бирже нет.
        self.price_by_symbol: dict[str, Decimal] = {}
        # Ответы массовых эндпоинтов по пути: объём, лучшие цены, фандинг
        self.bulk: dict[str, list[dict[str, Any]]] = {}
        self.public_calls: list[str] = []

    # --- public ---

    async def load_markets(self, force: bool = False) -> dict[str, Market]:
        self._markets = {
            "BTCUSDT": Market(
                symbol="BTCUSDT",
                base="BTC",
                quote="USDT",
                tick_size=self.tick,
                step_size=self.step,
                min_qty=self.step,
                max_qty=D("1000"),
                min_notional=D("5"),
                price_precision=2,
                qty_precision=3,
            )
        }
        return self._markets

    async def get_public(self, path: str, params: dict | None = None) -> Any:
        self.public_calls.append(path)
        return self.bulk.get(path, [])

    async def ticker(self, symbol: str) -> Ticker:
        if symbol in self.price_by_symbol:
            return Ticker(symbol=symbol, price=self.price_by_symbol[symbol])
        if symbol != "BTCUSDT":
            # Настоящая биржа на незнакомый инструмент отвечает ошибкой, и
            # расчёту важно отличать «курса нет» от «курс равен основной цене».
            raise ExchangeError(self.name, f"нет такого инструмента: {symbol}")
        return Ticker(symbol=symbol, price=self.price)

    async def order_book(self, symbol: str, limit: int = 20) -> OrderBook:
        half = self.tick / 2
        if self.depth_qty <= 0:
            return OrderBook(symbol=symbol, bids=[], asks=[])
        return OrderBook(
            symbol=symbol,
            bids=[(self.price - half, self.depth_qty)],
            asks=[(self.price + half, self.depth_qty)],
        )

    async def funding(self, symbol: str) -> Funding:
        return Funding(
            symbol=symbol,
            rate=self.funding_rate,
            interval_hours=8,
            next_funding_time=0,
            mark_price=self.price,
            index_price=self.price,
        )

    async def fees(self, symbol: str) -> Fees:
        return Fees(symbol=symbol, maker=self.maker_fee, taker=self.taker_fee)

    # --- private ---

    async def income(self, symbol=None, income_type=None, start_time=None, limit=100) -> list[Income]:
        return list(self.income_rows)

    async def balance(self) -> dict[str, Decimal]:
        return {"USDT": D("100000")}

    async def positions(self, symbol: str | None = None) -> list[Position]:
        if self.open_position_qty == 0:
            return []
        return [
            Position(
                exchange=self.name,
                symbol=symbol or "BTCUSDT",
                qty=self.open_position_qty,
                entry_price=self.entry_override if self.entry_override is not None else self.price,
                mark_price=self.price,
                unrealized_pnl=D("0"),
                leverage=D("1"),
            )
        ]

    async def open_orders(self, symbol: str | None = None) -> list[Order]:
        return []

    async def place_order(
        self,
        symbol: str,
        side: str,
        qty: Decimal,
        type: str = "LIMIT",
        price: Decimal | None = None,
        time_in_force: str = "GTC",
        reduce_only: bool = False,
        client_order_id: str | None = None,
        stop_price: Decimal | None = None,
    ) -> Order:
        if self.fail_on_side == side:
            raise ExchangeError(self.name, f"тестовый отказ на {side}")

        if time_in_force == "GTX" and self.reject_gtx > 0:
            self.reject_gtx -= 1
            raise ExchangeError(self.name, "Order would immediately match and take")

        filled = qty * self.fill_ratio
        exec_price = price if price is not None else self.price
        if time_in_force == "GTX":
            # лимитка встаёт в стакан: исполнение появится при опросе get_order
            record = {
                "side": side,
                "qty": qty,
                "filled": D("0"),
                "type": type,
                "price": price if price is not None else self.price,
                "reduce_only": reduce_only,
                "tif": time_in_force,
            }
            self.orders.append(record)
            oid = str(len(self.orders))
            self._polls[oid] = 0
            return Order(
                exchange=self.name, symbol=symbol, order_id=oid,
                client_order_id=client_order_id or "", side=side, type=type,
                status="NEW", price=record["price"], qty=qty,
                filled_qty=D("0"), avg_price=D("0"),
            )

        record = {
            "side": side,
            "qty": qty,
            "filled": filled,
            "type": type,
            "price": exec_price,
            "reduce_only": reduce_only,
            "tif": time_in_force,
        }
        self.orders.append(record)
        return Order(
            exchange=self.name,
            symbol=symbol,
            order_id=str(len(self.orders)),
            client_order_id=client_order_id or "",
            side=side,
            type=type,
            status="FILLED" if filled == qty else "PARTIALLY_FILLED",
            price=exec_price,
            qty=qty,
            filled_qty=filled,
            avg_price=self.price,
        )

    async def get_order(self, symbol: str, order_id: str) -> Order:
        record = self.orders[int(order_id) - 1]
        if record["tif"] == "GTX" and self.maker_fills_after is not None:
            self._polls[order_id] = self._polls.get(order_id, 0) + 1
            if self._polls[order_id] >= self.maker_fills_after:
                record["filled"] = record["qty"]
        status = "FILLED" if record["filled"] >= record["qty"] else "NEW"
        return Order(
            exchange=self.name, symbol=symbol, order_id=order_id, client_order_id="",
            side=record["side"], type=record["type"], status=status,
            price=record["price"], qty=record["qty"],
            filled_qty=record["filled"],
            avg_price=record["price"] if record["filled"] else D("0"),
        )

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        self.cancels.append(order_id)

    async def cancel_all(self, symbol: str) -> None: ...

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        self.leverage_calls.append((symbol, leverage))

    async def close(self) -> None: ...

    @property
    def has_credentials(self) -> bool:
        return True

    @property
    def is_testnet(self) -> bool:
        return True
