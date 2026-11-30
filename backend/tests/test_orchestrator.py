"""Orchestrator (agent/orchestrator.py) with scripted models: one ScriptedLLM per role, picked by the system prompt."""
import pytest
from app.agent.orchestrator import MAX_STEPS

from tests.fakes import ScriptedLLM
from tests.test_multi import chat, trip  # noqa: F401  (trip is a fixture)


@pytest.fixture(autouse=True)
def scripted_turns(monkeypatch):
    monkeypatch.setattr("app.agent.loop._prefetch", lambda agent, msg: None)  # every turn here is scripted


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


def call(name, request):
    return (name, {"request": request})


def test_a_question_one_rule_settles_skips_the_orchestrator(client, trip):
    llm = Roles(docs=[{"tools": [("search_docs", {"query": "check-out time breakfast"})]}, {"text": "Check-out is 11:00 AM [1]."}])
    ev = chat(client, trip, "What time is check-out?", llm)
    assert starts(ev) == ["docs"] and ev[-1]["llmCalls"] == 2  # no orchestrator call
    assert text(ev).startswith("Check-out is 11:00 AM")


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
    # the orchestrator saw both results in its second step
    last = llm.by["orchestrator"].calls[1]["messages"][-1]["content"]
    assert [b["content"] for b in last] == ["Check-out is 11:00 AM [1].", "Tokyo will be clear, 13C."]


def test_dependent_chain_find_a_place_then_add_it(client, trip):
    q = "Find a vegetarian restaurant near my hotel and add dinner there at 7 PM on 2 December 2026 to my itinerary."
    add = {"action": "create", "type": "reservation", "title": "Dinner at Ain Soph", "start_at": "2026-12-02T19:00:00"}
    llm = Roles(
        orch=[{"tools": [call("ask_live", "Find a vegetarian restaurant near the hotel")]},
              {"tools": [call("ask_itinerary", "Add dinner at Ain Soph. Journey Shinjuku on 2026-12-02 at 19:00")]},
              {"text": "Added dinner at Ain Soph on 2 December at 7 PM. You can undo it."}],
        live=[{"tools": [("search_places", {"location": "Shinjuku", "vegetarian": True})]}, {"text": "Ain Soph. Journey Shinjuku is vegan, 4.5 stars."}],
        itin=[{"tools": [("write_itinerary", add)]}, {"text": "Added Dinner at Ain Soph on 2026-12-02 at 19:00."}])
    ev = chat(client, trip, q, llm)
    assert starts(ev) == ["orchestrator", "live", "orchestrator", "itinerary", "orchestrator"]
    assert any(e["type"] == "itinerary_updated" for e in ev) and "NOT changed" not in text(ev)
    items = client.get(f"/api/trips/{trip}/itinerary").json()
    assert [i["title"] for i in items] == ["Dinner at Ain Soph"] and items[0]["source"] == "agent"
    # the itinerary specialist got the place from the earlier step, through the orchestrator's request
    assert "Ain Soph. Journey Shinjuku" in llm.by["itinerary agent"].calls[0]["messages"][-1]["content"]
    assert llm.by["itinerary agent"].calls[0]["force_tool"] == "write_itinerary"  # an "Add ..." request still forces the write


def test_no_specialist_call_falls_back_to_the_rule_route(client, trip):
    llm = Roles(orch=[{"text": "Check-out is at noon."}],  # step 1: from memory, no call
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}])
    ev = chat(client, trip, "When do I have to be out of my lodgings?", llm)  # no rule matches: the default route is the documents agent
    assert starts(ev) == ["orchestrator", "docs"]  # one read-only specialist: it answers directly
    assert "noon" not in text(ev) and text(ev).startswith("Check-out is 11:00 AM [1].")


def test_empty_final_reply_falls_back_to_the_specialists_answer(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out time"), call("ask_live", "weather in Tokyo")]}, {"text": ""}],
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}], live=[{"text": "Clear."}])
    ev = chat(client, trip, "When do I have to be out of my lodgings?", llm)
    assert text(ev).startswith("Check-out is 11:00 AM [1].") and "Clear." in text(ev)


