"""Agent runtime: one chat turn -> stream of typed ChatEvents (spec 5.2).

Two modes share the same agent runner and guardrails:
  single: one agent with all tools (the original design)
  multi:  router -> specialist agents (parallel if more than one) -> composer -> citation verifier
"""
import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import anthropic

from ..config import get_settings
from ..db import connect, new_id, now_iso
from ..services.itinerary import list_items
from .guardrails import EXTERNAL_TOOLS, LABELS, summarize, verify_reason
from .llm import LLMError
from . import llm_log
from .prompt import composer_prompt, role_prompt
from .ratelimit import quota_status
from .router import ADD_REQUEST, AGENTS, ROUTER_PROMPT, matched_any, parse_intents, route, widen_fallback
from .verify import JUDGE_PROMPT, auto_cite, failed_claims, judge_input, numbers_present, parse_verdicts, verify_citations

MAX_ITERATIONS = 8
SPECIALIST_ITERATIONS = 5
HISTORY_LIMIT = 20
# an answer that says the itinerary was changed, checked against whether a write really succeeded
CHANGE_CLAIM = re.compile(r"\b(?:I(?:'ve|'ve| have)?\s+(?:added|scheduled|booked|removed|deleted|moved|updated|created)|"
                          r"(?:has|have) been (?:added|scheduled|booked|removed|deleted|moved|updated)|"
                          r"(?:added|scheduled|booked) (?:a |an |the )?\w*[^.\n]{0,40}(?:to|on|in) your (?:itinerary|schedule))", re.IGNORECASE)
# the answer already says the information was not found (so no extra note is needed)
NOT_FOUND = re.compile(r"not (found|available|provided|included|specified|mentioned|covered)|(could|can)(n't|not| not) find|couldn't|"
                       r"unable to (find|locate)|no (information|mention|details)|(doesn't|does not|don't|do not|isn't|is not) "
                       r"(say|mention|include|contain|specify|have|list|cover|provide)|don't have|do not have|general knowledge", re.IGNORECASE)
RANK = {"none": 0, "low": 1, "high": 2}


def _model_tools(tools: list[dict]) -> tuple[list[dict], set[str]]:
    """Hide trip_id from the model (the backend injects it, so the model can't read another trip)."""
    out, with_trip = [], set()
    for t in tools:
        schema = json.loads(json.dumps(t["input_schema"]))
        if "trip_id" in schema.get("properties", {}):
            with_trip.add(t["name"])
            schema["properties"].pop("trip_id")
            schema["required"] = [r for r in schema.get("required", []) if r != "trip_id"]
        out.append({**t, "input_schema": schema})
    return out, with_trip


def _anthropic_error(e: Exception) -> dict:
    if isinstance(e, anthropic.AuthenticationError):
        return {"code": "AGENT_FAILED", "message": "The Anthropic API key was rejected. Check ANTHROPIC_API_KEY.", "retryable": False}
    if isinstance(e, anthropic.RateLimitError) or (isinstance(e, anthropic.APIStatusError) and e.status_code >= 500):
        return {"code": "AGENT_FAILED", "message": "The assistant is busy right now. Please retry.", "retryable": True}
    if isinstance(e, anthropic.APIConnectionError):
        return {"code": "AGENT_FAILED", "message": "Could not reach the assistant. Check your connection and retry.", "retryable": True}
    return {"code": "AGENT_FAILED", "message": "The assistant hit an unexpected error.", "retryable": True}


