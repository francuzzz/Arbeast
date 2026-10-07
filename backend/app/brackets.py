"""Коридор TP/SL связки: закрывающие триггеры на самих биржах.

02.10.2026 пролив UAI на 33 % ликвидировал длинную ногу на Gate, короткая на
Aster осталась висеть, связка закрылась в −3.4 USDT. Сторож в терминале тут
не помогает: он смотрит на итог связки, а в пролив ноги гасят друг друга,
итог почти не двигается — пока одну из них не ликвидирует.

Поэтому каждой ноге ставится пара закрывающих ордеров на её бирже, по
марк-цене, на обеих границах коридора ±pct от цены входа ноги:

* лонг: стоп снизу, тейк сверху;
* шорт: стоп сверху, тейк снизу.

Пролив вниз закрывает лонг стопом, а шорт на другой бирже — тейком на той же
высоте: связка выходит целиком. Ордера живут на биржах и срабатывают, даже
если наш сервер в этот момент лежит.

Марки бирж расходятся, и в пролив сработать может только одна нога — тогда
вторую закрывает сторож висящей ноги (BracketWatcher).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path

from . import tradelog
from .config import get_settings
from .exchanges import ExchangeError, get_adapter

logger = logging.getLogger(__name__)

# ±20 % закрывали живые связки обычными колебаниями: 龙虾 02.10 — разгоном
# на 20 % за полчаса, US 03.10 — откатом к цене входа. Пролив UAI был 33 %
DEFAULT_PCT = Decimal("35")
# Если марк уже ближе к границе, чем столько процентов от неё, коридор от
# входа бессмыслен (сработал бы сразу) — тогда отсчёт от текущих марок
NEAR_EDGE_PCT = Decimal("5")
# Сторож висящей ноги: шаг проверки и сколько нога должна висеть одна.
# Залив ставит ноги по очереди, а тейк второй ноги срабатывает на своей
# бирже чуть позже — US 03.10: сторож через 16 с закрыл шорт по рынку на
# 0.64 хуже, чем закрыл бы его тейк
WATCH_SEC = 10.0
ORPHAN_GRACE_SEC = 30.0


@dataclass
class Bracket:
    symbol: str
    exchanges: list[str]
    pct: str
    # биржа → {"sl": цена, "tp": цена}
    levels: dict[str, dict[str, str]] = field(default_factory=dict)
    # биржа → id ордеров на ней
    orders: dict[str, list[str]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    updated_at: float = 0.0
    # От чего отсчитан коридор: «entry» — цены входа ног, «mark» — текущие марки
    base: str = "entry"


_brackets: dict[str, Bracket] = {}
_path: Path | None = None
_lock = asyncio.Lock()


def _store_path() -> Path:
    from .network import current

    return Path(get_settings().journal_path).with_name(f"brackets-{current()}.json")


def load() -> None:
    """Прочитать реестр коридоров с диска (при старте и смене сети)."""
    global _path
    _path = _store_path()
    _brackets.clear()
    try:
        data = json.loads(_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for item in data:
        try:
            _brackets[item["symbol"]] = Bracket(**item)
        except TypeError:
            continue


def _events_path() -> Path:
    """Рядом с реестром коридоров (в тестах — во временной папке)."""
    from .network import current

    return (_path or _store_path()).with_name(f"bracket-events-{current()}.jsonl")


def record(kind: str, symbol: str, **data) -> None:
    """Событие коридора в журнал на диске — по нему вкладка закрытых связок
    узнаёт, чем закрылась нога: коридором, сторожем висящей ноги."""
    row = {"ts": time.time(), "kind": kind, "symbol": symbol, **data}
    try:
        with _events_path().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("событие коридора не записано: %s", exc)


def events() -> list[dict]:
    try:
        lines = _events_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _save() -> None:
    path = _path or _store_path()
    try:
        path.write_text(json.dumps([asdict(b) for b in _brackets.values()], ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        logger.warning("реестр коридоров не записан: %s", exc)


def get(symbol: str) -> Bracket | None:
    return _brackets.get(symbol)


def all_brackets() -> list[Bracket]:
    return list(_brackets.values())


def levels_for(position_side: str, ref: Decimal, pct: Decimal) -> dict[str, Decimal]:
    """Цены стопа и тейка ноги: коридор ±pct от опорной цены."""
    lower = ref * (1 - pct / 100)
    upper = ref * (1 + pct / 100)
    return {"sl": lower, "tp": upper} if position_side == "LONG" else {"sl": upper, "tp": lower}


def near_edge(mark: Decimal, ref: Decimal, pct: Decimal) -> bool:
    """Марк уже у границы коридора от ref или за ней."""
    lower = ref * (1 - pct / 100)
    upper = ref * (1 + pct / 100)
    margin = NEAR_EDGE_PCT / 100
    return mark <= lower * (1 + margin) or mark >= upper * (1 - margin)


async def _cancel(exchange: str, symbol: str, ids: list[str]) -> None:
    adapter = get_adapter(exchange)
    for trigger_id in ids:
        try:
            await adapter.cancel_close_trigger(symbol, trigger_id)
        except ExchangeError as exc:
            # Сработал или снят руками — снимать уже нечего
            logger.info("триггер %s %s %s не снят: %s", exchange, symbol, trigger_id, exc)


async def protect(symbol: str, exchanges: list[str], pct: Decimal = DEFAULT_PCT) -> Bracket:
    """Поставить (или переставить) коридор связки от цен входа ног.

    Старые триггеры коридора по этой связке снимаются. Нога, которой нет,
    — ошибка: коридор ставится только на обе ноги сразу.
    """
    async with _lock:
        held = await asyncio.gather(*(get_adapter(ex).positions(symbol) for ex in exchanges))
        legs = {ex: next((p for p in ps if p.qty != 0), None) for ex, ps in zip(exchanges, held)}
        missing = [ex for ex, p in legs.items() if p is None]
        if missing:
            raise ExchangeError(missing[0], f"нет позиции по {symbol} — коридор ставится на обе ноги")

        old = _brackets.get(symbol)
        # От цены входа: тогда коридор ловит уход от входа, а не откат после
        # роста. Если цена уже у границы (позиция давно открыта и ушла), от
        # входа он сработал бы сразу — тогда от текущих марок, у обеих ног
        from_entry = all(
            p.entry_price > 0 and not near_edge(p.mark_price, p.entry_price, pct) for p in legs.values()
        )
        bracket = Bracket(
            symbol=symbol, exchanges=list(exchanges), pct=str(pct), updated_at=time.time(),
            base="entry" if from_entry else "mark",
        )

        async def one(ex: str) -> None:
            position = legs[ex]
            if old and old.orders.get(ex):
                await _cancel(ex, symbol, old.orders[ex])
            adapter = get_adapter(ex)
            placed = []
            ref = position.entry_price if from_entry else position.mark_price
            levels = levels_for(position.side, ref, pct)
            try:
                for kind in ("sl", "tp"):
                    trigger = await adapter.place_close_trigger(symbol, position.side, kind, levels[kind])
                    placed.append(trigger)
            finally:
                bracket.orders[ex] = [t.id for t in placed]
                bracket.levels[ex] = {t.kind: str(t.trigger_price) for t in placed}

        results = await asyncio.gather(*(one(ex) for ex in exchanges), return_exceptions=True)
        for ex, res in zip(exchanges, results):
            if isinstance(res, BaseException) and not isinstance(res, Exception):
                raise res
            if isinstance(res, Exception):
                bracket.errors[ex] = str(res)
        _brackets[symbol] = bracket
        _save()
        summary = "; ".join(
            f"{ex} стоп {lv.get('sl', '—')} тейк {lv.get('tp', '—')}" for ex, lv in bracket.levels.items()
        )
        base = "от входа" if from_entry else "от текущей цены"
        record("set", symbol, pct=str(pct), base=bracket.base, levels=bracket.levels)
        tradelog.write("bracket", symbol, f"коридор ±{pct}% {base}: {summary}"
                       + (f"; ошибки: {bracket.errors}" if bracket.errors else ""))
        return bracket


async def unprotect(symbol: str, reason: str = "снят") -> bool:
    """Снять коридор связки: триггеры на биржах и запись в реестре."""
    async with _lock:
        bracket = _brackets.pop(symbol, None)
        if bracket is None:
            return False
        await asyncio.gather(*(_cancel(ex, symbol, ids) for ex, ids in bracket.orders.items()))
        _save()
        record("removed", symbol, reason=reason, levels=bracket.levels)
        tradelog.write("bracket", symbol, f"коридор {reason}")
        return True


def _busy(symbol: str) -> bool:
    """По паре идёт залив или выход — ноги могут на миг стоять по одной."""
    from .executor import JobStatus, list_jobs

    return any(
        j.config.symbol == symbol and j.status in (JobStatus.WAITING, JobStatus.FILLING) for j in list_jobs()
    )


class BracketWatcher:
    """Сторож висящей ноги: одна нога связки закрыта (сработал триггер,
    ликвидация), другая открыта — закрыть её по рынку."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        # Когда нога впервые замечена висящей
        self._orphan_since: dict[str, float] = {}

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="bracket-watcher")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            for bracket in all_brackets():
                try:
                    await self.check(bracket)
                except Exception as exc:
                    logger.warning("коридор %s: проверка не удалась: %s", bracket.symbol, exc)
            await asyncio.sleep(WATCH_SEC)

    async def check(self, bracket: Bracket) -> None:
        symbol = bracket.symbol
        if _busy(symbol):
            self._orphan_since.pop(symbol, None)
            return
        held = await asyncio.gather(*(get_adapter(ex).positions(symbol) for ex in bracket.exchanges))
        open_legs = {ex: p for ex, ps in zip(bracket.exchanges, held) for p in ps if p.qty != 0}
        if not open_legs:
            self._orphan_since.pop(symbol, None)
            await unprotect(symbol, "снят: позиция закрыта")
            return
        if len(open_legs) == len(bracket.exchanges):
            self._orphan_since.pop(symbol, None)
            return
        # Дать второй ноге закрыться своим триггером на своей бирже
        since = self._orphan_since.setdefault(symbol, time.time())
        if time.time() - since < ORPHAN_GRACE_SEC:
            return
        self._orphan_since.pop(symbol, None)
        for ex, position in open_legs.items():
            side = "SELL" if position.qty > 0 else "BUY"
            try:
                await get_adapter(ex).place_order(symbol, side, abs(position.qty), "MARKET", reduce_only=True)
                record("orphan", symbol, exchange=ex, qty=str(position.qty))
                tradelog.write("bracket", symbol, f"висящая нога {ex} {position.qty} закрыта по рынку")
            except ExchangeError as exc:
                tradelog.write("bracket", symbol, f"висящую ногу {ex} {position.qty} закрыть не удалось: {exc}")
                return   # попробуем на следующем круге
        await unprotect(symbol, "снят: вторая нога закрыта, висящая нога закрыта по рынку")


watcher = BracketWatcher()
