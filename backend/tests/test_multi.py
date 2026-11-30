import json
import time

import pytest
from app.agent.router import matched_any, parse_intents, route, widen_fallback
from app.agent.verify import failed_claims, numbers_present, parse_verdicts, verify_citations

from tests.fakes import ScriptedLLM
from tests.test_agent import HOTEL, Q_HOTEL, RULES, types

FLIGHT = (b"Passenger: A\nFlight: JL 44\nDeparts: London Heathrow, 30 November 2026, 6:00 PM\n"
          b"Check-in closes 60 minutes before departure.\n")


@pytest.fixture
def trip(client):
    tid = client.post("/api/trips", json={"name": "Tokyo", "destinations": ["Tokyo"], "start_date": "2026-11-30",
                                          "end_date": "2026-12-06", "timezone": "Asia/Tokyo"}).json()["id"]
    for name, data in (("hotel.txt", HOTEL), ("rules.txt", RULES), ("flight.txt", FLIGHT)):
        did = client.post(f"/api/trips/{tid}/documents", files={"file": (name, data)}).json()["id"]
        for _ in range(50):
            if client.get(f"/api/trips/{tid}/documents/{did}/status").json()["status"] == "ready":
                break
            time.sleep(0.1)
    return tid


def chat(client, tid, message, llm, cid=None):
    client.app.state.llm = llm
    events = []
    with client.stream("POST", f"/api/trips/{tid}/chat", json={"message": message, "conversationId": cid}) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:]))
    return events


def test_verifier_marker_after_an_attribution_sentence_and_iso_dates():
    """Found by the eval set: 'fact. This is based on the documents [1].' and '2026-11-30' vs '30 November 2026' were rejected."""
    refs = {1: {"text": "Visitors may bring in 400 cigarettes and 3 bottles of alcohol (760 ml each) duty-free."},
            2: {"text": "Departs: London Heathrow (LHR) Terminal 3, 30 November 2026, 6:00 PM"}}
    ok = "You can bring in 3 bottles of alcohol (760 ml each) duty-free. This information is based on the customs rules in the documents [1]."
    assert verify_citations(ok, refs) == {"1": True}
    wrong = "You can bring in 5 bottles of alcohol (760 ml each) duty-free. This information is based on the customs rules in the documents [1]."
    assert verify_citations(wrong, refs) == {"1": False}  # the previous sentence is checked too: a wrong number still fails
    assert verify_citations("The flight departs on 2026-11-30 at 6:00 PM [2].", refs) == {"2": True}
    assert verify_citations("The flight departs on 2026-11-29 at 6:00 PM [2].", refs) == {"2": False}


# ---------- router ----------
@pytest.mark.parametrize("q,expected", [
    ("What time is check-out, and does the hotel include breakfast?", ["docs"]),
    ("Is my 6 PM flight delayed?", ["live"]),
    ("What's the rule for bringing medication into Japan?", ["docs"]),
    ("Find a vegetarian place near my hotel that's open now.", ["live"]),
    ("Add a dinner reservation at 8 PM to tomorrow's itinerary.", ["itinerary"]),
    ("What's on my itinerary today?", ["itinerary"]),
    ("What's the weather in Tokyo and what's the check-out time?", ["docs", "live"]),
    ("hi", ["docs"]),
    ("What is the Wi-Fi password at the airport lounge?", ["docs"]),
    # found by the eval set: "rain" used to match inside "trains", and guide/flight-document questions went to live only
    ("When do the trains stop running at night?", ["docs"]),
    ("Which terminal do I fly from at Heathrow?", ["docs", "live"]),
    ("Any tips for eating vegetarian in Tokyo?", ["docs", "live"]),
    ("How heavy can my checked bag be?", ["docs"]),
    ("Will it rain tomorrow?", ["live"]),
])
def test_router(q, expected):
    assert route(q) == expected


# ---------- verifier ----------
def test_verifier_flags_wrong_numbers_and_wrong_passages():
    refs = {1: {"text": "Check-out: 11:00 AM on 6 December 2026\nBreakfast is included, served daily 6:30 AM to 10:00 AM"},
            2: {"text": "Wi-Fi is free in all rooms."}}
    assert verify_citations("Check-out is at 11:00 AM [1].", refs) == {"1": True}
    assert verify_citations("Check-out is at 9:00 AM [1].", refs) == {"1": False}        # number not in evidence
    assert verify_citations("The pool opens at sunrise [2].", refs) == {"2": False}      # wrong passage
    flight = {1: {"text": "Flight: JL 44 Departs: London Heathrow 6:00 PM"}}
    claim = "Flight JL 44 is delayed 35 minutes [1]."
    assert verify_citations(claim, flight) == {"1": False}  # the delay is not in the passage...
    live = ['{"delay_minutes": 35, "status": "delayed"}']
    assert verify_citations(claim, flight, evidence=live) == {"1": True}  # ...but is in the live tool result


