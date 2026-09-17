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
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import websockets

logger = logging.getLogger(__name__)

DEPTH_LEVELS = 20
DEPTH_INTERVAL = "100ms"
# Стакан старше этого считаем протухшим и откатываемся на REST
DEFAULT_STALENESS_SEC = 5.0
# ...если только соединение не рвалось с тех пор, как стакан пришёл. Стримы
# шлют обновление, только когда стакан меняется, и на тонкой паре он может
# стоять десятки секунд. Считать такой стакан протухшим значило ходить за ним
# по REST на каждом проходе скана — два запроса на пару раз в две секунды, —
# хотя стрим жив и сообщил бы о любом изменении. Предел всё же есть: подписку
# на отдельную пару биржа может потерять молча.
QUIET_BOOK_MAX_SEC = 60.0
# Сколько соединение может молчать, прежде чем его стаканам перестать верить.
# Зависшее соединение обнаруживается по таймауту пинга не сразу, а до того
# замёрзший стакан сходил бы и за свежий, и за тихий. 15.09.2026 на LSKUSDT при
# росте цены на 4.7% за две минуты локальный стенд, где стрим Binance то и дело
# зависал, увидел расхождение 1.69%, а прод в ту же секунду — 0.24%. По 30–50
# парам сообщения идут постоянно, и молчание дольше пары секунд — это зависание,
# а не тихий рынок.
STREAM_STALL_SEC = 3.0
# Насколько сообщение может опоздать к нам относительно времени события на
# бирже (поле E). Возраст стакана считается от момента, когда сообщение
# разобрано, и опоздание он не видит: если процесс не успевает разбирать поток
# (по 54 парам это ~3200 сообщений в секунду), стакан секундной давности по
# бирже выглядит только что пришедшим. В первую боевую ночь 16–17.09.2026
# охотник шесть раз увидел спред 0.6–1.6%, которого на биржах уже не было:
# IOC на ZECUSDT ушёл на Binance по 1309, а рынок стоял на 1328.
MAX_BOOK_LAG_SEC = 1.0
# Не чаще этого пишем в лог, что стрим отстаёт
LAG_WARN_EVERY_SEC = 10.0
# Пинг чаще: зависшее соединение закрывается и переподключается за 20 с, а не за 40
PING_INTERVAL_SEC = 10.0
PING_TIMEOUT_SEC = 10.0
# Биржа рвёт соединение с 1008 «Too many requests», если слать SUBSCRIBE
# по одному на символ. Копим и отправляем одним сообщением.
SUBSCRIBE_BATCH_DELAY_SEC = 0.25
# Не больше стримов в одном SUBSCRIBE: у биржи лимит и на размер сообщения,
# и на число входящих сообщений в секунду.
SUBSCRIBE_CHUNK = 50
# Потолок пар на соединение. У фьючерсов Binance до 200 стримов на коннект,
# на пару мы берём два — глубину и лучшие цены. Когда вкладка сканера на бою
# запросила все 400 пар, Binance рвал соединение, а Aster отвечал 414: все
# стримы вшивались прямо в адрес подключения.
MAX_SYMBOLS = 100
# Пару, которую никто не спрашивал столько времени, отписываем. Иначе
# подписки только копятся: одна открытая вкладка навсегда оставляет весь рынок.
IDLE_EVICT_SEC = 300.0
IDLE_CHECK_EVERY_SEC = 30.0
# Паузу переподключения сбрасываем, только если соединение продержалось.
# Биржа, которая принимает подключение и тут же его рвёт, иначе получала бы
# переподключение раз в секунду — так и шёл шторм, который мог стоить бана.
STABLE_AFTER_SEC = 30.0
MAX_RECONNECT_DELAY_SEC = 30.0


def next_reconnect_delay(delay: float, lived_sec: float | None) -> float:
    """Пауза перед следующей попыткой.

    `lived_sec` — сколько прожило оборвавшееся соединение, None — если оно так
    и не установилось. Возвращает паузу, которую выдержать сейчас; следующая
    будет вдвое больше, пока соединение не продержится `STABLE_AFTER_SEC`.
    """
    if lived_sec is not None and lived_sec >= STABLE_AFTER_SEC:
        return 1.0
    return min(delay, MAX_RECONNECT_DELAY_SEC)