def _load_conversation(conn, trip_id: str, conversation_id: str) -> list[dict]:
    row = conn.execute("SELECT trip_id FROM conversations WHERE id=?", (conversation_id,)).fetchone()
    if row and row["trip_id"] != trip_id:
        raise ValueError("conversation belongs to another trip")
    if not row:
        conn.execute("INSERT INTO conversations VALUES (?,?,?)", (conversation_id, trip_id, now_iso()))
    rows = conn.execute("""SELECT role, content FROM messages WHERE conversation_id=?
                           ORDER BY rowid DESC LIMIT ?""", (conversation_id, HISTORY_LIMIT)).fetchall()
    msgs = [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
    return _without_failed_turns(msgs)


FAILED_TURN = re.compile(r"The itinerary was NOT changed|The assistant returned no answer")


def _without_failed_turns(msgs: list[dict]) -> list[dict]:
    """Small models copy their own earlier replies: after a failed 'add' (a reply that ends with our NOT-changed or no-answer
    warning) every retry in the same chat repeated the failure. The failed question and its reply stay in the stored chat
    (the user sees them) but are not sent back to the model."""
    out: list[dict] = []
    for m in msgs:
        if m["role"] == "assistant" and FAILED_TURN.search(m["content"] or ""):
            if out and out[-1]["role"] == "user":
                out.pop()  # the question that led to the failed reply
            continue
        out.append(m)
    return out


def _save(conn, conversation_id, role, content) -> str:
    mid = new_id()
    conn.execute("INSERT INTO messages VALUES (?,?,?,?,?)", (mid, conversation_id, role, content, now_iso()))
    conn.commit()
    return mid


def _used_external(conn, cid) -> int:
    r = conn.execute("SELECT external_calls FROM usage WHERE conversation_id=?", (cid,)).fetchone()
    return r["external_calls"] if r else 0


def _bump_external(conn, cid):
    conn.execute("""INSERT INTO usage(conversation_id, external_calls) VALUES (?,1)
                    ON CONFLICT(conversation_id) DO UPDATE SET external_calls = external_calls + 1""", (cid,))
    conn.commit()


@dataclass
class Turn:
    """State shared by every agent in one chat turn. Budgets and citation numbering are turn-wide."""
    trip: dict
    conversation_id: str
    conn: object
    hub: object
    tools: list[dict]
    with_trip: set[str]
    prefs: dict | None = None
    itinerary: list[dict] | None = None                        # the traveler's items, shown to every agent
    refs: dict[int, dict] = field(default_factory=dict)       # [n] -> citation target + passage text (server side only)
    evidence: list[str] = field(default_factory=list)         # live tool results, used by the verifier
    conf_levels: list[str] = field(default_factory=list)
    tool_count: int = 0
    llm_calls: int = 0
    wrote_itinerary: bool = False
    failed_write: str = ""                                      # error text of a write_itinerary call that failed (and was not retried OK)
    streamed: str = ""                                          # everything streamed to the user as tokens


async def _none():
    return
    yield  # an empty async generator


async def run_agent(turn: Turn, llm, *, agent: str | None, system: str, allowed: set[str] | None, messages: list[dict],
                    stream_text: bool, out: dict, max_iter: int = MAX_ITERATIONS,
                    prefetch: tuple[str, dict] | None = None, force_first_tool: str | None = None) -> AsyncIterator[dict]:
    """Run one agent to completion. Yields events; the agent's answer is left in out["text"]."""
    s = get_settings()
    tag = {"agent": agent} if agent else {}
    llm_log.set_context(agent=agent or "agent")
    if agent:
        yield {"type": "agent_start", "agent": agent, "label": AGENTS[agent]["label"]}
    tools = [t for t in turn.tools if allowed is None or t["name"] in allowed]
    messages = list(messages)
    accumulated, last_text = "", ""
    exhausted = True
    force_pending, nudged = force_first_tool, False   # the forced first step is retried once if the model answers in text instead
    for it in range(max_iter):
        final, last_text = None, ""
        if it == 0 and prefetch and any(t["name"] == prefetch[0] for t in tools):
            # Small models sometimes skip the lookup, or copy an earlier "not found" reply from the chat history:
            # make the first lookup deterministically, so a fresh result is always in front of the model.
            final = {"content": [{"type": "tool_use", "id": f"prefetch_{prefetch[0]}", "name": prefetch[0],
                                  "input": prefetch[1], "synthetic": True}], "stop_reason": "tool_use"}
        else:
            turn.llm_calls += 1
        forced = {"force_tool": force_pending} if force_pending and any(t["name"] == force_pending for t in tools) else {}
        # the forced step offers only that tool: servers differ in how strictly they honour a named tool_choice
        call_tools = [_strict_create(t) for t in tools if t["name"] == force_pending] if forced else tools
        async for kind, payload in (_none() if final else llm.turn(system, call_tools, messages, **forced)):
            if kind == "wait":  # the adapter is queued for the rate limit or backing off: tell the UI
                yield {"type": "waiting", **payload, **tag}
            elif kind == "text":
                last_text += payload
                accumulated += payload
                if stream_text and not forced:  # a forced step should be a tool call: its text is held back (it may be a false "I added it")
                    turn.streamed += payload
                    yield {"type": "token", "text": payload}
            else:
                final = payload
        if final is None:
            raise RuntimeError("LLM returned no final message")
        tool_uses = [b for b in final["content"] if b["type"] == "tool_use"]
        if forced and not tool_uses and not nudged and CHANGE_CLAIM.search(last_text):
            # the model wrote prose claiming the change instead of calling the tool (small models do, esp. when the message also asks
            # a question): drop that text and ask once more. A reply that asks for missing details is NOT retried: it is the right answer.
            nudged = True
            accumulated = ""
            last = messages[-1]
            if last["role"] == "user" and isinstance(last["content"], str):
                messages[-1] = {**last, "content": last["content"] + f"\n\n(Call {force_pending} now with the details above. Do not answer in text.)"}
            continue
        if forced and not tool_uses and stream_text and last_text:  # still no call: show what the model said (the NOT-changed note follows)
            turn.streamed += last_text
            yield {"type": "token", "text": last_text}
        messages.append({"role": "assistant", "content": final["content"]})
        if tool_uses:
            force_pending = None
        if not tool_uses:
            exhausted = False
            break

        results = []
        for tu in tool_uses:
            name, args = tu["name"], dict(tu["input"] or {})
            yield {"type": "tool_start", "toolCallId": tu["id"], "name": name, "label": LABELS.get(name, name), **tag}
            turn.tool_count += 1
            if allowed is not None and name not in allowed:
                res = {"error": {"code": "VALIDATION_FAILED", "message": "That tool is not available to you."}}
            elif turn.tool_count > s.max_tools_per_turn:
                res = {"error": {"code": "BUDGET_EXCEEDED", "message": "Tool limit for this turn reached. Answer with what you have."}}
            elif name in EXTERNAL_TOOLS and _used_external(turn.conn, turn.conversation_id) >= s.max_external_calls_per_session:
                res = {"error": {"code": "BUDGET_EXCEEDED", "message": "External lookup budget for this chat is used up."}}
            else:
                if name in EXTERNAL_TOOLS:
                    _bump_external(turn.conn, turn.conversation_id)
                if name in turn.with_trip:
                    args["trip_id"] = turn.trip["id"]
                try:
                    res = await turn.hub.call(name, args)
                except Exception:  # noqa: BLE001
                    res = {"error": {"code": "EXTERNAL_UNAVAILABLE", "message": "Tool call failed."}}
            ok = "error" not in res
            if ok and name == "search_docs":
                turn.conf_levels.append(res["confidence"])
                for h in res["results"]:
                    n = len(turn.refs) + 1
                    turn.refs[n] = {"docId": h["document_id"], "chunkId": h["chunk_id"],
                                    "label": f"{h['document_name']}, p.{h['page']}", "text": h["text"]}
                    h["ref"] = f"[{n}]"
                    for k in ("chunk_id", "document_id", "trip_id", "doc_type"):
                        h.pop(k, None)
            elif ok and name != "write_itinerary":
                turn.evidence.append(json.dumps(res))
            if name == "write_itinerary" and not ok:
                turn.failed_write = (res.get("error") or {}).get("message", "unknown error")
                res = {**res, "hint": "The itinerary was NOT changed. Call write_itinerary again with every required field "
                                      "(type, title, start_at), or tell the traveler the change failed. Never say it was added."}
            if ok and name == "write_itinerary":
                turn.failed_write = ""
                turn.wrote_itinerary = True
                yield {"type": "itinerary_updated", "itemId": res["item_id"], "action": res["action"], "undoId": res["undo_id"]}
            llm_log.log_tool(name, args, res, ok, prefetched=bool(tu.get("synthetic")))  # as the model sees it (ids stripped, refs added)
            yield {"type": "tool_result", "toolCallId": tu["id"], "ok": ok, "summary": summarize(name, args, res), **tag}
            results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": json.dumps(res),
                            **({"is_error": True} if not ok else {})})
        messages.append({"role": "user", "content": results})

    if exhausted:
        note = "\n\n(I stopped because this took too many steps.)"
        accumulated += note
        last_text += note
        if stream_text:
            turn.streamed += note
            yield {"type": "token", "text": note}
    out["text"] = accumulated if stream_text else last_text
    if agent:
        yield {"type": "agent_end", "agent": agent}