def test_verifier_real_gemini_answers():
    """Regression: answers recorded from live Gemini that an earlier, stricter verifier wrongly rejected."""
    hotel = {
        1: {"text": "Breakfast is included for up to 2 guests, served daily 6:30 AM to 10:00 AM in the 2nd floor restaurant.\n"
                    "Late check-out until 1:00 PM is available for 3,000 JPY, subject to availability."},
        2: {"text": "Check-in: 3:00 PM on 1 December 2026\nCheck-out: 11:00 AM on 6 December 2026\nRoom: Superior Double"},
    }
    two_facts = ("Check-out is at 11:00 AM [2], and breakfast is included for up to 2 guests, served daily from "
                 "6:30 AM to 10:00 AM in the 2nd-floor restaurant [1].")
    assert verify_citations(two_facts, hotel) == {"1": True, "2": True}
    # swapping the markers must fail: each half now points at the wrong passage
    swapped = two_facts.replace("[2]", "[X]").replace("[1]", "[2]").replace("[X]", "[1]")
    assert verify_citations(swapped, hotel) == {"1": False, "2": False}

    flight = {2: {"text": "Flight: JL 44\nDeparts: London Heathrow (LHR) Terminal 3, 30 November 2026, 6:00 PM"}}
    live = [('{"flight": "JL44", "status": "delayed", "delay_minutes": 35, "gate": "114", "terminal": "3", '
            '"scheduled_departure": "2026-11-30T18:00:00", "estimated_departure": "2026-11-30T18:35:00"}')]
    answer = ("Your 6:00 PM flight **JL 44** from London Heathrow is currently **delayed by 35 minutes** [2].\n"
              "* **Estimated Departure:** 6:35 PM (Gate 114, Terminal 3) [2]")
    assert verify_citations(answer, flight, evidence=live) == {"2": True}
    assert verify_citations("Estimated departure is 7:10 PM [2].", flight, evidence=live) == {"2": False}  # invented time


# ---------- single specialist ----------
def _hash_friendly_prefetch(monkeypatch):
    """Tests use the hash embedder, which scores long natural-language queries low: prefetch a keyword query instead."""
    monkeypatch.setattr("app.agent.loop._prefetch", lambda agent, msg: ("search_docs", {"query": Q_HOTEL}) if agent == "docs" else None)


def test_docs_agent_answers_directly_with_verified_citation(client, trip, monkeypatch):
    _hash_friendly_prefetch(monkeypatch)
    llm = ScriptedLLM([{"text": "Check-out is 11:00 AM and breakfast is included [1]."}])  # search_docs is prefetched
    ev = chat(client, trip, "What time is check-out, and does the hotel include breakfast?", llm)
    t = types(ev)
    assert t[0] == "agent_start" and ev[0]["agent"] == "docs" and ev[0]["label"] == "Documents agent"
    assert all(e.get("agent") == "docs" for e in ev if e["type"] in ("tool_start", "tool_result"))
    assert "agent_end" in t and t[-1] == "done"
    assert next(e for e in ev if e["type"] == "verified") == {"type": "verified", "checked": 1, "unsupported": 0}
    assert "citation" in t and next(e for e in ev if e["type"] == "confidence")["level"] == "high"
    done = ev[-1]
    assert done["llmCalls"] == 1 and done["toolCalls"] == 1  # prefetched search, no router/composer calls
    # the docs agent only sees its own tool, with a role-specific prompt
    assert [t["name"] for t in llm.calls[0]["tools"]] == ["search_docs"]
    assert "Documents agent" not in llm.calls[0]["system"] and "documents agent" in llm.calls[0]["system"]


