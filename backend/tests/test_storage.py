"""Папка данных: запись, метка и запрет торговли без неё."""

from __future__ import annotations

import os
from decimal import Decimal

import pytest

from app import storage


@pytest.fixture(autouse=True)
def clean_status():
    storage.reset()
    yield
    storage.reset()


def test_empty_folder_is_marked_fresh_once(tmp_path):
    first = storage.check(tmp_path / "data")
    again = storage.check(tmp_path / "data")

    assert first.writable and first.fresh
    assert again.writable and not again.fresh
    assert (tmp_path / "data" / storage.MARKER).exists()


def test_folder_with_history_but_no_marker_is_not_fresh(tmp_path):
    """Папка времён до метки: история есть — предупреждать не о чем."""
    (tmp_path / "hunts-mainnet.jsonl").write_text("{}\n", encoding="utf-8")

    result = storage.check(tmp_path)

    assert result.writable and not result.fresh


@pytest.mark.skipif(os.geteuid() == 0, reason="root пишет куда угодно")
def test_folder_without_write_access_is_reported(tmp_path):
    """Так выглядела пустая папка root, подсунутая вместо тома."""
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        result = storage.check(locked)
    finally:
        locked.chmod(0o700)

    assert not result.writable
    assert result.error


def test_trading_does_not_start_without_a_writable_data_folder():
    """Без папки данных не сохранятся ни журнал, ни сторожа — торговать нельзя."""
    from app.executor import SpreadJobConfig, start_job
    from app.network import SwitchRefused

    storage._status = storage.DataDirStatus("/app/data", writable=False, fresh=False, error="PermissionError")

    with pytest.raises(SwitchRefused, match="папка данных"):
        start_job(SpreadJobConfig(symbol="BTCUSDT", total_qty=Decimal("1"), part_qty=Decimal("1")))
