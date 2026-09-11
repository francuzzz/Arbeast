"""Журнал охоты: что охотник сделал и чем это кончилось.

Состояние охотника живёт в памяти процесса, и первый же перезапуск стёр историю
первого круга целиком — вместе с тем, сколько он принёс. Журнал пишется на диск.

Формат — строки JSON, по строке на событие, дописыванием в конец. Причина
такая: обрыв на середине портит одну последнюю строку, а не весь файл, и
прочитать журнал можно глазами без всякого инструмента. База данных ради
десятка записей в день была бы тяжелее задачи.

Круг (round) — один заход охотника от входа до закрытия. Открывается событием
`entry`, закрывается `exit`; при чтении события сворачиваются в круги по id.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

logger = logging.getLogger(__name__)

ZERO = Decimal(0)


@dataclass
class Round:
    """Один заход: вход, и чем он кончился."""

    id: str                       # совпадает с id задачи входа
    hunter_id: str
    symbol: str
    long_exchange: str
    short_exchange: str
    qty: Decimal
    leg_notional: Decimal
    leverage: int
    entry_ts: float
    entry_net_pct: Decimal
    entry_gross_pct: Decimal
    # Спред за круг на входе. None у записей, сделанных до появления метрики:
    # переписывать историю задним числом нельзя, там его никто не считал.
    entry_round_pct: Decimal | None = None
    # Круг следопыта: всё посчитано, но ордеров не было. Такие круги нельзя
    # складывать с настоящими — иначе итог журнала превращается в выдумку.
    dry: bool = False
    # Заполняется при закрытии круга
    exit_ts: float | None = None
    exit_reason: str | None = None
    filled: bool = False          # состоялся ли вход вообще
    net_usdt: Decimal | None = None
    realized_usdt: Decimal | None = None
    funding_usdt: Decimal | None = None
    commissions: dict[str, Decimal] = field(default_factory=dict)
    # Входят ли комиссии в чужих активах в `net_usdt`. У кругов, записанных до
    # того, как мы научились их пересчитывать, — нет, и итог у них завышен.
    foreign_fees_included: bool = False

    @property
    def is_closed(self) -> bool:
        return self.exit_ts is not None

    @property
    def duration_sec(self) -> float | None:
        return None if self.exit_ts is None else self.exit_ts - self.entry_ts


@dataclass
class HuntSummary:
    """Сводка по журналу.

    Считается только по закрытым и состоявшимся кругам: незакрытый круг ещё
    ничего не заработал, а несостоявшийся вход не является ни выигрышем, ни
    проигрышем — он просто не случился.

    Настоящие круги и круги следопыта суммируются раздельно: смешать их
    значило бы приписать себе деньги, которых не было.
    """

    rounds: int = 0
    closed: int = 0
    unfilled: int = 0
    wins: int = 0
    losses: int = 0
    net_usdt: Decimal = ZERO
    best_usdt: Decimal | None = None
    worst_usdt: Decimal | None = None
    commissions: dict[str, Decimal] = field(default_factory=dict)
    avg_duration_sec: float | None = None

    @property
    def win_rate_pct(self) -> Decimal:
        scored = self.wins + self.losses
        return ZERO if scored == 0 else Decimal(self.wins) / Decimal(scored) * 100


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


_path: Path | None = None


def configure(path: str | Path) -> None:
    """Куда писать журнал. Каталог создаётся при первой записи."""
    global _path
    _path = Path(path)


def _file() -> Path:
    if _path is None:
        configure("data/hunts.jsonl")
    assert _path is not None
    return _path


def _append(event: dict) -> None:
    """Дописывает событие.

    Журнал — вспомогательная запись, а не условие торговли: сбой записи не
    должен ронять охоту, поэтому ошибка только логируется.
    """
    try:
        path = _file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("журнал охоты не записан: %s", exc)


def record_entry(
    *,
    round_id: str,
    hunter_id: str,
    symbol: str,
    long_exchange: str,
    short_exchange: str,
    qty: Decimal,
    leg_notional: Decimal,
    leverage: int,
    entry_net_pct: Decimal,
    entry_gross_pct: Decimal,
    entry_round_pct: Decimal | None = None,
    dry: bool = False,
    ts: float | None = None,
) -> None:
    _append(
        {
            "event": "entry",
            "id": round_id,
            "hunterId": hunter_id,
            "ts": ts if ts is not None else time.time(),
            "symbol": symbol,
            "longExchange": long_exchange,
            "shortExchange": short_exchange,
            "qty": str(qty),
            "legNotional": str(leg_notional),
            "leverage": leverage,
            "netPct": str(entry_net_pct),
            "grossPct": str(entry_gross_pct),
            "roundPct": str(entry_round_pct) if entry_round_pct is not None else None,
            "dry": dry,
        }
    )


def record_exit(
    *,
    round_id: str,
    reason: str,
    filled: bool,
    net_usdt: Decimal | None = None,
    realized_usdt: Decimal | None = None,
    funding_usdt: Decimal | None = None,
    commissions: dict[str, Decimal] | None = None,
    foreign_fees_included: bool = False,
    ts: float | None = None,
) -> None:
    _append(
        {
            "event": "exit",
            "id": round_id,
            "ts": ts if ts is not None else time.time(),
            "reason": reason,
            "filled": filled,
            "netUsdt": str(net_usdt) if net_usdt is not None else None,
            "realizedUsdt": str(realized_usdt) if realized_usdt is not None else None,
            "fundingUsdt": str(funding_usdt) if funding_usdt is not None else None,
            "commissions": {a: str(v) for a, v in (commissions or {}).items()},
            "foreignFeesIncluded": foreign_fees_included,
        }
    )


def load_rounds(limit: int | None = None) -> list[Round]:
    """Читает журнал и сворачивает события в круги, свежие первыми.

    Битую строку пропускаем, а не падаем: она может остаться от обрыва записи,
    и терять из-за неё всю историю было бы неправильно.
    """
    path = _file()
    if not path.exists():
        return []

    rounds: dict[str, Round] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        logger.warning("журнал охоты не прочитан: %s", exc)
        return []

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
            if event.get("event") == "entry":
                rounds[event["id"]] = Round(
                    id=event["id"],
                    hunter_id=event.get("hunterId", ""),
                    symbol=event["symbol"],
                    long_exchange=event["longExchange"],
                    short_exchange=event["shortExchange"],
                    qty=Decimal(event["qty"]),
                    leg_notional=Decimal(event.get("legNotional", "0")),
                    leverage=int(event.get("leverage", 0)),
                    entry_ts=float(event["ts"]),
                    entry_net_pct=Decimal(event["netPct"]),
                    entry_gross_pct=Decimal(event["grossPct"]),
                    entry_round_pct=_dec(event.get("roundPct")),
                    dry=bool(event.get("dry")),
                )
            elif event.get("event") == "exit":
                found = rounds.get(event["id"])
                if found is None:
                    # Закрытие круга, начало которого не сохранилось, — считать
                    # по нему нечего, но и падать не из-за чего.
                    continue
                found.exit_ts = float(event["ts"])
                found.exit_reason = event.get("reason")
                found.filled = bool(event.get("filled"))
                found.net_usdt = _dec(event.get("netUsdt"))
                found.realized_usdt = _dec(event.get("realizedUsdt"))
                found.funding_usdt = _dec(event.get("fundingUsdt"))
                found.foreign_fees_included = bool(event.get("foreignFeesIncluded"))
                found.commissions = {
                    a: Decimal(v) for a, v in (event.get("commissions") or {}).items()
                }
        except (KeyError, ValueError, TypeError) as exc:
            logger.warning("строка журнала пропущена: %s", exc)

    ordered = sorted(rounds.values(), key=lambda r: r.entry_ts, reverse=True)
    return ordered[:limit] if limit else ordered


def summarize(rounds: list[Round]) -> HuntSummary:
    out = HuntSummary(rounds=len(rounds))
    durations: list[float] = []
    scored: list[Decimal] = []

    for r in rounds:
        if not r.is_closed:
            continue
        out.closed += 1
        if not r.filled:
            out.unfilled += 1
            continue
        if r.duration_sec is not None:
            durations.append(r.duration_sec)
        for asset, amount in r.commissions.items():
            out.commissions[asset] = out.commissions.get(asset, ZERO) + amount
        if r.net_usdt is None:
            continue
        scored.append(r.net_usdt)
        out.net_usdt += r.net_usdt
        if r.net_usdt >= 0:
            out.wins += 1
        else:
            out.losses += 1

    if scored:
        out.best_usdt, out.worst_usdt = max(scored), min(scored)
    if durations:
        out.avg_duration_sec = sum(durations) / len(durations)
    return out
