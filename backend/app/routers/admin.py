"""Служебные ручки: передача работы между экземплярами и диагностика памяти."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter

from .. import activation

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _state() -> dict:
    return {
        "role": activation.role(),
        "active": activation.is_active(),
        "savedRole": activation.saved_role(),
    }


@router.get("/state")
async def state() -> dict:
    return _state()


@router.post("/activate")
async def activate() -> dict:
    """Принять работу: сторожа, прерванные задачи и сборщики.

    Повторный вызов ничего не ломает: если экземпляр уже работает, он просто
    подтверждает это.
    """
    from ..main import take_over

    if not activation.is_active():
        await take_over()
    return _state()


@router.post("/drain")
async def drain() -> dict:
    """Отдать работу: остановить всё, что торгует и пишет на диск.

    Состояние охот и задач остаётся на диске, сторожа — в своём файле: их
    поднимет тот экземпляр, который примет работу следующим.
    """
    from ..main import stand_down

    if activation.is_active():
        await stand_down()
    return _state()


@router.get("/memory")
async def memory(types: bool = False) -> dict:
    """Чем занята память процесса.

    19.09.2026 экземпляр в Токио набрал 2.9 ГБ, утянул машину в своп и был убит
    ядром; сторожа к тому моменту отвечали по сорок секунд. Ручка показывает
    размер процесса и, если включено слежение, самые растущие места в коде.

    Перепись объектов (`types=true`) обходит всю кучу и на большом процессе
    занимает секунды, поэтому по умолчанию выключена и считается в потоке —
    сторожа не должны ждать диагностику.
    """
    import tracemalloc

    out: dict = {"rssMb": _rss_mb(), "tracing": tracemalloc.is_tracing()}
    if types:
        out.update(await asyncio.to_thread(_census))
    if tracemalloc.is_tracing():
        current, peak = tracemalloc.get_traced_memory()
        out["tracedMb"] = round(current / 1048576, 1)
        out["tracedPeakMb"] = round(peak / 1048576, 1)
        out["growth"] = await asyncio.to_thread(_growth)
    return out


def _rss_mb() -> float | None:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return None


def _census() -> dict:
    """Самые многочисленные типы в куче. Считает только то, что видит сборщик:
    массивы, байты и числа сюда не попадают — их ищут слежением."""
    import gc
    from collections import Counter

    objects = gc.get_objects()
    by_type = Counter(type(o).__name__ for o in objects)
    return {
        "objects": len(objects),
        "garbage": len(gc.garbage),
        "counts": gc.get_count(),
        "top": [{"type": name, "count": n} for name, n in by_type.most_common(20)],
    }


_baseline = None


def _growth(limit: int = 25) -> list[dict]:
    """Где прибавилось с последнего снимка: файл, строка, сколько мегабайт."""
    import tracemalloc

    global _baseline
    snapshot = tracemalloc.take_snapshot()
    stats = snapshot.compare_to(_baseline, "lineno") if _baseline else snapshot.statistics("lineno")
    _baseline = snapshot
    rows = []
    for stat in stats[:limit]:
        frame = stat.traceback[0]
        rows.append(
            {
                "where": f"{frame.filename}:{frame.lineno}",
                "mb": round(getattr(stat, "size_diff", stat.size) / 1048576, 2),
                "blocks": getattr(stat, "count_diff", stat.count),
            }
        )
    return rows


@router.post("/memory/trace")
async def memory_trace(on: bool = True) -> dict:
    """Включить или выключить слежение за выделением памяти.

    Слежение замедляет процесс, поэтому по умолчанию выключено и включается
    руками, когда память снова начала расти.
    """
    import tracemalloc

    global _baseline
    if on:
        if not tracemalloc.is_tracing():
            tracemalloc.start(15)
        _baseline = tracemalloc.take_snapshot()
    else:
        tracemalloc.stop()
        _baseline = None
    return {"tracing": tracemalloc.is_tracing()}