def test_auto_cite_attaches_only_passages_that_support_the_answer():
    from app.agent.verify import auto_cite

    refs = {1: {"text": "Hotel: Shinjuku Granbell Hotel Check-in: 3:00 PM on 1 December 2026 Check-out: 11:00 AM on 6 December 2026"},
            2: {"text": "Breakfast is included for up to 2 guests, served daily 6:30 AM to 10:00 AM in the 2nd floor restaurant."},
            3: {"text": "JAPAN ENTRY RULES: Most prescription medicine may be brought into Japan up to a one-month supply."}}
    # a real Mistral-7B answer from the eval: right facts, no [n] markers
    real = ("The check-out time is at 11:00 AM, as stated in the hotel confirmation document. "
            "Breakfast is included, served daily from 6:30 AM to 10:00 AM in the 2nd floor restaurant.")
    assert set(auto_cite(real, refs)) == {"1", "2"}                      # both supporting passages, never the unrelated one [3]
    assert auto_cite("Check-out is at 9:45 PM at the Granbell Hotel.", refs) == []   # a wrong time is not attributed to a passage
    assert auto_cite("The police number in Japan is 110.", refs) == []   # nothing retrieved supports it
    assert auto_cite("Sure! Happy to help.", refs) == []                 # too short to attribute
    assert len(auto_cite(real, refs, limit=1)) == 1


def test_answer_without_markers_gets_sources_line_and_no_unsourced_note(client, trip, monkeypatch):
    _hash_friendly_prefetch(monkeypatch)
    llm = ScriptedLLM([{"text": "Check-out is 11:00 AM and breakfast is included for up to 2 guests."}])  # no [1], like Mistral
    ev = chat(client, trip, "What time is check-out, and does the hotel include breakfast?", llm)
    text = "".join(e["text"] for e in ev if e["type"] == "token")
    assert text.rstrip().endswith("Sources: [1]") and "Not found in your documents" not in text
    assert "citation" in types(ev) and next(e for e in ev if e["type"] == "confidence")["level"] == "high"
    assert next(e for e in ev if e["type"] == "verified") == {"type": "verified", "checked": 1, "unsupported": 0}


def test_unsupported_unmarked_answer_is_not_auto_cited(client, trip, monkeypatch):
    _hash_friendly_prefetch(monkeypatch)
    llm = ScriptedLLM([{"text": "Check-out is at 9:45 PM and the hotel has a rooftop swimming pool open all night."}])
    ev = chat(client, trip, "What time is check-out?", llm)
    text = "".join(e["text"] for e in ev if e["type"] == "token")
    assert "Sources:" not in text and "citation" not in types(ev)
    assert next(e for e in ev if e["type"] == "confidence")["level"] == "low" and "Not found in your documents" in text


def test_unsupported_citation_is_dropped_and_confidence_lowered(client, trip):
    llm = ScriptedLLM([{"text": "Check-out is at 9:45 PM [1]."}])  # wrong time: not in the passage
    ev = chat(client, trip, "What time is check-out?", llm)
    assert next(e for e in ev if e["type"] == "verified")["unsupported"] == 1
    assert "citation" not in types(ev)
    assert next(e for e in ev if e["type"] == "confidence")["level"] == "low"


def test_live_agent_has_live_tools_and_docs_lookup(client, trip):
    llm = ScriptedLLM([{"tools": [("get_flight_status", {"flight_number": "JL44", "date": "2026-11-30"})]},
                       {"text": "JL 44 is delayed by 35 minutes."}])
    ev = chat(client, trip, "Is my 6 PM flight delayed?", llm)
    assert ev[0]["agent"] == "live"
    assert {t["name"] for t in llm.calls[0]["tools"]} == {"search_docs", "get_flight_status", "get_weather",
                                                              "search_places", "convert_currency"}
    assert [e["summary"] for e in ev if e["type"] == "tool_result"][1] == "JL44 delayed by 35 min"


def test_agent_cannot_call_tools_outside_its_allowlist(client, trip):
    llm = ScriptedLLM([{"tools": [("write_itinerary", {"action": "create", "type": "note", "title": "x",
                                                      "start_at": "2026-12-02T20:00:00"})]},
                       {"text": "I can't change the itinerary."}])
    ev = chat(client, trip, "What does my hotel confirmation say?", llm)  # routed to docs
    tr = [e for e in ev if e["type"] == "tool_result"][-1]
    assert tr["ok"] is False and "not available" in tr["summary"]
    assert client.get(f"/api/trips/{trip}/itinerary").json() == []
    assert "itinerary_updated" not in types(ev)


