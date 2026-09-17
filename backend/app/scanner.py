"""Сканер спредов по всем парам, торгуемым на обеих биржах.

Спред зависит от объёма: на верхушке стакана он один, а на реальном размере
позиции заметно другой — VWAP съедает глубину. Поэтому сканер считает спред
не «по лучшей цене», а на заданном номинале, том самом, которым собираются
заходить. Иначе список кандидатов вводит в заблуждение.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from decimal import Decimal

from .exchanges import get_adapter, get_stream
from .spread import NoLiveBook, SpreadSide, quote_spread, require_live_books

logger = logging.getLogger(__name__)

ZERO = Decimal(0)
# Сколько пар считаем одновременно. На прогретых стримах расчёт почти бесплатен,
# но при откате на REST это 4 запроса к биржам на пару — тогда важно не частить.
SCAN_CONCURRENCY = 6
PRICE_TTL_SEC = 60.0
SYMBOLS_TTL_SEC = 600.0
# Цены одного и того же контракта на двух биржах так далеко не расходятся.
# Если расходятся — под одним тикером разные контракты (другой множитель,
# другой токен), и «спред» — это арифметическая ошибка, а не возможность:
# у MEMEUSDT он выходил 8110%.
MAX_PRICE_GAP_PCT = Decimal(5)


@dataclass(frozen=True)
class ReferenceQuote:
    """Третья площадка для сравнения — без участия в расчёте спреда пары.

    Нужна, чтобы видеть фандинг и цену на площадке, которая в паре не
    участвует, — в том числе на такой, где торговать нельзя вовсе.
    """

    exchange: str
    mark_price: Decimal
    funding_24h_pct: Decimal
    funding_rate_pct: Decimal
    funding_interval_hours: int
    # Отклонение цены справочной площадки от длинной ноги пары
    price_diff_pct: Decimal


@dataclass(frozen=True)
class ScanRow:
    symbol: str
    direction: str
    long_exchange: str
    short_exchange: str
    qty: Decimal
    notional: Decimal
    gross_pct: Decimal
    fee_pct: Decimal
    net_pct: Decimal
    # Обратный переход через спред при закрытии — вход по исполнимым ценам его
    # не учитывает, а платить придётся
    exit_cost_pct: Decimal
    round_net_pct: Decimal
    # Спред в обратную сторону прямо сейчас — то, что дало бы немедленное
    # закрытие позиции, открытой в `direction`. Нужен, чтобы считать круг по
    # уже открытой (в том числе бумажной) позиции, не спрашивая биржи заново.
    reverse_pct: Decimal
    funding_24h_pct: Decimal
    fillable_qty: Decimal
    source: str
    book_age_ms: int
    book_lag_ms: int = 0
    # Время последнего события в стаканах пары по часам биржи
    book_event_ts: float | None = None
    reference: ReferenceQuote | None = None

    @property
    def is_fillable(self) -> bool:
        return self.fillable_qty >= self.qty

    @property
    def price_mismatch(self) -> bool:
        """Разные контракты под одним тикером — входить нельзя ни при каком спреде."""
        return abs(self.gross_pct) > MAX_PRICE_GAP_PCT or abs(self.reverse_pct) > MAX_PRICE_GAP_PCT


_symbols_cache: dict[tuple[str, str], tuple[float, list[str]]] = {}
_price_cache: dict[tuple[str, str], tuple[float, Decimal]] = {}


async def shared_symbols(exchange_a: str, exchange_b: str) -> list[str]:
    """Инструменты, которые торгуются на обеих биржах."""
    key = (exchange_a, exchange_b)
    hit = _symbols_cache.get(key)
    now = time.time()
    if hit and now - hit[0] < SYMBOLS_TTL_SEC:
        return hit[1]

    a, b = await asyncio.gather(
        get_adapter(exchange_a).load_markets(), get_adapter(exchange_b).load_markets()
    )
    shared = sorted(set(a) & set(b))
    _symbols_cache[key] = (now, shared)
    return shared


async def _reference_price(exchange: str, symbol: str, allow_rest: bool = True) -> Decimal:
    """Цена для пересчёта номинала в количество.

    Берётся из стрима, если он прогрет, иначе разово по REST — точность здесь
    не важна, нужен лишь порядок величины для расчёта объёма.
    """
    stream = get_stream(exchange)
    book = stream.book(symbol) if stream is not None else None
    if book is not None and book.best_bid and book.best_ask:
        return (book.best_bid + book.best_ask) / 2
    if not allow_rest:
        raise NoLiveBook(exchange, f"{symbol}: стакана из стрима ещё нет")

    key = (exchange, symbol)
    hit = _price_cache.get(key)
    now = time.time()
    if hit and now - hit[0] < PRICE_TTL_SEC:
        return hit[1]

    price = (await get_adapter(exchange).ticker(symbol)).price
    _price_cache[key] = (now, price)
    return price


async def _reference(exchange: str, symbol: str, long_price: Decimal) -> ReferenceQuote | None:
    """Данные справочной площадки. None, если инструмента там нет."""
    adapter = get_adapter(exchange)
    try:
        await adapter.market(symbol)
        funding = await adapter.funding(symbol)
    except Exception:
        # Инструмент есть не везде — это норма, а не ошибка скана
        return None

    mark = funding.mark_price
    diff = (mark - long_price) / long_price * Decimal(100) if long_price else ZERO
    return ReferenceQuote(
        exchange=exchange,
        mark_price=mark,
        funding_24h_pct=funding.rate_24h * Decimal(100),
        funding_rate_pct=funding.rate * Decimal(100),
        funding_interval_hours=funding.interval_hours,
        price_diff_pct=diff,
    )


async def _scan_one(
    symbol: str,
    exchange_a: str,
    exchange_b: str,
    notional: Decimal,
    reference: str | None = None,
    allow_rest: bool = True,
) -> ScanRow | None:
    if not allow_rest:
        await require_live_books(symbol, (exchange_a, exchange_b))
    adapter = get_adapter(exchange_a)
    market = await adapter.market(symbol)
    price = await _reference_price(exchange_a, symbol, allow_rest)
    if price <= 0:
        return None

    qty = market.round_qty(notional / price)
    if qty < market.min_qty:
        qty = market.min_qty
    if qty * price < market.min_notional:
        # Номинал ниже минимального ордера биржи — заходить всё равно нельзя.
        return None

    quote = await quote_spread(symbol, exchange_a, exchange_b, qty, allow_rest=allow_rest)
    side: SpreadSide = quote.best
    # Закрытие — это те же сделки, что вход в противоположную сторону:
    # длинную ногу продаём, короткую выкупаем.
    reverse: SpreadSide = next(s for s in quote.sides if s.direction != side.direction)

    ref = None
    if reference and reference not in (exchange_a, exchange_b):
        ref = await _reference(reference, symbol, side.buy_price)

    return ScanRow(
        symbol=symbol,
        direction=side.direction,
        long_exchange=side.long_exchange,
        short_exchange=side.short_exchange,
        qty=qty,
        notional=qty * price,
        gross_pct=side.spread_pct,
        fee_pct=side.fee_pct,
        net_pct=side.net_spread_pct,
        exit_cost_pct=side.exit_cost_pct,
        round_net_pct=side.round_net_pct,
        reverse_pct=reverse.spread_pct,
        funding_24h_pct=side.funding_24h_pct,
        fillable_qty=side.fillable_qty,
        source=quote.a.source if quote.a.source == quote.b.source else "mixed",
        book_age_ms=max(quote.a.book_age_ms, quote.b.book_age_ms),
        book_lag_ms=max(quote.a.book_lag_ms, quote.b.book_lag_ms),
        book_event_ts=max(
            (t for t in (quote.a.book_event_ts, quote.b.book_event_ts) if t is not None),
            default=None,
        ),
        reference=ref,
    )


async def scan(
    exchange_a: str = "binance",
    exchange_b: str = "aster",
    notional: Decimal = Decimal("100"),
    symbols: list[str] | None = None,
    reference: str | None = None,
    allow_rest: bool = True,
) -> list[ScanRow]:
    """Спреды по всем общим парам на заданном номинале, лучшие сверху.

    `reference` — третья площадка для сравнения фандинга. В расчёт спреда она
    не входит: её данные идут отдельной колонкой.
    """
    if symbols:
        targets = symbols
    else:
        # Без явного списка — выборка по умолчанию, а не весь рынок. На боевой
        # сети общих пар около 400, и полный обход довёл Aster до 429. Это
        # касается и алертов: они зовут скан без списка.
        from .universe import select

        targets = (await select(exchange_a, exchange_b)).symbols
    limiter = asyncio.Semaphore(SCAN_CONCURRENCY)

    async def one(sym: str) -> ScanRow | None:
        async with limiter:
            try:
                return await _scan_one(sym, exchange_a, exchange_b, notional, reference, allow_rest)
            except NoLiveBook:
                # Пара только что попала в выборку, стакан придёт из стрима следом
                return None
            except Exception as exc:
                # Одна нерабочая пара не должна ронять весь список: сканер
                # обходит полтора десятка инструментов, и любой из них может
                # временно отвалиться (делистинг, обрыв стрима, пустой стакан).
                logger.warning("скан %s пропущен: %s", sym, exc)
                return None

    rows = await asyncio.gather(*(one(s) for s in targets))
    return sorted(
        # Сортируем по метрике круга: она честнее нетто, потому что учитывает
        # ещё и обратный переход через спред. Разные контракты — в самый низ:
        # их «круг» в тысячи процентов иначе стоял бы первым.
        (r for r in rows if r is not None),
        key=lambda r: (not r.price_mismatch, r.round_net_pct),
        reverse=True,
    )
