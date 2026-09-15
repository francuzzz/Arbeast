"""Живой стакан: потолок подписок, вытеснение и пауза переподключения."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from app.exchanges import stream as stream_mod
from app.exchanges.stream import (
    MAX_SYMBOLS,
    STABLE_AFTER_SEC,
    SUBSCRIBE_CHUNK,
    MarketStream,
    next_reconnect_delay,
)


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        import json

        self.sent.append(json.loads(raw))


def idle_stream(clock: list[float]) -> MarketStream:
    """Стрим без сети: задача «подключения» просто спит."""
    s = MarketStream("binance", "wss://example.invalid/stream")
    s._clock = lambda: clock[0]
    s._task = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
    return s


def test_reconnect_delay_is_not_reset_by_a_connection_that_drops_at_once():
    """Биржа приняла подключение и тут же порвала — это не повод ждать секунду.

    Именно так шёл шторм: Binance рвал соединение со 400 подписками, пауза
    сбрасывалась на 1 с при каждом подключении, и переподключения шли раз в
    секунду.
    """
    assert next_reconnect_delay(8.0, lived_sec=0.5) == 8.0
    assert next_reconnect_delay(8.0, lived_sec=None) == 8.0
    assert next_reconnect_delay(8.0, lived_sec=STABLE_AFTER_SEC + 1) == 1.0


def test_connection_url_carries_no_stream_list():
    """Все стримы в адресе подключения — это 414 URI Too Long у Aster."""
    s = MarketStream("aster", "wss://example.invalid/stream")
    s._symbols = {f"SYM{i}USDT" for i in range(400)}
    assert s._url() == "wss://example.invalid/stream"


async def test_subscription_count_is_capped_and_oldest_is_evicted():
    clock = [1000.0]
    s = idle_stream(clock)
    try:
        for i in range(MAX_SYMBOLS + 5):
            clock[0] += 1
            await s.watch(f"SYM{i}USDT")

        assert len(s._symbols) == MAX_SYMBOLS
        assert "SYM0USDT" not in s._symbols, "вытесняется давно не спрашиваемая пара"
        assert f"SYM{MAX_SYMBOLS + 4}USDT" in s._symbols
    finally:
        # close() гасит и задачу подключения, и досылку подписки
        await s.close()


async def test_recently_watched_pair_survives_eviction():
    clock = [1000.0]
    s = idle_stream(clock)
    try:
        for i in range(MAX_SYMBOLS):
            clock[0] += 1
            await s.watch(f"SYM{i}USDT")
        clock[0] += 1
        await s.watch("SYM0USDT")              # старейшую снова спросили
        clock[0] += 1
        await s.watch("NEWUSDT")

        assert "SYM0USDT" in s._symbols
        assert "SYM1USDT" not in s._symbols
    finally:
        # close() гасит и задачу подключения, и досылку подписки
        await s.close()


async def test_idle_pairs_are_unsubscribed():
    """Одна открытая вкладка не должна навсегда оставлять весь рынок в подписке."""
    clock = [1000.0]
    s = idle_stream(clock)
    ws = FakeWs()
    s._ws = ws
    try:
        await s.watch("OLDUSDT")
        clock[0] += stream_mod.IDLE_EVICT_SEC + stream_mod.IDLE_CHECK_EVERY_SEC + 1
        await s.watch("BTCUSDT")
        await asyncio.sleep(0)                  # даём уйти отписке

        assert "OLDUSDT" not in s._symbols
        unsub = [m for m in ws.sent if m["method"] == "UNSUBSCRIBE"]
        assert unsub and all("oldusdt" in p for p in unsub[0]["params"])
    finally:
        # close() гасит и задачу подключения, и досылку подписки
        await s.close()


async def test_subscription_is_sent_in_chunks():
    s = MarketStream("binance", "wss://example.invalid/stream")
    ws = FakeWs()
    s._ws = ws
    symbols = [f"SYM{i}USDT" for i in range(60)]   # 120 стримов

    await s._subscribe(symbols)

    sizes = [len(m["params"]) for m in ws.sent]
    assert all(size <= SUBSCRIBE_CHUNK for size in sizes)
    assert sum(sizes) == 120


def _book(age: float) -> "BookSnapshot":
    from app.exchanges.stream import BookSnapshot

    return BookSnapshot("LSKUSDT", [(Decimal("1"), Decimal("5"))], [(Decimal("1.01"), Decimal("5"))],
                        updated_at=time.time() - age)


def test_quiet_book_on_a_live_connection_is_still_good():
    """Тонкая пара стоит десятки секунд — это не повод идти за стаканом по REST."""
    s = MarketStream("aster", "wss://example.invalid/stream")
    s.connected, s.connected_since = True, time.time() - 120
    s.last_message_at = time.time()          # по другим парам сообщения идут
    s._books["LSKUSDT"] = _book(age=30)

    assert s.book("LSKUSDT") is not None


def test_old_book_is_dropped_when_the_connection_broke_since():
    """Пока соединения не было, изменения могли пройти мимо."""
    s = MarketStream("aster", "wss://example.invalid/stream")
    s.connected, s.connected_since = True, time.time() - 10
    s._books["LSKUSDT"] = _book(age=30)
    assert s.book("LSKUSDT") is None

    s.connected, s.connected_since = False, None
    s._books["LSKUSDT"] = _book(age=6)
    assert s.book("LSKUSDT") is None


def test_quiet_book_has_a_ceiling():
    """Подписку на отдельную пару биржа может потерять молча."""
    from app.exchanges.stream import QUIET_BOOK_MAX_SEC

    s = MarketStream("aster", "wss://example.invalid/stream")
    s.connected, s.connected_since = True, time.time() - 1000
    s.last_message_at = time.time()
    s._books["LSKUSDT"] = _book(age=QUIET_BOOK_MAX_SEC + 5)

    assert s.book("LSKUSDT") is None


def test_stalled_connection_is_not_a_quiet_market():
    """Соединение висит, а пинг ещё не истёк: замёрзший стакан — не тихий рынок.

    На LSKUSDT при резком росте цены так получилось ложное расхождение 1.69%.
    """
    from app.exchanges.stream import STREAM_STALL_SEC

    s = MarketStream("binance", "wss://example.invalid/stream")
    s.connected, s.connected_since = True, time.time() - 120
    s.last_message_at = time.time() - (STREAM_STALL_SEC + 5)    # соединение молчит

    s._books["LSKUSDT"] = _book(age=4)          # моложе порога свежести в 5 с
    assert s.book("LSKUSDT") is None, "замёрзший стакан не должен сходить за свежий"
    s._books["LSKUSDT"] = _book(age=30)
    assert s.book("LSKUSDT") is None, "и за тихий тоже"

    s._books["LSKUSDT"] = _book(age=1)          # только что пришёл — ему верим
    assert s.book("LSKUSDT") is not None


def test_any_message_marks_the_connection_alive():
    s = MarketStream("binance", "wss://example.invalid/stream")
    s.last_message_at = 0.0
    s._handle('{"result": null, "id": 1}')     # служебный ответ на подписку
    assert time.time() - s.last_message_at < 1
