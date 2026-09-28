"""Портфель: позиции, внесённые руками, и их доходность.

Не все позиции подключаются по API: спот в стейкинге, Variational без
торгового API, биржи без ключей. Такая позиция вносится руками — две ноги,
у каждой площадка, спот или фьючерс, сторона, объём, цена входа, плечо, — а
всё остальное считается само по рыночным данным боевой сети:

* **цена** — PnL ноги от цены входа до текущей (у закрытой — до цены выхода);
* **фандинг** — у фьючерсной ноги сумма выплат с момента входа: лонг платит
  ставку, шорт получает. Номинал выплаты — объём × цена на момент выплаты по
  15-минутным свечам площадки, как считает сама биржа. Сначала бралась цена
  входа, и на BTW, выросшем за неделю вдвое, фандинг выходил на треть меньше
  начисленного биржами; без свечей (Variational) — цена входа;
* **доход спота** — годовые стейкинга, если заданы: объём × цена × ставка ×
  дни / 365;
* **комиссия входа** — номинал × тейкерская ставка площадки, или сумма,
  введённая руками;
* **итог** — цена обеих ног + фандинг + стейкинг − комиссии входа (и
  выхода, если позиция закрыта). APR — итог к марже, растянутый на год.

Позиция без объёма или цены входа — черновик: её можно сохранить и
дозаполнить, доходность у неё не считается.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from .portfolio_market import KINDS, TAKER_FEES, PortfolioMarket, symbol_of, venues

ZERO = Decimal(0)
DAY_SEC = 86_400
# С какого срока показывать APR позиции
MIN_APR_DAYS = 1.0
MS = 1000


@dataclass
class Leg:
    side: str                              # long / short
    venue: str                             # binance, aster, gate, bybit, hyperliquid, variational
    kind: str = "futures"                  # spot / futures
    qty: Decimal | None = None
    open_price: Decimal | None = None
    leverage: Decimal = Decimal(1)
    open_fee: Decimal | None = None        # $; None — считать по ставке площадки
    yield_apr: Decimal | None = None       # годовые спота (стейкинг), %
    close_price: Decimal | None = None
    close_fee: Decimal | None = None


@dataclass
class Position:
    id: str
    base: str                              # монета: ATOM
    opened_at: float                       # время входа, секунды
    legs: list[Leg]
    note: str = ""
    status: str = "open"                   # open / closed
    closed_at: float | None = None
    created_at: float = field(default_factory=time.time)

    @property
    def symbol(self) -> str:
        return symbol_of(self.base)

    @property
    def draft(self) -> bool:
        return any(leg.qty is None or leg.open_price is None for leg in self.legs)


DECIMAL_FIELDS = ("qty", "open_price", "leverage", "open_fee", "yield_apr", "close_price", "close_fee")


def _leg_from(data: dict[str, Any]) -> Leg:
    values = {}
    for key, value in data.items():
        if key in DECIMAL_FIELDS:
            values[key] = None if value in (None, "") else Decimal(str(value))
        elif key in Leg.__dataclass_fields__:
            values[key] = value
    if values.get("leverage") is None:
        values["leverage"] = Decimal(1)
    return Leg(**values)


def position_from(data: dict[str, Any]) -> Position:
    known = Position.__dataclass_fields__
    values = {k: v for k, v in data.items() if k in known and k != "legs"}
    return Position(legs=[_leg_from(l) for l in data.get("legs", [])], **values)


def validate(pos: Position) -> str | None:
    if not pos.base.strip():
        return "не указана монета"
    if len(pos.legs) != 2:
        return "у позиции должно быть две ноги"
    if {leg.side for leg in pos.legs} != {"long", "short"}:
        return "одна нога — лонг, другая — шорт"
    for leg in pos.legs:
        if leg.venue not in venues():
            return f"площадка {leg.venue} не поддерживается"
        if leg.kind not in KINDS:
            return f"тип ноги {leg.kind}: spot или futures"
        if leg.kind == "spot" and leg.side == "short":
            return "спот шортить нельзя — шортовая нога должна быть фьючерсом"
        if leg.kind == "spot" and leg.venue == "variational":
            return "у Variational нет спота"
        if leg.leverage <= 0:
            return "плечо должно быть больше нуля"
        for name in ("qty", "open_price"):
            value = getattr(leg, name)
            if value is not None and value <= 0:
                return f"{name} должно быть больше нуля"
    return None


# --- хранилище ---

class PortfolioStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS positions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def all(self) -> list[Position]:
        with self._connect() as db:
            rows = db.execute("SELECT data FROM positions").fetchall()
        return [position_from(json.loads(r[0])) for r in rows]

    def get(self, pos_id: str) -> Position | None:
        with self._connect() as db:
            row = db.execute("SELECT data FROM positions WHERE id = ?", (pos_id,)).fetchone()
        return position_from(json.loads(row[0])) if row else None

    def save(self, pos: Position) -> None:
        data = asdict(pos)
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO positions VALUES (?, ?)",
                (pos.id, json.dumps(data, default=str, ensure_ascii=False)),
            )

    def delete(self, pos_id: str) -> bool:
        with self._connect() as db:
            return db.execute("DELETE FROM positions WHERE id = ?", (pos_id,)).rowcount > 0


_store: PortfolioStore | None = None


def configure(path: Path | str | None) -> None:
    global _store
    _store = PortfolioStore(Path(path)) if path else None


def store() -> PortfolioStore:
    global _store
    if _store is None:
        from .config import get_settings

        _store = PortfolioStore(Path(get_settings().journal_path).parent / "portfolio.sqlite")
    return _store


def new_id() -> str:
    return uuid.uuid4().hex[:12]


# --- расчёт ---

@dataclass
class LegResult:
    price: Decimal | None = None           # текущая цена (у закрытой — цена выхода)
    price_reference: str | None = None     # цена — ориентир с другой площадки
    notional: Decimal = ZERO               # номинал по текущей цене
    margin: Decimal = ZERO                 # номинал входа / плечо
    pnl: Decimal = ZERO                    # ценовой PnL
    funding: Decimal = ZERO                # накопленный фандинг
    funding_estimated: bool = False
    funding_payments: int = 0
    staking: Decimal = ZERO                # доход спота
    fees: Decimal = ZERO                   # комиссии входа и выхода, со знаком плюс
    fees_estimated: bool = False
    daily_now: Decimal = ZERO              # фандинг и стейкинг за сутки по текущим ставкам
    funding_rate_day_pct: Decimal | None = None
    error: str | None = None

    @property
    def pnl_pct(self) -> Decimal | None:
        return self.pnl / self.margin * 100 if self.margin > 0 else None


@dataclass
class Result:
    legs: list[LegResult]
    days: float
    entry_spread_pct: Decimal | None = None
    spread_now_pct: Decimal | None = None
    delta: Decimal | None = None           # лонг − шорт, монет

    @property
    def pnl(self) -> Decimal:
        return sum((l.pnl for l in self.legs), ZERO)

    @property
    def funding(self) -> Decimal:
        return sum((l.funding for l in self.legs), ZERO)

    @property
    def staking(self) -> Decimal:
        return sum((l.staking for l in self.legs), ZERO)

    @property
    def fees(self) -> Decimal:
        return sum((l.fees for l in self.legs), ZERO)

    @property
    def margin(self) -> Decimal:
        return sum((l.margin for l in self.legs), ZERO)

    @property
    def profit(self) -> Decimal:
        return self.pnl + self.funding + self.staking - self.fees

    @property
    def apr_pct(self) -> Decimal | None:
        # Меньше суток — не показываем: итог за час, растянутый на год, давал
        # «+2475%» у только что внесённой позиции
        if self.margin <= 0 or self.days < MIN_APR_DAYS:
            return None
        return self.profit / self.margin * Decimal(365) / Decimal(str(self.days)) * 100

    @property
    def income_apr_now_pct(self) -> Decimal | None:
        """Фандинг и стейкинг за сутки по текущим ставкам — к марже, в годовых."""
        if self.margin <= 0:
            return None
        return sum((l.daily_now for l in self.legs), ZERO) / self.margin * 365 * 100


def price_at(closes: list[tuple[int, float]], ts: int, fallback: float) -> float:
    """Цена закрытия последней свечи, начавшейся не позже ts. Нет свечей — fallback."""
    lo, hi = 0, len(closes) - 1
    found = None
    while lo <= hi:
        mid = (lo + hi) // 2
        if closes[mid][0] <= ts:
            found, lo = closes[mid][1], mid + 1
        else:
            hi = mid - 1
    return found if found is not None else fallback


def _fee(leg: Leg, notional: Decimal, given: Decimal | None) -> tuple[Decimal, bool]:
    if given is not None:
        return given, False
    return notional * TAKER_FEES.get((leg.venue, leg.kind), Decimal("0.001")), True


async def evaluate(pos: Position, market: PortfolioMarket, now: float | None = None) -> Result:
    now = now or time.time()
    until = pos.closed_at if pos.status == "closed" and pos.closed_at else now
    days = max(0.0, (until - pos.opened_at) / DAY_SEC)
    if pos.draft:
        return Result(legs=[LegResult() for _ in pos.legs], days=days)

    async def one(leg: Leg) -> LegResult:
        r = LegResult()
        sign = Decimal(1) if leg.side == "long" else Decimal(-1)
        qty, entry = leg.qty, leg.open_price
        entry_notional = qty * entry
        r.margin = entry_notional / (leg.leverage if leg.kind == "futures" else Decimal(1))
        open_fee, est_open = _fee(leg, entry_notional, leg.open_fee)
        r.fees, r.fees_estimated = open_fee, est_open
        try:
            if pos.status == "closed" and leg.close_price is not None:
                r.price = leg.close_price
                close_fee, est_close = _fee(leg, qty * leg.close_price, leg.close_fee)
                r.fees += close_fee
                r.fees_estimated = r.fees_estimated or est_close
            else:
                quote = await market.price(leg.venue, leg.kind, pos.symbol)
                r.price, r.price_reference = quote.price, quote.reference
            r.notional = qty * r.price
            r.pnl = (r.price - entry) * qty * sign
            if leg.kind == "futures":
                series, closes = await asyncio.gather(
                    market.funding_history(leg.venue, pos.symbol, int(pos.opened_at * MS), int(until * MS)),
                    market.closes(leg.venue, pos.symbol, int(pos.opened_at) - 900),
                )
                # Лонг платит ставку, шорт получает; номинал — по цене на момент выплаты
                paid = sum(rate * price_at(closes, ts // MS, float(entry)) for ts, rate in series.rows)
                r.funding = -sign * qty * Decimal(str(paid))
                r.funding_payments = len(series.rows)
                r.funding_estimated = series.estimated
                if pos.status == "open":
                    rate = await market.funding_now(leg.venue, pos.symbol)
                    r.funding_rate_day_pct = rate.per_day * 100
                    r.daily_now = -sign * r.notional * rate.per_day
            elif leg.yield_apr:
                apr = leg.yield_apr / 100
                r.staking = qty * r.price * apr * Decimal(str(days)) / 365
                if pos.status == "open":
                    r.daily_now = qty * r.price * apr / 365
        except Exception as exc:  # биржа недоступна — показываем, что есть
            r.error = str(exc) or type(exc).__name__
        return r

    legs = list(await asyncio.gather(*(one(leg) for leg in pos.legs)))
    res = Result(legs=legs, days=days)
    long_i = next(i for i, l in enumerate(pos.legs) if l.side == "long")
    short_i = 1 - long_i
    lo, sh = pos.legs[long_i], pos.legs[short_i]
    res.entry_spread_pct = (sh.open_price - lo.open_price) / lo.open_price * 100
    if legs[long_i].price and legs[short_i].price:
        res.spread_now_pct = (legs[short_i].price - legs[long_i].price) / legs[long_i].price * 100
    res.delta = lo.qty - sh.qty
    return res
