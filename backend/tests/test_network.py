"""Переключение сети: тестовая или боевая."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app import history, network
from app.exchanges import get_adapter, reset_adapters

D = Decimal


@pytest.fixture(autouse=True)
def fresh_network():
    """Каждый тест стартует в тестнете, без адаптеров и без работающих задач.

    Реестры охотников, сторожей и задач общие на процесс, и соседние тестовые
    модули оставляют в них живых сторожей. Переключение сети их честно видит и
    отказывает — поэтому здесь реестры очищаются на время теста и
    восстанавливаются после.
    """
    from app import executor, hunter, protection

    saved = (dict(protection._guards), dict(hunter._hunters), dict(executor._jobs))
    protection._guards.clear()
    hunter._hunters.clear()
    executor._jobs.clear()
    reset_adapters()
    network._current = "testnet"
    yield
    reset_adapters()
    network._current = "testnet"
    for registry, backup in zip(
        (protection._guards, hunter._hunters, executor._jobs), saved
    ):
        registry.clear()
        registry.update(backup)


def test_process_starts_in_testnet_by_default():
    network._current = None
    assert network.current() == "testnet"


def test_adapters_follow_the_network():
    """Смешанный режим невозможен: обе биржи всегда в одной сети."""
    assert get_adapter("binance").is_testnet and get_adapter("aster").is_testnet

    network._current = "mainnet"
    reset_adapters()
    assert not get_adapter("binance").is_testnet
    assert not get_adapter("aster").is_testnet


def test_mainnet_never_borrows_testnet_keys(monkeypatch):
    """Боевой адаптер не должен подхватить тестовые ключи.

    Общие поля на обе сети опасны: ключ, положенный не туда, торговал бы
    не в той сети, где показывает интерфейс.
    """
    from app import config

    settings = config.get_settings()
    monkeypatch.setattr(settings, "binance_api_key", "testnet-key")
    monkeypatch.setattr(settings, "binance_api_secret", "testnet-secret")
    monkeypatch.setattr(settings, "binance_mainnet_api_key", "")
    monkeypatch.setattr(settings, "binance_mainnet_api_secret", "")

    network._current = "mainnet"
    reset_adapters()
    assert get_adapter("binance").has_credentials is False


async def test_switch_rebuilds_adapters_and_clears_market_data(tmp_path, monkeypatch):
    from app import config
    from app.pnl import _price_cache

    monkeypatch.setattr(config.get_settings(), "journal_path", str(tmp_path / "hunts.jsonl"))
    old = get_adapter("binance")
    history._series[("BTCUSDT", "binance", "aster")] = history.deque([object()])
    _price_cache["ASTERUSDT"] = (0.0, D("1"))

    await network.switch("mainnet")

    assert network.current() == "mainnet"
    assert get_adapter("binance") is not old, "клиент старой сети не должен остаться"
    assert not get_adapter("binance").is_testnet
    assert history._series == {}, "точки другого рынка смешивать нельзя"
    assert _price_cache == {}


async def test_each_network_writes_its_own_journal(tmp_path, monkeypatch):
    """Круги тестнета и боя в одном итоге дали бы сумму, которой не было."""
    from app import config, journal

    monkeypatch.setattr(config.get_settings(), "journal_path", str(tmp_path / "hunts.jsonl"))

    await network.switch("mainnet")
    assert journal._file() == tmp_path / "hunts-mainnet.jsonl"

    await network.switch("testnet")
    assert journal._file() == tmp_path / "hunts-testnet.jsonl"


async def test_switch_is_refused_while_a_guard_watches(monkeypatch):
    """Сторож после переключения спросил бы позицию уже в другой сети.

    Увидел бы пустоту, решил бы, что позицию закрыли, — а настоящая осталась
    бы без защиты.
    """
    from app import protection
    from app.protection import Guard, GuardConfig, GuardStatus

    guard = Guard(id="g", config=GuardConfig(symbol="BTCUSDT"))
    guard.status = GuardStatus.WATCHING
    protection._guards["g"] = guard
    try:
        with pytest.raises(network.SwitchRefused, match="BTCUSDT"):
            await network.switch("mainnet")
        assert network.current() == "testnet", "отказ не должен ничего менять"
    finally:
        protection._guards.pop("g", None)


def test_live_hunting_on_mainnet_needs_allow_mainnet(monkeypatch):
    """Живой охотник на боевой сети — только при ALLOW_MAINNET, следопыт — всегда."""
    from app.config import get_settings
    from app.hunter import HunterConfig

    network._current = "mainnet"
    monkeypatch.setattr(get_settings(), "allow_mainnet", False)
    live = HunterConfig(take_profit_pct=D("0.2"))
    with pytest.raises(ValueError, match="ALLOW_MAINNET"):
        live.validate()
    HunterConfig(take_profit_pct=D("0.2"), dry_run=True).validate()

    monkeypatch.setattr(get_settings(), "allow_mainnet", True)
    live.validate()


async def test_switch_forgets_the_old_network_symbol_list(tmp_path, monkeypatch):
    """Список пар кэшируется на десять минут, а у сетей он разный.

    Без очистки сканер после переключения на бой отдавал 17 пар тестнета
    вместо 396 боевых — и охотник обходил бы не тот рынок.
    """
    from app import config, scanner, spread

    monkeypatch.setattr(config.get_settings(), "journal_path", str(tmp_path / "hunts.jsonl"))
    scanner._symbols_cache[("binance", "aster")] = (10**12, ["BTCUSDT"])
    scanner._price_cache[("binance", "BTCUSDT")] = (10**12, D("1"))
    spread._funding_cache[("binance", "BTCUSDT")] = (10**12, object())

    await network.switch("mainnet")

    assert scanner._symbols_cache == {}
    assert scanner._price_cache == {}
    assert spread._funding_cache == {}
