"""Передача работы между экземплярами при выкладке без простоя."""

from __future__ import annotations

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
