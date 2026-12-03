"""Orchestrator: one LLM loop whose tools are the specialist agents (ask_documents / ask_live / ask_itinerary).

The model decides which specialists a message needs, in what order, and what to pass between them (a place search needs the
hotel address first; an itinerary add needs the place and the time). There is no keyword routing: the prompt and the tool
schemas carry the decisions. Specialists are the existing `run_agent` runs (own prompt, own tool allowlist).

What the code still guarantees whatever the model does (a 9B model is unreliable at this):
- if the model calls no specialist on its first step, the documents agent runs (the safe default: look it up, admit if absent);
- `ask_itinerary` has a required `mode` enum: "add" forces the first itinerary step to be write_itinerary, "read" prefetches the plan;
- at most MAX_STEPS orchestrator steps; the last one offers no tools, so an answer is always produced;
- budgets, citation numbering, trip_id injection and write tracking stay turn-wide (shared `Turn`);
- an empty final reply falls back to the specialists' own answers, and an add that did not happen gets the NOT-changed note."""
import json
import re
from collections.abc import AsyncIterator

from . import llm_log
from .agents import AGENTS
from .prompt import orchestrator_prompt, role_prompt

MAX_STEPS = 5   # e.g. hotel lookup, place search, add, answer (+1 spare)
SPECIALIST = {"ask_documents": "docs", "ask_live": "live", "ask_itinerary": "itinerary"}
_REQ = {"type": "string", "description": "A complete, standalone request for this specialist, with every fact it needs (names, addresses, dates, times)"}
ORCH_TOOLS = [
    {"name": "ask_documents", "description": "Look something up in the traveler's own documents: hotel booking, flights, visa and customs rules, the travel guide. Not for weather, places or the plan.",
     "input_schema": {"type": "object", "properties": {"request": _REQ}, "required": ["request"]}},
    {"name": "ask_live", "description": "Current information: weather, flight status, nearby places or restaurants, currency conversion. Not for facts in the documents.",
     "input_schema": {"type": "object", "properties": {"request": _REQ}, "required": ["request"]}},
    {"name": "ask_itinerary", "description": 'The traveler\'s day-by-day plan. mode "read": show what is planned. mode "add": put one item in the plan (the request must give the title, the date and the time).',
     "input_schema": {"type": "object", "properties": {"request": _REQ, "mode": {"type": "string", "enum": ["read", "add"]}}, "required": ["request", "mode"]}},
]


def _words(text: str) -> list[str]:
    return re.findall(r"\S+\s*", text)


def _job(u: dict, user_message: str) -> tuple[str, str, str]:
    """(specialist, request, mode) of one orchestrator tool call; the model's arguments are validated here."""
    inp = u.get("input") or {}
    a = SPECIALIST[u["name"]]
    req = str(inp.get("request") or "").strip() or user_message
    mode = "add" if a == "itinerary" and inp.get("mode") == "add" else "read" if a == "itinerary" else ""
    return a, req, mode


async def run_orchestrator(turn, llm, history: list[dict], user_message: str) -> AsyncIterator[dict]:
    from .loop import SPECIALIST_ITERATIONS, _merge, _prefetch, run_agent  # loop imports this module lazily

    msgs: list[dict] = [*history, {"role": "user", "content": user_message}]
    system = orchestrator_prompt(turn.trip, prefs=turn.prefs)
    findings: list[str] = []
    for step in range(MAX_STEPS):
        yield {"type": "agent_start", "agent": "orchestrator", "label": "Planning the answer"}
        llm_log.set_context(agent="orchestrator")
        turn.llm_calls += 1
        final, text, live_text = None, "", ""
        async for kind, payload in llm.turn(system, [] if step == MAX_STEPS - 1 else ORCH_TOOLS, msgs):
            if kind == "wait":
                yield {"type": "waiting", **payload, "agent": "orchestrator"}
            elif kind == "text":
                text += payload
                if step > 0:  # after the first lookup the text is the answer: stream it as it arrives (kept if the call then fails).
                    live_text += payload  # On step 0 any text would be from memory, so it is held back.
                    turn.streamed += payload
                    yield {"type": "token", "text": payload}
            else:
                final = payload
        yield {"type": "agent_end", "agent": "orchestrator"}
        if final is None:
            raise RuntimeError("LLM returned no final message")
        uses = [] if step == MAX_STEPS - 1 else [b for b in final["content"] if b["type"] == "tool_use"]  # last step offers no tools
        if not uses and step == 0:
            # it answered (or said nothing) without asking any specialist: that text would come from memory.
            # Look it up in the documents instead, then let it answer from the result.
            uses = [{"type": "tool_use", "id": "orch_fallback_docs", "name": "ask_documents", "input": {"request": user_message}, "synthetic": True}]
            final = {"content": uses, "stop_reason": "tool_use"}
            text = ""
        if not uses:
            if not live_text.strip():  # nothing was streamed (an empty reply): show what the specialists found
                for w in _words("\n\n".join(findings)):
                    turn.streamed += w
                    yield {"type": "token", "text": w}
            return
        msgs.append({"role": "assistant", "content": final["content"]})

        # run the requested specialists (identical repeated calls share one run), in parallel
        jobs: dict[tuple[str, str, str], dict] = {}
        gens = []
        for u in uses:
            if u["name"] not in SPECIALIST:
                continue
            a, req, mode = _job(u, user_message)
            if (a, req, mode) in jobs:
                continue
            jobs[(a, req, mode)] = {}
            if mode == "add":
                turn.add_requested = True
            gens.append(run_agent(turn, llm, agent=a, system=role_prompt(a, turn.trip, prefs=turn.prefs, itinerary=turn.itinerary),
                                  allowed=AGENTS[a]["tools"], messages=[*history, {"role": "user", "content": req}],
                                  stream_text=False, out=jobs[(a, req, mode)], max_iter=SPECIALIST_ITERATIONS,
                                  prefetch=_prefetch(a, req, mode), force_first_tool="write_itinerary" if mode == "add" else None))
        async for ev in _merge(gens):
            yield ev
        results = []
        for u in uses:
            if u["name"] not in SPECIALIST:
                results.append({"type": "tool_result", "tool_use_id": u["id"], "is_error": True,
                                "content": json.dumps({"error": "Unknown tool. Use ask_documents, ask_live or ask_itinerary."})})
                continue
            out = (jobs[_job(u, user_message)].get("text") or "").strip() or "(no answer)"
            if out != "(no answer)":  # never show the placeholder to the traveler
                findings.append(out)
            results.append({"type": "tool_result", "tool_use_id": u["id"], "content": out})
        msgs.append({"role": "user", "content": results})
