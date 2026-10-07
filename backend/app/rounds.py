"""Закрытые связки: расклад по каждой, восстановленный по истории бирж.

Раньше расклад по закрытию собирался руками: сделки, начисления, свечи,
журнал. Здесь то же самое автоматически.

* Свои сделки каждой биржи по каждой монете дают историю позиции. Отрезок,
  где позиция не ноль, — нога; ноги одной монеты, открытые одновременно (на
  любых биржах), — одна связка. Закрыта, когда все её ноги в нуле.
* Начисления бирж за время жизни ноги: закрытый PnL, фандинг, комиссии.
* Чем закрыта нога: ликвидация (биржа отмечает сделку или отдаёт историю
  принудительных закрытий), выход терминалом (журнал порций), сторож
  висящей ноги и коридор TP/SL (журнал событий коридора), иначе — вручную.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal

from .exchanges import ExchangeError, Income, UserTrade, get_adapter, list_adapters

ZERO = Decimal(0)
DAY_MS = 86_400_000
WINDOW_DAYS = 30
# Ноги одной монеты, открытые с разницей до стольких мс, — одна связка: залив
# ставит ноги по очереди, а выход сторожа висящей ноги — через полминуты
MERGE_GAP_MS = 5 * 60_000
# Начисления закрытия (PnL, комиссия) приходят со временем сделки, допуск — на часы
SETTLE_MS = 10_000
# Цена выхода ближе стольких процентов к уровню коридора — закрыта им
TRIGGER_NEAR_PCT = Decimal("3")
CACHE_SEC = 120.0
EPS = Decimal("1e-9")

ORIGIN_LABEL = {"manual": "ручной", "hunter": "охотник", "guard": "сторож TP/SL"}

FUNDING = "FUNDING_FEE"
REALIZED = "REALIZED_PNL"
COMMISSION = "COMMISSION"


@dataclass
class Leg:
    exchange: str
    side: str                     # LONG / SHORT
    qty: Decimal                  # наибольший объём, монет
    entry_price: Decimal          # средняя входа
    exit_price: Decimal           # средняя выхода
    opened_ms: int
    closed_ms: int
    before_window: bool = False   # открыта раньше окна истории — вход неполный
    realized: Decimal = ZERO
    funding: Decimal = ZERO
    fees: Decimal = ZERO          # положительное число — расход
    exit: str = "manual"          # liquidation / terminal / orphan / stop / take / manual
    exit_note: str = ""
    # Вход целиком до выхода, без доливов после частичного выхода — тогда
    # средние честно раскладывают цену на спред входа и выхода
    clean: bool = True

    @property
    def net(self) -> Decimal:
        return self.realized + self.funding - self.fees


@dataclass
class Round:
    symbol: str
    opened_ms: int
    closed_ms: int
    legs: list[Leg] = field(default_factory=list)
    # Разложение цены для пары лонг/шорт: спред, взятый на входе и на выходе,
    # и остаток — разные средние у бирж, частичные выходы
    entry_spread: Decimal | None = None
    exit_spread: Decimal | None = None

    @property
    def realized(self) -> Decimal:
        return sum((leg.realized for leg in self.legs), ZERO)

    @property
    def funding(self) -> Decimal:
        return sum((leg.funding for leg in self.legs), ZERO)

    @property
    def fees(self) -> Decimal:
        return sum((leg.fees for leg in self.legs), ZERO)

    @property
    def net(self) -> Decimal:
        return self.realized + self.funding - self.fees

    @property
    def notional(self) -> Decimal:
        """Номинал связки: наибольшая нога по цене входа."""
        return max((leg.qty * leg.entry_price for leg in self.legs), default=ZERO)

    @property
    def days(self) -> float:
        return max(0.0, (self.closed_ms - self.opened_ms) / DAY_MS)


# --- восстановление ---

def segments(trades: list[UserTrade], qty_now: Decimal, since_ms: int) -> list[tuple[int, int | None, list[UserTrade], Decimal]]:
    """Отрезки ненулевой позиции: (открыта, закрыта или None, сделки, объём на
    начале отрезка). Объём в начале окна восстанавливается от текущего: сейчас
    минус все сделки окна; не ноль — позиция открыта ещё до окна.
    Сделка-переворот делится на закрывающую часть и открывающую.
    """
    running = qty_now - sum((t.qty for t in trades), ZERO)
    out: list[tuple[int, int | None, list[UserTrade], Decimal]] = []
    start_qty = running if abs(running) > EPS else ZERO
    opened: int | None = since_ms if start_qty else None
    current: list[UserTrade] = []
    for t in trades:
        prev = running
        running += t.qty
        if abs(prev) <= EPS:
            if abs(running) > EPS:
                opened, current, start_qty = t.time, [t], ZERO
            continue
        if prev * running < 0:
            # Переворот: закрываем прежнюю позицию, остаток открывает новую
            current.append(UserTrade(t.exchange, t.symbol, t.time, -prev, t.price, t.kind))
            out.append((opened or t.time, t.time, current, start_qty))
            opened, start_qty = t.time, ZERO
            current = [UserTrade(t.exchange, t.symbol, t.time, running, t.price, t.kind)]
            continue
        current.append(t)
        if abs(running) <= EPS:
            out.append((opened or t.time, t.time, current, start_qty))
            opened, current, start_qty = None, [], ZERO
    if opened is not None and abs(running) > EPS:
        out.append((opened, None, current, start_qty))
    return out


def leg_from(exchange: str, opened: int, closed: int, trades: list[UserTrade], start_qty: Decimal) -> Leg:
    """Нога по сделкам отрезка: сторона, наибольший объём, средние входа и выхода."""
    running = start_qty
    side = 0 if not start_qty else (1 if start_qty > 0 else -1)
    entry_q = entry_v = exit_q = exit_v = ZERO
    peak = abs(start_qty)
    clean = True
    for t in trades:
        if side == 0:
            side = 1 if t.qty > 0 else -1
        if (t.qty > 0) == (side > 0):
            if exit_q:
                clean = False   # долив после частичного выхода
            entry_q += abs(t.qty)
            entry_v += abs(t.qty) * t.price
        else:
            exit_q += abs(t.qty)
            exit_v += abs(t.qty) * t.price
        running += t.qty
        peak = max(peak, abs(running))
    return Leg(
        exchange=exchange,
        side="LONG" if side > 0 else "SHORT",
        qty=peak,
        entry_price=entry_v / entry_q if entry_q else ZERO,
        exit_price=exit_v / exit_q if exit_q else ZERO,
        opened_ms=opened,
        closed_ms=closed,
        before_window=bool(start_qty),
        clean=clean,
    )


def group_rounds(symbol: str, legs: list[tuple[Leg, bool]]) -> list[Round]:
    """Ноги одной монеты → связки. legs: (нога, закрыта ли). Связка, где хоть
    одна нога ещё открыта, — не закрытая, её здесь нет."""
    legs = sorted(legs, key=lambda x: x[0].opened_ms)
    rounds: list[tuple[list[Leg], bool, int]] = []
    for leg, closed in legs:
        end = leg.closed_ms if closed else 2**62
        if rounds and leg.opened_ms <= rounds[-1][2] + MERGE_GAP_MS:
            group, all_closed, last = rounds[-1]
            rounds[-1] = (group + [leg], all_closed and closed, max(last, end))
        else:
            rounds.append(([leg], closed, end))
    out = []
    for group, all_closed, _ in rounds:
        if not all_closed:
            continue
        r = Round(symbol, min(x.opened_ms for x in group), max(x.closed_ms for x in group), group)
        longs = [x for x in group if x.side == "LONG"]
        shorts = [x for x in group if x.side == "SHORT"]
        if (len(longs) == 1 and len(shorts) == 1
                and all(x.clean and not x.before_window for x in group)
                and abs(longs[0].qty - shorts[0].qty) <= max(longs[0].qty, shorts[0].qty) / 100):
            lo, sh = longs[0], shorts[0]
            q = min(lo.qty, sh.qty)
            r.entry_spread = q * (sh.entry_price - lo.entry_price)
            r.exit_spread = q * (lo.exit_price - sh.exit_price)
        out.append(r)
    return out


def apply_income(r: Round, rows: dict[str, list[Income]], rates: dict[str, Decimal], used: set[int]) -> None:
    """Начисления бирж по каждой ноге за время её жизни. Строка достаётся
    одной ноге: у отрезков одной биржи границы соприкасаются."""
    for leg in sorted(r.legs, key=lambda x: x.closed_ms):
        start, end = leg.opened_ms - 5_000, leg.closed_ms + SETTLE_MS
        for row in rows.get(leg.exchange, []):
            if row.symbol != r.symbol or not start <= row.time <= end or id(row) in used:
                continue
            used.add(id(row))
            amount = row.amount if row.asset in ("USDT", "USDC", "") else row.amount * rates.get(row.asset, ZERO)
            if row.income_type == REALIZED:
                leg.realized += amount
            elif row.income_type == FUNDING:
                leg.funding += amount
            elif row.income_type == COMMISSION:
                leg.fees -= amount


def classify_exit(leg: Leg, symbol: str, trades: list[UserTrade], liquidated_at: list[int],
                  exits: list[dict], events: list[dict]) -> None:
    """Чем закрыта нога. exits — выходы терминалом (журнал порций),
    events — журнал коридора."""
    closing = [t for t in trades if abs(t.time - leg.closed_ms) <= 60_000]
    if any(t.kind == "liq" for t in closing) or any(abs(ts - leg.closed_ms) <= 120_000 for ts in liquidated_at):
        leg.exit, leg.exit_note = "liquidation", "ликвидация"
        return
    for e in exits:
        if leg.exchange in (e["long"], e["short"]) and -180_000 <= leg.closed_ms - e["ts"] <= 60_000:
            leg.exit, leg.exit_note = "terminal", f"выход терминалом ({e['origin']})"
            return
    for e in events:
        if e["kind"] == "orphan" and e.get("exchange") == leg.exchange and abs(e["ts"] * 1000 - leg.closed_ms) <= 90_000:
            leg.exit, leg.exit_note = "orphan", "сторож висящей ноги — по рынку"
            return
    # Уровни коридора, стоявшего на момент закрытия
    levels = None
    for e in events:
        if e["kind"] == "set" and e["ts"] * 1000 <= leg.closed_ms:
            levels = (e.get("levels") or {}).get(leg.exchange)
    if levels and leg.exit_price:
        best = None
        for kind in ("sl", "tp"):
            if not levels.get(kind):
                continue
            level = Decimal(str(levels[kind]))
            gap = abs(leg.exit_price - level) / level * 100
            if gap <= TRIGGER_NEAR_PCT and (best is None or gap < best[1]):
                best = (kind, gap, level)
        if best or any(t.kind == "trigger" for t in closing):
            kind = best[0] if best else "sl"
            leg.exit = "stop" if kind == "sl" else "take"
            leg.exit_note = f"коридор: {'стоп' if kind == 'sl' else 'тейк'}" + (f" {best[2]}" if best else "")
            return
    if any(t.kind == "trigger" for t in closing):
        leg.exit, leg.exit_note = "stop", "условный ордер на бирже"
        return
    leg.exit, leg.exit_note = "manual", "вручную на бирже"


# --- журналы терминала ---

_LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+Z (\S+) bracket (\S+) (.*)$")
_LOG_SET = re.compile(r"коридор ±([\d.]+)%[^:]*: (.*)$")
_LOG_LEVEL = re.compile(r"(\w+) стоп (\S+) тейк (\S+)")
_LOG_ORPHAN = re.compile(r"висящая нога (\w+) (\S+) закрыта по рынку")


def events_from_tradelog(network: str) -> list[dict]:
    """События коридора из текстового журнала — для закрытий до 07.10.2026,
    когда структурного журнала событий ещё не было. Имя монеты там обрезано
    до 8 символов."""
    from . import tradelog

    out = []
    for path in tradelog.paths():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if " bracket " not in line:
                continue
            m = _LOG_LINE.match(line)
            if not m or m.group(2) != network:
                continue
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) - time.timezone
            body = m.group(4)
            if (s := _LOG_SET.search(body)):
                levels = {ex: {"sl": sl.rstrip(";"), "tp": tp.rstrip(";")} for ex, sl, tp in _LOG_LEVEL.findall(s.group(2))}
                out.append({"ts": ts, "kind": "set", "symbol": m.group(3), "levels": levels})
            elif (o := _LOG_ORPHAN.search(body)):
                out.append({"ts": ts, "kind": "orphan", "symbol": m.group(3), "exchange": o.group(1)})
    return out


def _events_for(symbol: str, all_events: list[dict]) -> list[dict]:
    short = symbol[:8]
    return sorted((e for e in all_events if e["symbol"] in (symbol, short)), key=lambda e: e["ts"])


# --- сборка с кэшем ---

_trades: dict[tuple[str, str, str], tuple[int, list[UserTrade]]] = {}
_cache: tuple[float, str, dict] | None = None
_lock = asyncio.Lock()


async def _trades_for(network: str, exchange: str, symbol: str, since: int, now: int) -> list[UserTrade]:
    """Сделки с подкачкой: уже скачанное не запрашивается заново."""
    key = (network, exchange, symbol)
    have_until, have = _trades.get(key, (since, []))
    fresh = await get_adapter(exchange).user_trades(symbol, max(since, have_until - 60_000), now)
    seen = {(t.time, t.qty, t.price) for t in have}
    merged = [t for t in have if t.time >= since] + [t for t in fresh if (t.time, t.qty, t.price) not in seen]
    merged.sort(key=lambda t: t.time)
    _trades[key] = (now, merged)
    return merged


async def closed_rounds(force: bool = False) -> dict:
    """Закрытые связки за окно истории, новые сверху."""
    global _cache
    from . import brackets, fills as fills_journal
    from .income_stats import _history
    from .network import current
    from .pnl import asset_price

    network = current()
    async with _lock:
        if not force and _cache and _cache[1] == network and time.time() - _cache[0] < CACHE_SEC:
            return _cache[2]
        now = int(time.time() * 1000)
        since = now - WINDOW_DAYS * DAY_MS
        names = [n for n in list_adapters() if get_adapter(n).has_credentials and not get_adapter(n).read_only]
        errors: dict[str, str] = {}

        income: dict[str, list[Income]] = {}
        held: dict[str, dict[str, Decimal]] = {}
        for name, res_income, res_pos in zip(
            names,
            await asyncio.gather(*(_history(n, since) for n in names), return_exceptions=True),
            await asyncio.gather(*(get_adapter(n).positions() for n in names), return_exceptions=True),
        ):
            if isinstance(res_income, Exception) or isinstance(res_pos, Exception):
                errors[name] = str(res_income if isinstance(res_income, Exception) else res_pos)
                continue
            income[name] = res_income[0]
            held[name] = {p.symbol: p.qty for p in res_pos}

        rates: dict[str, Decimal] = {}
        for name, rows in income.items():
            for asset in {r.asset for r in rows if r.asset not in ("USDT", "USDC", "")}:
                if asset not in rates:
                    price = await asset_price(name, asset, "USDT")
                    if price is not None:
                        rates[asset] = price

        # Монеты, по которым были сделки: у каждой сделки есть комиссия
        pairs = sorted({(name, r.symbol) for name, rows in income.items() for r in rows
                        if r.income_type in (COMMISSION, REALIZED) and r.symbol})
        exits = [
            {"ts": int(f.ts * 1000), "symbol": f.symbol, "long": f.long_exchange, "short": f.short_exchange,
             "origin": ORIGIN_LABEL.get(f.origin, f.origin)}
            for f in fills_journal.read(network, limit=5000) if f.reduce_only
        ]
        all_events = brackets.events() + events_from_tradelog(network)

        by_symbol: dict[str, list[tuple[Leg, bool, list[UserTrade]]]] = {}
        for name, symbol in pairs:
            try:
                trades = await _trades_for(network, name, symbol, since, now)
            except ExchangeError as exc:
                errors[f"{name}:{symbol}"] = str(exc)
                continue
            for opened, closed, seg_trades, start_qty in segments(trades, held[name].get(symbol, ZERO), since):
                leg = leg_from(name, opened, closed or now, seg_trades, start_qty)
                by_symbol.setdefault(symbol, []).append((leg, closed is not None, seg_trades))

        rounds: list[Round] = []
        used: set[int] = set()
        for symbol, items in by_symbol.items():
            trades_of = {id(leg): tr for leg, _, tr in items}
            symbol_events = _events_for(symbol, all_events)
            symbol_exits = [e for e in exits if e["symbol"] == symbol]
            for r in group_rounds(symbol, [(leg, closed) for leg, closed, _ in items]):
                apply_income(r, income, rates, used)
                for leg in r.legs:
                    liq = await get_adapter(leg.exchange).liquidations(
                        symbol, leg.closed_ms - 600_000, leg.closed_ms + 600_000
                    )
                    classify_exit(leg, symbol, trades_of[id(leg)], liq, symbol_exits, symbol_events)
                rounds.append(r)
        rounds.sort(key=lambda r: r.closed_ms, reverse=True)
        result = {"rounds": rounds, "errors": errors, "since": since}
        _cache = (time.time(), network, result)
        return result