async def _merge(gens: list[AsyncIterator[dict]]) -> AsyncIterator[dict]:
    """Interleave several event streams (specialists running in parallel). A failure in any raises here."""
    q: asyncio.Queue = asyncio.Queue()
    end = object()

    async def pump(g):
        try:
            async for ev in g:
                await q.put(ev)
        except Exception as e:  # noqa: BLE001
            await q.put(e)
        finally:
            await q.put(end)

    tasks = [asyncio.create_task(pump(g)) for g in gens]
    left = len(tasks)
    try:
        while left:
            ev = await q.get()
            if ev is end:
                left -= 1
            elif isinstance(ev, Exception):
                raise ev
            else:
                yield ev
    finally:
        for t in tasks:
            t.cancel()


def _itinerary(conn, trip_id: str) -> list[dict] | None:
    try:
        return list_items(conn, trip_id)
    except Exception:  # noqa: BLE001 - context only: never fail a chat turn because of it
        return None


def _strict_create(tool: dict) -> dict:
    """The forced step is always an 'add': make the create fields required in the schema the model sees, because
    small models treat the optional-looking title as skippable and put the name in notes."""
    schema = json.loads(json.dumps(tool["input_schema"]))
    schema["required"] = ["action", "type", "title", "start_at"]
    props = schema.get("properties", {})
    if "action" in props:
        props["action"] = {"type": "string", "enum": ["create"]}
    if "title" in props:
        props["title"] = {"type": "string", "description": 'Short name of the item, e.g. "Dinner"'}
    if "type" in props:
        props["type"] = {"type": "string", "enum": ["flight", "hotel", "reservation", "activity", "transit", "note"]}
    if "start_at" in props:
        props["start_at"] = {"type": "string", "description": "ISO 8601 local time, e.g. 2026-12-02T20:00:00"}
    return {**tool, "input_schema": schema}


