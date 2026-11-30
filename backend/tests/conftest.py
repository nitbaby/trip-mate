import os

import pytest

os.environ["EMBEDDINGS"] = "hash"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIPMATE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("EMBEDDINGS", "hash")
    monkeypatch.setenv("VERIFIER_LLM_RESCUE", "false")  # same: the rescue has its own tests
    monkeypatch.setenv("ROUTER_LLM_FALLBACK", "false")  # existing tests script exact LLM turns; the fallback has its own tests
    monkeypatch.setenv("ROUTER_MODE", "rules")  # same: the default (llm) adds a router turn to every question; it has its own tests
    monkeypatch.setenv("ORCHESTRATOR", "false")  # the older tests script the router/composer flow; the orchestrator has its own tests
    monkeypatch.setenv("LLM_LOG", "false")  # on by default in the app; only tests/test_llm_log.py turns it on
    monkeypatch.setenv("LIVE_MODE", "mock")  # never hit the network from tests, whatever .env says
    from app import config

    config.get_settings.cache_clear()
    from app.main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        yield c
    config.get_settings.cache_clear()
