import json

from tests.fakes import ScriptedLLM
from tests.test_agent import chat, trip  # noqa: F401  (trip is a fixture)


def read_log(client):
    from app import config

    p = config.get_settings().tripmate_data_dir / "llm_log.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def test_log_can_be_switched_off(client, trip):  # the fixture sets LLM_LOG=false, as a user would in .env
    chat(client, trip, "What time is check-out?", ScriptedLLM([{"text": "11:00 AM."}]), cid="nolog")
    assert read_log(client) == []


def test_log_records_llm_calls_and_tool_calls(client, trip, monkeypatch):
    from app import config

    monkeypatch.setenv("LLM_LOG", "true")
    config.get_settings.cache_clear()
    chat(client, trip, "What time is check-out?", ScriptedLLM([{"text": "Check-out is 11:00 AM [1]."}]), cid="log1")
    rows = read_log(client)
    everything = [r for r in rows if r["kind"] == "llm"]
    assert [r["agent"] for r in everything] == ["orchestrator", "docs", "orchestrator"]  # every call is logged with its agent
    assert all(r["prompt_version"] for r in everything)
    llm = [r for r in everything if r["agent"] == "docs"]
    tools = [r for r in rows if r["kind"] == "tool"]
    assert len(llm) == 1 and llm[0]["agent"] == "docs" and llm[0]["conversation_id"] == "log1" and llm[0]["trip_id"] == trip
    from app.agent.prompt import PROMPT_VERSION

    assert llm[0]["prompt_version"] == PROMPT_VERSION
    assert "documents agent" in llm[0]["system"] and llm[0]["tools_offered"] == ["search_docs"]
    assert llm[0]["reply_text"].startswith("Check-out is 11:00 AM") and llm[0]["error"] is None and llm[0]["seconds"] >= 0
    assert any("passage" in m or "check-out" in m.lower() for m in llm[0]["messages"])  # the prefetched search result went in
    assert tools and tools[0]["name"] == "search_docs" and tools[0]["prefetched"] is True and tools[0]["ok"] is True
    assert "trip_id" in tools[0]["args"]  # the backend-injected trip id is what really ran


def test_log_records_a_failed_llm_call_and_keeps_the_error(client, trip, monkeypatch):
    import anthropic
    import httpx

    from app import config

    monkeypatch.setenv("LLM_LOG", "true")
    config.get_settings.cache_clear()
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "http://x"))
    chat(client, trip, "What time is check-out?", ScriptedLLM([{"text": "Partial", "raise": err}]), cid="log2")
    llm = [r for r in read_log(client) if r["kind"] == "llm"]
    assert llm and "APIConnectionError" in llm[-1]["error"] and llm[-1]["reply_text"] == "Par"  # the part streamed before the failure


def test_log_rotates_when_too_big(client, trip, monkeypatch):
    from app import config

    monkeypatch.setenv("LLM_LOG", "true")
    monkeypatch.setenv("LLM_LOG_MAX_MB", "0")  # every write is over the limit
    config.get_settings.cache_clear()
    chat(client, trip, "What time is check-out?", ScriptedLLM([{"text": "11 AM."}]), cid="log3")
    chat(client, trip, "What time is check-in?", ScriptedLLM([{"text": "3 PM."}]), cid="log4")
    d = config.get_settings().tripmate_data_dir
    assert (d / "llm_log.jsonl.1").exists() and (d / "llm_log.jsonl").exists()