def _force(agent: str | None, message: str) -> str | None:
    """Small models sometimes say they added something without calling the tool: an explicit 'add ...' request
    forces the first step to be write_itinerary (the model still fills in the arguments)."""
    return "write_itinerary" if agent in (None, "itinerary") and ADD_REQUEST.search(message) else None


def _prefetch(agent: str, message: str) -> tuple[str, dict] | None:
    """Lookups made before the model's first turn: documents for document questions (and live questions about
    'my ...'), the itinerary for plan questions (an 'add ...' request skips it: it goes straight to the write)."""
    if agent == "docs" or (agent == "live" and re.search(r"\bmy\b", message, re.IGNORECASE)):
        if agent == "live" and re.search(r"\bmy (?:hotel|accommodation|stay)\b", message, re.IGNORECASE):
            return "search_docs", {"query": "hotel name and address"}  # the question's own words would match guide text, not the booking
        return "search_docs", {"query": message}
    if agent == "itinerary" and not ADD_REQUEST.search(message):
        return "read_itinerary", {}
    return None


async def _route(turn: Turn, llm, history: list[dict], user_message: str) -> AsyncIterator[dict]:
    """Yields events, then finally {"type": "_intents", "intents": [...]} (internal, not sent to the client).
    Rules first; the LLM is asked only when no rule matched (ROUTER_MODE=llm: asked every time). Any LLM failure keeps the rules' answer."""
    intents = route(user_message)
    s = get_settings()
    always = s.router_mode == "llm"
    if s.llm_provider == "demo" or not (always or (s.router_llm_fallback and not matched_any(user_message))):
        yield {"type": "_intents", "intents": intents}
        return
    yield {"type": "agent_start", "agent": "router", "label": "Understanding the question"}
    llm_log.set_context(agent="router")
    turn.llm_calls += 1
    prev = next((m["content"] for m in reversed(history) if m["role"] == "user" and isinstance(m["content"], str)), None)
    ask = f"Previous question: {prev}\n\nLatest message: {user_message}" if prev else f"Latest message: {user_message}"
    text = ""
    try:
        async for kind, payload in llm.turn(ROUTER_PROMPT, [], [{"role": "user", "content": ask}]):
            if kind == "wait":
                yield {"type": "waiting", **payload, "agent": "router"}
            elif kind == "text":
                text += payload
        if not always or re.search(r"\{.*\}", text, re.DOTALL):  # in llm mode an unusable reply keeps the rules' route
            intents = widen_fallback(parse_intents(text))
    except LLMError:
        pass  # the specialist call will report a real provider problem itself; routing just keeps the default
    yield {"type": "agent_end", "agent": "router"}
    yield {"type": "_intents", "intents": intents}