def test_itinerary_agent_writes_with_undo(client, trip):
    llm = ScriptedLLM([{"tools": [("write_itinerary", {"action": "create", "type": "reservation", "title": "Dinner",
                                                      "start_at": "2026-12-02T20:00:00"})]},
                       {"text": "Added dinner. You can undo it."}])
    ev = chat(client, trip, "Add a dinner reservation at 8 PM tomorrow", llm)
    assert ev[0]["agent"] == "itinerary"
    assert llm.calls[0]["force_tool"] == "write_itinerary" and llm.calls[1]["force_tool"] is None  # forced on step 1 only
    up = next(e for e in ev if e["type"] == "itinerary_updated")
    assert client.post(f"/api/trips/{trip}/undo/{up['undoId']}").status_code == 200
    assert "confidence" not in types(ev)


# ---------- compound question: parallel specialists + composer ----------
def test_compound_question_runs_specialists_then_composer(client, trip, monkeypatch):
    _hash_friendly_prefetch(monkeypatch)
    docs_turns = [{"text": "Check-out is 11:00 AM [1]."}]
    live_turns = [{"tools": [("get_weather", {"location": "Tokyo", "days": 2})]}, {"text": "Tokyo will be clear, 13C."}]

    class Router:  # dispatch by system prompt so parallel ordering doesn't matter
        def __init__(self):
            self.docs, self.live, self.composer_input = ScriptedLLM(docs_turns), ScriptedLLM(live_turns), None
            self.calls = []

        async def turn(self, system, tools, messages):
            self.calls.append(system[:40])
            if "COMPOSER" in system:
                self.composer_input = messages[-1]["content"]
                agen = ScriptedLLM([{"text": "Check-out is 11:00 AM [1]. Tokyo will be clear, 13C."}]).turn(system, tools, messages)
            else:
                agen = (self.docs if "documents agent" in system else self.live).turn(system, tools, messages)
            async for x in agen:
                yield x

    llm = Router()
    ev = chat(client, trip, "What's the weather in Tokyo and what's the check-out time?", llm)
    t = types(ev)
    starts = [e["agent"] for e in ev if e["type"] == "agent_start"]
    assert set(starts[:2]) == {"docs", "live"} and starts[2] == "composer"
    assert t.index("agent_start") < t.index("tool_start")
    # specialist text is NOT streamed to the user; only the composer's answer is
    streamed = "".join(e["text"] for e in ev if e["type"] == "token")
    assert streamed == "Check-out is 11:00 AM [1]. Tokyo will be clear, 13C."
    assert "Documents agent" in llm.composer_input and "Live info agent" in llm.composer_input
    assert "[1]" in llm.composer_input  # citation markers pass through to the composer
    assert next(e for e in ev if e["type"] == "verified")["unsupported"] == 0
    assert ev[-1]["llmCalls"] == 4 and ev[-1]["toolCalls"] == 2  # docs: prefetched search + answer; live: 2; composer: 1


def test_failure_in_one_specialist_ends_the_turn_with_an_error(client, trip):
    from app.agent.llm import LLMError

    class Boom:
        async def turn(self, system, tools, messages):
            raise LLMError("Gemini rate limit reached. Wait and retry.", True)
            yield  # pragma: no cover

    ev = chat(client, trip, "What's the weather in Tokyo and what's the check-out time?", Boom())
    assert ev[-1]["type"] == "error" and ev[-1]["retryable"] is True and "done" not in types(ev)


# ---------- small-model safeguards ----------
def test_docs_agent_searches_even_if_the_model_would_not(client, trip):
    llm = ScriptedLLM([{"text": "I couldn't find it in your documents."}])
    ev = chat(client, trip, "What is the wifi password at the airport lounge?", llm)
    names = [e["name"] for e in ev if e["type"] == "tool_start"]
    assert names == ["search_docs"] and ev[-1]["llmCalls"] == 1


def test_failed_itinerary_write_is_never_reported_as_done(client, trip):
    llm = ScriptedLLM([{"tools": [("write_itinerary", {"action": "create", "type": "reservation",
                                                      "start_at": "2026-12-02T20:00:00"})]},  # no title: rejected
                       {"text": "I've added dinner at 8 PM to your itinerary."}])  # the model lies
    ev = chat(client, trip, "Add dinner at 8 PM tomorrow to my itinerary", llm)
    assert [e for e in ev if e["type"] == "tool_result"][-1]["ok"] is False
    said = "".join(e["text"] for e in ev if e["type"] == "token")
    assert "NOT changed" in said
    assert client.get(f"/api/trips/{trip}/itinerary").json() == []
    # the model is told the change did not happen
    assert "NOT changed" in json.dumps(llm.calls[1]["messages"])


