import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app import journal


@pytest.fixture(autouse=True)
def isolated_journal(tmp_path, monkeypatch):
    """Каждому тесту — свой журнал, свои сторожа и мгновенные паузы.

    Без этого тесты охотника дописывали круги в настоящий файл истории, и в
    интерфейсе появлялись входы, которых не было. Сторожа из реестра прошлого
    теста блокировали бы пару в следующем, а сохранённые — попали бы в
    настоящий файл состояния.
    """
    from app import brackets, executor, network, protection, state

    journal.configure(tmp_path / "hunts.jsonl")
    # Состояние охот и задач в тестах на диск не пишем: иначе одна проверка
    # поднимала бы задачи другой
    state.configure(None)
    protection._guards.clear()
    protection._watchers.clear()
    protection.configure_store(tmp_path / "guards.json")
    monkeypatch.setattr(network, "guards_path", lambda net: tmp_path / f"guards-{net}.json")
    # Паузы нужны живым биржам, чтобы успеть отразить сделки; фейковым — нет
    monkeypatch.setattr(executor, "ORDER_LOOKUP_PAUSE_SEC", 0.0)
    monkeypatch.setattr(executor, "SETTLE_DELAY_SEC", 0.0)
    monkeypatch.setattr(protection, "CLOSE_SETTLE_SEC", 0.0)
    # Плечо, выставленное в одном тесте, не должно считаться выставленным в другом
    executor._leverage_set.clear()
    # Реестр коридоров TP/SL — тоже свой у каждого теста
    brackets._brackets.clear()
    monkeypatch.setattr(brackets, "_path", tmp_path / "brackets.json")
    yield
    protection.configure_store(None)
