import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    """Tests must never call an external LLM, even if a key is in the environment."""
    monkeypatch.delenv("COACH_LLM_API_KEY", raising=False)


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    path = tmp_path / "chess_coach_test.sqlite3"
    monkeypatch.setenv("CHESS_COACH_DB", str(path))
    from app.db import init_db

    init_db()
    return path