def test_claiming_a_change_without_any_write_gets_a_warning(client, trip):
    llm = ScriptedLLM([{"tools": [("read_itinerary", {})]}, {"text": "I've added dinner at 8 PM to your itinerary."}])
    ev = chat(client, trip, "Add dinner at 8 PM tomorrow to my itinerary", llm)
    assert "NOT changed" in "".join(e["text"] for e in ev if e["type"] == "token")


def test_an_add_request_that_writes_nothing_is_flagged_even_if_the_text_does_not_claim_it(client, trip):
    """Seen with Mistral-7B: it printed the call as text ("write_itinerary(...)") and described the change without making it."""
    llm = ScriptedLLM([{"text": 'I will create it:\n```\nwrite_itinerary(action="create", title="India Gate")\n```'}] * 5)
    ev = chat(client, trip, "Can you add a plan for India Gate visit at 4 pm on Feb 10th?", llm)
    assert "NOT changed" in "".join(e["text"] for e in ev if e["type"] == "token")
    assert client.get(f"/api/trips/{trip}/itinerary").json() == []


def test_an_empty_model_reply_is_reported_not_saved_as_blank(client, trip):
    """Seen with a gateway that streamed nothing back: the user got an empty message and no explanation."""
    llm = ScriptedLLM([{"text": ""}] * 5)  # the forced write is retried once, so one more model call than before
    ev = chat(client, trip, "Can you add a plan for India Gate visit at 4 pm on Feb 10th?", llm, cid="empty1")
    said = "".join(e["text"] for e in ev if e["type"] == "token")
    assert "returned no answer" in said and "NOT changed" in said and ev[-1]["type"] == "done"
    msgs = client.get(f"/api/trips/{trip}/conversations/empty1/messages").json()
    assert msgs[-1]["role"] == "assistant" and "returned no answer" in msgs[-1]["content"]
    ev = chat(client, trip, "What is the meaning of life?", ScriptedLLM([{"text": ""}] * 3))
    assert "returned no answer" in "".join(e["text"] for e in ev if e["type"] == "token")


def test_failed_add_attempts_are_not_sent_back_to_the_model(client, trip):
    """Found live with Mistral-7B: after a failed add, every retry in the same chat copied the earlier failed reply."""
    chat(client, trip, "Can you add a plan for India Gate visit at 4 pm on Feb 10th?", ScriptedLLM([{"text": ""}] * 5), cid="retry1")
    llm = ScriptedLLM([{"tools": [("write_itinerary", {"action": "create", "type": "activity", "title": "Sarojini Market",
                                                      "start_at": "2026-12-03T10:00:00"})]},
                       {"text": "Added Sarojini Market."}])
    ev = chat(client, trip, "Can you add a plan for Sarojini Market visit on Dec 3rd?", llm, cid="retry1")
    sent = json.dumps(llm.calls[0]["messages"])
    assert "India Gate" not in sent and "returned no answer" not in sent  # the failed exchange is not in the model's context
    assert any(e["type"] == "itinerary_updated" for e in ev)
    shown = client.get(f"/api/trips/{trip}/conversations/retry1/messages").json()
    assert any("returned no answer" in m["content"] for m in shown)  # but the user still sees it


def test_a_real_write_has_no_warning(client, trip):
    llm = ScriptedLLM([{"tools": [("write_itinerary", {"action": "create", "type": "reservation", "title": "Dinner",
                                                      "start_at": "2026-12-02T20:00:00"})]},
                       {"text": "I've added dinner at 8 PM to your itinerary."}])
    ev = chat(client, trip, "Add dinner at 8 PM tomorrow to my itinerary", llm)
    assert "NOT changed" not in "".join(e["text"] for e in ev if e["type"] == "token")


@pytest.mark.parametrize("msg,forced", [("Add dinner at 8 PM tomorrow to my itinerary", True), ("please schedule a tour on Dec 3", True),
                                        ("What is on my itinerary tomorrow?", False), ("Cancel my dinner", False),
                                        ("Is the hotel breakfast included?", False)])
def test_only_explicit_add_requests_force_the_write_tool(msg, forced):
    from app.agent.loop import _force
    assert (_force("itinerary", msg) == "write_itinerary") is forced
    assert _force("docs", msg) is None


