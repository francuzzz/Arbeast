"""Журнал исполненных порций: по какой цене вошла каждая нога.

Порции задачи живут в памяти процесса, и выкладка стирала их вместе с
задачей. В журнале торговых событий они остаются строкой «100 @ 0.7194500 /
100 @ 0.7210680», но без бирж: какая нога была покупкой, по нему не понять.
Для ручных заливов это главный вопрос: по ценам ног считают вход и среднюю.

Формат тот же, что у журнала охоты: строка JSON на событие, дописыванием в
конец. Файл один на обе сети, сеть стоит в каждой строке.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

# Кто завёл задачу: руками из терминала, охотник или сторож при закрытии
Origin = Literal["manual", "hunter", "guard"]


@dataclass
class FillRecord:
    id: str                    # задача и номер порции: «854c96f5…-2»
    job_id: str
    network: str
    origin: str
    symbol: str
    ts: float
    reduce_only: bool          # выход, а не залив
    long_exchange: str
    short_exchange: str
    buy_qty: Decimal
    buy_price: Decimal
    sell_qty: Decimal
    sell_price: Decimal
    spread_pct: Decimal
    fee_pct: Decimal
    order_style: str = ""
    # Восстановлена из журнала событий и истории сделок биржи задним числом
    backfilled: bool = False
    # Фактические комиссии по данным биржи: {биржа: {актив: сумма}}, суммы со
    # знаком минус. Ордер их не возвращает, поэтому подбираются из истории
    # начислений после порции — см. enrich
    commissions: dict = field(default_factory=dict)
    # Все комиссии порции в USDT. Чужой актив (ASTER) — по текущему курсу
    commission_usdt: Decimal | None = None
    # Подбор комиссий завершён: даже если начислений не нашлось, больше не ищем
    enriched: bool = False

    @property
    def net_pct(self) -> Decimal:
        return self.spread_pct - self.fee_pct


_path: Path | None = None
DECIMALS = ("buy_qty", "buy_price", "sell_qty", "sell_price", "spread_pct", "fee_pct")


def configure(path: str | Path | None) -> None:
    global _path
    _path = Path(path) if path else None


def append(record: FillRecord) -> None:
    """Дописать порцию. Сбой записи торговлю не роняет — только в лог."""
    if _path is None:
        return
    data = asdict(record)
    for key in DECIMALS:
        data[key] = str(data[key])
    if data["commission_usdt"] is not None:
        data["commission_usdt"] = str(data["commission_usdt"])
    data["commissions"] = {
        ex: {asset: str(amount) for asset, amount in by_asset.items()}
        for ex, by_asset in record.commissions.items()
    }
    try:
        _path.parent.mkdir(parents=True, exist_ok=True)
        with _path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("журнал порций не записан: %s", exc)


def read(network: str, symbol: str | None = None, origin: str | None = None,
         limit: int = 500) -> list[FillRecord]:
    """Порции сети, новые сверху. Битая строка (обрыв записи) пропускается."""
    if _path is None or not _path.exists():
        return []
    known = FillRecord.__dataclass_fields__
    out: list[FillRecord] = []
    seen: set[str] = set()
    with _path.open(encoding="utf-8") as fh:
        lines = fh.readlines()
    for line in reversed(lines):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if data.get("network") != network:
            continue
        if symbol and data.get("symbol") != symbol:
            continue
        if origin and data.get("origin") != origin:
            continue
        # Одна порция могла попасть дважды: восстановлена задним числом и
        # записана вживую. Берём последнюю запись
        if data.get("id") in seen:
            continue
        seen.add(data.get("id"))
        try:
            for key in DECIMALS:
                data[key] = Decimal(str(data[key]))
            if data.get("commission_usdt") is not None:
                data["commission_usdt"] = Decimal(str(data["commission_usdt"]))
            data["commissions"] = {
                ex: {asset: Decimal(str(v)) for asset, v in by_asset.items()}
                for ex, by_asset in (data.get("commissions") or {}).items()
            }
            out.append(FillRecord(**{k: v for k, v in data.items() if k in known}))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        if len(out) >= limit:
            break
    out.sort(key=lambda r: r.ts, reverse=True)
    return out


def open_since(network: str) -> dict[str, float]:
    """Начало незакрытой серии заливов по каждой паре — время входа позиции.

    Идём по порциям от старых к новым: заливы прибавляют объём, выходы
    вычитают; когда объём возвращается к нулю, серия закрыта и следующий
    залив начинает новую. Позицию, закрытую мимо терминала, журнал не видит —
    тогда вход окажется раньше настоящего, поэтому журнал охоты главнее.
    """
    net: dict[str, Decimal] = {}
    since: dict[str, float] = {}
    for r in sorted(read(network, limit=100_000), key=lambda r: r.ts):
        qty = min(r.buy_qty, r.sell_qty)
        if r.reduce_only:
            net[r.symbol] = net.get(r.symbol, Decimal(0)) - qty
            if net[r.symbol] <= qty * Decimal("0.001"):
                net.pop(r.symbol, None)
                since.pop(r.symbol, None)
        else:
            if r.symbol not in since:
                since[r.symbol] = r.ts
            net[r.symbol] = net.get(r.symbol, Decimal(0)) + qty
    return since


def entry_fees(network: str, symbol: str, since_ts: float) -> tuple[Decimal, bool]:
    """Комиссии входа открытой позиции, USDT (положительное число) и признак оценки.

    Складываются заливы по паре с момента входа. У порции без подобранных
    комиссий — оценка: половина тейкерской ставки круга (fee_pct — вход и
    выход обеих ног) от номинала порции.
    """
    total, estimated = Decimal(0), False
    for r in read(network, symbol, limit=2000):
        if r.reduce_only or r.ts < since_ts:
            continue
        if r.commission_usdt is not None and r.enriched:
            total += -r.commission_usdt
        else:
            total += r.buy_qty * r.buy_price * r.fee_pct / Decimal(200)
            estimated = True
    return total, estimated


# --- комиссии порций по данным биржи ---

# Начисление комиссии относится к порции, если пришло не раньше чем за столько
# секунд до её записи: ноги исполняются до того, как порция записана. После
# записи — только на расхождение часов с биржей: порции ручного залива идут
# через две секунды, и допуск шире отдал бы комиссию соседней порции
MATCH_BEFORE_SEC = 30.0
MATCH_AFTER_SEC = 0.5
# Раньше этого после порции биржа может ещё не показать начисление
SETTLE_SEC = 20.0
# Искать дольше бессмысленно: не нашлось — значит, и не найдётся
GIVE_UP_SEC = 600.0
# Подбор не чаще раза в столько секунд: история начислений на Binance стоит
# 30 единиц веса, а журнал опрашивается раз в пять секунд
ENRICH_PAUSE_SEC = 30.0
# Вес выше этого — начисления не трогаем, он нужнее сторожам
WEIGHT_BACKOFF = 1200

_enrich_at = 0.0
_enrich_task = None


def assign(fill_times: list[float], rows: list[tuple[float, str, Decimal]]) -> dict[int, dict[str, Decimal]]:
    """Разложить начисления комиссии по порциям одной биржи и символа.

    `fill_times` — моменты записи порций по возрастанию, `rows` — (время,
    актив, сумма). Строка уходит ближайшей порции не раньше себя: порции
    ручного залива идут через две секунды, и широкое окно посчитало бы одну
    комиссию дважды. Начисление далеко от любой порции — чужое (например,
    откуп лишней ноги) и не берётся.
    """
    out: dict[int, dict[str, Decimal]] = {}
    for t, asset, amount in rows:
        for i, ts in enumerate(fill_times):
            if ts + MATCH_AFTER_SEC >= t:
                if ts - t <= MATCH_BEFORE_SEC:
                    by_asset = out.setdefault(i, {})
                    by_asset[asset] = by_asset.get(asset, Decimal(0)) + amount
                break
    return out


def schedule_enrich(network: str) -> None:
    """Запустить подбор комиссий в фоне, если он не идёт и давно не шёл."""
    import asyncio
    import time

    global _enrich_at, _enrich_task
    if _path is None or (_enrich_task is not None and not _enrich_task.done()):
        return
    if time.time() - _enrich_at < ENRICH_PAUSE_SEC:
        return
    _enrich_at = time.time()
    _enrich_task = asyncio.create_task(enrich(network))


async def enrich(network: str) -> int:
    """Подобрать фактические комиссии порциям, у которых их ещё нет.

    Один запрос истории начислений на биржу и символ покрывает все его
    порции сразу. Возвращает, сколько порций дописано.
    """
    import time

    from .exchanges import ExchangeError, get_adapter
    from .pnl import asset_price

    now = time.time()
    pending = [r for r in read(network, limit=2000) if not r.enriched and now - r.ts >= SETTLE_SEC]
    if not pending:
        return 0

    groups: dict[tuple[str, str], list[FillRecord]] = {}
    for r in pending:
        for ex in {r.long_exchange, r.short_exchange}:
            groups.setdefault((ex, r.symbol), []).append(r)

    found: dict[str, dict[str, dict[str, Decimal]]] = {}   # id → биржа → актив → сумма
    failed: set[str] = set()
    for (ex, symbol), records in groups.items():
        try:
            adapter = get_adapter(ex)
        except Exception:
            failed.update(r.id for r in records)
            continue
        used = getattr(getattr(adapter, "rate_limit", None), "last_used_weight", None) or 0
        if used > WEIGHT_BACKOFF:
            failed.update(r.id for r in records)
            continue
        records.sort(key=lambda r: r.ts)
        start = int((records[0].ts - MATCH_BEFORE_SEC) * 1000)
        try:
            rows = await adapter.income(symbol=symbol, income_type="COMMISSION", start_time=start, limit=1000)
        except ExchangeError as exc:
            logger.info("комиссии %s %s не получены: %s", ex, symbol, exc)
            failed.update(r.id for r in records)
            continue
        matched = assign(
            [r.ts for r in records],
            [(i.time / 1000, i.asset, i.amount) for i in rows if i.income_type == "COMMISSION"],
        )
        for index, by_asset in matched.items():
            found.setdefault(records[index].id, {})[ex] = by_asset

    written = 0
    for r in pending:
        if r.id in failed:
            continue
        legs = found.get(r.id, {})
        complete = len(legs) == len({r.long_exchange, r.short_exchange})
        if not complete and now - r.ts < GIVE_UP_SEC:
            continue   # биржа ещё не показала начисление — попробуем позже
        total = Decimal(0)
        priced = True
        for ex, by_asset in legs.items():
            for asset, amount in by_asset.items():
                rate = await asset_price(ex, asset, "USDT")
                if rate is None:
                    priced = False
                else:
                    total += amount * rate
        r.commissions = legs
        r.commission_usdt = total if priced and legs else (None if legs else Decimal(0))
        r.enriched = True
        append(r)
        written += 1
    return written
