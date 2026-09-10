import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app import journal


@pytest.fixture(autouse=True)
def isolated_journal(tmp_path):
    """Каждому тесту — свой журнал.

    Без этого тесты охотника дописывали круги в настоящий файл истории, и в
    интерфейсе появлялись входы, которых не было.
    """
    journal.configure(tmp_path / "hunts.jsonl")
    yield
