"""Живой стакан по WebSocket.

Обе биржи используют одинаковые имена стримов и одинаковый формат сообщений
(`<symbol>@depth20@100ms`, `<symbol>@bookTicker`), поэтому клиент один на двоих —
различаются только хосты.

Частичные стримы глубины присылают снимок верхних уровней, а не диффы, так что
локальный стакан собирать не нужно: пришедшее сообщение просто заменяет прежнее.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import websockets

logger = logging.getLogger(__name__)

DEPTH_LEVELS = 20
DEPTH_INTERVAL = "100ms"
# Стакан старше этого считаем протухшим и откатываемся на REST
DEFAULT_STALENESS_SEC = 5.0
# Биржа рвёт соединение с 1008 «Too many requests», если слать SUBSCRIBE
# по одному на символ. Копим и отправляем одним сообщением.
SUBSCRIBE_BATCH_DELAY_SEC = 0.25


@dataclass
class BookSnapshot:
    symbol: str
    bids: list[tuple[Decimal, Decimal]]
    asks: list[tuple[Decimal, Decimal]]
    updated_at: float = field(default_factory=time.time)

    @property
    def age_sec(self) -> float:
        return time.time() - self.updated_at

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0][0] if self.asks else None


class MarketStream:
    """Один WebSocket-коннект на биржу, много символов, авто-переподключение."""

    def __init__(
        self,
        name: str,
        ws_url: str,
        staleness_sec: float = DEFAULT_STALENESS_SEC,
    ) -> None:
        self.name = name
        self.ws_url = ws_url
        self.staleness_sec = staleness_sec
        self._symbols: set[str] = set()
        self._books: dict[str, BookSnapshot] = {}
        self._task: asyncio.Task | None = None
        self._ws: Any = None
        self._msg_id = 0
        self._pending: set[str] = set()
        self._flush_task: asyncio.Task | None = None
        self.connected = False
        self.last_error: str | None = None

    # --- управление подпиской ---

    def streams_for(self, symbol: str) -> list[str]:
        low = symbol.lower()
        return [f"{low}@depth{DEPTH_LEVELS}@{DEPTH_INTERVAL}", f"{low}@bookTicker"]

    async def watch(self, symbol: str) -> None:
        """Подписаться на символ; коннект поднимается при первом вызове."""
        symbol = symbol.upper()
        if symbol in self._symbols:
            return
        self._symbols.add(symbol)

        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
            return

        # Уже подключены — досылаем подписку, но пачкой: скан сразу просит
        # полтора десятка пар, и по одному сообщению на каждую биржа отвечает
        # разрывом соединения.
        self._pending.add(symbol)
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_subscriptions())

    async def _flush_subscriptions(self) -> None:
        await asyncio.sleep(SUBSCRIBE_BATCH_DELAY_SEC)
        symbols, self._pending = self._pending, set()
        if not symbols or self._ws is None:
            return
        params = [s for sym in sorted(symbols) for s in self.streams_for(sym)]
        try:
            await self._send({"method": "SUBSCRIBE", "params": params})
        except Exception as exc:
            # Не смогли досказать подписку — не беда: при переподключении URL
            # собирается из полного набора символов, и они подхватятся сами.
            logger.warning("%s: подписка не отправлена (%s)", self.name, exc)

    def book(self, symbol: str) -> BookSnapshot | None:
        """Свежий стакан или None, если его нет либо он протух."""
        snapshot = self._books.get(symbol.upper())
        if snapshot is None or snapshot.age_sec > self.staleness_sec:
            return None
        return snapshot

    async def close(self) -> None:
        if self._flush_task:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
            self._flush_task = None
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._ws = None
        self.connected = False

    # --- транспорт ---

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._ws is None:
            return
        self._msg_id += 1
        await self._ws.send(json.dumps({**payload, "id": self._msg_id}))

    def _url(self) -> str:
        streams = [s for sym in sorted(self._symbols) for s in self.streams_for(sym)]
        return f"{self.ws_url}?streams={'/'.join(streams)}"

    async def _run(self) -> None:
        delay = 1.0
        while True:
            try:
                async with websockets.connect(
                    self._url(), open_timeout=15, ping_interval=20, ping_timeout=20
                ) as ws:
                    self._ws = ws
                    self.connected = True
                    self.last_error = None
                    delay = 1.0
                    logger.info("%s: стрим подключён (%s)", self.name, ",".join(self._symbols))
                    async for raw in ws:
                        self._handle(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("%s: стрим отвалился (%s), переподключение через %.0fс",
                               self.name, self.last_error, delay)
            finally:
                self._ws = None
                self.connected = False

            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    def _handle(self, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return

        data = msg.get("data", msg)
        event = data.get("e")
        symbol = data.get("s")
        if not symbol:
            return

        if event == "depthUpdate":
            # частичный стрим глубины — это снимок верхних уровней, а не дифф
            self._books[symbol] = BookSnapshot(
                symbol=symbol,
                bids=_levels(data.get("b")),
                asks=_levels(data.get("a")),
            )
        elif event == "bookTicker":
            # лучшие цены приходят чаще глубины — обновляем верхушку, не теряя остальной стакан
            previous = self._books.get(symbol)
            bid, bid_qty = Decimal(data["b"]), Decimal(data["B"])
            ask, ask_qty = Decimal(data["a"]), Decimal(data["A"])
            bids = _merge_top(previous.bids if previous else [], bid, bid_qty, reverse=True)
            asks = _merge_top(previous.asks if previous else [], ask, ask_qty, reverse=False)
            self._books[symbol] = BookSnapshot(symbol=symbol, bids=bids, asks=asks)


def _levels(raw: Any) -> list[tuple[Decimal, Decimal]]:
    if not raw:
        return []
    return [(Decimal(p), Decimal(q)) for p, q in raw]


def _merge_top(
    levels: list[tuple[Decimal, Decimal]], price: Decimal, qty: Decimal, reverse: bool
) -> list[tuple[Decimal, Decimal]]:
    """Ставит свежую лучшую цену поверх известной глубины.

    bookTicker обгоняет стрим глубины, поэтому уровни хуже новой верхушки
    остаются как есть, а всё, что оказалось по ту сторону, отбрасывается.
    """
    keep = [(p, q) for p, q in levels if (p < price if reverse else p > price)]
    return [(price, qty), *keep]