# ---------- itinerary context for every agent ----------
def test_every_agent_sees_the_travelers_itinerary(client, trip):
    client.post(f"/api/trips/{trip}/itinerary", json={"type": "activity", "title": "Japanese Garden Visit",
                                                      "start_at": "2026-12-01T10:00:00"})
    llm = ScriptedLLM([{"text": "On Dec 1 you have a Japanese Garden Visit at 10:00."}])
    ev = chat(client, trip, "Is the weather good for my day out?", llm)  # routed to live, not itinerary
    assert ev[0]["agent"] == "live"
    assert "Japanese Garden Visit" in llm.calls[0]["system"] and "2026-12-01 10:00" in llm.calls[0]["system"]
    assert "NOT documents" in llm.calls[0]["system"]


def test_empty_itinerary_is_stated_and_plan_wordings_reach_the_itinerary_agent(client, trip):
    llm = ScriptedLLM([{"text": "Nothing planned yet."}])
    ev = chat(client, trip, "What is planned for my trip on Dec 1?", llm)
    assert ev[0]["agent"] == "itinerary" and "empty so far" in llm.calls[0]["system"]
    for q in ["What are my travel plans?", "What should I do on December 1?", "Do I have anything booked on Dec 1?"]:
        assert route(q) == ["itinerary"], q
    for q in ["What time is check-out?", "Is my 6 PM flight delayed?", "What are the rules for medication?"]:
        assert "itinerary" not in route(q), q


def test_plan_questions_read_the_itinerary_first_even_after_stale_not_found_replies(client, trip):
    client.post(f"/api/trips/{trip}/itinerary", json={"type": "activity", "title": "Japanese Garden Visit",
                                                      "start_at": "2026-12-01T10:00:00"})
    stale = "I could not find any specific itinerary details for your trip in the provided documents."
    for _ in range(2):  # a conversation whose earlier answers were wrong
        ev = chat(client, trip, "What is the itinerary for this trip?", ScriptedLLM([{"text": stale}]), cid="c1")
    llm = ScriptedLLM([{"text": "You have a Japanese Garden Visit on Dec 1."}])
    ev = chat(client, trip, "What is the itinerary for this trip?", llm, cid="c1")
    assert [e["name"] for e in ev if e["type"] == "tool_start"] == ["read_itinerary"]  # prefetched, before the model spoke
    last = llm.calls[0]["messages"][-1]["content"][0]["content"]
    assert "Japanese Garden Visit" in last
    assert "overrides anything said earlier" in llm.calls[0]["system"]


def test_scheduling_requests_reach_the_itinerary_agent():
    for q in ["Schedule a visit to Senso-ji on 2 December at 10 AM.", "Add a museum visit on Dec 3", "Book a tour for Friday"]:
        assert route(q) == ["itinerary"], q


def test_live_answer_without_citations_has_no_document_confidence_badge(client, trip):
    llm = ScriptedLLM([{"tools": [("get_weather", {"location": "Tokyo", "days": 1})]}, {"text": "Tokyo will be clear, 13C."}])
    ev = chat(client, trip, "What is the weather in Tokyo for my trip?", llm)  # "my" prefetches a docs search too
    assert "confidence" not in types(ev)


def test_prefetch_query_for_my_hotel_looks_up_the_hotel_not_the_question():
    from app.agent.loop import _prefetch
    assert _prefetch("live", "Find a vegetarian restaurant near my hotel.") == ("search_docs", {"query": "hotel name and address"})
    assert _prefetch("live", "Is my flight delayed?") == ("search_docs", {"query": "Is my flight delayed?"})
    assert _prefetch("docs", "What time is check-out?") == ("search_docs", {"query": "What time is check-out?"})


def test_answer_from_memory_without_support_gets_an_unverified_note(client, trip, monkeypatch):
    """Found by the eval set: 'How much is the visa fee?' was answered from the model's memory with no source."""
    monkeypatch.setattr("app.agent.loop._prefetch", lambda agent, msg: ("search_docs", {"query": "zebra quantum submarine"}) if agent == "docs" else None)
    invented = "The Japan tourist visa fee is approximately 1,500 yen for a single-entry visa valid for up to ninety days, depending on nationality."
    ev = chat(client, trip, "What does Japan charge for a tourist visa?", ScriptedLLM([{"text": invented}]))
    text = "".join(e.get("text", "") for e in ev if e["type"] == "token")
    assert "Not found in your documents as written" in text and next(e for e in ev if e["type"] == "confidence")["level"] in ("low", "none")
    honest = "I could not find the visa fee in your documents. Please check the embassy website for the current fee and the application steps."
    ev = chat(client, trip, "What does Japan charge for a tourist visa?", ScriptedLLM([{"text": honest}]))
    assert "Not found in your documents as written" not in "".join(e.get("text", "") for e in ev if e["type"] == "token")


