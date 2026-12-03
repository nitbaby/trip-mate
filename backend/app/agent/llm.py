"""LLM adapters. The agent loop only needs: an async generator of ("text", str) chunks followed by one
("final", {"content": [blocks], "stop_reason": str}). Blocks use the Anthropic shape (text / tool_use /
tool_result) as the canonical format; each adapter translates to its provider's wire format.
Tests substitute a scripted fake with the same shape."""
import asyncio
import json
import math
import uuid
from collections.abc import AsyncIterator
from urllib.parse import urlparse

import anthropic
import httpx
import openai

from ..config import Settings
from .ratelimit import (
    Limits,
    TooLong,
    count_request,
    hours_until_reset,
    is_daily_exhausted,
    limiter_for,
    resolve_limits,
    retry_after_seconds,
    used_today,
)


class LLMError(Exception):
    """Provider-independent failure, already phrased for the end user."""

    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.message, self.retryable = message, retryable


# ---------- OpenAI-compatible (Gemini default, Groq, OpenRouter, Ollama, ...) ----------

def sanitize_schema(node):
    """Gemini's function schema is a strict OpenAPI subset: drop title/default/additionalProperties and
    collapse Optional[...] (anyOf with null) to the non-null type."""
    if isinstance(node, list):
        return [sanitize_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    node = {k: v for k, v in node.items() if k not in ("title", "default", "additionalProperties", "$schema")}
    if "anyOf" in node:
        options = [o for o in node["anyOf"] if o.get("type") != "null"]
        rest = {k: v for k, v in node.items() if k != "anyOf"}
        if len(options) == 1:
            return sanitize_schema({**options[0], **rest})
        node = {**rest, "anyOf": options}
    # "properties" maps parameter names to schemas: a parameter called "title" must survive
    return {k: ({n: sanitize_schema(sub) for n, sub in v.items()} if k == "properties" and isinstance(v, dict)
                else sanitize_schema(v)) for k, v in node.items()}


def to_openai_tools(tools: list[dict]) -> list[dict]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                              "parameters": sanitize_schema(t["input_schema"])}} for t in tools]


GEMINI_SKIP_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}  # documented dummy for injected calls


def to_openai_messages(system: str, messages: list[dict], gemini: bool = False) -> list[dict]:
    out = [{"role": "system", "content": system}]
    for m in messages:
        c = m["content"]
        if isinstance(c, str):
            out.append({"role": m["role"], "content": c})
        elif m["role"] == "assistant":
            text = "".join(b["text"] for b in c if b["type"] == "text")
            calls = []
            for b in c:
                if b["type"] == "tool_use":
                    call = {"id": b["id"], "type": "function",
                            "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                    if b.get("extra_content"):  # e.g. Gemini thought signatures must be echoed back
                        call["extra_content"] = b["extra_content"]
                    elif b.get("synthetic") and gemini:  # a call the app made (not the model): Gemini 3 needs a signature anyway
                        call["extra_content"] = GEMINI_SKIP_SIGNATURE
                    calls.append(call)
            msg = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
        else:  # user turn made of tool_result blocks
            for b in c:
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]})
    return out


