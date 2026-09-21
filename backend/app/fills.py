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
from dataclasses import asdict, dataclass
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
            out.append(FillRecord(**{k: v for k, v in data.items() if k in known}))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        if len(out) >= limit:
            break
    out.sort(key=lambda r: r.ts, reverse=True)
    return out