async def _rescue(turn: Turn, llm, full_text: str, failed: list[str]) -> AsyncIterator[dict]:
    """Rescue-only LLM check of citations the heuristic rejected. Yields events, then {"type": "_rescued", "markers": [...]}.
    It can only restore a citation; if the call fails or the reply is unusable, the heuristic's verdict stands."""
    claims = failed_claims(full_text, turn.refs, failed)
    if not claims:
        yield {"type": "_rescued", "markers": []}
        return
    yield {"type": "agent_start", "agent": "verifier", "label": "Double-checking sources"}
    llm_log.set_context(agent="verifier")
    turn.llm_calls += 1
    text = ""
    try:
        async for kind, payload in llm.turn(JUDGE_PROMPT, [], [{"role": "user", "content": judge_input(claims, turn.refs)}]):
            if kind == "wait":
                yield {"type": "waiting", **payload, "agent": "verifier"}
            elif kind == "text":
                text += payload
    except LLMError:
        text = ""
    yield {"type": "agent_end", "agent": "verifier"}
    ok = parse_verdicts(text, set(claims))
    yield {"type": "_rescued", "markers": [m for m in claims if m in ok and numbers_present(claims[m], turn.refs[int(m)]["text"], turn.evidence)]}


async def _run_direct(turn: Turn, llm, a: str, msgs: list[dict], user_message: str) -> AsyncIterator[dict]:
    """One specialist answers the user directly (no router call result is needed, no composer)."""
    async for ev in run_agent(turn, llm, agent=a, system=role_prompt(a, turn.trip, prefs=turn.prefs, itinerary=turn.itinerary),
                              allowed=AGENTS[a]["tools"], messages=msgs, stream_text=True, out={},
                              prefetch=_prefetch(a, user_message), force_first_tool=_force(a, user_message)):
        yield ev


