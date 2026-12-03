"""Orchestrator (agent/orchestrator.py) with scripted models: one ScriptedLLM per role, picked by the system prompt.
There is no keyword routing: every message reaches the orchestrator model, which decides; these tests pin what the CODE guarantees."""
import json

import pytest
from app.agent.orchestrator import MAX_STEPS

from tests.fakes import ScriptedLLM
from tests.test_multi import chat as _chat
from tests.test_multi import trip  # noqa: F401  (trip is a fixture)


@pytest.fixture(autouse=True)
def scripted_turns(monkeypatch):
    monkeypatch.setattr("app.agent.loop._prefetch", lambda agent, msg, mode="": None)  # every turn here is scripted


def chat(client, tid, message, llm, cid=None):
    return _chat(client, tid, message, llm, cid=cid, via=None)  # these tests script the orchestrator themselves


class Roles:
    """Dispatches each LLM call to the scripted model of its role (orchestrator, docs, live, itinerary)."""

    def __init__(self, orch=(), docs=(), live=(), itin=()):
        self.by = {"orchestrator": ScriptedLLM(orch), "documents agent": ScriptedLLM(docs),
                   "live information agent": ScriptedLLM(live), "itinerary agent": ScriptedLLM(itin)}

    async def turn(self, system, tools, messages, force_tool=None):
        key = next(k for k in self.by if f"TripMate's {k}" in system)
        async for x in self.by[key].turn(system, tools, messages, force_tool=force_tool):
            yield x


def starts(ev):
    return [e["agent"] for e in ev if e["type"] == "agent_start"]


def text(ev):
    return "".join(e["text"] for e in ev if e["type"] == "token")


def call(name, request, mode=None):
    return (name, {"request": request, **({"mode": mode} if mode else {})})


ADD = {"action": "create", "type": "reservation", "title": "Dinner", "start_at": "2026-12-02T19:00:00"}
LODGINGS = "When do I have to be out of my lodgings?"


def test_independent_specialists_run_in_one_step_then_the_orchestrator_answers(client, trip):
    llm = Roles(
        orch=[{"tools": [call("ask_documents", "What time is check-out?"), call("ask_live", "Weather in Tokyo")]},
              {"text": "Check-out is 11:00 AM [1]. Tokyo will be clear."}],
        docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}],
        live=[{"tools": [("get_weather", {"location": "Tokyo", "days": 2})]}, {"text": "Tokyo will be clear, 13C."}])
    ev = chat(client, trip, "What's the weather in Tokyo and what's the check-out time?", llm)
    s = starts(ev)
    assert s[0] == "orchestrator" and set(s[1:3]) == {"docs", "live"} and s[3] == "orchestrator"
    assert text(ev).startswith("Check-out is 11:00 AM [1]. Tokyo will be clear.")  # specialists' own text is not streamed
    assert next(e for e in ev if e["type"] == "verified")["unsupported"] == 0
    assert ev[-1]["llmCalls"] == 6 and ev[-1]["toolCalls"] == 2
    last = llm.by["orchestrator"].calls[1]["messages"][-1]["content"]  # the orchestrator saw both results in its second step
    assert [b["content"] for b in last] == ["Check-out is 11:00 AM [1].", "Tokyo will be clear, 13C."]


def test_dependent_chain_find_a_place_then_add_it(client, trip):
    q = "Find a vegetarian restaurant near my hotel and add dinner there at 7 PM on 2 December 2026 to my itinerary."
    add = {**ADD, "title": "Dinner at Ain Soph"}
    llm = Roles(
        orch=[{"tools": [call("ask_live", "Find a vegetarian restaurant near the hotel")]},
              {"tools": [call("ask_itinerary", "Add dinner at Ain Soph. Journey Shinjuku on 2026-12-02 at 19:00", "add")]},
              {"text": "Added dinner at Ain Soph on 2 December at 7 PM. You can undo it."}],
        live=[{"tools": [("search_places", {"location": "Shinjuku", "vegetarian": True})]}, {"text": "Ain Soph. Journey Shinjuku is vegan, 4.5 stars."}],
        itin=[{"tools": [("write_itinerary", add)]}, {"text": "Added Dinner at Ain Soph on 2026-12-02 at 19:00."}])
    ev = chat(client, trip, q, llm)
    assert starts(ev) == ["orchestrator", "live", "orchestrator", "itinerary", "orchestrator"]
    assert any(e["type"] == "itinerary_updated" for e in ev) and "NOT changed" not in text(ev)
    items = client.get(f"/api/trips/{trip}/itinerary").json()
    assert [i["title"] for i in items] == ["Dinner at Ain Soph"] and items[0]["source"] == "agent"
    assert "Ain Soph. Journey Shinjuku" in llm.by["itinerary agent"].calls[0]["messages"][-1]["content"]  # the place travelled through the request