# ---------- router LLM fallback ----------
@pytest.mark.parametrize("q,expected", [
    ("What's the check-out time?", True), ("hi", False), ("what is my hotel address", True), ("Is it going to rain?", True),
    ("Any coffee shops close to my hotel?", False),  # weak docs word + proximity phrase: let the LLM decide
    ("anything around the hotel worth seeing", False),
    ("Is my hotel room near the station?", True),  # no proximity phrase from the list: the weak word settles it
    ("Is there a restaurant close to my hotel?", True),  # a strong live word still settles it by rule
])
def test_matched_any(q, expected):
    assert matched_any(q) is expected


def test_widen_fallback_only_touches_live_only():
    assert widen_fallback(["live"]) == ["docs", "live"]
    assert widen_fallback(["docs"]) == ["docs"] and widen_fallback(["itinerary"]) == ["itinerary"]
    assert widen_fallback(["docs", "live"]) == ["docs", "live"]


@pytest.mark.parametrize("text,expected", [
    ('{"intents": ["live"]}', ["live"]),
    ('Sure! ```json\n{"intents": ["itinerary", "docs"]}\n```', ["docs", "itinerary"]),  # stable order, tolerant of wrapping
    ('{"intents": ["live", "hacker"]}', ["live"]),  # unknown agents are dropped
    ('{"intents": ["hacker"]}', ["docs"]),
    ('{"intents": "live"}', ["docs"]),
    ("I think live", ["docs"]),
    ("", ["docs"]),
    ("{not json}", ["docs"]),
])
def test_parse_intents(text, expected):
    assert parse_intents(text) == expected


@pytest.fixture
def fallback_on(client, monkeypatch):
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "router_llm_fallback", True)
    monkeypatch.setattr(s, "llm_provider", "gemini")


BROLLY = "Will I need a brolly tomorrow?"  # no rule matches this paraphrase


def test_fallback_routes_a_paraphrase_to_live_and_also_docs(client, trip, fallback_on, monkeypatch):
    _hash_friendly_prefetch(monkeypatch)
    assert route(BROLLY) == ["docs"] and not matched_any(BROLLY)

    class Dispatch:  # by system prompt, so the parallel specialists' order doesn't matter
        def __init__(self):
            self.calls = []
            self.router = ScriptedLLM([{"text": '{"intents": ["live"]}'}])
            self.docs = ScriptedLLM([{"text": "Not found in your documents."}])
            self.live = ScriptedLLM([{"tools": [("get_weather", {"location": "Tokyo", "days": 2})]}, {"text": "Bring one, it rains."}])
            self.composer = ScriptedLLM([{"text": "Bring an umbrella."}])

        async def turn(self, system, tools, messages):
            self.calls.append(system[:30])
            which = ("router" if "route questions" in system else "composer" if "COMPOSER" in system
                     else "docs" if "documents agent" in system else "live")
            async for x in getattr(self, which).turn(system, tools, messages):
                yield x

    llm = Dispatch()
    ev = chat(client, trip, BROLLY, llm)
    starts = [e["agent"] for e in ev if e["type"] == "agent_start"]
    assert starts[0] == "router" and set(starts[1:3]) == {"docs", "live"} and starts[3] == "composer"
    assert "get_weather" in [e["name"] for e in ev if e["type"] == "tool_start"]
    assert llm.router.calls[0]["tools"] == []  # the router call has no tools


def test_fallback_keeps_live_only_out_of_the_rule_path(client, trip):
    assert route("Will it rain tomorrow?") == ["live"]  # a rule match is never widened


@pytest.mark.parametrize("reply", [{"text": "no idea"}, {"raise": "llm"}])
def test_fallback_failure_keeps_the_documents_default(client, trip, fallback_on, reply):
    from app.agent.llm import LLMError
    if reply.get("raise"):
        reply = {"raise": LLMError("rate limited", True)}
    llm = ScriptedLLM([reply, {"text": "Not found in your documents."}])
    ev = chat(client, trip, BROLLY, llm)
    assert [e["agent"] for e in ev if e["type"] == "agent_start"] == ["router", "docs"]
    assert ev[-1]["type"] == "done"


