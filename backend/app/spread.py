"""Расчёт межбиржевого спреда между перпами.

Главная мысль: сравнивать надо не «последние цены», а те, по которым реально
исполнится заданный объём. Позиция всегда парная — покупаем на одной бирже,
продаём на другой, поэтому спред считается от исполнимых цен обеих ног.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from . import history
from .exchanges import (
    ExchangeAdapter,
    ExchangeError,
    Fees,
    Funding,
    Market,
    OrderBook,
    get_adapter,
    get_stream,
)

Direction = Literal["A_LONG_B_SHORT", "B_LONG_A_SHORT"]

ZERO = Decimal(0)


def vwap(levels: list[tuple[Decimal, Decimal]], qty: Decimal) -> tuple[Decimal, Decimal]:
    """Средняя цена набора qty по уровням стакана.

    Возвращает (средняя цена, набранный объём). Если стакана не хватило,
    набранный объём будет меньше запрошенного — это и есть сигнал,
    что заявку надо дробить.
    """
    if qty <= 0 or not levels:
        return ZERO, ZERO
    spent = ZERO
    taken = ZERO
    for price, size in levels:
        if taken >= qty:
            break
        chunk = min(size, qty - taken)
        spent += price * chunk
        taken += chunk
    if taken == 0:
        return ZERO, ZERO
    return spent / taken, taken


@dataclass(frozen=True)
class LegQuote:
    exchange: str
    last: Decimal
    book: OrderBook
    funding: Funding
    market: Market
    fees: Fees
    source: str = "rest"       # откуда стакан: ws или rest
    book_age_ms: int = 0       # возраст данных на момент расчёта
    book_lag_ms: int = 0       # на сколько стакан опоздал к нам от события на бирже
    book_event_ts: float | None = None  # время события стакана по часам биржи

    def buy_price(self, qty: Decimal) -> tuple[Decimal, Decimal]:
        """Во сколько обойдётся покупка qty (идём по аскам)."""
        return vwap(self.book.asks, qty)

    def sell_price(self, qty: Decimal) -> tuple[Decimal, Decimal]:
        """Сколько выручим за продажу qty (идём по бидам)."""
        return vwap(self.book.bids, qty)


@dataclass(frozen=True)
class SpreadSide:
    """Одно из двух направлений входа в спред."""

    direction: Direction
    long_exchange: str
    short_exchange: str
    buy_price: Decimal
    sell_price: Decimal
    fillable_qty: Decimal
    spread_pct: Decimal
    funding_24h_pct: Decimal
    fee_pct: Decimal          # тейкерская комиссия за полный круг: вход + выход, обе ноги
    # Во что обойдётся обратный переход через спред на выходе
    exit_cost_pct: Decimal
    fees_estimated: bool

    @property
    def net_spread_pct(self) -> Decimal:
        """Спред за вычетом комиссий круга."""
        return self.spread_pct - self.fee_pct

    @property
    def round_net_pct(self) -> Decimal:
        """Что останется за круг, если спред сойдётся полностью.

        Спред входа считается по исполнимым ценам, поэтому переход через стакан
        **на входе** в нём уже учтён. Выход — нет: закрываться придётся снова
        через спред, только в обратную сторону, и это стоит примерно полусуммы
        внутренних спредов обеих бирж.

        Разница не косметическая. На тестнете Binance внутренний спред доходит
        до полупроцента, и вход «с преимуществом 0.2 %» оказывался убыточным по
        построению: выйти стоило 0.35 %. Именно `net_spread_pct` показывал те
        0.2 % и выглядел приглашением зайти.
        """
        return self.spread_pct - self.fee_pct - self.exit_cost_pct

    @property
    def is_open_profitable(self) -> bool:
        return self.round_net_pct > 0


@dataclass(frozen=True)
class SpreadQuote:
    symbol: str
    qty: Decimal
    a: LegQuote
    b: LegQuote
    mid_spread_pct: Decimal
    sides: list[SpreadSide]

    @property
    def best(self) -> SpreadSide:
        return max(self.sides, key=lambda s: s.spread_pct)


def _pct(numerator: Decimal, denominator: Decimal) -> Decimal:
    if denominator == 0:
        return ZERO
    return numerator / denominator * Decimal(100)


def _side(
    direction: Direction, long_leg: LegQuote, short_leg: LegQuote, qty: Decimal
) -> SpreadSide:
    buy, buy_filled = long_leg.buy_price(qty)
    sell, sell_filled = short_leg.sell_price(qty)
    # Цены обратного прохода: длинную ногу продадим по биду её биржи, короткую
    # выкупим по аску своей. Разница с ценами входа — это внутренние спреды
    # обеих площадок; при полном схождении пары платить придётся их половину.
    long_exit, _ = long_leg.sell_price(qty)
    short_exit, _ = short_leg.buy_price(qty)
    exit_cost = _pct((buy - long_exit) + (short_exit - sell), buy) / Decimal(2)
    # Держим long_leg и шортим short_leg: по длинной ноге фандинг платим, по короткой получаем.
    funding_24h = short_leg.funding.rate_24h - long_leg.funding.rate_24h
    # Круг — четыре тейкерские сделки: открыть обе ноги и закрыть обе.
    fee = (long_leg.fees.taker + short_leg.fees.taker) * Decimal(2) * Decimal(100)
    return SpreadSide(
        direction=direction,
        long_exchange=long_leg.exchange,
        short_exchange=short_leg.exchange,
        buy_price=buy,
        sell_price=sell,
        fillable_qty=min(buy_filled, sell_filled),
        spread_pct=_pct(sell - buy, buy),
        funding_24h_pct=funding_24h * Decimal(100),
        fee_pct=fee,
        exit_cost_pct=exit_cost,
        fees_estimated=long_leg.fees.estimated or short_leg.fees.estimated,
    )


# Ставка фандинга меняется раз в несколько часов, а спред опрашивается
# десятки раз в секунду — держим её кэш, чтобы поллинг не ходил в сеть.
#
# Минута, а не пять секунд: запрос фандинга идёт на каждую пару отдельно, и
# при пяти секундах охотник и вкладка сканера по 45 парам слали Aster около
# 540 таких запросов в минуту — после этого Aster ответил 429. Цена в фандинге
# нужна только как запасная, если стакана нет; её свежесть здесь не важна.
FUNDING_TTL_SEC = 60.0
_funding_cache: dict[tuple[str, str], tuple[float, Funding]] = {}


async def cached_funding(adapter: ExchangeAdapter, symbol: str) -> Funding:
    key = (adapter.name, symbol)
    now = time.time()
    hit = _funding_cache.get(key)
    if hit and now - hit[0] < FUNDING_TTL_SEC:
        return hit[1]
    funding = await _bulk_funding(adapter, symbol)
    if funding is None:
        funding = await adapter.funding(symbol)
    _funding_cache[key] = (now, funding)
    return funding


async def _bulk_funding(adapter: ExchangeAdapter, symbol: str) -> Funding | None:
    """Фандинг из массового premiumIndex, который отбор пар и так берёт раз в минуту.

    Запрос фандинга по каждой паре отдельно был основным расходом REST: около 70
    запросов в минуту на биржу при выборке в 30–50 пар. Из массового ответа он
    бесплатен и не растёт с числом пар. None — данных по паре там нет.
    """
    from .universe import market_data

    try:
        item = (await market_data(adapter.name)).get(symbol)
    except ExchangeError:
        return None
    if not item or item.get("lastFundingRate") in (None, ""):
        return None
    interval = await adapter.funding_interval(symbol)
    return Funding(
        symbol=symbol,
        rate=Decimal(str(item.get("lastFundingRate") or "0")),
        interval_hours=interval,
        next_funding_time=int(item.get("nextFundingTime") or 0),
        mark_price=Decimal(str(item.get("markPrice") or "0")),
        index_price=Decimal(str(item.get("indexPrice") or "0")),
    )


class NoLiveBook(ExchangeError):
    """Стакана из стрима по паре ещё нет, а откат на REST запрещён.

    Широкий отбор меняет хвост выборки на ходу. Если за стаканом новой пары
    ходить по REST, пока стрим не прислал её первый снимок, каждая смена выборки
    стоила бы по четыре запроса на пару. Такая пара просто пропускается: через
    проход-другой стакан придёт из стрима.
    """


async def require_live_books(symbol: str, exchanges: tuple[str, ...]) -> None:
    """Подписывает пару на стримы всех бирж сразу и проверяет, что стаканы есть.

    Подписка — на обе ноги до проверки: иначе нога, упавшая первой, не дала бы
    подписаться второй, и пара не дождалась бы стакана никогда.
    """
    missing = []
    for name in exchanges:
        stream = get_stream(name)
        if stream is not None:
            await stream.watch(symbol)
        if stream is None or stream.book(symbol) is None:
            missing.append(name)
    if missing:
        raise NoLiveBook("spread", f"{symbol}: стакана из стрима ещё нет ({', '.join(missing)})")


async def _leg(
    adapter: ExchangeAdapter,
    symbol: str,
    depth: int,
    allow_rest: bool = True,
    max_age_ms: int | None = None,
) -> LegQuote:
    market, funding, fees = await asyncio.gather(
        adapter.market(symbol),
        cached_funding(adapter, symbol),
        adapter.fees(symbol),
    )

    stream = get_stream(adapter.name)
    snapshot = None
    if stream is not None:
        await stream.watch(symbol)
        snapshot = stream.book(symbol)
        # Тихий стакан стрим отдаёт как есть, хоть ему минута. Для решения
        # «входить» этого мало: 20.09.2026 триггер на BTWUSDT сработал по
        # цене Aster полуторасекундной давности, ask уже ушёл, и лишняя нога
        # на Binance стоила откупа. С `max_age_ms` такая нога берётся по REST.
        if snapshot is not None and max_age_ms is not None and snapshot.age_sec * 1000 > max_age_ms:
            snapshot = None

    if snapshot is not None:
        # Стакан из стрима: сетевых запросов на этом пути нет вовсе.
        book = OrderBook(symbol=symbol, bids=snapshot.bids, asks=snapshot.asks)
        source, age_ms = "ws", int(snapshot.age_sec * 1000)
        lag_ms = int(snapshot.lag_sec * 1000)
        event_ts = snapshot.event_ts
        best_bid, best_ask = book.best_bid, book.best_ask
        last = (best_bid + best_ask) / 2 if best_bid and best_ask else funding.mark_price
    else:
        if not allow_rest:
            raise NoLiveBook(adapter.name, f"{symbol}: стакан из стрима устарел")
        # Стрим ещё не прогрелся или отвалился — откатываемся на REST.
        ticker, book = await asyncio.gather(
            adapter.ticker(symbol), adapter.order_book(symbol, depth)
        )
        source, age_ms, lag_ms, last = "rest", 0, 0, ticker.price
        event_ts = None

    return LegQuote(
        exchange=adapter.name,
        last=last,
        book=book,
        funding=funding,
        market=market,
        fees=fees,
        source=source,
        book_age_ms=age_ms,
        book_lag_ms=lag_ms,
        book_event_ts=event_ts,
    )


async def quote_spread(
    symbol: str,
    exchange_a: str = "binance",
    exchange_b: str = "aster",
    qty: Decimal | None = None,
    depth: int = 20,
    allow_rest: bool = True,
    max_age_ms: int | None = None,
) -> SpreadQuote:
    """Снимок спреда по паре бирж для конкретного объёма.

    `allow_rest=False` — только по стримам: пара без живого стакана бросает
    NoLiveBook, а не идёт за ним по REST.

    `max_age_ms` — стакан из стрима старше этого берётся заново по REST.
    """
    a_adapter = get_adapter(exchange_a)
    b_adapter = get_adapter(exchange_b)
    if not allow_rest:
        await require_live_books(symbol, (exchange_a, exchange_b))
    a, b = await asyncio.gather(
        _leg(a_adapter, symbol, depth, allow_rest, max_age_ms),
        _leg(b_adapter, symbol, depth, allow_rest, max_age_ms),
    )

    if qty is None:
        # объём по умолчанию — минимально допустимый на обеих биржах
        qty = max(a.market.min_qty, b.market.min_qty)

    result = SpreadQuote(
        symbol=symbol,
        qty=qty,
        a=a,
        b=b,
        mid_spread_pct=_pct(a.last - b.last, b.last),
        sides=[
            _side("A_LONG_B_SHORT", a, b, qty),
            _side("B_LONG_A_SHORT", b, a, qty),
        ],
    )
    # История графика набирается побочным эффектом обычных запросов спреда:
    # терминал, сканер и охотник и так спрашивают его по своим парам.
    history.record(result)
    return result