def test_step_cap_forces_an_answer_without_tools(client, trip):
    first = {"tools": [call("ask_documents", "check-out time"), call("ask_live", "weather in Tokyo")]}  # two specialists: no passthrough
    more = {"tools": [call("ask_documents", "check-out time")]}
    doc = [{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}]
    llm = Roles(orch=[first] + [more] * (MAX_STEPS - 2) + [{"text": "Check-out is 11:00 AM [1]."}],
                docs=doc * (MAX_STEPS - 1), live=[{"text": "Clear."}])
    ev = chat(client, trip, "When do I have to be out of my lodgings?", llm)
    calls = llm.by["orchestrator"].calls
    assert len(calls) == MAX_STEPS and calls[-1]["tools"] == [] and all(c["tools"] for c in calls[:-1])
    assert text(ev).startswith("Check-out is 11:00 AM [1].")


def test_a_tool_call_on_the_last_step_is_ignored_and_findings_are_shown(client, trip):
    first = {"tools": [call("ask_documents", "check-out time"), call("ask_live", "weather in Tokyo")]}
    more = {"tools": [call("ask_documents", "check-out time")]}
    llm = Roles(orch=[first] + [more] * (MAX_STEPS - 1),
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}] * (MAX_STEPS - 1), live=[{"text": "Clear."}])
    ev = chat(client, trip, "When do I have to be out of my lodgings?", llm)
    assert text(ev).startswith("Check-out is 11:00 AM [1].") and ev[-1]["type"] == "done" and len(llm.by["orchestrator"].calls) == MAX_STEPS


def test_unknown_tool_gets_an_error_result(client, trip):
    llm = Roles(orch=[{"tools": [("ask_the_internet", {"request": "x"}), call("ask_documents", "check-out time")]}, {"text": "Check-out is 11:00 AM [1]."}],
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}])
    chat(client, trip, "When do I have to be out of my lodgings?", llm)
    results = llm.by["orchestrator"].calls[1]["messages"][-1]["content"]
    assert results[0].get("is_error") and "Unknown tool" in results[0]["content"] and not results[1].get("is_error")


def test_failed_write_is_reported_as_not_changed_even_if_the_orchestrator_says_added(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "Add dinner on 2026-12-02")]}, {"text": "I've added dinner to your itinerary."}],
                itin=[{"tools": [("write_itinerary", {"action": "create", "type": "reservation"})]}, {"text": "Could not add it."}])
    ev = chat(client, trip, "What do I have planned, and add dinner on 2 December", llm)
    assert "The itinerary was NOT changed" in text(ev) and client.get(f"/api/trips/{trip}/itinerary").json() == []


def test_tool_budget_is_shared_by_specialists_running_in_parallel(client, trip, monkeypatch):
    from app import config

    monkeypatch.setenv("MAX_TOOLS_PER_TURN", "1")
    config.get_settings.cache_clear()
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out"), call("ask_live", "weather in Tokyo")]}, {"text": "Done."}],
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "ok"}],
                live=[{"tools": [("get_weather", {"location": "Tokyo", "days": 1})]}, {"text": "ok"}])
    ev = chat(client, trip, "What's the weather in Tokyo and what's the check-out time?", llm)
    results = [e["ok"] for e in ev if e["type"] == "tool_result"]
    assert sorted(results) == [False, True]


def test_one_read_only_specialist_answers_the_traveler_directly_keeping_its_citation(client, trip):
    # the paraphrase case: no rule matches, the model asks only the documents agent -> its answer is streamed as it is
    llm = Roles(orch=[{"tools": [call("ask_documents", "hotel check-out time")]}],  # no second orchestrator turn is scripted
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}])
    ev = chat(client, trip, "When do I have to be out of my lodgings?", llm)
    assert starts(ev) == ["orchestrator", "docs"] and text(ev).startswith("Check-out is 11:00 AM [1].")
    assert "citation" in [e["type"] for e in ev] and ev[-1]["llmCalls"] == 3
    # the specialist saw the traveler's own words, not the orchestrator's rewording
    assert "lodgings" in llm.by["documents agent"].calls[0]["messages"][-1]["content"]