Levels = list[tuple[Decimal, Decimal]]
RawLevels = list[list[str]]
Top = tuple[str, str]


class BookSnapshot:
    """Стакан пары из стрима.

    Уровни разбираются в Decimal только когда их спросили. Стрим присылает
    тысячи сообщений в секунду, а читается стакан раз в секунду-другую, и
    разбор каждого сообщения целиком съедал процессор, из-за чего разбор
    потока отставал от биржи.
    """

    __slots__ = ("symbol", "updated_at", "event_ts", "_raw_bids", "_raw_asks",
                 "_top_bid", "_top_ask", "_bids", "_asks")

    def __init__(
        self,
        symbol: str,
        bids: Levels | None = None,
        asks: Levels | None = None,
        updated_at: float | None = None,
        event_ts: float | None = None,
        *,
        raw_bids: RawLevels | None = None,
        raw_asks: RawLevels | None = None,
        top_bid: Top | None = None,
        top_ask: Top | None = None,
    ) -> None:
        self.symbol = symbol
        self.updated_at = time.time() if updated_at is None else updated_at
        # Время события по часам биржи; None — если биржа его не прислала
        self.event_ts = event_ts
        self._raw_bids = raw_bids or []
        self._raw_asks = raw_asks or []
        self._top_bid = top_bid
        self._top_ask = top_ask
        self._bids = bids
        self._asks = asks

    @property
    def age_sec(self) -> float:
        return time.time() - self.updated_at

    @property
    def lag_sec(self) -> float:
        """На сколько сообщение опоздало к нам относительно события на бирже."""
        if self.event_ts is None:
            return 0.0
        return max(0.0, self.updated_at - self.event_ts)

    @property
    def bids(self) -> Levels:
        if self._bids is None:
            self._bids = _merge_top(_levels(self._raw_bids), self._top_bid, reverse=True)
        return self._bids

    @property
    def asks(self) -> Levels:
        if self._asks is None:
            self._asks = _merge_top(_levels(self._raw_asks), self._top_ask, reverse=False)
        return self._asks

    @property
    def best_bid(self) -> Decimal | None:
        if self._bids is None and self._top_bid is not None:
            return Decimal(self._top_bid[0])
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        if self._asks is None and self._top_ask is not None:
            return Decimal(self._top_ask[0])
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
        self._last_watch: dict[str, float] = {}
        self._last_idle_check = 0.0
        self._clock = time.time
        self.connected = False
        # Когда поднялось текущее соединение; None — если его нет
        self.connected_since: float | None = None
        # Когда соединение последний раз хоть что-то прислало
        self.last_message_at = 0.0
        self.last_error: str | None = None
        # Кого звать при обновлении стакана: fn(биржа, символ). Вызов идёт прямо
        # из разбора сообщения, поэтому слушатель должен быть дешёвым.
        self._listeners: list[Callable[[str, str], None]] = []
        # Опоздание последнего сообщения и максимумы по секундам за минуту
        self.lag_sec = 0.0
        self._lag_by_second: dict[int, float] = {}
        self._lag_warned_at = 0.0

    def add_listener(self, fn: Callable[[str, str], None]) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[str, str], None]) -> None:
        with contextlib.suppress(ValueError):
            self._listeners.remove(fn)

    def _notify(self, symbol: str) -> None:
        for fn in list(self._listeners):
            try:
                fn(self.name, symbol)
            except Exception:
                logger.exception("%s: слушатель стакана упал", self.name)

    @property
    def max_lag_sec_1m(self) -> float:
        cutoff = int(time.time()) - 60
        return max((v for k, v in self._lag_by_second.items() if k >= cutoff), default=0.0)

    def _note_lag(self, now: float, lag: float) -> None:
        self.lag_sec = lag
        second = int(now)
        if lag > self._lag_by_second.get(second, -1.0):
            self._lag_by_second[second] = lag
            if len(self._lag_by_second) > 120:
                cutoff = second - 60
                self._lag_by_second = {k: v for k, v in self._lag_by_second.items() if k >= cutoff}
        if lag > MAX_BOOK_LAG_SEC and now - self._lag_warned_at > LAG_WARN_EVERY_SEC:
            self._lag_warned_at = now
            logger.warning(
                "%s: стрим отстаёт от биржи на %.1f с — стаканам не верим", self.name, lag
            )

    # --- управление подпиской ---

    def streams_for(self, symbol: str) -> list[str]:
        low = symbol.lower()
        return [f"{low}@depth{DEPTH_LEVELS}@{DEPTH_INTERVAL}", f"{low}@bookTicker"]

    async def watch(self, symbol: str) -> None:
        """Подписаться на символ; коннект поднимается при первом вызове."""
        symbol = symbol.upper()
        now = self._clock()
        self._last_watch[symbol] = now
        self._evict_idle(now)
        if symbol in self._symbols:
            return
        if len(self._symbols) >= MAX_SYMBOLS:
            self._evict_oldest()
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
        symbols, self._pending = self._pending & self._symbols, set()
        if not symbols or self._ws is None:
            return
        try:
            await self._subscribe(sorted(symbols))
        except Exception as exc:
            # Не смогли досказать подписку — не беда: при переподключении
            # подписка отправляется заново на весь набор символов.
            logger.warning("%s: подписка не отправлена (%s)", self.name, exc)

    async def _subscribe(self, symbols: list[str]) -> None:
        """Подписка пачками: одно огромное сообщение биржа не примет."""
        streams = [s for sym in symbols for s in self.streams_for(sym)]
        for i in range(0, len(streams), SUBSCRIBE_CHUNK):
            if i:
                await asyncio.sleep(SUBSCRIBE_BATCH_DELAY_SEC)
            await self._send({"method": "SUBSCRIBE", "params": streams[i : i + SUBSCRIBE_CHUNK]})

    def _evict_idle(self, now: float) -> None:
        if now - self._last_idle_check < IDLE_CHECK_EVERY_SEC:
            return
        self._last_idle_check = now
        stale = [s for s in self._symbols if now - self._last_watch.get(s, 0.0) > IDLE_EVICT_SEC]
        if stale:
            self._forget(stale)

    def _evict_oldest(self) -> None:
        oldest = min(self._symbols, key=lambda s: self._last_watch.get(s, 0.0))
        self._forget([oldest])

    def _forget(self, symbols: list[str]) -> None:
        for sym in symbols:
            self._symbols.discard(sym)
            self._pending.discard(sym)
            self._books.pop(sym, None)
            self._last_watch.pop(sym, None)
        if self._ws is not None:
            streams = [s for sym in symbols for s in self.streams_for(sym)]
            asyncio.create_task(self._unsubscribe(streams))

    async def _unsubscribe(self, streams: list[str]) -> None:
        try:
            for i in range(0, len(streams), SUBSCRIBE_CHUNK):
                await self._send(
                    {"method": "UNSUBSCRIBE", "params": streams[i : i + SUBSCRIBE_CHUNK]}
                )
        except Exception as exc:
            logger.warning("%s: отписка не отправлена (%s)", self.name, exc)

    def book(self, symbol: str) -> BookSnapshot | None:
        """Свежий стакан или None, если его нет либо он протух."""
        snapshot = self._books.get(symbol.upper())
        if snapshot is None:
            return None
        # Сообщение пришло с опозданием, или весь поток сейчас разбирается с
        # опозданием — цена в стакане уже не та, что на бирже.
        if snapshot.lag_sec > MAX_BOOK_LAG_SEC or self.lag_sec > MAX_BOOK_LAG_SEC:
            return None
        age = snapshot.age_sec
        if age <= STREAM_STALL_SEC:
            return snapshot
        # Стакан старше пары секунд — верим ему, только если соединение живо
        # прямо сейчас, то есть что-то присылает. Иначе это может быть не тихий
        # рынок, а зависшее соединение.
        if not self.connected or time.time() - self.last_message_at > STREAM_STALL_SEC:
            return None
        if age <= self.staleness_sec:
            return snapshot
        # Тихий рынок: стакан старый, но соединение живо с момента его прихода,
        # значит изменений просто не было.
        quiet = (
            self.connected_since is not None
            and snapshot.updated_at >= self.connected_since
            and age <= QUIET_BOOK_MAX_SEC
        )
        return snapshot if quiet else None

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
        self.connected_since = None

    # --- транспорт ---

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._ws is None:
            return
        self._msg_id += 1
        await self._ws.send(json.dumps({**payload, "id": self._msg_id}))

    def _url(self) -> str:
        # Голый адрес без списка стримов: подписка уходит сообщениями после
        # подключения. Раньше все стримы вшивались в адрес, и на 400 парах
        # Aster отказывал в подключении с 414 URI Too Long.
        return self.ws_url

    async def _run(self) -> None:
        delay = 1.0
        while True:
            started: float | None = None
            try:
                async with websockets.connect(
                    self._url(),
                    open_timeout=15,
                    ping_interval=PING_INTERVAL_SEC,
                    ping_timeout=PING_TIMEOUT_SEC,
                ) as ws:
                    self._ws = ws
                    self.connected = True
                    self.last_error = None
                    started = self._clock()
                    # Стаканы, пришедшие до этого соединения, тихими не считаются:
                    # пока его не было, изменения могли пройти мимо.
                    self.connected_since = time.time()
                    self.last_message_at = self.connected_since
                    await self._subscribe(sorted(self._symbols))
                    logger.info("%s: стрим подключён, пар %d", self.name, len(self._symbols))
                    async for raw in ws:
                        self._handle(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
            finally:
                self._ws = None
                self.connected = False
                self.connected_since = None

            lived = None if started is None else self._clock() - started
            wait = next_reconnect_delay(delay, lived)
            logger.warning(
                "%s: стрим отвалился (%s), переподключение через %.0fс",
                self.name, self.last_error or "соединение закрыто", wait,
            )
            await asyncio.sleep(wait)
            delay = min(wait * 2, MAX_RECONNECT_DELAY_SEC)

    def _handle(self, raw: str | bytes) -> None:
        # Любое сообщение — признак живого соединения, даже служебное
        now = time.time()
        self.last_message_at = now
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return

        data = msg.get("data", msg)
        event = data.get("e")
        symbol = data.get("s")
        if not symbol:
            return
        event_ts = data.get("E")
        event_ts = event_ts / 1000 if isinstance(event_ts, (int, float)) else None
        if event_ts is not None:
            self._note_lag(now, max(0.0, now - event_ts))

        if event == "depthUpdate":
            # Частичный стрим глубины — это снимок верхних уровней, а не дифф.
            # Верхушку из bookTicker он заменяет: снимок не старше её.
            self._books[symbol] = BookSnapshot(
                symbol, updated_at=now, event_ts=event_ts,
                raw_bids=data.get("b"), raw_asks=data.get("a"),
            )
        elif event == "bookTicker":
            # Лучшие цены приходят чаще глубины — ставим новую верхушку поверх
            # известной глубины, не разбирая её сейчас.
            previous = self._books.get(symbol)
            self._books[symbol] = BookSnapshot(
                symbol, updated_at=now, event_ts=event_ts,
                raw_bids=previous._raw_bids if previous else None,
                raw_asks=previous._raw_asks if previous else None,
                top_bid=(data["b"], data["B"]),
                top_ask=(data["a"], data["A"]),
            )
        else:
            return
        if self._listeners:
            self._notify(symbol)


def _levels(raw: Any) -> list[tuple[Decimal, Decimal]]:
    if not raw:
        return []
    return [(Decimal(p), Decimal(q)) for p, q in raw]


def _merge_top(levels: Levels, top: Top | None, reverse: bool) -> Levels:
    """Ставит свежую лучшую цену поверх известной глубины.

    bookTicker обгоняет стрим глубины, поэтому уровни хуже новой верхушки
    остаются как есть, а всё, что оказалось по ту сторону, отбрасывается.
    """
    if top is None:
        return levels
    price, qty = Decimal(top[0]), Decimal(top[1])
    keep = [(p, q) for p, q in levels if (p < price if reverse else p > price)]
    return [(price, qty), *keep]
