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

* `liquidity` — по объёму на более тонкой площадке. Торговать можно только
  тем, что вмещает тонкая сторона, поэтому по ней и ранжируем. По умолчанию.
* `divergence` — по расхождению цен прямо сейчас: где разъехалось.
* `funding` — по разнице ставок фандинга: где держать позицию выгодно, и где
  цены чаще расходятся из-за разного фандинга.
* `cheap_exit` — по дешевизне перехода через спред: где круг обходится
  дешевле всего и окупается даже небольшое расхождение.
* `volatility` — по суточному движению: волатильные пары расходятся чаще.
* `manual` — свой список пар.

Все фильтры, кроме ручного, отсекают пары с объёмом ниже порога: иначе
«лучшее расхождение» первым делом находило бы мёртвые рынки, где цена стоит,
потому что её никто не двигает.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .exchanges import get_adapter

ZERO = Decimal(0)
HUNDRED = Decimal(100)

FILTERS = ("liquidity", "divergence", "funding", "cheap_exit", "volatility", "manual")
DEFAULT_FILTER = "liquidity"
DEFAULT_LIMIT = 30
# Потолок выборки. Стрим держит до 100 пар на соединение; половина запаса —
# терминалу и охотнику, чьи пары могут не совпадать с выборкой сканера.
MAX_LIMIT = 50
DEFAULT_MIN_VOLUME_USD = Decimal(200_000)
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


@dataclass(frozen=True)
class Selection:
    filter: str
    limit: int
    total_shared: int          # общих пар всего
    eligible: int              # прошли порог объёма
    rows: list[Candidate]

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


async def select(
    exchange_a: str = "binance",
    exchange_b: str = "aster",
    filter: str = DEFAULT_FILTER,
    limit: int = DEFAULT_LIMIT,
    min_volume_usd: Decimal = DEFAULT_MIN_VOLUME_USD,
    symbols: list[str] | None = None,
    ascii_only: bool = False,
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
        wanted = [s.upper() for s in (symbols or [])]
        picked = [s for s in wanted if s in set(shared)][:limit]
        bulk_a, bulk_b = await asyncio.gather(_bulk(exchange_a), _bulk(exchange_b))
        rows = [_candidate(s, bulk_a.get(s, {}), bulk_b.get(s, {})) for s in picked]
        return Selection(filter, limit, len(shared), len(picked), rows)

    bulk_a, bulk_b = await asyncio.gather(_bulk(exchange_a), _bulk(exchange_b))
    candidates = [
        _candidate(s, bulk_a[s], bulk_b[s]) for s in shared if s in bulk_a and s in bulk_b
    ]
    eligible = [c for c in candidates if c.volume_usd >= min_volume_usd]
    key, reverse = _SORT_KEYS[filter]
    eligible.sort(key=key, reverse=reverse)
    return Selection(filter, limit, len(shared), len(eligible), eligible[:limit])
