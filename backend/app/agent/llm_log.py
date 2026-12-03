"""Local log of every LLM request and tool call (on by default; LLM_LOG=false turns it off). One JSON object per line in
<data dir>/llm_log.jsonl: what each agent sent to the model (system prompt, messages, offered tools), what came
back (text, tool calls), how long it took, and each tool call's arguments and result.

The file contains your documents' text (prompts and tool results), so it stays on this machine;
sensitive values are already masked before anything reaches the model. When it passes LLM_LOG_MAX_MB it is moved to
llm_log.jsonl.1 (one old file is kept). Logging never breaks a chat turn: write errors are ignored."""
import contextvars
import json
import time
from datetime import datetime, timezone

from ..config import get_settings
from .prompt import PROMPT_VERSION

_ctx: contextvars.ContextVar[dict | None] = contextvars.ContextVar("llm_log_ctx", default=None)
CLIP_MESSAGE = 8000   # characters kept per message / tool result in the log
CLIP_TOOL = 4000


def enabled() -> bool:
    return bool(get_settings().llm_log)


def set_context(**kw) -> None:
    """conversation_id / trip_id / agent for the entries written from here on (per task, so parallel agents don't mix)."""
    cur = dict(_ctx.get() or {})
    cur.update(kw)
    _ctx.set(cur)


def _clip(obj, limit: int):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + f"...[truncated, {len(s)} chars]"


def write(entry: dict) -> None:
    s = get_settings()
    if not s.llm_log:
        return
    try:
        path = s.tripmate_data_dir / "llm_log.jsonl"
        if path.exists() and path.stat().st_size > s.llm_log_max_mb * 1024 * 1024:
            path.replace(path.with_name("llm_log.jsonl.1"))
        row = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **(_ctx.get() or {}), **entry}
        with path.open("a", encoding="utf8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001 - a log problem must never fail an answer
        pass


def log_tool(name: str, args: dict, result: dict, ok: bool, prefetched: bool = False) -> None:
    if enabled():
        write({"kind": "tool", "name": name, "args": args, "ok": ok, "prefetched": prefetched, "result": _clip(result, CLIP_TOOL)})


class LoggedLLM:
    """Wraps an LLM adapter: same interface, plus one log entry per turn() (written when the stream ends or fails)."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def turn(self, system, tools, messages, **kw):
        started, text, final, error = time.monotonic(), "", None, None
        try:
            async for kind, payload in self._inner.turn(system, tools, messages, **kw):
                if kind == "text":
                    text += payload
                elif kind == "final":
                    final = payload
                yield kind, payload
        except BaseException as e:  # noqa: BLE001 - recorded, then re-raised unchanged
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            calls = [{"name": b["name"], "input": b["input"]} for b in (final or {}).get("content", []) if b.get("type") == "tool_use"]
            write({"kind": "llm", "prompt_version": PROMPT_VERSION, "model": getattr(self._inner, "model", None), "seconds": round(time.monotonic() - started, 2),
                   "system": system, "tools_offered": [t["name"] for t in tools or []], "force_tool": kw.get("force_tool"),
                   "messages": [_clip(m, CLIP_MESSAGE) for m in messages], "reply_text": text, "reply_tool_calls": calls,
                   "stop_reason": (final or {}).get("stop_reason"), "error": error})
