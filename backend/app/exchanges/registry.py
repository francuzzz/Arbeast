"""Реестр адаптеров: по одному живому клиенту на биржу за процесс."""

from __future__ import annotations

from ..config import get_settings
from .aster import AsterFutures
from .base import ExchangeAdapter, ExchangeError
from .stream import MarketStream

_adapters: dict[str, ExchangeAdapter] = {}
_streams: dict[str, MarketStream] = {}


ALL_EXCHANGES = ("binance", "aster", "bybit", "gate", "hyperliquid")


def is_enabled(name: str) -> bool:
    """Включена ли биржа флагом <ИМЯ>_ENABLED в .env."""
    return bool(getattr(get_settings(), f"{name}_enabled", False))


def _build(name: str) -> ExchangeAdapter:
    from ..network import is_mainnet

    s = get_settings()
    mainnet = is_mainnet()
    if name in ALL_EXCHANGES and not is_enabled(name):
        raise ExchangeError(name, f"{name} выключен — {name.upper()}_ENABLED=true в .env")
    if name == "binance":
        from .binance import BinanceFutures

        return BinanceFutures(
            api_key=s.binance_mainnet_api_key if mainnet else s.binance_api_key,
            api_secret=s.binance_mainnet_api_secret if mainnet else s.binance_api_secret,
            testnet=not mainnet,
            timeout=s.http_timeout,
            recv_window=s.recv_window,
            # Переопределение хоста — только для тестнета, который Binance
            # уже переносил. Боевой хост подменять нельзя.
            base_url="" if mainnet else s.binance_base_url,
        )
    if name == "aster":
        return AsterFutures(
            user=s.aster_mainnet_user if mainnet else s.aster_user,
            signer=s.aster_mainnet_signer if mainnet else s.aster_signer,
            private_key=s.aster_mainnet_private_key if mainnet else s.aster_private_key,
            testnet=not mainnet,
            timeout=s.http_timeout,
        )
    if name == "bybit":
        from .bybit import BybitFutures

        return BybitFutures(
            testnet=not mainnet,
            timeout=s.http_timeout,
            api_key=s.bybit_mainnet_api_key if mainnet else s.bybit_api_key,
            api_secret=s.bybit_mainnet_api_secret if mainnet else s.bybit_api_secret,
        )
    if name == "gate":
        from .gate import GateFutures

        return GateFutures(
            testnet=not mainnet,
            timeout=s.http_timeout,
            api_key=s.gate_mainnet_api_key if mainnet else s.gate_api_key,
            api_secret=s.gate_mainnet_api_secret if mainnet else s.gate_api_secret,
        )
    if name == "hyperliquid":
        from .hyperliquid import HyperliquidFutures

        return HyperliquidFutures(
            testnet=not mainnet,
            timeout=s.http_timeout,
            address=s.hyperliquid_mainnet_address if mainnet else s.hyperliquid_address,
            private_key=s.hyperliquid_mainnet_private_key if mainnet else s.hyperliquid_private_key,
        )
    raise ExchangeError(name, "неизвестная биржа")


def register_adapter(name: str, adapter: ExchangeAdapter) -> None:
    """Подменяет адаптер — используется в тестах."""
    _adapters[name.lower()] = adapter


def reset_adapters() -> None:
    _adapters.clear()
    _streams.clear()


def get_adapter(name: str) -> ExchangeAdapter:
    name = name.lower()
    if name not in _adapters:
        _adapters[name] = _build(name)
    return _adapters[name]


def get_stream(name: str) -> MarketStream | None:
    """Живой стакан биржи. None, если у адаптера нет адреса стрима."""
    name = name.lower()
    if name not in _streams:
        adapter = get_adapter(name)
        if not adapter.ws_url:
            return None
        _streams[name] = MarketStream(name, adapter.ws_url)
    return _streams[name]


def list_adapters() -> list[str]:
    """Биржи в работе — по флагам <ИМЯ>_ENABLED. Через этот список их
    подхватывают сканер, анализатор, сборщики истории, балансы и позиции."""
    return [name for name in ALL_EXCHANGES if is_enabled(name)]


async def close_all() -> None:
    for stream in _streams.values():
        await stream.close()
    _streams.clear()
    for adapter in _adapters.values():
        await adapter.close()
    _adapters.clear()
