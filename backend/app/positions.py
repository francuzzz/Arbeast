"""Сводная позиция по спреду: обе ноги, ценовой PNL, фандинг и его прогноз.

Главный вопрос по открытой позиции — «держать или закрывать». Поэтому здесь
считается не только текущее состояние, но и результат немедленного закрытия
по реальному стакану с учётом комиссий, а также сколько часов фандинга нужно,
чтобы этот результат вытянуть в плюс.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal

from .exchanges import ExchangeAdapter, ExchangeError, Funding, Income, Position, get_adapter
from .spread import LegQuote, cached_funding, quote_spread

ZERO = Decimal(0)
DAY_MS = 24 * 60 * 60 * 1000


def _dec(raw: dict, key: str) -> Decimal | None:
    """Аккуратный разбор числа из сырого ответа биржи: поля есть не у всех."""
    value = raw.get(key)
    if value in (None, "", "0", 0):
        # Ноль в liquidationPrice у Binance означает «ликвидации нет»,
        # а не «ликвидация по нулю» — поэтому ноль тоже считаем отсутствием.
        return None
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return parsed or None


@dataclass(frozen=True)
class LegPosition:
    exchange: str
    position: Position | None
    funding: Funding
    funding_paid: Decimal      # уже начисленный фандинг за период (может быть отрицательным)

    @property
    def qty(self) -> Decimal:
        return self.position.qty if self.position else ZERO

    @property
    def entry_price(self) -> Decimal:
        return self.position.entry_price if self.position else ZERO

    @property
    def mark_price(self) -> Decimal:
        return self.position.mark_price if self.position else ZERO

    @property
    def notional(self) -> Decimal:
        if not self.position:
            return ZERO
        return abs(self.position.qty) * self.position.mark_price

    @property
    def unrealized_pnl(self) -> Decimal:
        return self.position.unrealized_pnl if self.position else ZERO

    # --- поля из сырого ответа биржи: набор отличается, поэтому всё опционально ---

    @property
    def liquidation_price(self) -> Decimal | None:
        return _dec(self.position.raw, "liquidationPrice") if self.position else None

    @property
    def liquidation_distance_pct(self) -> Decimal | None:
        """На сколько процентов цена должна уйти до ликвидации этой ноги."""
        liq = self.liquidation_price
        if liq is None or not self.mark_price:
            return None
        return abs(self.mark_price - liq) / self.mark_price * Decimal(100)

    @property
    def break_even_price(self) -> Decimal | None:
        """Цена безубытка с учётом уже уплаченных комиссий (отдаёт Binance)."""
        return _dec(self.position.raw, "breakEvenPrice") if self.position else None

    @property
    def margin_type(self) -> str | None:
        """«cross» или «isolated»; None — биржа не сообщает."""
        return self.position.margin_mode if self.position else None

    @property
    def update_time(self) -> int:
        if not self.position:
            return 0
        try:
            return int(self.position.raw.get("updateTime", 0) or 0)
        except (TypeError, ValueError):
            return 0

    # --- фандинг ---

    @property
    def funding_next(self) -> Decimal:
        """Сколько начислят в ближайшую выплату: длинная позиция платит, короткая получает."""
        if not self.position or self.position.qty == 0:
            return ZERO
        sign = Decimal(-1) if self.position.qty > 0 else Decimal(1)
        return sign * self.funding.rate * self.notional

    @property
    def funding_24h(self) -> Decimal:
        if not self.position or self.position.qty == 0:
            return ZERO
        sign = Decimal(-1) if self.position.qty > 0 else Decimal(1)
        return sign * self.funding.rate_24h * self.notional


@dataclass(frozen=True)
class CloseEstimate:
    """Что получится, если закрыть позицию прямо сейчас по стакану.

    Считается по исполнимым ценам на нужный объём, а не по последней цене:
    длинная нога продаётся по бидам, короткая выкупается по аскам.
    """

    qty: Decimal
    sell_price: Decimal        # по чём уходит длинная нога
    buy_price: Decimal         # по чём выкупается короткая
    fillable_qty: Decimal      # сколько реально влезает в стакан
    mark_pnl: Decimal          # «бумажный» результат по марк-цене, как показывает биржа
    slippage_cost: Decimal     # во сколько обходится проход по стакану
    gross_pnl: Decimal         # до комиссий закрытия
    fee_cost: Decimal          # тейкерские комиссии обеих ног на закрытие
    net_pnl: Decimal           # gross - fee_cost
    net_pct: Decimal           # net_pnl в % от номинала входа

    @property
    def is_partial(self) -> bool:
        """Стакана не хватает на весь объём — закрытие придётся дробить."""
        return self.fillable_qty < self.qty

    @property
    def slippage_dominates(self) -> bool:
        """Проскальзывание больше комиссий — значит позиция крупнее стакана.

        Это главный сигнал: комиссии предсказуемы, а проход по тонкому стакану
        может стоить в разы больше и съесть весь спред.
        """
        return self.slippage_cost > self.fee_cost


@dataclass(frozen=True)
class SpreadPosition:
    symbol: str
    legs: list[LegPosition]
    exit_spread_pct: Decimal
    since_ms: int
    # Фандинг посчитан с момента входа (по журналу), а не за окно по умолчанию
    funding_from_entry: bool = False
    entry_spread_pct: Decimal = ZERO
    close: CloseEstimate | None = None

    @property
    def is_open(self) -> bool:
        return any(leg.qty != 0 for leg in self.legs)

    @property
    def net_delta(self) -> Decimal:
        """Непокрытая часть позиции. У ровного спреда должна быть около нуля."""
        return sum((leg.qty for leg in self.legs), ZERO)

    @property
    def notional(self) -> Decimal:
        return sum((leg.notional for leg in self.legs), ZERO) / Decimal(2)

    @property
    def price_pnl(self) -> Decimal:
        return sum((leg.unrealized_pnl for leg in self.legs), ZERO)

    @property
    def funding_pnl(self) -> Decimal:
        return sum((leg.funding_paid for leg in self.legs), ZERO)

    @property
    def total_pnl(self) -> Decimal:
        return self.price_pnl + self.funding_pnl

    @property
    def funding_next(self) -> Decimal:
        return sum((leg.funding_next for leg in self.legs), ZERO)

    @property
    def funding_24h_forecast(self) -> Decimal:
        """Прогноз фандинга на сутки при текущих ставках и объёме."""
        return sum((leg.funding_24h for leg in self.legs), ZERO)

    @property
    def next_funding_time(self) -> int:
        times = [leg.funding.next_funding_time for leg in self.legs if leg.funding.next_funding_time]
        return min(times) if times else 0

    @property
    def hours_to_funding_breakeven(self) -> Decimal | None:
        """Сколько часов держать, чтобы фандинг покрыл убыток от закрытия.

        None, если закрывать уже выгодно, либо если фандинг играет против нас
        и ждать бессмысленно — держать позицию тогда только дороже.
        """
        if self.close is None or self.close.net_pnl >= 0:
            return None
        per_day = self.funding_24h_forecast
        if per_day <= 0:
            return None
        return -self.close.net_pnl / per_day * Decimal(24)

    @property
    def opened_at(self) -> int:
        """Момент последнего изменения позиции по данным бирж."""
        times = [leg.update_time for leg in self.legs if leg.update_time]
        return min(times) if times else 0


async def _leg(
    adapter: ExchangeAdapter, symbol: str, since_ms: int, with_funding_history: bool = True
) -> LegPosition:
    market = await adapter.market(symbol)
    # История начислений — самый тяжёлый запрос (до 1000 строк на ногу).
    # Сторожу TP/SL она не нужна, а опрашивается он в цикле, поэтому отключаема.
    history = (
        _funding_income(adapter, symbol, since_ms, market.quote)
        if with_funding_history
        else _zero()
    )
    positions, funding, incomes = await asyncio.gather(
        adapter.positions(symbol),
        cached_funding(adapter, symbol),
        history,
    )
    return LegPosition(
        exchange=adapter.name,
        position=positions[0] if positions else None,
        funding=funding,
        funding_paid=incomes,
    )


async def _zero() -> Decimal:
    return ZERO


# Начисления меняются раз в выплату (час и реже), а вкладка терминала
# спрашивает позицию каждые пару секунд. Запрос истории начислений у Binance
# стоит 30 единиц веса из 2400 в минуту: 19.09.2026 открытая вкладка выбрала
# почти весь лимит, биржа поставила паузу, и сторожа остались без данных.
FUNDING_INCOME_TTL_SEC = 60.0
_income_cache: dict[tuple[str, str, int], tuple[float, Decimal]] = {}


async def _funding_income(
    adapter: ExchangeAdapter, symbol: str, since_ms: int, quote: str
) -> Decimal:
    """Сумма фандинга в валюте котировки, с кэшем на минуту.

    Начисления приходят в разных активах — Aster, например, списывает комиссию
    в токене ASTER. Складывать их в одну сумму нельзя, поэтому берём только
    строки в котируемой валюте.
    """
    key = (adapter.name, symbol, since_ms // 60_000)
    hit = _income_cache.get(key)
    now = time.time()
    if hit and now - hit[0] < FUNDING_INCOME_TTL_SEC:
        return hit[1]
    try:
        rows: list[Income] = await adapter.income(
            symbol=symbol, income_type="FUNDING_FEE", start_time=since_ms, limit=1000
        )
    except ExchangeError:
        return ZERO
    total = sum((r.amount for r in rows if r.asset == quote), ZERO)
    _income_cache[key] = (now, total)
    if len(_income_cache) > 500:
        for old in sorted(_income_cache, key=lambda k: _income_cache[k][0])[:100]:
            _income_cache.pop(old, None)
    return total


def _close_estimate(
    qty: Decimal,
    long_leg: LegPosition,
    short_leg: LegPosition,
    long_quote: LegQuote,
    short_quote: LegQuote,
) -> CloseEstimate:
    sell_price, sell_filled = long_quote.sell_price(qty)
    buy_price, buy_filled = short_quote.buy_price(qty)

    gross = qty * ((sell_price - long_leg.entry_price) + (short_leg.entry_price - buy_price))

    # То же самое, но по марк-цене: столько показывает биржа в «нереализованном
    # PnL». Разница с gross — цена прохода по стакану, и на тонкой книге она
    # бывает в разы больше комиссий.
    mark_pnl = qty * (
        (long_leg.mark_price - long_leg.entry_price)
        + (short_leg.entry_price - short_leg.mark_price)
    )

    # Закрытие — две тейкерские сделки; комиссии входа уже уплачены и в PnL не входят.
    fee_cost = qty * (sell_price * long_quote.fees.taker + buy_price * short_quote.fees.taker)
    net = gross - fee_cost
    entry_notional = qty * long_leg.entry_price

    return CloseEstimate(
        qty=qty,
        sell_price=sell_price,
        buy_price=buy_price,
        fillable_qty=min(sell_filled, buy_filled),
        mark_pnl=mark_pnl,
        slippage_cost=mark_pnl - gross,
        gross_pnl=gross,
        fee_cost=fee_cost,
        net_pnl=net,
        net_pct=(net / entry_notional * Decimal(100)) if entry_notional else ZERO,
    )


async def open_symbols(exchange_a: str, exchange_b: str) -> list[str]:
    """Инструменты, по которым хоть на одной ноге есть позиция.

    Спрашиваем биржи без фильтра по символу — два запроса вместо обхода всего
    списка инструментов.
    """
    async def one(exchange: str) -> set[str]:
        try:
            return {p.symbol for p in await get_adapter(exchange).positions() if p.qty != 0}
        except ExchangeError:
            return set()

    a, b = await asyncio.gather(one(exchange_a), one(exchange_b))
    return sorted(a | b)


async def spread_positions(
    exchange_a: str = "binance",
    exchange_b: str = "aster",
    with_funding_history: bool = True,
) -> list[SpreadPosition]:
    """Все открытые парные позиции, самые крупные сверху."""
    symbols = await open_symbols(exchange_a, exchange_b)
    if not symbols:
        return []

    found = await asyncio.gather(
        *(
            spread_position(sym, exchange_a, exchange_b, with_funding_history=with_funding_history)
            for sym in symbols
        ),
        return_exceptions=True,
    )
    positions = [p for p in found if isinstance(p, SpreadPosition) and p.is_open]
    return sorted(positions, key=lambda p: p.notional, reverse=True)


async def all_spread_positions(with_funding_history: bool = True) -> list[SpreadPosition]:
    """Все связки на всех биржах с ключами, независимо от выбранной пары.

    Панель позиций спрашивала только пару из верхнего переключателя, и связка
    Gate⇄Aster при выбранной Binance⇄Aster выглядела голой ногой Aster с
    перекосом во весь объём. Здесь каждая монета собирается со своими
    биржами: где по ней есть позиция, те и ноги. Нога одна — вторая берётся
    по умолчанию, и позиция честно показывается с перекосом. Больше двух —
    берутся две самые крупные, остальные позиции по монете в сводку не
    попадают (такой залив теперь отклоняется, см. shared_leg_problem).
    """
    from .exchanges import list_adapters

    names = [n for n in list_adapters() if get_adapter(n).has_credentials and not get_adapter(n).read_only]
    if not names:
        return []

    async def one(name: str) -> list[Position]:
        try:
            return [p for p in await get_adapter(name).positions() if p.qty != 0]
        except ExchangeError:
            return []

    found = await asyncio.gather(*(one(n) for n in names))
    by_symbol: dict[str, dict[str, Decimal]] = {}
    for name, rows in zip(names, found):
        for pos in rows:
            by_symbol.setdefault(pos.symbol, {})[name] = pos.qty

    def pair_for(legs: dict[str, Decimal]) -> tuple[str, str]:
        held = sorted(legs, key=lambda n: abs(legs[n]), reverse=True)[:2]
        if len(held) == 1:
            partner = next((n for n in names if n != held[0]), held[0])
            held.append(partner)
        a, b = sorted(held, key=names.index)
        return a, b

    results = await asyncio.gather(
        *(
            spread_position(sym, *pair_for(legs), with_funding_history=with_funding_history)
            for sym, legs in by_symbol.items()
        ),
        return_exceptions=True,
    )
    positions = [p for p in results if isinstance(p, SpreadPosition) and p.is_open]
    return sorted(positions, key=lambda p: p.notional, reverse=True)


# Журнал кругов читается с диска, а панель позиций спрашивает раз в пару
# секунд — кэш на минуту
ENTRY_TTL_SEC = 60.0
_entry_cache: tuple[float, dict[str, float]] = (0.0, {})


def entry_time_ms(symbol: str) -> int | None:
    """Когда открыт незакрытый круг по паре. None — неизвестно.

    Сначала журнал охоты, затем журнал порций — там и ручные заливы.

    Фандинг за фиксированные семь дней вводит в заблуждение: у позиции,
    открытой час назад, он показывал бы выплаты по прошлым позициям той же
    пары. С известным временем входа считается ровно то, что набежало.
    """
    global _entry_cache
    now = time.time()
    if now - _entry_cache[0] > ENTRY_TTL_SEC:
        from . import fills as fills_journal
        from . import journal
        from .network import current

        # Ручные заливы в журнал охоты не попадают — их вход по журналу порций
        opened: dict[str, float] = fills_journal.open_since(current())
        rounds_seen: set[str] = set()
        for r in journal.load_rounds():
            if r.dry or r.is_closed or r.symbol in rounds_seen:
                continue
            rounds_seen.add(r.symbol)
            opened[r.symbol] = r.entry_ts
        _entry_cache = (now, opened)
    ts = _entry_cache[1].get(symbol)
    return int(ts * 1000) if ts else None


async def spread_position(
    symbol: str,
    exchange_a: str = "binance",
    exchange_b: str = "aster",
    since_ms: int | None = None,
    with_funding_history: bool = True,
) -> SpreadPosition:
    """Снимок парной позиции. since_ms — с какого момента считать фандинг."""
    from_entry = False
    if since_ms is None:
        entry = entry_time_ms(symbol)
        # Секундой раньше входа: выплата могла пройти в ту же секунду
        since_ms = entry - 1000 if entry else int(time.time() * 1000) - 7 * DAY_MS
        from_entry = entry is not None

    a, b = await asyncio.gather(
        _leg(get_adapter(exchange_a), symbol, since_ms, with_funding_history),
        _leg(get_adapter(exchange_b), symbol, since_ms, with_funding_history),
    )

    exit_spread = ZERO
    entry_spread = ZERO
    close: CloseEstimate | None = None

    qty = min(abs(a.qty), abs(b.qty))
    if qty > 0:
        long_leg, short_leg = (a, b) if a.qty > 0 else (b, a)
        if long_leg.entry_price:
            entry_spread = (
                (short_leg.entry_price - long_leg.entry_price) / long_leg.entry_price * Decimal(100)
            )

        # Выход зеркален входу: длинную ногу продаём по биду, короткую выкупаем по аску.
        quote = await quote_spread(symbol, exchange_a, exchange_b, qty)
        side = next(
            (s for s in quote.sides if s.short_exchange == long_leg.exchange), quote.sides[0]
        )
        exit_spread = side.spread_pct

        quotes = {quote.a.exchange: quote.a, quote.b.exchange: quote.b}
        close = _close_estimate(
            qty, long_leg, short_leg, quotes[long_leg.exchange], quotes[short_leg.exchange]
        )

    return SpreadPosition(
        symbol=symbol,
        legs=[a, b],
        exit_spread_pct=exit_spread,
        funding_from_entry=from_entry,
        since_ms=since_ms,
        entry_spread_pct=entry_spread,
        close=close,
    )


async def foreign_legs(symbol: str, exchange_a: str, exchange_b: str) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """Позиции по символу: на биржах пары и на всех остальных биржах с ключами.

    Биржа складывает одну монету из разных связок в одну позицию: шорт 200
    из Binance⇄Aster и шорт 100 из Gate⇄Aster на Aster — это просто шорт 300.
    Ни сторож, ни сверка, ни панель позиций не могут потом разделить, чья
    какая часть. 21.09.2026 из-за этого сверка задачи Gate⇄Aster откупила
    хедж связки Binance⇄Aster. Возвращает (пара, остальные); нулевые позиции
    не попадают. Биржу, которую не удалось спросить, — ExchangeError: не
    знать про чужую ногу хуже, чем не начать задачу.
    """
    from .exchanges import get_adapter, list_adapters

    names = [exchange_a, exchange_b] + [
        n for n in list_adapters()
        if n not in (exchange_a, exchange_b) and get_adapter(n).has_credentials
    ]
    found = await asyncio.gather(*(get_adapter(n).positions(symbol) for n in names), return_exceptions=True)
    pair: dict[str, Decimal] = {}
    other: dict[str, Decimal] = {}
    for name, rows in zip(names, found):
        if isinstance(rows, Exception):
            raise ExchangeError(name, f"позиции по {symbol} не проверить: {rows}")
        qty = sum((p.qty for p in rows if p.symbol == symbol), ZERO)
        if qty != 0:
            (pair if name in (exchange_a, exchange_b) else other)[name] = qty
    return pair, other


def shared_leg_problem(symbol: str, pair: dict[str, Decimal], other: dict[str, Decimal]) -> str | None:
    """Текст отказа, если на бирже пары лежит нога другой связки. None — можно."""
    if not pair or not other:
        return None
    here = ", ".join(f"{ex} {q}" for ex, q in pair.items())
    there = ", ".join(f"{ex} {q}" for ex, q in other.items())
    return (
        f"по {symbol} на бирже этой пары уже есть позиция ({here}), а у монеты есть и "
        f"нога вне пары ({there}) — это другая связка. Биржа сложит их в одну позицию, "
        "и сторож со сверкой перестанут отличать, где чья. Закройте ту связку или "
        "заливайте на другой паре бирж"
    )