class OpenAICompatLLM:
    def __init__(self, api_key: str, model: str, base_url: str, max_tokens: int = 2048,
                 http_client: httpx.AsyncClient | None = None, provider_name: str = "LLM",
                 reasoning_effort: str | None = None, limits: Limits | None = None, sleep=asyncio.sleep,
                 read_timeout: float = 60.0, extra_headers: dict[str, str] | None = None):
        # default SDK timeout is 10 minutes; a stalled free-tier request must not freeze the chat
        self.client = openai.AsyncOpenAI(api_key=api_key, base_url=base_url, http_client=http_client, max_retries=0,  # we retry ourselves so waits are visible and counted
                                         default_headers=extra_headers or None,  # e.g. a gateway key such as x-bf-vk
                                         timeout=httpx.Timeout(read_timeout, connect=10.0))
        self.model, self.max_tokens, self.provider = model, max_tokens, provider_name
        self.reasoning_effort = reasoning_effort
        self.gemini = provider_name == "Gemini"  # Gemini-only message quirks (thought signatures); not implied by reasoning_effort
        self.limits, self._sleep = limits, sleep
        self._required_ok = True  # flips to False once the server turns out not to honour tool_choice=required

    @staticmethod
    def _detail(e: Exception) -> tuple[object, str]:
        """(headers, body text) of an API error, for reading the provider's retry hints."""
        resp = getattr(e, "response", None)
        headers = getattr(resp, "headers", None)
        body = getattr(e, "body", None)
        text = json.dumps(body) if body is not None else ""
        try:
            text += getattr(resp, "text", "") or ""
        except Exception:  # noqa: BLE001 - streamed responses may not be readable
            pass
        return headers, text

    def _wrap(self, e: Exception) -> LLMError:
        p = self.provider
        if isinstance(e, (openai.AuthenticationError, openai.PermissionDeniedError)):
            return LLMError(f"{p} rejected the API key. Check the key in .env.", False)
        if isinstance(e, openai.NotFoundError):
            return LLMError(f"{p} does not know the model '{self.model}'. Set a valid model name in .env.", False)
        if isinstance(e, openai.RateLimitError):
            headers, text = self._detail(e)
            if is_daily_exhausted(text):
                return LLMError(f"{p} says the daily request limit is used up. It resets at midnight Pacific time "
                                f"(in about {hours_until_reset(self.limits.tz if self.limits else 'America/Los_Angeles')} h).", False)
            wait = retry_after_seconds(headers, text)
            hint = f" Try again in about {math.ceil(wait)} s." if wait else " Wait a minute and retry."
            return LLMError(f"{p} rate limit reached.{hint}", True)
        if isinstance(e, openai.APITimeoutError):
            return LLMError(f"{p} took too long to answer. Please retry, or try a lighter model.", True)
        if isinstance(e, openai.APIConnectionError):
            return LLMError(f"Could not reach {p}. Check your connection and retry.", True)
        if isinstance(e, openai.APIStatusError) and e.status_code == 402:
            return LLMError(f"{p} says the prepaid credits for this API key's project are used up. "
                            "Check billing in Google AI Studio, or use a key from a free-tier project.", False)
        if isinstance(e, openai.APIStatusError) and e.status_code >= 500:
            return LLMError(f"{p} is having problems. Please retry.", True)
        if isinstance(e, openai.APIStatusError):
            return LLMError(f"{p} rejected the request ({e.status_code}).", False)
        return LLMError("The assistant hit an unexpected error.", True)

    def _retry_delay(self, e: Exception, attempt: int) -> float | None:
        """Seconds to wait before retrying this failure, or None if it should not be retried."""
        max_wait = self.limits.max_wait if self.limits else 30.0
        if isinstance(e, openai.RateLimitError):
            headers, text = self._detail(e)
            if is_daily_exhausted(text):
                return None
            delay = retry_after_seconds(headers, text)
            delay = (delay + 1.0) if delay is not None else 5.0 * (attempt + 1)
            return delay if delay <= max_wait else None
        if isinstance(e, openai.APIStatusError) and e.status_code in (500, 502, 503, 504):
            return 2.0 if attempt == 0 else None
        if isinstance(e, openai.APIConnectionError) and not isinstance(e, openai.APITimeoutError):
            return 1.0 if attempt == 0 else None
        return None

    async def turn(self, system: str, tools: list[dict], messages: list[dict],
                   force_tool: str | None = None) -> AsyncIterator[tuple[str, object]]:
        """Yields ("wait", {"seconds", "reason"}) while queued or backing off, then ("text", ...) chunks, then ("final", ...)."""
        lim = self.limits
        attempt = 0
        while True:
            if lim:  # budget first: the daily cap, then a slot in the per-minute window shared by all agents
                if lim.daily and used_today(lim) >= lim.daily:
                    raise LLMError(f"The daily limit of {lim.daily} assistant requests is used up. It resets at midnight "
                                   f"Pacific time (in about {hours_until_reset(lim.tz)} h).", False)
                if lim.rpm:
                    try:
                        wait = limiter_for(lim.model_key, lim.rpm).reserve(lim.max_wait)
                    except TooLong as t:
                        raise LLMError(f"Too many assistant requests right now. Try again in about {math.ceil(t.seconds)} s.", True) from t
                    if wait > 0.5:
                        yield "wait", {"seconds": math.ceil(wait), "reason": "rate_limit"}
                    if wait > 0:
                        await self._sleep(wait)
                count_request(lim)
            text, calls, finish, started = "", [], None, False  # calls: {id, name, args, index, extra}
            choice = "required" if force_tool and self._required_ok else openai.NOT_GIVEN
            try:
                stream = await self.client.chat.completions.create(
                    model=self.model, max_tokens=self.max_tokens, temperature=0.2, stream=True,
                    messages=to_openai_messages(system, messages, gemini=self.gemini), tools=to_openai_tools(tools) or openai.NOT_GIVEN,
                    reasoning_effort=self.reasoning_effort or openai.NOT_GIVEN,
                    tool_choice=choice)
                async for chunk in stream:
                    if not chunk.choices:
                        continue
                    ch = chunk.choices[0]
                    d = ch.delta
                    if d.content:
                        started = True
                        text += d.content
                        yield "text", d.content
                    for tc in d.tool_calls or []:
                        started = True
                        fn = tc.function
                        if fn and fn.name:  # a name only ever appears on the first fragment of a call
                            calls.append({"id": tc.id or f"call_{uuid.uuid4().hex[:10]}", "name": fn.name, "args": "",
                                          "index": tc.index, "extra": (tc.model_extra or {}).get("extra_content")})
                        if fn and fn.arguments is not None and calls:
                            target = next((c for c in reversed(calls) if c["index"] == tc.index), calls[-1])
                            target["args"] += fn.arguments
                    if ch.finish_reason:
                        finish = ch.finish_reason
                if choice == "required" and not text and not calls:
                    # Some servers (e.g. vLLM with its Mistral tool parser) accept tool_choice=required but stream nothing back:
                    # only one tool is offered on a forced step, so plain "auto" is a safe fallback.
                    self._required_ok = False
                    continue
                break
            except openai.OpenAIError as e:
                if choice == "required" and isinstance(e, openai.BadRequestError):  # the server rejects tool_choice=required
                    self._required_ok = False
                    continue
                delay = None if started else self._retry_delay(e, attempt)  # never retry after output began
                if delay is None or attempt >= 2:
                    raise self._wrap(e) from e
                attempt += 1
                yield "wait", {"seconds": math.ceil(delay), "reason": "retry"}
                await self._sleep(delay)
        blocks = [{"type": "text", "text": text}] if text else []
        for c in calls:
            args = parse_tool_args(c["args"])
            block = {"type": "tool_use", "id": c["id"], "name": c["name"], "input": args if isinstance(args, dict) else {}}
            if c["extra"]:
                block["extra_content"] = c["extra"]
            blocks.append(block)
        yield "final", {"content": blocks, "stop_reason": "tool_use" if calls else (finish or "end_turn")}


