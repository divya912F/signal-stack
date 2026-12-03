import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.update({"CRAWL_PER_HOST_DELAY_SECONDS": "0", "LLM_MIN_INTERVAL_SECONDS": "0", "SCHEDULER_ENABLED": "0",
                   "USE_DDGS": "0", "NEWS_PROVIDER": "google", "LLM_CACHE": "1"})

from signalstack import config, db, extract, fetch, llm, search  # noqa: E402

extract.trafilatura = None  # deterministic extraction in tests
from fakes import FakeLLM, FakeWeb, fake_search  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("DB_PATH", raising=False)
    config.reload_settings()
    db.close()
    db.init_db()
    web, model = FakeWeb(), FakeLLM()
    fetch.set_transport(web.transport)
    fetch._RETRY_WAIT = 0
    search.set_search_override(fake_search)
    llm.set_override(model)
    yield {"web": web, "llm": model, "tmp": tmp_path}
    llm.set_override(None)
    search.set_search_override(None)
    fetch.set_transport(None)
    db.close()
