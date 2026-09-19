"""Рабочий экземпляр и запасной: кто из двух сейчас торгует.

Выкладка раньше останавливала единственный процесс, и позиции на десятки
секунд оставались без сторожей. Теперь рядом поднимается второй экземпляр,
прогревается в режиме ожидания и принимает работу за секунду-другую.

Правило одно и жёсткое: **в каждый момент работает ровно один**. Запасной
ничего не сторожит, не охотится, не собирает историю и не пишет на диск — он
только отвечает на чтение. Два активных экземпляра означали бы двух сторожей
на одной позиции и два закрытия подряд.

Кто активен, помнит файл `active-role` в папке данных. Он же решает, что
делать после перезагрузки машины: экземпляр своей роли включается сам,
чужой остаётся ждать.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MARKER = "active-role"

_role = "a"
# По умолчанию экземпляр считает себя рабочим: в ожидание его переводит только
# запуск с чужой ролью. Иначе процесс, поднятый вне пары (тесты, разовый
# скрипт), молча отказывался бы торговать.
_active = True
_data_dir: Path | None = None


def configure(role: str, data_dir: Path | str | None) -> None:
    global _role, _data_dir
    _role = role or "a"
    _data_dir = Path(data_dir) if data_dir else None


def role() -> str:
    return _role


def is_active() -> bool:
    return _active


def _marker_path() -> Path | None:
    return _data_dir / MARKER if _data_dir else None


def saved_role() -> str | None:
    """Чья очередь работать по записи на диске. None — записи ещё нет."""
    path = _marker_path()
    if path is None or not path.exists():
        return None
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("отметку активного экземпляра не прочитать: %s", exc)
        return None
    return value or None


def should_start_active() -> bool:
    """Включаться ли при старте: своя роль записана или записи нет вовсе."""
    saved = saved_role()
    return saved is None or saved == _role


def mark_active() -> None:
    """Записать на диск, что теперь работает этот экземпляр."""
    global _active
    _active = True
    path = _marker_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_role, encoding="utf-8")
    except OSError as exc:
        logger.warning("отметку активного экземпляра не записать: %s", exc)


def mark_standby() -> None:
    """Экземпляр уходит в ожидание. Отметку на диске не трогаем: её пишет тот,
    кто принимает работу, — иначе после перезагрузки не включился бы никто."""
    global _active
    _active = False
