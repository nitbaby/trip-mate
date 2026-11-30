"""Orchestrator: one LLM loop whose tools are the specialist agents (ask_documents / ask_live / ask_itinerary).

Why: a one-shot router picks specialists up front, so a specialist can never use another's result ("find a vegetarian
place near my hotel and add dinner there"). Here the model calls specialists, reads what they found, and may call more
in a later step. Specialists are the existing `run_agent` runs (own prompt, own tool allowlist, prefetch, forced write).

What the code guarantees whatever the model does (a 9B model is unreliable at this):
- a question that one rule clearly settles skips the orchestrator call entirely (no added latency);
- if the model calls no specialist on its first step, the rule route's specialists run anyway;
- at most MAX_STEPS (5) orchestrator steps; the last one offers no tools, so an answer is always produced;
- budgets, citation numbering, trip_id injection and write tracking stay turn-wide (shared `Turn`);
- an empty final reply falls back to the specialists' own answers."""
import json
import re
from collections.abc import AsyncIterator

from . import llm_log
from .prompt import orchestrator_prompt, role_prompt
from .router import ADD_REQUEST, AGENTS, matched_any, route

MAX_STEPS = 5   # e.g. lookup, search, (one nudge to finish an add), the add, the answer
COMPOUND_ADD = re.compile(r"\b(?:and|also)\s+(?:also\s+)?(?:add|schedule)\b", re.IGNORECASE)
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
    if COMPOUND_ADD.search(message):  # a question plus "... and also add X": two jobs, so the orchestrator plans them
        return None
    return intents if matched_any(message) and len(intents) == 1 else None


def _words(text: str) -> list[str]:
    return re.findall(r"\S+\s*", text)


async def run_orchestrator(turn, llm, history: list[dict], user_message: str) -> AsyncIterator[dict]:
    from .loop import SPECIALIST_ITERATIONS, _force, _merge, _prefetch, _run_direct, run_agent  # loop imports this module lazily

    msgs: list[dict] = [*history, {"role": "user", "content": user_message}]
    system = orchestrator_prompt(turn.trip, prefs=turn.prefs)
    findings: list[str] = []
    nudged = covered = False
    called: set[str] = set()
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
        if not uses and step > 0 and not covered and step < MAX_STEPS - 1:
            # coverage: the model is about to answer, but a lookup the rules require was never made (e.g. it asked the documents
            # about "is my flight delayed?" and never the live agent): run it now, then let the model answer with it
            missing = [a for a in route(user_message) if a in ("docs", "live") and a not in called]
            if missing:
                covered = True
                uses = [{"type": "tool_use", "id": f"orch_cover_{a}", "name": n, "input": {"request": user_message}, "synthetic": True}
                        for n, a in SPECIALIST.items() if a in missing]
                final = {"content": uses, "stop_reason": "tool_use"}
                text = ""
        if not uses and step == 0:
            # the model answered (or said nothing) without asking any specialist: its text would come from memory.
            # Run the specialists the rules pick instead, then let it answer from their results.
            uses = [{"type": "tool_use", "id": f"orch_fallback_{a}", "name": n, "input": {"request": user_message}, "synthetic": True}
                    for n, a in SPECIALIST.items() if a in route(user_message)]
            text = ""
            final = {"content": uses, "stop_reason": "tool_use"}
        if (not uses and findings and not nudged and step < MAX_STEPS - 1 and ADD_REQUEST.search(user_message)
                and not turn.wrote_itinerary and not turn.failed_write):
            # the traveler asked for a change, the lookups are done, and the model stopped to ask which option: ask it once to
            # go on (it is explicit, reversible with undo, and "which one" is the model's job when the traveler said "there")
            nudged = True
            msgs.append({"role": "assistant", "content": [{"type": "text", "text": text.strip() or "(no answer)"}]})
            msgs.append({"role": "user", "content": "The itinerary has not been changed yet. Call ask_itinerary now to add what I asked for, "
                                                    "using the results above; if several options fit, choose the best-rated one yourself."})
            continue
        if not uses:
            answer = text.strip() or "\n\n".join(findings)
            for w in _words(answer):
                turn.streamed += w
                yield {"type": "token", "text": w}
            return
        if step == 0:
            wanted = {SPECIALIST.get(u["name"]) for u in uses}
            need = [a for a in route(user_message) if a in ("docs", "live") and a not in wanted]
            if "itinerary" in wanted and need:
                # information before action: the rules say this message needs a lookup the model skipped (e.g. "at the hotel's
                # check-out time"), so run the lookups first and let the model add the item in its next step with the facts in hand
                uses = [u for u in uses if SPECIALIST.get(u["name"]) != "itinerary"] + [
                    {"type": "tool_use", "id": f"orch_lookup_{a}", "name": n, "input": {"request": user_message}, "synthetic": True}
                    for n, a in SPECIALIST.items() if a in need]
                final = {"content": uses, "stop_reason": "tool_use"}
                wanted = {SPECIALIST.get(u["name"]) for u in uses}
            if len(route(user_message)) == 1 and len(wanted) == 1 and wanted != {None} and "itinerary" not in wanted and not ADD_REQUEST.search(user_message):
                # one read-only specialist is the whole job (the usual case for a paraphrase the rules missed): it answers the
                # traveler directly, as it did behind the old router. Rewriting its answer only lost citations and sometimes
                # turned "not found" into a guess.
                async for ev in _run_direct(turn, llm, wanted.pop(), msgs, user_message):
                    yield ev
                return
        called |= {SPECIALIST[u["name"]] for u in uses if u["name"] in SPECIALIST}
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
                if out != "(no answer)":  # never show the placeholder to the traveler
                    findings.append(out)
                results.append({"type": "tool_result", "tool_use_id": u["id"], "content": out})
            else:
                results.append({"type": "tool_result", "tool_use_id": u["id"], "is_error": True,
                                "content": json.dumps({"error": "Unknown tool. Use ask_documents, ask_live or ask_itinerary."})})
        msgs.append({"role": "user", "content": results})
