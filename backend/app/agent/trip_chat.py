"""Chat-based trip creation: a small, separate agent for the Trips home screen (there is no trip yet, so no documents or itinerary).

The model has ONE tool, create_trip, and it cannot create anything: the tool only validates the values and the app shows them
as a `trip_proposed` event. The trip is created by the user pressing "Create this trip" in the UI, which calls the normal,
validated POST /api/trips. So a confused or manipulated model can at worst propose a trip the user then declines.
History is carried by the client (a short list of messages): nothing about this chat is stored on the server."""
import json
import re
from collections.abc import AsyncIterator
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from ..config import get_settings
from ..schemas import TripIn
from . import llm_log
from .llm import LLMError
from .prompt import trip_planner_prompt

MAX_STEPS = 3
MAX_TRIP_DAYS = 365
# first destination -> IANA zone. Used before the model's own value: small models misspell zones, and a wrong zone silently shifts every itinerary time.
TZ_BY_CITY = {
    "tokyo": "Asia/Tokyo", "kyoto": "Asia/Tokyo", "osaka": "Asia/Tokyo", "japan": "Asia/Tokyo", "seoul": "Asia/Seoul", "beijing": "Asia/Shanghai",
    "shanghai": "Asia/Shanghai", "hong kong": "Asia/Hong_Kong", "singapore": "Asia/Singapore", "bangkok": "Asia/Bangkok", "bali": "Asia/Makassar",
    "delhi": "Asia/Kolkata", "mumbai": "Asia/Kolkata", "india": "Asia/Kolkata", "dubai": "Asia/Dubai", "istanbul": "Europe/Istanbul",
    "london": "Europe/London", "paris": "Europe/Paris", "rome": "Europe/Rome", "madrid": "Europe/Madrid", "barcelona": "Europe/Madrid",
    "berlin": "Europe/Berlin", "amsterdam": "Europe/Amsterdam", "lisbon": "Europe/Lisbon", "vienna": "Europe/Vienna", "prague": "Europe/Prague",
    "athens": "Europe/Athens", "new york": "America/New_York", "boston": "America/New_York", "chicago": "America/Chicago",
    "denver": "America/Denver", "los angeles": "America/Los_Angeles", "san francisco": "America/Los_Angeles", "seattle": "America/Los_Angeles",
    "toronto": "America/Toronto", "vancouver": "America/Vancouver", "mexico city": "America/Mexico_City", "sydney": "Australia/Sydney",
    "melbourne": "Australia/Melbourne", "auckland": "Pacific/Auckland", "cairo": "Africa/Cairo", "cape town": "Africa/Johannesburg",
}
CREATE_TRIP = {
    "name": "create_trip",
    "description": "Propose a new trip to the traveler (nothing is created until they press the Create button). Call it once, only when you know the destination and both dates.",
    "input_schema": {"type": "object", "properties": {
        "name": {"type": "string", "description": 'Short trip name, e.g. "Tokyo in December". If the traveler gave none, use "<destination> trip".'},
        "destinations": {"type": "array", "items": {"type": "string"}, "description": "Cities or countries, e.g. [\"Tokyo\"]"},
        "start_date": {"type": "string", "description": "First day, YYYY-MM-DD"},
        "end_date": {"type": "string", "description": "Last day, YYYY-MM-DD"},
        "timezone": {"type": "string", "description": "IANA zone of the destination, e.g. Asia/Tokyo (optional)"}},
        "required": ["name", "destinations", "start_date", "end_date"]},
}


def _clean(text, limit: int) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", str(text or ""))).strip()[:limit]