async def _answer_multi(turn: Turn, llm, history: list[dict], user_message: str) -> AsyncIterator[dict]:
    if get_settings().orchestrator and get_settings().llm_provider != "demo":  # the demo model can't plan: it keeps the rule route
        from .orchestrator import is_simple, run_orchestrator

        one = is_simple(user_message)
        if one:
            async for ev in _run_direct(turn, llm, one[0], [*history, {"role": "user", "content": user_message}], user_message):
                yield ev
        else:
            async for ev in run_orchestrator(turn, llm, history, user_message):
                yield ev
        return
    intents: list[str] = ["docs"]
    async for ev in _route(turn, llm, history, user_message):
        if ev["type"] == "_intents":
            intents = ev["intents"]
        else:
            yield ev
    msgs = [*history, {"role": "user", "content": user_message}]
    if len(intents) == 1:  # the specialist answers the user directly: no extra composer call
        async for ev in _run_direct(turn, llm, intents[0], msgs, user_message):
            yield ev
        return
    outs: dict[str, dict] = {a: {} for a in intents}
    gens = [run_agent(turn, llm, agent=a, system=role_prompt(a, turn.trip, prefs=turn.prefs, itinerary=turn.itinerary), allowed=AGENTS[a]["tools"],
                      messages=msgs, stream_text=False, out=outs[a], max_iter=SPECIALIST_ITERATIONS,
                      prefetch=_prefetch(a, user_message), force_first_tool=_force(a, user_message)) for a in intents]
    async for ev in _merge(gens):
        yield ev
    findings = "\n\n".join(f"[{AGENTS[a]['label']}]\n{outs[a].get('text', '').strip() or '(no answer)'}" for a in intents)
    yield {"type": "agent_start", "agent": "composer", "label": "Composing the answer"}
    llm_log.set_context(agent="composer")
    turn.llm_calls += 1
    final = None
    async for kind, payload in llm.turn(composer_prompt(turn.trip, turn.prefs), [],
                                        [{"role": "user", "content": f"Question: {user_message}\n\nSpecialist answers:\n\n{findings}"}]):
        if kind == "wait":
            yield {"type": "waiting", **payload, "agent": "composer"}
        elif kind == "text":
            turn.streamed += payload
            yield {"type": "token", "text": payload}
        else:
            final = payload
    if final is None:
        raise RuntimeError("LLM returned no final message")
    yield {"type": "agent_end", "agent": "composer"}


