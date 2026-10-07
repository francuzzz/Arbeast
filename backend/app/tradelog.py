"""Журнал торговых событий на диске.

Записи охотника, задач исполнителя и сторожей живут в памяти процесса и
обрезаются: у задачи остаются последние 200 строк, у охотника — последние
события. Первая боевая ночь 16–17.09.2026 показала, чем это плохо. Шесть
входов не состоялись, а понять почему по интерфейсу было нельзя: у каждой
задачи от начала лога остался только хвост «ждём: спред …». Вывод контейнера
не выручает, он тонет в строках доступа к API.

Поэтому каждая такая запись дублируется в отдельный файл в папке данных с
ротацией по размеру. Файл переживает перезапуск и выкладку.
"""

from __future__ import annotations

import logging
import logging.handlers
import time
from pathlib import Path

MAX_BYTES = 5 * 1024 * 1024
# Текущий файл и два архива — около 15 МБ: на неделю разборов хватает, а диск
# на прод-машине маленький
BACKUP_COUNT = 2

_logger = logging.getLogger("arbeast.trade")
_logger.setLevel(logging.INFO)
_logger.propagate = False


class _UtcFormatter(logging.Formatter):
    converter = time.gmtime


_path: Path | None = None


def paths() -> list[Path]:
    """Файлы журнала, от старого к новому: ротация держит предыдущий в .1."""
    if _path is None:
        return []
    return [p for p in (_path.with_name(_path.name + ".1"), _path) if p.exists()]


def configure(path: str | Path) -> None:
    global _path
    for handler in list(_logger.handlers):
        _logger.removeHandler(handler)
        handler.close()
    path = Path(path)
    _path = path
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
    )
    handler.setFormatter(_UtcFormatter("%(asctime)s.%(msecs)03dZ %(message)s", "%Y-%m-%d %H:%M:%S"))
    _logger.addHandler(handler)


def write(kind: str, ident: str, message: str) -> None:
    """Одна строка: сеть, кто пишет (hunter/job/guard), его id и сообщение."""
    if not _logger.handlers:
        return
    from .network import current

    try:
        _logger.info("%s %s %s %s", current(), kind, ident[:8], message)
    except Exception:  # журнал — вспомогательный, торговлю он ронять не должен
        pass
