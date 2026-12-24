import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _isolate_breaker(tmp_path, monkeypatch):
    monkeypatch.setenv("GUZHI_BREAKER_PAUSE_FILE", str(tmp_path / ".batch_paused"))
    from valuation_expert import llm_breaker as b
    b.reset()
    yield
    b.reset()