def validate_proposal(args: dict, today: date) -> tuple[dict | None, str]:
    """(proposal, "") or (None, error message the model can act on). Never raises."""
    dests = args.get("destinations")
    dests = [dests] if isinstance(dests, str) else dests
    dests = [d for d in (_clean(x, 60) for x in (dests or [])) if d][:5]
    if not dests:
        return None, "destinations is empty: ask the traveler where they are going."
    name = _clean(args.get("name"), 80) or f"{dests[0]} trip"
    tz = TZ_BY_CITY.get(dests[0].lower())
    if not tz:
        tz = _clean(args.get("timezone"), 40)
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
            return None, "unknown timezone: pass the IANA zone of the destination, e.g. Europe/Paris."
    try:
        body = TripIn(name=name, destinations=dests, start_date=_clean(args.get("start_date"), 10), end_date=_clean(args.get("end_date"), 10), timezone=tz)
    except ValidationError:
        return None, "dates must be real calendar dates as YYYY-MM-DD, and the end date must not be before the start date."
    if body.start_date < today:
        return None, f"the start date {body.start_date} is in the past (today is {today}): ask the traveler for the right dates."
    if (body.end_date - body.start_date).days > MAX_TRIP_DAYS:
        return None, "the trip is longer than a year: ask the traveler to confirm the dates."
    return {"name": body.name, "destinations": body.destinations, "start_date": str(body.start_date),
            "end_date": str(body.end_date), "timezone": body.timezone}, ""


def _today() -> date:
    return datetime.now(ZoneInfo("UTC")).date()


async def run_trip_chat(llm, messages: list[dict], today: date | None = None) -> AsyncIterator[dict]:
    """Events like the trip chat's (token, tool_start, tool_result, done, error) plus `trip_proposed`."""
    s = get_settings()
    if s.llm_log:
        llm = llm_log.LoggedLLM(llm)
    llm_log.set_context(conversation_id=None, trip_id=None, agent="trip_planner")
    today = today or _today()
    system = trip_planner_prompt(today)
    msgs = [dict(m) for m in messages]
    streamed, proposed, calls, tools = "", None, 0, 0
    try:
        yield {"type": "agent_start", "agent": "trip_planner", "label": "Planning your trip"}
        for step in range(MAX_STEPS):
            calls += 1
            final, text = None, ""
            async for kind, payload in llm.turn(system, [] if step == MAX_STEPS - 1 else [CREATE_TRIP], msgs):
                if kind == "wait":
                    yield {"type": "waiting", **payload, "agent": "trip_planner"}
                elif kind == "text":
                    text += payload
                else:
                    final = payload
            if final is None:
                raise RuntimeError("LLM returned no final message")
            uses = [b for b in final["content"] if b["type"] == "tool_use" and step < MAX_STEPS - 1]
            if not uses:
                if proposed and not text.strip():
                    text = (f"Here is the trip I would create: {proposed['name']}, {', '.join(proposed['destinations'])}, "
                            f"{proposed['start_date']} to {proposed['end_date']}. Press “Create this trip” to confirm, or tell me what to change.")
                if not text.strip():
                    text = "Sorry, I did not get that. Which destination and which dates?"
                for w in re.findall(r"\S+\s*", text):
                    streamed += w
                    yield {"type": "token", "text": w}
                break
            msgs.append({"role": "assistant", "content": final["content"]})
            results = []
            for u in uses:
                tools += 1
                yield {"type": "tool_start", "toolCallId": u["id"], "name": u["name"], "label": "Preparing your trip"}
                if u["name"] != "create_trip":
                    res, err = None, "Unknown tool. Only create_trip exists."
                elif proposed:
                    res, err = None, "A trip was already proposed in this turn. Wait for the traveler."
                else:
                    res, err = validate_proposal(dict(u["input"] or {}), today)
                if res:
                    proposed = res
                    yield {"type": "trip_proposed", "trip": res}
                msg = ("Proposal shown to the traveler. The trip is NOT created until they press the Create button: "
                       "briefly summarise it and ask them to check it and confirm, or to say what to change.") if res else f"Error: {err}"
                llm_log.log_tool(u["name"], dict(u["input"] or {}), {"ok": msg} if res else {"error": err}, bool(res))
                yield {"type": "tool_result", "toolCallId": u["id"], "ok": bool(res), "summary": "proposal ready" if res else err[:120]}
                results.append({"type": "tool_result", "tool_use_id": u["id"], "content": json.dumps({"ok": msg} if res else {"error": err}), **({} if res else {"is_error": True})})
            msgs.append({"role": "user", "content": results})
        yield {"type": "agent_end", "agent": "trip_planner"}
        yield {"type": "done", "llmCalls": calls, "toolCalls": tools}
    except LLMError as e:
        yield {"type": "error", "code": "AGENT_FAILED", "message": e.message, "retryable": e.retryable}
    except RuntimeError as e:
        yield {"type": "error", "code": "AGENT_FAILED", "message": str(e)[:160], "retryable": False}
