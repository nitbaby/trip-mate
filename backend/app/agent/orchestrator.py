"""Orchestrator: one LLM loop whose tools are the specialist agents (ask_documents / ask_live / ask_itinerary).

Why: a one-shot router picks specialists up front, so a specialist can never use another's result ("find a vegetarian
place near my hotel and add dinner there"). Here the model calls specialists, reads what they found, and may call more
in a later step. Specialists are the existing `run_agent` runs (own prompt, own tool allowlist, prefetch, forced write).

What the code guarantees whatever the model does (a 9B model is unreliable at this):
- a question that one rule clearly settles skips the orchestrator call entirely (no added latency);
- if the model calls no specialist on its first step, the rule route's specialists run anyway;
- at most MAX_STEPS orchestrator steps; the last one offers no tools, so an answer is always produced;
- budgets, citation numbering, trip_id injection and write tracking stay turn-wide (shared `Turn`);
- an empty final reply falls back to the specialists' own answers."""
import json
import re
from collections.abc import AsyncIterator

from . import llm_log
from .prompt import orchestrator_prompt, role_prompt
from .router import AGENTS, matched_any, route

MAX_STEPS = 4
SPECIALIST = {"ask_documents": "docs", "ask_live": "live", "ask_itinerary": "itinerary"}
_REQ = {"type": "object", "properties": {"request": {"type": "string", "description": "A complete, standalone request for this specialist, with every fact it needs"}},
        "required": ["request"]}
ORCH_TOOLS = [
    {"name": "ask_documents", "description": "Look something up in the traveler's own documents (hotel booking, flights, visa and customs rules, travel guide). Not for weather, places or the plan.", "input_schema": _REQ},
    {"name": "ask_live", "description": "Current information: weather, flight status, nearby places or restaurants, currency conversion. Not for document facts.", "input_schema": _REQ},
    {"name": "ask_itinerary", "description": "Read the traveler's day-by-day plan, or add/change an item in it (give the title, date and time).", "input_schema": _REQ},
]


def is_simple(message: str) -> list[str] | None:
    """The single intent when the rules settle the question (the specialist then answers directly), else None."""
    intents = route(message)
    return intents if matched_any(message) and len(intents) == 1 else None


def _words(text: str) -> list[str]:
    return re.findall(r"\S+\s*", text)


async def run_orchestrator(turn, llm, history: list[dict], user_message: str) -> AsyncIterator[dict]:
    from .loop import SPECIALIST_ITERATIONS, _force, _merge, _prefetch, run_agent  # loop imports this module lazily

    msgs: list[dict] = [*history, {"role": "user", "content": user_message}]
    system = orchestrator_prompt(turn.trip, prefs=turn.prefs)
    findings: list[str] = []
    for step in range(MAX_STEPS):
        yield {"type": "agent_start", "agent": "orchestrator", "label": "Planning the answer"}
        llm_log.set_context(agent="orchestrator")
        turn.llm_calls += 1
        final, text = None, ""
        async for kind, payload in llm.turn(system, [] if step == MAX_STEPS - 1 else ORCH_TOOLS, msgs):
            if kind == "wait":
                yield {"type": "waiting", **payload, "agent": "orchestrator"}
            elif kind == "text":
                text += payload
            else:
                final = payload
        yield {"type": "agent_end", "agent": "orchestrator"}
        if final is None:
            raise RuntimeError("LLM returned no final message")
        uses = [] if step == MAX_STEPS - 1 else [b for b in final["content"] if b["type"] == "tool_use"]  # last step offers no tools
        if not uses and step == 0:
            # the model answered (or said nothing) without asking any specialist: its text would come from memory.
            # Run the specialists the rules pick instead, then let it answer from their results.
            uses = [{"type": "tool_use", "id": f"orch_fallback_{a}", "name": n, "input": {"request": user_message}, "synthetic": True}
                    for n, a in SPECIALIST.items() if a in route(user_message)]
            text = ""
            final = {"content": uses, "stop_reason": "tool_use"}
        if not uses:
            answer = text.strip() or "\n\n".join(findings)
            for w in _words(answer):
                turn.streamed += w
                yield {"type": "token", "text": w}
            return
        msgs.append({"role": "assistant", "content": final["content"]})

        # run the requested specialists (identical repeated calls share one run), in parallel
        jobs: dict[tuple[str, str], dict] = {}
        gens = []
        for u in uses:
            a = SPECIALIST.get(u["name"])
            req = str((u["input"] or {}).get("request") or "").strip() or user_message
            if a and (a, req) not in jobs:
                jobs[(a, req)] = {}
                gens.append(run_agent(turn, llm, agent=a, system=role_prompt(a, turn.trip, prefs=turn.prefs, itinerary=turn.itinerary),
                                      allowed=AGENTS[a]["tools"], messages=[*history, {"role": "user", "content": req}],
                                      stream_text=False, out=jobs[(a, req)], max_iter=SPECIALIST_ITERATIONS,
                                      prefetch=_prefetch(a, req), force_first_tool=_force(a, req)))
        async for ev in _merge(gens):
            yield ev
        results = []
        for u in uses:
            a = SPECIALIST.get(u["name"])
            req = str((u["input"] or {}).get("request") or "").strip() or user_message
            if a:
                out = (jobs[(a, req)].get("text") or "").strip() or "(no answer)"
                findings.append(out)
                results.append({"type": "tool_result", "tool_use_id": u["id"], "content": out})
            else:
                results.append({"type": "tool_result", "tool_use_id": u["id"], "is_error": True,
                                "content": json.dumps({"error": "Unknown tool. Use ask_documents, ask_live or ask_itinerary."})})
        msgs.append({"role": "user", "content": results})
