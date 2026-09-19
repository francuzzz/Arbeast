"""Состояние работающих охотников и задач на диске.

Сторожа переживали перезапуск с самого начала — их состояние пишется в файл и
поднимается при старте. Охотники и задачи исполнителя жили только в памяти, и
каждая выкладка их снимала: 19.09.2026 ручной залив на 龙虾USDT исчез молча,
а охотника приходилось запускать заново после каждого обновления.

Хранилище намеренно простое: SQLite рядом с остальными данными, по строке на
запись. Redis здесь не нужен — процесс один, данных мало, а лишний контейнер
на машине с гигабайтом памяти стоил бы дороже пользы.

Восстановление подчиняется двум правилам:

* **Своя сеть.** Запись помнит, в какой сети создана: задачи боя не оживут в
  тестовой сети и наоборот.
* **Сначала сверка, потом ордера.** Восстанавливаются только задачи, которые
  ещё не отправили ни одного ордера. Та, что прервалась посреди залива, не
  продолжается сама: её ноги разбирают сторож и сверка позиций, а в журнале
  остаётся запись о том, что случилось.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import fields, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS live (
    kind TEXT NOT NULL,        -- hunter | job
    id TEXT NOT NULL,
    network TEXT NOT NULL,
    status TEXT NOT NULL,
    config TEXT NOT NULL,      -- JSON настроек
    extra TEXT NOT NULL,       -- JSON остального состояния
    updated REAL NOT NULL,
    PRIMARY KEY (kind, id)
) WITHOUT ROWID;
"""


def dump_config(config: Any) -> str:
    """Настройки в JSON: Decimal — строкой, чтобы не терять точность."""
    out: dict[str, Any] = {}
    for f in fields(config):
        value = getattr(config, f.name)
        if isinstance(value, Decimal):
            value = str(value)
        elif isinstance(value, (list, tuple)):
            value = [str(v) if isinstance(v, Decimal) else v for v in value]
        elif value is not None and not isinstance(value, (str, int, float, bool, dict)):
            continue   # задачи и прочие живые объекты на диск не идут
        out[f.name] = value
    return json.dumps(out, ensure_ascii=False)


def load_config(cls: type, raw: str) -> Any:
    """Настройки из JSON обратно в объект. Поля, которых уже нет, отбрасываются."""
    if not is_dataclass(cls):
        raise TypeError(f"{cls} не dataclass")
    known = {f.name: f for f in fields(cls)}
    kwargs: dict[str, Any] = {}
    for name, value in json.loads(raw).items():
        field = known.get(name)
        if field is None or value is None:
            if field is not None:
                kwargs[name] = None
            continue
        annotation = str(field.type)
        if "Decimal" in annotation:
            kwargs[name] = Decimal(str(value))
        else:
            kwargs[name] = value
    return cls(**kwargs)


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def save(self, kind: str, id: str, network: str, status: str, config: str, extra: dict | None = None) -> None:
        import time

        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO live VALUES (?,?,?,?,?,?,?)",
                (kind, id, network, status, config, json.dumps(extra or {}, ensure_ascii=False), time.time()),
            )

    def delete(self, kind: str, id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM live WHERE kind = ? AND id = ?", (kind, id))

    def load(self, kind: str, network: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, status, config, extra FROM live WHERE kind = ? AND network = ? ORDER BY updated",
                (kind, network),
            ).fetchall()
        return [{"id": r[0], "status": r[1], "config": r[2], "extra": json.loads(r[3] or "{}")} for r in rows]


_store: StateStore | None = None


def configure(path: Path | str | None) -> None:
    """Куда писать состояние. None — не писать вовсе (тесты)."""
    global _store
    _store = StateStore(Path(path)) if path else None


def store() -> StateStore | None:
    return _store


def save(kind: str, id: str, status: str, config: Any, extra: dict | None = None) -> None:
    if _store is None:
        return
    from .network import current

    try:
        _store.save(kind, id, current(), status, dump_config(config), extra)
    except Exception as exc:   # хранилище — страховка, торговлю оно ронять не должно
        logger.warning("состояние %s %s не сохранено: %s", kind, id[:8], exc)


def forget(kind: str, id: str) -> None:
    if _store is None:
        return
    try:
        _store.delete(kind, id)
    except Exception as exc:
        logger.warning("состояние %s %s не удалено: %s", kind, id[:8], exc)


def saved(kind: str, network: str) -> list[dict[str, Any]]:
    if _store is None:
        return []
    try:
        return _store.load(kind, network)
    except Exception as exc:
        logger.warning("состояние %s не прочитано: %s", kind, exc)
        return []
