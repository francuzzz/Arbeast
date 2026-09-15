"""Отбор пар: какие инструменты сканировать.

Общих пар у Binance и Aster на боевой сети около 400. Скан всех разом — это
сотни запросов за проход: вкладка сканера так довела Aster до `429`, а Binance
до 2063 из 2400 единиц веса в минуту. При этом больше миллиона долларов в
сутки на Aster проходит лишь по двум десяткам пар — остальное тонкий хвост,
где торговать нечем. Поэтому сканируется выборка — по умолчанию 30 пар.

Выборка строится без обхода рынка: у обеих бирж есть массовые публичные
эндпоинты, которые одним запросом отдают объём, лучшие цены и фандинг сразу по
всем инструментам. Три запроса на площадку раз в минуту — около 70 единиц веса
из 2400.

Фильтры — это разные ответы на вопрос «где искать»:

* `wide` — весь рынок: оценка за круг по лучшим ценам всех общих пар раз в
  секунду, в выборку идут лучшие по оценке (см. prescreen). Пока оценка
  прогревается, выборка смешанная.
* `mixed` — половина выборки по ликвидности, половина по расхождению за
  вычетом стоимости выхода. По умолчанию: ликвидное ядро не теряется, а
  разъехавшиеся пары середины списка (ON, FLOCK) в выборку всё же попадают.
* `liquidity` — по объёму на более тонкой площадке. Торговать можно только
  тем, что вмещает тонкая сторона, поэтому по ней и ранжируем.
* `divergence` — по расхождению цен прямо сейчас: где разъехалось.
* `funding` — по разнице ставок фандинга: где держать позицию выгодно, и где
  цены чаще расходятся из-за разного фандинга.
* `cheap_exit` — по дешевизне перехода через спред: где круг обходится
  дешевле всего и окупается даже небольшое расхождение.
* `volatility` — по суточному движению: волатильные пары расходятся чаще.
* `manual` — свой список пар.

Все фильтры, кроме ручного, отсекают пары с объёмом ниже порога: иначе
«лучшее расхождение» первым делом находило бы мёртвые рынки, где цена стоит,
потому что её никто не двигает. Ещё они по умолчанию берут только пары к USDT:
BTCUSD1 и подобные занимали места в выборке, а маржа под них в другой монете.

Пары, чьи цены на двух биржах отличаются больше чем на `MAX_PRICE_GAP_PCT`,
из фильтров исключаются всегда. Это не арбитраж, а разные контракты под одним
тикером: у MEMEUSDT расхождение было 195%, а «прибыль за круг» — 7824%.

Закреплённые пары (`pinned`) добавляются к выборке сверх лимита, без порога
объёма и без отсева по котировке: это выбор человека, как и свой список.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any

from .exchanges import get_adapter
from .scanner import MAX_PRICE_GAP_PCT

ZERO = Decimal(0)
HUNDRED = Decimal(100)

FILTERS = ("wide", "mixed", "liquidity", "divergence", "funding", "cheap_exit", "volatility", "manual")
DEFAULT_FILTER = "mixed"
DEFAULT_LIMIT = 30
# Потолок выборки. Стрим держит до 100 пар на соединение; половина запаса —
# терминалу и охотнику, чьи пары могут не совпадать с выборкой сканера.
MAX_LIMIT = 50
# Закреплённые идут сверх лимита, поэтому их число ограничено отдельно:
# 50 + 20 всё ещё умещаются в стрим на 100 пар.
MAX_PINNED = 20
DEFAULT_MIN_VOLUME_USD = Decimal(200_000)
QUOTE_SUFFIXES = ("USDT", "USDC", "USD1", "BUSD", "FDUSD")


def normalize_symbol(raw: str) -> str:
    """«rez» → «REZUSDT»: тикер без котировки дополняется до пары к USDT."""
    symbol = raw.strip().upper()
    if symbol and not symbol.endswith(QUOTE_SUFFIXES):
        symbol += "USDT"
    return symbol


BULK_TTL_SEC = 60.0

BULK_PATHS = ("/fapi/v1/ticker/24hr", "/fapi/v1/ticker/bookTicker", "/fapi/v1/premiumIndex")


@dataclass(frozen=True)
class Candidate:
    symbol: str
    volume_usd: Decimal        # суточный объём на более тонкой площадке
    divergence_pct: Decimal    # расхождение середин стаканов по модулю
    funding_gap_pct: Decimal   # разница ставок фандинга по модулю, за интервал
    exit_cost_pct: Decimal     # цена одного перехода через спред
    move_pct: Decimal          # суточное движение цены, большее из двух площадок
    pinned: bool = False       # закреплена человеком, а не отобрана фильтром
    # Оценка за круг по лучшим ценам — только в широком отборе
    estimate_round_pct: Decimal | None = None

    @property
    def mismatch(self) -> bool:
        """Цены так далеко, что это разные контракты под одним тикером."""
        return self.divergence_pct > MAX_PRICE_GAP_PCT

    @property
    def net_divergence_pct(self) -> Decimal:
        """Расхождение, которое остаётся после перехода через спред."""
        return self.divergence_pct - self.exit_cost_pct


@dataclass(frozen=True)
class Selection:
    filter: str
    limit: int
    total_shared: int          # общих пар всего
    eligible: int              # прошли порог объёма
    rows: list[Candidate]
    mismatched: tuple[str, ...] = ()   # исключены как разные контракты
    note: str | None = None            # что пошло не так, как просили

    @property
    def symbols(self) -> list[str]:
        return [r.symbol for r in self.rows]


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return ZERO


_bulk_cache: dict[tuple[str, str], tuple[float, dict[str, dict[str, Any]]]] = {}
_bulk_locks: dict[tuple[str, str], asyncio.Lock] = {}


async def _bulk(exchange: str) -> dict[str, dict[str, Any]]:
    """Объём, лучшие цены и фандинг по всем инструментам биржи.

    Кэш привязан к сети: после переключения на бой данные тестнета не должны
    подмешиваться даже на минуту.
    """
    from .network import current

    key = (current(), exchange)
    hit = _bulk_cache.get(key)
    if hit and time.time() - hit[0] < BULK_TTL_SEC:
        return hit[1]

    # Замок против давки: сканер, охотник и интерфейс могут спросить выборку
    # одновременно, и без него все трое ушли бы в сеть за одним и тем же.
    lock = _bulk_locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _bulk_cache.get(key)
        if hit and time.time() - hit[0] < BULK_TTL_SEC:
            return hit[1]

        adapter = get_adapter(exchange)
        tickers, books, premiums = await asyncio.gather(
            *(adapter.get_public(path) for path in BULK_PATHS)
        )
        merged: dict[str, dict[str, Any]] = {}
        for source in (tickers, books, premiums):
            for item in source or []:
                symbol = item.get("symbol")
                if symbol:
                    merged.setdefault(symbol, {}).update(item)
        _bulk_cache[key] = (time.time(), merged)
        return merged


def _mid(item: dict[str, Any]) -> tuple[Decimal, Decimal]:
    """Середина стакана и половина спреда. Нули — если цен нет."""
    bid, ask = _dec(item.get("bidPrice")), _dec(item.get("askPrice"))
    if bid <= 0 or ask <= 0:
        return ZERO, ZERO
    return (bid + ask) / 2, (ask - bid) / 2


def _candidate(symbol: str, a: dict[str, Any], b: dict[str, Any]) -> Candidate:
    mid_a, half_a = _mid(a)
    mid_b, half_b = _mid(b)
    ref = (mid_a + mid_b) / 2
    if ref > 0 and mid_a > 0 and mid_b > 0:
        divergence = abs(mid_a - mid_b) / ref * HUNDRED
        exit_cost = (half_a + half_b) / ref * HUNDRED
    else:
        divergence, exit_cost = ZERO, ZERO
    return Candidate(
        symbol=symbol,
        volume_usd=min(_dec(a.get("quoteVolume")), _dec(b.get("quoteVolume"))),
        divergence_pct=divergence,
        funding_gap_pct=abs(_dec(a.get("lastFundingRate")) - _dec(b.get("lastFundingRate"))) * HUNDRED,
        exit_cost_pct=exit_cost,
        move_pct=max(abs(_dec(a.get("priceChangePercent"))), abs(_dec(b.get("priceChangePercent")))),
    )


_SORT_KEYS = {
    "liquidity": (lambda c: c.volume_usd, True),
    "divergence": (lambda c: c.divergence_pct, True),
    "funding": (lambda c: c.funding_gap_pct, True),
    "cheap_exit": (lambda c: c.exit_cost_pct, False),
    "volatility": (lambda c: c.move_pct, True),
}


def _ranked(filter: str, eligible: list[Candidate], limit: int) -> list[Candidate]:
    if filter != "mixed":
        key, reverse = _SORT_KEYS[filter]
        return sorted(eligible, key=key, reverse=reverse)[:limit]

    # Ликвидная половина берётся первой и с округлением вверх: при нечётном
    # лимите лишнее место достаётся ядру, где торговать точно есть чем.
    liquid = sorted(eligible, key=lambda c: c.volume_usd, reverse=True)[: (limit + 1) // 2]
    taken = {c.symbol for c in liquid}
    diverged = sorted(
        (c for c in eligible if c.symbol not in taken),
        key=lambda c: c.net_divergence_pct,
        reverse=True,
    )
    return liquid + diverged[: limit - len(liquid)]


def _with_pinned(
    rows: list[Candidate],
    pinned: list[str] | None,
    shared: list[str],
    bulk_a: dict[str, dict[str, Any]],
    bulk_b: dict[str, dict[str, Any]],
) -> list[Candidate]:
    present = {r.symbol for r in rows}
    shared_set = set(shared)
    extra: list[Candidate] = []
    for symbol in [normalize_symbol(s) for s in pinned or []]:
        if symbol in present or symbol not in shared_set:
            continue
        present.add(symbol)
        candidate = _candidate(symbol, bulk_a.get(symbol, {}), bulk_b.get(symbol, {}))
        extra.append(replace(candidate, pinned=True))
        if len(extra) >= MAX_PINNED:
            break
    return rows + extra


async def select(
    exchange_a: str = "binance",
    exchange_b: str = "aster",
    filter: str = DEFAULT_FILTER,
    limit: int = DEFAULT_LIMIT,
    min_volume_usd: Decimal = DEFAULT_MIN_VOLUME_USD,
    symbols: list[str] | None = None,
    ascii_only: bool = False,
    pinned: list[str] | None = None,
    usdt_only: bool = True,
) -> Selection:
    """Выборка пар по фильтру.

    Тикеры не на латинице (`龙虾USDT`, `牛来USDT`) участвуют наравне с
    остальными. Сначала они исключались на всякий случай — было неясно, примут
    ли биржи подписку WebSocket на такое имя. Проверено на обеих боевых сетях:
    и Binance, и Aster подтверждают подписку и шлют по ним стакан и лучшие
    цены, REST тоже работает. А исключение било по хорошим рынкам: `龙虾USDT`
    восьмой по объёму на Aster с выходом дешевле 0.05%. Слабые же тикеры такого
    рода и без него отсекаются порогом объёма и лимитом стоимости выхода.

    `ascii_only=True` оставлен на случай, если какая-то площадка начнёт такие
    имена отвергать.
    """
    from .scanner import shared_symbols

    if filter not in FILTERS:
        raise ValueError(f"неизвестный фильтр: {filter}")
    limit = max(1, min(int(limit), MAX_LIMIT))

    shared = await shared_symbols(exchange_a, exchange_b)
    if ascii_only:
        shared = [s for s in shared if s.isascii()]

    if filter == "manual":
        shared_set = set(shared)
        wanted = list(dict.fromkeys(normalize_symbol(s) for s in (symbols or [])))
        picked = [s for s in wanted if s in shared_set][:limit]
        bulk_a, bulk_b = await asyncio.gather(_bulk(exchange_a), _bulk(exchange_b))
        rows = [_candidate(s, bulk_a.get(s, {}), bulk_b.get(s, {})) for s in picked]
        rows = _with_pinned(rows, pinned, shared, bulk_a, bulk_b)
        return Selection(filter, limit, len(shared), len(picked), rows)

    bulk_a, bulk_b = await asyncio.gather(_bulk(exchange_a), _bulk(exchange_b))
    rank_by, note = filter, None
    if filter == "wide":
        from .prescreen import get_prescreen

        wide = await get_prescreen(exchange_a, exchange_b).top(limit, min_volume_usd, usdt_only)
        if wide is not None:
            rows, eligible_count, mismatched = wide
            rows = _with_pinned(rows, pinned, shared, bulk_a, bulk_b)
            return Selection(filter, limit, len(shared), eligible_count, rows, mismatched)
        # Оценка ещё прогревается: выборка на это время смешанная, а не пустая
        rank_by, note = "mixed", "широкий отбор прогревается — пока смешанная выборка"

    candidates = [
        _candidate(s, bulk_a[s], bulk_b[s])
        for s in shared
        if s in bulk_a and s in bulk_b and (not usdt_only or s.endswith("USDT"))
    ]
    mismatched = tuple(c.symbol for c in candidates if c.mismatch)
    eligible = [c for c in candidates if c.volume_usd >= min_volume_usd and not c.mismatch]
    rows = _with_pinned(_ranked(rank_by, eligible, limit), pinned, shared, bulk_a, bulk_b)
    return Selection(filter, limit, len(shared), len(eligible), rows, mismatched, note)


async def market_data(exchange: str) -> dict[str, dict[str, Any]]:
    """Массовые данные биржи по всем инструментам (кэш на минуту)."""
    return await _bulk(exchange)


async def candidates(
    exchange_a: str = "binance", exchange_b: str = "aster", usdt_only: bool = True
) -> list[Candidate]:
    """Все общие пары с данными обеих бирж — без порогов и сортировки.

    Нужны тем, кому выборка из 30 пар мала: например, сбору истории фандинга.
    """
    from .scanner import shared_symbols

    shared = await shared_symbols(exchange_a, exchange_b)
    bulk_a, bulk_b = await asyncio.gather(_bulk(exchange_a), _bulk(exchange_b))
    return [
        _candidate(s, bulk_a[s], bulk_b[s])
        for s in shared
        if s in bulk_a and s in bulk_b and (not usdt_only or s.endswith("USDT"))
    ]