def test_an_add_request_is_never_passed_through_to_one_specialist(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_live", "find a place")]}, {"tools": [call("ask_itinerary", "Add dinner on 2026-12-02 at 19:00")]}, {"text": "Done."}],
                live=[{"text": "Ain Soph."}],
                itin=[{"tools": [("write_itinerary", {"action": "create", "type": "reservation", "title": "Dinner", "start_at": "2026-12-02T19:00:00"})]}, {"text": "Added."}])
    ev = chat(client, trip, "Find a vegetarian restaurant near my hotel and add dinner there at 7 PM on 2 December 2026 to my itinerary.", llm)
    assert starts(ev) == ["orchestrator", "live", "orchestrator", "itinerary", "orchestrator"] and text(ev) == "Done."


def test_forced_write_retries_once_when_the_model_answers_in_text(client, trip):
    # the model wrote "I've added it" without calling the tool
    add = {"action": "create", "type": "reservation", "title": "Lunch", "start_at": "2026-12-01T12:30:00"}
    llm = Roles(itin=[{"text": "I've added Lunch at 12:30 PM."}, {"tools": [("write_itinerary", add)]}, {"text": "Added Lunch on 2026-12-01 at 12:30."}])
    ev = chat(client, trip, "Add lunch at 12:30 PM on 1 December 2026 to my itinerary.", llm)
    calls = llm.by["itinerary agent"].calls
    assert len(calls) == 3 and calls[1]["force_tool"] == "write_itinerary" and "Call write_itinerary now" in calls[1]["messages"][-1]["content"]
    assert "I've added Lunch at 12:30 PM." not in text(ev) and "NOT changed" not in text(ev)  # the false first answer was never shown
    assert [i["title"] for i in client.get(f"/api/trips/{trip}/itinerary").json()] == ["Lunch"]


def test_forced_write_that_never_happens_shows_the_text_and_the_not_changed_note(client, trip):
    llm = Roles(itin=[{"text": "I've added Lunch."}, {"text": "I've added Lunch."}])
    ev = chat(client, trip, "Add lunch at 12:30 PM on 1 December 2026 to my itinerary.", llm)
    assert "I've added Lunch." in text(ev) and "The itinerary was NOT changed" in text(ev)
    assert client.get(f"/api/trips/{trip}/itinerary").json() == []


def test_a_reply_that_asks_for_missing_details_is_not_pushed_into_a_write(client, trip):
    llm = Roles(itin=[{"text": "Which restaurant, and what time? I don't have those details."}])  # one turn only: a retry would crash the script
    ev = chat(client, trip, "Add dinner at that place my friend recommended to my itinerary.", llm)
    assert "Which restaurant" in text(ev) and len(llm.by["itinerary agent"].calls) == 1
    assert client.get(f"/api/trips/{trip}/itinerary").json() == []


def test_a_question_plus_an_add_goes_through_the_orchestrator(client, trip):
    add = {"action": "create", "type": "reservation", "title": "Lunch", "start_at": "2026-12-01T12:30:00"}
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "What is planned on 2026-12-01?"), call("ask_itinerary", "Add lunch on 2026-12-01 at 12:30")]},
                      {"text": "On 1 December: nothing yet. I added Lunch at 12:30. You can undo it."}],
                itin=[{"text": "Nothing is planned."}, {"tools": [("write_itinerary", add)]}, {"text": "Added Lunch."}])
    ev = chat(client, trip, "What is already planned for 1 December, and also add lunch at 12:30 PM that day.", llm)
    assert starts(ev)[0] == "orchestrator" and "Lunch" in text(ev) and any(e["type"] == "itinerary_updated" for e in ev)