def test_mode_add_forces_the_write_tool_and_mode_read_does_not(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "Add dinner on 2026-12-02 at 19:00", "add")]}, {"text": "Added."}],
                itin=[{"tools": [("write_itinerary", ADD)]}, {"text": "Added."}])
    chat(client, trip, "Add dinner tomorrow at 7", llm)
    first = llm.by["itinerary agent"].calls[0]
    assert first["force_tool"] == "write_itinerary" and [t["name"] for t in first["tools"]] == ["write_itinerary"]
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "What is planned on 2026-12-02?", "read")]}, {"text": "Nothing."}], itin=[{"text": "Nothing planned."}])
    chat(client, trip, "What is planned on the 2nd?", llm)
    assert llm.by["itinerary agent"].calls[0]["force_tool"] is None


@pytest.mark.parametrize("mode", [None, "delete", "ADD"])
def test_a_missing_or_unknown_mode_is_read_only(client, trip, mode):
    llm = Roles(orch=[{"tools": [("ask_itinerary", {"request": "Remove everything", **({"mode": mode} if mode else {})})]}, {"text": "Nothing."}],
                itin=[{"text": "Nothing planned."}])
    ev = chat(client, trip, "Clear my plan", llm)
    assert llm.by["itinerary agent"].calls[0]["force_tool"] is None and "NOT changed" not in text(ev)


def test_no_specialist_call_falls_back_to_the_documents_agent(client, trip):
    llm = Roles(orch=[{"text": "Check-out is at noon."}, {"text": "Check-out is 11:00 AM [1]."}],  # step 1: from memory, no call
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}])
    ev = chat(client, trip, LODGINGS, llm)
    assert starts(ev) == ["orchestrator", "docs", "orchestrator"] and "noon" not in text(ev)
    assert text(ev).startswith("Check-out is 11:00 AM [1].")


def test_the_answer_is_streamed_after_the_first_lookup_so_a_failure_keeps_it(client, trip):
    import anthropic
    import httpx

    err = anthropic.APIConnectionError(request=httpx.Request("POST", "http://x"))
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out")]}, {"text": "Check-out is 11", "raise": err}],
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}])
    ev = chat(client, trip, LODGINGS, llm, cid="partial")
    assert ev[-1]["type"] == "error" and text(ev).startswith("Check-o")  # the fake yields half the text, then fails
    saved = client.get(f"/api/trips/{trip}/conversations/partial/messages").json()
    assert saved[-1]["role"] == "assistant" and saved[-1]["content"].startswith("Check-o")


def test_empty_final_reply_falls_back_to_the_specialists_answer(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out time"), call("ask_live", "weather in Tokyo")]}, {"text": ""}],
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}], live=[{"text": "Clear."}])
    ev = chat(client, trip, LODGINGS, llm)
    assert text(ev).startswith("Check-out is 11:00 AM [1].") and "Clear." in text(ev)


def test_when_nothing_answers_the_traveler_never_sees_a_placeholder(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out time"), call("ask_live", "weather in Tokyo")]}, {"text": ""}],
                docs=[{"text": ""}], live=[{"text": ""}])
    ev = chat(client, trip, LODGINGS, llm)
    assert "(no answer)" not in text(ev) and "returned no answer" in text(ev)


def test_step_cap_forces_an_answer_without_tools(client, trip):
    more = {"tools": [call("ask_documents", "check-out time")]}
    doc = [{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}]
    llm = Roles(orch=[more] * (MAX_STEPS - 1) + [{"text": "Check-out is 11:00 AM [1]."}], docs=doc * (MAX_STEPS - 1))
    ev = chat(client, trip, LODGINGS, llm)
    calls = llm.by["orchestrator"].calls
    assert len(calls) == MAX_STEPS and calls[-1]["tools"] == [] and all(c["tools"] for c in calls[:-1])
    assert text(ev).startswith("Check-out is 11:00 AM [1].")


def test_a_tool_call_on_the_last_step_is_ignored_and_findings_are_shown(client, trip):
    more = {"tools": [call("ask_documents", "check-out time")]}
    llm = Roles(orch=[more] * MAX_STEPS, docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}] * (MAX_STEPS - 1))
    ev = chat(client, trip, LODGINGS, llm)
    assert text(ev).startswith("Check-out is 11:00 AM [1].") and ev[-1]["type"] == "done" and len(llm.by["orchestrator"].calls) == MAX_STEPS


def test_unknown_tool_gets_an_error_result(client, trip):
    llm = Roles(orch=[{"tools": [("ask_the_internet", {"request": "x"}), call("ask_documents", "check-out time")]}, {"text": "Check-out is 11:00 AM [1]."}],
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}])
    chat(client, trip, LODGINGS, llm)
    results = llm.by["orchestrator"].calls[1]["messages"][-1]["content"]
    assert results[0].get("is_error") and "Unknown tool" in json.loads(results[0]["content"])["error"] and not results[1].get("is_error")


