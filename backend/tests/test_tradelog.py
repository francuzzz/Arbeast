"""Журнал торговых событий на диске."""

from __future__ import annotations

from app import tradelog
from app.executor import SpreadJob, SpreadJobConfig
from decimal import Decimal


def test_job_notes_land_in_the_file(tmp_path):
    path = tmp_path / "trade.log"
    tradelog.configure(path)
    try:
        job = SpreadJob(id="4af27f07abcdef", config=SpreadJobConfig(symbol="ZECUSDT", total_qty=Decimal("0.023"), part_qty=Decimal("0.023")))
        job.note("binance: BUY IOC по 1309.36 исполнен на 0 из 0.023")
    finally:
        for handler in list(tradelog._logger.handlers):
            tradelog._logger.removeHandler(handler)
            handler.close()

    line = path.read_text(encoding="utf-8").strip()
    assert " job 4af27f07 ZECUSDT: binance: BUY IOC по 1309.36" in line
    assert line.endswith("исполнен на 0 из 0.023")


def test_without_configuration_nothing_is_written(tmp_path):
    job = SpreadJob(id="x", config=SpreadJobConfig(symbol="ZECUSDT", total_qty=Decimal("1"), part_qty=Decimal("1")))
    job.note("никуда")
    assert not list(tmp_path.iterdir())