def test_fallback_is_not_used_when_a_rule_matched(client, trip, fallback_on):
    llm = ScriptedLLM([{"text": "Check-out is 11:00 AM [1]."}])
    ev = chat(client, trip, "What time is check-out?", llm)
    assert "router" not in [e.get("agent") for e in ev if e["type"] == "agent_start"]
    assert ev[-1]["llmCalls"] == 1


def test_fallback_is_off_for_the_demo_provider(client, trip, fallback_on, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "llm_provider", "demo")
    llm = ScriptedLLM([{"text": "Not found in your documents."}])
    ev = chat(client, trip, BROLLY, llm)
    assert "router" not in [e.get("agent") for e in ev if e["type"] == "agent_start"]


@pytest.fixture
def llm_router(client, monkeypatch):
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "router_mode", "llm")
    monkeypatch.setattr(s, "llm_provider", "gemini")


def test_llm_router_mode_asks_the_llm_even_when_a_rule_matches(client, trip, llm_router, monkeypatch):
    _hash_friendly_prefetch(monkeypatch)
    assert matched_any("What time is check-out?") and route("What time is check-out?") == ["docs"]
    llm = ScriptedLLM([{"text": '{"intents": ["docs"]}'}, {"text": "Check-out is 11:00 AM [1]."}])
    ev = chat(client, trip, "What time is check-out?", llm)
    assert [e["agent"] for e in ev if e["type"] == "agent_start"][:2] == ["router", "docs"]
    assert "route questions" in llm.calls[0]["system"] and llm.calls[0]["tools"] == []
    assert ev[-1]["llmCalls"] == 2  # one extra request for the router


def test_llm_router_mode_overrides_the_rules(client, trip, llm_router):
    """The rules say live for 'rain'; the LLM says itinerary: the LLM wins (and a live-only answer is still widened, as in the fallback)."""
    assert route("Will it rain on my day trip?") == ["live"]
    llm = ScriptedLLM([{"text": '{"intents": ["itinerary"]}'}, {"text": "You have nothing planned."}])
    ev = chat(client, trip, "Will it rain on my day trip?", llm)
    assert [e["agent"] for e in ev if e["type"] == "agent_start"][:2] == ["router", "itinerary"]


@pytest.mark.parametrize("reply", [{"text": "no idea"}, {"raise": "llm"}])
def test_llm_router_mode_failure_keeps_the_rule_route(client, trip, llm_router, reply):
    from app.agent.llm import LLMError
    if reply.get("raise"):
        reply = {"raise": LLMError("rate limited", True)}
    llm = ScriptedLLM([reply, {"text": "Clear and mild."}])
    ev = chat(client, trip, "What's the weather in Tokyo?", llm)  # rules: live; an unusable reply must not demote it to docs
    assert [e["agent"] for e in ev if e["type"] == "agent_start"][:2] == ["router", "live"]


def test_default_router_mode_is_llm(client, monkeypatch):
    from app.config import Settings
    monkeypatch.delenv("ROUTER_MODE")  # the test fixture pins "rules"; this is the shipped default
    assert Settings(_env_file=None).router_mode == "llm"


def test_demo_provider_always_uses_the_rules_even_in_llm_mode(client, trip, llm_router, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "llm_provider", "demo")
    llm = ScriptedLLM([{"text": "Not found in your documents."}])
    ev = chat(client, trip, "What's the weather in Tokyo?", llm)
    assert "router" not in [e.get("agent") for e in ev if e["type"] == "agent_start"]


def test_fallback_sees_the_previous_question_for_follow_ups(client, trip, fallback_on):
    chat(client, trip, "What's the weather in Tokyo?",
         ScriptedLLM([{"tools": [("get_weather", {"location": "Tokyo", "days": 1})]}, {"text": "Clear."}]), cid="c1")  # a rule matches
    llm = ScriptedLLM([{"text": '{"intents": ["itinerary"]}'}, {"text": "Nothing else is planned."}])  # itinerary is not widened
    chat(client, trip, "And tomorrow?", llm, cid="c1")
    asked = llm.calls[0]["messages"][-1]["content"]
    assert "Previous question: What's the weather in Tokyo?" in asked and "Latest message: And tomorrow?" in asked
