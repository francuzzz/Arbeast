"""Широкий отбор: грубая оценка за круг по всем общим парам раз в секунду.

Точный спред считается по полному стакану из стрима, а потоков на соединение у
биржи ограниченное число: у Binance 200, по два на пару — 100 пар. Поэтому
раньше проверялась выборка из 30 пар, хотя общих USDT-пар около 400.

Широкий отбор делит работу на две ступени. Первая — дёшево по всем парам: лучшие
цены обеих бирж одним массовым запросом `GET /fapi/v1/ticker/bookTicker` раз в
секунду и оценка за круг по верхушке стакана. Вторая — точно, но для немногих:
лучшие по оценке пары идут в обычный скан по полному стакану, и вход решается
только по нему.

Почему REST, а не поток (замерено 15.09.2026 на боевой сети):

* Binance `!bookTicker` по всему рынку — не каждое изменение, а снимок раз в
  5–6 секунд на инструмент: BTCUSDT за 12 с обновился в нём 2 раза, а в потоке
  `btcusdt@bookTicker` — 34 тысячи раз. Массовый REST раз в секунду свежее.
* Aster `!bookTicker` шлёт каждое изменение: ~7000 сообщений и ~1 МБ в секунду —
  ~80 ГБ трафика в сутки и ядро процессора только на разбор.
* Массовый запрос дешёвый: вес 5 у Binance и 2 у Aster; раз в секунду это 300 и
  120 из 2400 в минуту. Ответ ~100 КБ, сжатый — в разы меньше.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from .exchanges import ExchangeError, get_adapter
from .exchanges.base import DEFAULT_FEES, RateLimited

if TYPE_CHECKING:
    from .universe import Candidate

logger = logging.getLogger(__name__)

BOOK_TICKER_PATH = "/fapi/v1/ticker/bookTicker"
POLL_SEC = 1.0
# Цены старше этого в оценку не идут: пропущенный опрос не должен выдавать
# старый спред за нынешний
MAX_BOOK_AGE_SEC = 5.0
# Широкий отбор никто не спрашивал столько времени — опрос останавливается:
# 120 запросов в минуту впустую не нужны
IDLE_STOP_SEC = 300.0
# Пара, попавшая в выборку, держится в ней, пока остаётся в верхних 2×N. Иначе
# хвост выборки менялся бы каждую секунду, а с ним — подписки на стримы
STICKY_RANK_FACTOR = 2
# Оценка готова, когда цены есть хотя бы у половины пар
READY_COVERAGE = 0.5
# Дальше этого цены одного контракта не расходятся — это разные контракты
MAX_GAP_PCT = 5.0
# Типовая комиссия круга: четыре тейкерские сделки. Точная — в скане по стакану
FEE_PCT = float((DEFAULT_FEES[1] + DEFAULT_FEES[1]) * 2 * 100)


@dataclass(frozen=True)
class Top:
    """Лучшие цены инструмента на момент опроса."""

    bid: float
    ask: float
    at: float


@dataclass(frozen=True)
class Estimate:
    symbol: str
    direction: str          # A_LONG_B_SHORT | B_LONG_A_SHORT
    gross_pct: float        # продажа по биду одной биржи против покупки по аску другой
    exit_cost_pct: float    # обратный переход через спред
    round_pct: float        # за вычетом комиссий и выхода


def estimate(symbol: str, a: Top, b: Top, fee_pct: float = FEE_PCT) -> Estimate | None:
    """Оценка за круг по верхушке стакана — те же формулы, что в скане, но без глубины."""
    if min(a.bid, a.ask, b.bid, b.ask) <= 0:
        return None
    ref = (a.bid + a.ask + b.bid + b.ask) / 4
    exit_cost = ((a.ask - a.bid) / 2 + (b.ask - b.bid) / 2) / ref * 100
    long_a = (b.bid - a.ask) / a.ask * 100
    long_b = (a.bid - b.ask) / b.ask * 100
    direction, gross = ("A_LONG_B_SHORT", long_a) if long_a >= long_b else ("B_LONG_A_SHORT", long_b)
    if abs(gross) > MAX_GAP_PCT:
        return None
    return Estimate(symbol, direction, gross, exit_cost, gross - fee_pct - exit_cost)


class TopPoller:
    """Лучшие цены по всем инструментам биржи одним запросом."""

    def __init__(self, exchange: str, clock: Callable[[], float] = time.time) -> None:
        self.exchange = exchange
        self._clock = clock
        self.books: dict[str, Top] = {}
        self.polls = 0
        self.last_poll_at = 0.0
        self.last_error: str | None = None

    def apply(self, data: Any, now: float | None = None) -> int:
        at = self._clock() if now is None else now
        count = 0
        for item in data if isinstance(data, list) else []:
            try:
                bid, ask = float(item["bidPrice"]), float(item["askPrice"])
            except (KeyError, TypeError, ValueError):
                continue
            self.books[item["symbol"]] = Top(bid, ask, at)
            count += 1
        return count

    def book(self, symbol: str, now: float | None = None) -> Top | None:
        top = self.books.get(symbol)
        at = self._clock() if now is None else now
        return top if top is not None and at - top.at <= MAX_BOOK_AGE_SEC else None

    async def poll(self) -> None:
        try:
            data = await get_adapter(self.exchange).get_public(BOOK_TICKER_PATH)
        except RateLimited as exc:
            # Пауза за частоту — ждём её конца, а не долбим
            self.last_error = str(exc)
            await asyncio.sleep(min(exc.retry_in, 60.0))
            return
        except ExchangeError as exc:
            self.last_error = str(exc)
            return
        self.apply(data)
        self.polls += 1
        self.last_poll_at = self._clock()
        self.last_error = None


class Prescreen:
    def __init__(
        self, exchange_a: str = "binance", exchange_b: str = "aster", clock: Callable[[], float] = time.time
    ) -> None:
        self.exchange_a = exchange_a
        self.exchange_b = exchange_b
        self._clock = clock
        self.pollers = {exchange_a: TopPoller(exchange_a, clock), exchange_b: TopPoller(exchange_b, clock)}
        self.network: str | None = None
        self._task: asyncio.Task | None = None
        self._last_used = 0.0
        # Что выбрали в прошлый раз — отдельно на каждый размер выборки: сканер
        # и охотник спрашивают разное число пар
        self._picked: dict[int, set[str]] = {}
        self.evaluated = 0
        self.eligible = 0
        self.evaluated_at = 0.0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def ensure_started(self) -> None:
        from .network import current

        self._last_used = self._clock()
        if not self.running:
            self.network = current()
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _run(self) -> None:
        while self._clock() - self._last_used < IDLE_STOP_SEC:
            started = self._clock()
            await asyncio.gather(*(p.poll() for p in self.pollers.values()))
            await asyncio.sleep(max(0.0, POLL_SEC - (self._clock() - started)))
        logger.info("широкий отбор остановлен: его давно не спрашивали")

    async def top(
        self, limit: int, min_volume_usd: Decimal, usdt_only: bool = True
    ) -> tuple[list[Candidate], int, tuple[str, ...]] | None:
        """Лучшие по оценке пары. None — оценка ещё не готова (прогрев).

        Возвращает (пары, сколько прошло порог объёма, исключённые разные контракты).
        """
        from .network import current
        from .universe import candidates

        self.ensure_started()
        if self.network != current():
            # Сменили сеть — цены прошлой сети к этой отношения не имеют
            await self.stop()
            for poller in self.pollers.values():
                poller.books.clear()
            self._picked.clear()
            self.ensure_started()
            return None

        now = self._clock()
        cands = await candidates(self.exchange_a, self.exchange_b, usdt_only)
        mismatched = tuple(c.symbol for c in cands if c.mismatch)
        eligible = [c for c in cands if c.volume_usd >= min_volume_usd and not c.mismatch]
        pa, pb = self.pollers[self.exchange_a], self.pollers[self.exchange_b]

        rated: list[tuple[Candidate, Estimate]] = []
        for cand in eligible:
            ta, tb = pa.book(cand.symbol, now), pb.book(cand.symbol, now)
            if ta is None or tb is None:
                continue
            est = estimate(cand.symbol, ta, tb)
            if est is not None:
                rated.append((cand, est))

        self.eligible = len(eligible)
        if not eligible or len(rated) < len(eligible) * READY_COVERAGE:
            return None
        rated.sort(key=lambda pair: pair[1].round_pct, reverse=True)
        self.evaluated, self.evaluated_at = len(rated), now

        head = rated[:limit]
        previous = self._picked.get(limit, set())
        sticky = [
            pair for pair in rated[limit : limit * STICKY_RANK_FACTOR] if pair[0].symbol in previous
        ][: max(1, limit // 2)]
        picked = head + sticky
        self._picked[limit] = {cand.symbol for cand, _ in picked}

        rows = [
            replace(cand, estimate_round_pct=Decimal(f"{est.round_pct:.6f}")) for cand, est in picked
        ]
        return rows, len(eligible), mismatched

    def status(self) -> dict:
        now = self._clock()
        return {
            "running": self.running,
            "network": self.network,
            "pollSec": POLL_SEC,
            "eligible": self.eligible,
            "evaluated": self.evaluated,
            "evaluatedAgoMs": int((now - self.evaluated_at) * 1000) if self.evaluated_at else None,
            "exchanges": [
                {
                    "exchange": p.exchange,
                    "instruments": len(p.books),
                    "polls": p.polls,
                    "ageMs": int((now - p.last_poll_at) * 1000) if p.last_poll_at else None,
                    "error": p.last_error,
                }
                for p in self.pollers.values()
            ],
        }


_prescreens: dict[tuple[str, str], Prescreen] = {}


def get_prescreen(exchange_a: str = "binance", exchange_b: str = "aster") -> Prescreen:
    key = (exchange_a, exchange_b)
    if key not in _prescreens:
        _prescreens[key] = Prescreen(exchange_a, exchange_b)
    return _prescreens[key]


async def stop_all() -> None:
    """Остановить опрос и забыть цены: при смене сети и выключении процесса."""
    for pre in list(_prescreens.values()):
        await pre.stop()
    _prescreens.clear()
