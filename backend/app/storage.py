"""Папка данных: журнал охоты и состояние сторожей.

Однажды Docker Desktop перезапустился и поднял контейнеры раньше, чем
подключилась папка из WSL. Вместо данных в контейнер попала пустая папка
root, куда бэкенд не мог писать. История охоты выглядела пустой, хотя журнал
на диске был цел, — а новые круги и состояние сторожей писать было некуда.
С включённой торговлей это значило бы потерянную защиту позиций.

Поэтому при старте папка проверяется:

* **запись** — пробный файл создаётся и удаляется. Не вышло — торговля не
  запускается, а `/api/health` и интерфейс показывают причину;
* **метка** `.arbeast-data` — ставится в папку при первом запуске. Если метки
  нет и папка пустая, это либо первый запуск, либо подмена пустой папкой.
  Отличить одно от другого изнутри нельзя, поэтому интерфейс об этом
  предупреждает: истории нет — проверьте, подключился ли том.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

MARKER = ".arbeast-data"


@dataclass(frozen=True)
class DataDirStatus:
    path: str
    writable: bool
    # Метки не было и папка пустая: первый запуск — или подменённая папка
    fresh: bool
    error: str | None = None


_status: DataDirStatus | None = None


def check(path: str | Path) -> DataDirStatus:
    """Проверяет папку данных и запоминает результат для health и запуска торговли."""
    global _status
    folder = Path(path)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / f".write-test-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        _status = DataDirStatus(
            str(folder), writable=False, fresh=False, error=f"{type(exc).__name__}: {exc}"
        )
        return _status

    marker = folder / MARKER
    fresh = False
    if not marker.exists():
        # Данные без метки — просто папка времён до метки, а не новая
        fresh = not any(child.name != MARKER for child in folder.iterdir())
        marker.write_text(f"создана {time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8")
    _status = DataDirStatus(str(folder), writable=True, fresh=fresh)
    return _status


def status() -> DataDirStatus | None:
    """Результат последней проверки; None — проверки не было (тесты)."""
    return _status


def reset() -> None:
    global _status
    _status = None