async def run_turn(*, trip: dict, conversation_id: str, user_message: str, llm, hub, prefs: dict | None = None) -> AsyncIterator[dict]:
    s = get_settings()
    if s.llm_log:
        llm = llm_log.LoggedLLM(llm)
        llm_log.set_context(conversation_id=conversation_id, trip_id=trip["id"], agent=None)
    conn = connect()
    saved_assistant = False
    turn = None
    try:
        history = _load_conversation(conn, trip["id"], conversation_id)
        _save(conn, conversation_id, "user", user_message)
        try:
            tools, with_trip = _model_tools(await hub.tools())
        except Exception:  # noqa: BLE001
            yield {"type": "error", "code": "AGENT_FAILED", "message": "The tool server is unavailable.", "retryable": True}
            return
        turn = Turn(trip=trip, conversation_id=conversation_id, conn=conn, hub=hub, tools=tools, with_trip=with_trip, prefs=prefs,
                    itinerary=_itinerary(conn, trip["id"]))
        async for ev in _answer_multi(turn, llm, history, user_message):
            yield ev
        claims_change = bool(CHANGE_CLAIM.search(turn.streamed))
        asked_to_add = bool(ADD_REQUEST.search(user_message))  # an explicit "add ..." that wrote nothing is always a failure, whatever the text says
        if not turn.streamed.strip() and not turn.wrote_itinerary:  # the model (or its server) returned nothing at all
            note = ("⚠️ The assistant returned no answer"
                    + (", so the itinerary was NOT changed. Please try again, or add it in the Itinerary tab." if asked_to_add else ". Please try again."))
            turn.streamed += note
            yield {"type": "token", "text": note}
        elif not turn.wrote_itinerary and (turn.failed_write or claims_change or asked_to_add):
            note = ("\n\n⚠️ The itinerary was NOT changed: the update failed. Please try again with the day, time and a title."
                    if turn.failed_write else
                    "\n\n⚠️ The itinerary was NOT changed: no update was made. Please try again.")
            turn.streamed += note
            yield {"type": "token", "text": note}
        full_text = turn.streamed

        # citations: only markers the model used that map to a real passage (and are grounded)
        cited = []
        for m in re.findall(r"\[(\d+)\]", full_text):
            if int(m) in turn.refs and m not in cited:
                cited.append(m)
        grounded = verify_citations(full_text, turn.refs, turn.evidence)
        failed = [m for m in cited if not grounded.get(m, False)]
        if failed and s.verifier_llm_rescue and s.llm_provider != "demo":
            async for ev in _rescue(turn, llm, full_text, failed):
                if ev["type"] == "_rescued":
                    grounded = {**grounded, **{m: True for m in ev["markers"]}}
                else:
                    yield ev
        supported = [m for m in cited if grounded.get(m, False)]
        if cited:
            yield {"type": "verified", "checked": len(cited), "unsupported": len(cited) - len(supported)}
        if not cited and turn.refs and not turn.wrote_itinerary and not NOT_FOUND.search(full_text):
            # the model wrote no [n] marker at all (small models often don't): attach the passages that really support the
            # answer, found by the same word/number grounding as the verifier, instead of showing a correct answer as unsourced
            auto = auto_cite(full_text, turn.refs)
            if auto:
                note = "\n\nSources: " + " ".join(f"[{m}]" for m in auto)
                turn.streamed += note
                full_text += note
                yield {"type": "token", "text": note}
                supported = auto
                yield {"type": "verified", "checked": len(auto), "unsupported": 0}
        for m in supported:
            r = turn.refs[int(m)]
            yield {"type": "citation", "marker": f"[{m}]", "docId": r["docId"], "chunkId": r["chunkId"], "label": r["label"]}
        live_answer = bool(turn.evidence) and not supported  # answered from live data (shown with its own last-updated time)
        if turn.conf_levels and not turn.wrote_itinerary and not live_answer:  # actions skip the confidence check (spec 3.3)
            level = max(turn.conf_levels, key=RANK.get)
            if level != "none" and not supported:
                level = "low"  # CHAT-02: no (grounded) citation means no "high"
            yield {"type": "confidence", "level": level}
            if level in ("low", "none") and not supported and len(full_text.strip()) > 80 and not NOT_FOUND.search(full_text):
                # small models sometimes answer from memory when the search found nothing: say so, so it is not read as sourced
                note = ("\n\n⚠️ Not found in your documents as written: treat this as unverified general knowledge and check an official source.")
                turn.streamed += note
                full_text += note
                yield {"type": "token", "text": note}
        reason = verify_reason(user_message, full_text)
        if reason:
            yield {"type": "verify", "reason": reason}
        mid = _save(conn, conversation_id, "assistant", full_text)
        saved_assistant = True
        done = {"type": "done", "messageId": mid, "llmCalls": turn.llm_calls, "toolCalls": turn.tool_count}
        try:
            quota = quota_status(s)
        except Exception:  # noqa: BLE001 - a quota read must never break an answer
            quota = None
        if quota:
            done["quota"] = {"used": quota["used"], "limit": quota["limit"]}
        yield done
    except (LLMError, anthropic.APIError, ValueError, RuntimeError) as e:
        if isinstance(e, LLMError):
            err = {"code": "AGENT_FAILED", "message": e.message, "retryable": e.retryable}
        elif isinstance(e, anthropic.APIError):
            err = _anthropic_error(e)
        else:
            err = {"code": "AGENT_FAILED", "message": str(e)[:160], "retryable": False}
        yield {"type": "error", **err}
    finally:
        text = turn.streamed if turn else ""
        if text and not saved_assistant:  # keep partial text on error / client stop (CHAT-06)
            try:
                _save(conn, conversation_id, "assistant", text)
            except Exception:  # noqa: BLE001
                pass
        conn.close()


def new_conversation_id() -> str:
    return uuid.uuid4().hex[:12]