def test_failed_write_is_reported_as_not_changed_even_if_the_orchestrator_says_added(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "Add dinner on 2026-12-02", "add")]}, {"text": "I've added dinner to your itinerary."}],
                itin=[{"tools": [("write_itinerary", {"action": "create", "type": "reservation"})]}, {"text": "Could not add it."}])
    ev = chat(client, trip, "What do I have planned, and add dinner on 2 December", llm)
    assert "The itinerary was NOT changed" in text(ev) and client.get(f"/api/trips/{trip}/itinerary").json() == []


def test_an_add_that_never_called_the_write_tool_is_flagged_even_if_the_text_does_not_claim_it(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "Add dinner on 2026-12-02 at 19:00", "add")]}, {"text": "Dinner is on the list for the 2nd."}],
                itin=[{"text": "Sure, dinner on the 2nd."}])  # no tool call, no "I've added"
    ev = chat(client, trip, "Put dinner on the 2nd", llm)
    assert "The itinerary was NOT changed" in text(ev) and client.get(f"/api/trips/{trip}/itinerary").json() == []


def test_forced_write_retries_once_when_the_model_claims_the_change_in_text(client, trip):
    add = {**ADD, "title": "Lunch", "start_at": "2026-12-01T12:30:00"}
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "Add lunch on 2026-12-01 at 12:30", "add")]}, {"text": "Added lunch at 12:30."}],
                itin=[{"text": "I've added Lunch at 12:30 PM."}, {"tools": [("write_itinerary", add)]}, {"text": "Added Lunch on 2026-12-01 at 12:30."}])
    ev = chat(client, trip, "Add lunch at 12:30 PM on 1 December 2026 to my itinerary.", llm)
    calls = llm.by["itinerary agent"].calls
    assert len(calls) == 3 and calls[1]["force_tool"] == "write_itinerary" and "Call write_itinerary now" in calls[1]["messages"][-1]["content"]
    assert "NOT changed" not in text(ev) and [i["title"] for i in client.get(f"/api/trips/{trip}/itinerary").json()] == ["Lunch"]


def test_forced_write_that_never_happens_still_gets_the_not_changed_note(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "Add lunch on 2026-12-01 at 12:30", "add")]}, {"text": "I've added Lunch."}],
                itin=[{"text": "I've added Lunch."}, {"text": "I've added Lunch."}])
    ev = chat(client, trip, "Add lunch at 12:30 PM on 1 December 2026 to my itinerary.", llm)
    assert "The itinerary was NOT changed" in text(ev) and client.get(f"/api/trips/{trip}/itinerary").json() == []


def test_a_reply_that_asks_for_missing_details_is_not_pushed_into_a_write(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "Add dinner at the friend's recommended place", "add")]}, {"text": "Which restaurant, and what time?"}],
                itin=[{"text": "Which restaurant, and what time? I don't have those details."}])  # one turn only: a retry would crash the script
    ev = chat(client, trip, "Add dinner at that place my friend recommended to my itinerary.", llm)
    assert "Which restaurant" in text(ev) and len(llm.by["itinerary agent"].calls) == 1
    assert client.get(f"/api/trips/{trip}/itinerary").json() == []


def test_tool_budget_is_shared_by_specialists_running_in_parallel(client, trip, monkeypatch):
    from app import config

    monkeypatch.setenv("MAX_TOOLS_PER_TURN", "1")
    config.get_settings.cache_clear()
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out"), call("ask_live", "weather in Tokyo")]}, {"text": "Done."}],
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "ok"}],
                live=[{"tools": [("get_weather", {"location": "Tokyo", "days": 1})]}, {"text": "ok"}])
    ev = chat(client, trip, "What's the weather in Tokyo and what's the check-out time?", llm)
    assert sorted(e["ok"] for e in ev if e["type"] == "tool_result") == [False, True]


def test_the_orchestrator_is_offered_exactly_the_three_specialist_tools_with_a_mode_enum(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out")]}, {"text": "ok"}], docs=[{"text": "ok"}])
    chat(client, trip, LODGINGS, llm)
    tools = {t["name"]: t for t in llm.by["orchestrator"].calls[0]["tools"]}
    assert set(tools) == {"ask_documents", "ask_live", "ask_itinerary"}
    assert tools["ask_itinerary"]["input_schema"]["properties"]["mode"]["enum"] == ["read", "add"]
    assert tools["ask_itinerary"]["input_schema"]["required"] == ["request", "mode"]


def test_the_orchestrator_prompt_carries_the_rules_the_eval_showed_it_needs(client, trip):
    """A contract test, not a quality test: the rules each failure in the 2026-12-02 eval led to are still in the prompt."""
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out")]}, {"text": "ok"}], docs=[{"text": "ok"}])
    chat(client, trip, LODGINGS, llm)
    system = llm.by["orchestrator"].calls[0]["system"]
    for needle in ("flight status and delays", "even when the question is about the traveler's own flight", "traveler's own words",
                   "[n] markers", "Do not fill the gap from your own knowledge", "Never answer from memory", "Examples"):
        assert needle in system, needle
    assert len(system.split()) < 450  # small models drop tool calls on long prompts