def test_lookups_the_rules_require_run_before_an_itinerary_call_the_model_made_too_early(client, trip):
    add = {"action": "create", "type": "note", "title": "Check out", "start_at": "2026-12-06T11:00:00"}
    llm = Roles(orch=[{"tools": [call("ask_itinerary", "Add a reminder to check out at the hotel's check-out time on 2026-12-06")]},  # skipped the lookup
                      {"tools": [call("ask_itinerary", "Add a reminder to check out on 2026-12-06 at 11:00")]}, {"text": "Added."}],
                docs=[{"tools": [("search_docs", {"query": "check-out"})]}, {"text": "Check-out is 11:00 AM [1]."}],
                itin=[{"tools": [("write_itinerary", add)]}, {"text": "Added."}])
    ev = chat(client, trip, "Add a reminder to check out of the hotel on 6 December 2026 at the hotel's check-out time.", llm)
    assert starts(ev) == ["orchestrator", "docs", "orchestrator", "itinerary", "orchestrator"]  # docs first, then the add
    assert [i["title"] for i in client.get(f"/api/trips/{trip}/itinerary").json()] == ["Check out"]


def test_a_multi_intent_message_is_not_passed_through_to_one_specialist(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_documents", "return flight time")]}, {"tools": [call("ask_live", "is JL 43 delayed")]}, {"text": "11:55, on time."}],
                docs=[{"tools": [("search_docs", {"query": "return flight"})]}, {"text": "Departs 11:55 [1]."}], live=[{"text": "On time."}])
    ev = chat(client, trip, "When does my return flight leave, and is it delayed?", llm)
    assert starts(ev) == ["orchestrator", "docs", "orchestrator", "live", "orchestrator"] and text(ev) == "11:55, on time."


def test_orchestrator_is_asked_once_to_finish_an_add_it_stopped_to_ask_about(client, trip):
    add = {"action": "create", "type": "reservation", "title": "Dinner at Ain Soph", "start_at": "2026-12-02T19:00:00"}
    llm = Roles(orch=[{"tools": [call("ask_live", "vegetarian restaurant near the hotel")]},
                      {"text": "I found two. Which one do you want?"},                       # stopped to ask
                      {"tools": [call("ask_itinerary", "Add dinner at Ain Soph on 2026-12-02 at 19:00")]}, {"text": "Added dinner at Ain Soph."}],
                live=[{"text": "Ain Soph (4.5) and Falafel Garden (4.2)."}],
                itin=[{"tools": [("write_itinerary", add)]}, {"text": "Added."}])
    ev = chat(client, trip, "Find a vegetarian restaurant near my hotel and add dinner there at 7 PM on 2 December 2026 to my itinerary.", llm)
    assert "Which one do you want" not in text(ev) and text(ev) == "Added dinner at Ain Soph."
    assert "best-rated" in llm.by["orchestrator"].calls[2]["messages"][-1]["content"]
    assert [i["title"] for i in client.get(f"/api/trips/{trip}/itinerary").json()] == ["Dinner at Ain Soph"]


def test_a_lookup_the_rules_require_is_run_before_the_orchestrator_answers(client, trip):
    # the model asked only the documents about "is it delayed?" and was about to answer without the live agent
    llm = Roles(orch=[{"tools": [call("ask_documents", "return flight time")]}, {"text": "11:55. No delay info."}, {"text": "11:55 and on time."}],
                docs=[{"tools": [("search_docs", {"query": "return flight"})]}, {"text": "Departs 11:55 [1]."}], live=[{"text": "JL 43 is on time."}])
    ev = chat(client, trip, "When does my return flight leave, and is it delayed?", llm)
    assert starts(ev) == ["orchestrator", "docs", "orchestrator", "live", "orchestrator"] and text(ev) == "11:55 and on time."


def test_when_nothing_answers_the_traveler_never_sees_a_placeholder(client, trip):
    llm = Roles(orch=[{"tools": [call("ask_documents", "check-out time"), call("ask_live", "weather in Tokyo")]}, {"text": ""}],
                docs=[{"text": ""}], live=[{"text": ""}])
    ev = chat(client, trip, "When do I have to be out of my lodgings?", llm)
    assert "(no answer)" not in text(ev) and "returned no answer" in text(ev)