# ---------- Anthropic ----------

class AnthropicLLM:
    def __init__(self, api_key: str, model: str, max_tokens: int = 2048):
        self.client = anthropic.AsyncAnthropic(api_key=api_key)
        self.model, self.max_tokens = model, max_tokens

    async def turn(self, system: str, tools: list[dict], messages: list[dict],
                   force_tool: str | None = None) -> AsyncIterator[tuple[str, object]]:
        extra = {"tool_choice": {"type": "tool", "name": force_tool}} if force_tool else {}
        messages = [{**m, "content": [{k: v for k, v in b.items() if k != "synthetic"} for b in m["content"]]}
                    if isinstance(m["content"], list) else m for m in messages]  # Anthropic rejects unknown block fields
        try:
            async with self.client.messages.stream(model=self.model, max_tokens=self.max_tokens, system=system,
                                                   tools=tools, messages=messages, **extra) as stream:
                async for text in stream.text_stream:
                    yield "text", text
                final = await stream.get_final_message()
        except anthropic.AuthenticationError as e:
            raise LLMError("Anthropic rejected the API key. Check ANTHROPIC_API_KEY.", False) from e
        except (anthropic.RateLimitError, anthropic.APIConnectionError) as e:
            raise LLMError("The assistant is busy or unreachable. Please retry.", True) from e
        except anthropic.APIStatusError as e:
            raise LLMError("Anthropic had a problem with this request.", e.status_code >= 500) from e
        blocks = []
        for b in final.content:
            if b.type == "text":
                blocks.append({"type": "text", "text": b.text})
            elif b.type == "tool_use":
                blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
        yield "final", {"content": blocks, "stop_reason": final.stop_reason}


