"""Переключение сети: тестовая или боевая."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..config import get_settings
from ..exchanges import get_adapter, list_adapters
from ..network import SwitchRefused, current, switch

router = APIRouter(prefix="/api/network", tags=["network"])


class SwitchRequest(BaseModel):
    network: str


def _state() -> dict:
    network = current()
    return {
        "network": network,
        # Торговля на бою разрешена только снятым предохранителем. Даже тогда
        # охотник на боевой сети — пока только следопыт.
        "mainnetTradingAllowed": get_settings().allow_mainnet,
        "keys": {name: get_adapter(name).has_credentials for name in list_adapters()},
    }


@router.get("")
async def get_network() -> dict:
    return _state()


@router.post("")
async def set_network(req: SwitchRequest) -> dict:
    try:
        await switch(req.network.lower())  # type: ignore[arg-type]
    except SwitchRefused as exc:
        raise HTTPException(
            status_code=409,
            detail=f"сеть сейчас не переключить — {exc}. Остановите их и повторите",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _state()