# ---------- factory ----------

def missing_key_message(s: Settings) -> str:
    if s.llm_provider == "demo":
        return ""
    name = {"gemini": "GEMINI_API_KEY", "openai": "LLM_API_KEY (and LLM_MODEL, LLM_BASE_URL)",
            "anthropic": "ANTHROPIC_API_KEY"}.get(s.llm_provider, "LLM_PROVIDER (gemini, openai or anthropic)")
    return f"{name} is not set. Add it to .env and restart."


def parse_tool_args(raw: str) -> object:
    """Parse streamed tool-call arguments. vLLM's Mistral parser drops the closing quote/braces of the last fragment
    (`{"title": "Dinner", "start_at": "2026-12-02T20:00:00`), so close an unterminated string and open objects before giving up."""
    raw = raw or "{}"
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    stack, in_str, esc = [], False, False
    for ch in raw:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
    try:
        return json.loads(raw + ('"' if in_str else "") + "".join(reversed(stack)))
    except json.JSONDecodeError:
        return {}


def parse_extra_headers(raw: str) -> dict[str, str]:
    """LLM_EXTRA_HEADERS is a JSON object, e.g. {"x-bf-vk": "..."}. Bad JSON fails loudly at startup, without echoing the value."""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError("LLM_EXTRA_HEADERS must be a JSON object, e.g. {\"x-bf-vk\": \"...\"}") from None
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise ValueError("LLM_EXTRA_HEADERS must be a JSON object of string names to string values")
    return data


def model_info(s: Settings) -> tuple[str, bool]:
    """(model name, runs on this computer?) for the Settings screen. Not a secret: it is the name in .env, never a key."""
    if s.llm_provider == "demo":
        return "demo stand-in (not an AI)", True
    if s.llm_provider == "gemini":
        return s.gemini_model, False
    if s.llm_provider == "anthropic":
        return s.anthropic_model, False
    if s.llm_provider == "openai":
        host = urlparse(s.llm_base_url).hostname or ""
        return s.llm_model, host in ("localhost", "127.0.0.1", "::1")
    return "", False


def build_llm(s: Settings):
    """Return the configured LLM adapter, or None when it is not configured."""
    if s.llm_provider == "demo":  # deterministic stand-in for tests/demos (see demo_llm.py)
        from .demo_llm import DemoLLM

        return DemoLLM()
    if s.llm_provider == "gemini" and s.gemini_api_key:
        return OpenAICompatLLM(s.gemini_api_key, s.gemini_model, s.gemini_base_url, provider_name="Gemini",
                               reasoning_effort=s.gemini_reasoning_effort or None, limits=resolve_limits(s))
    if s.llm_provider == "openai" and s.llm_api_key and s.llm_model and s.llm_base_url:
        return OpenAICompatLLM(s.llm_api_key, s.llm_model, s.llm_base_url, provider_name="The LLM provider",
                               limits=resolve_limits(s), read_timeout=s.llm_timeout_seconds,
                               reasoning_effort=s.llm_reasoning_effort or None,  # e.g. "none" turns Qwen3 thinking off on Ollama
                               extra_headers=parse_extra_headers(s.llm_extra_headers))
    if s.llm_provider == "anthropic" and s.anthropic_api_key:
        return AnthropicLLM(s.anthropic_api_key, s.anthropic_model)
    return None
