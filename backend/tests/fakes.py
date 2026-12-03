import itertools

_ids = itertools.count(1)


class ScriptedLLM:
    """Stands in for AnthropicLLM. Each turn is a dict {text, tools:[(name,input)], raise} or a callable
    (system, tools, messages) -> dict."""

    def __init__(self, turns):
        self.turns, self.calls = list(turns), []

    async def turn(self, system, tools, messages, force_tool=None):
        self.calls.append({"system": system, "tools": tools, "messages": [dict(m) for m in messages], "force_tool": force_tool})
        t = self.turns.pop(0)
        if callable(t):
            t = t(system, tools, messages)
        text = t.get("text", "")
        if text:
            mid = len(text) // 2
            yield "text", text[:mid]
            if t.get("raise"):
                raise t["raise"]
            yield "text", text[mid:]
        elif t.get("raise"):
            raise t["raise"]
        blocks = [{"type": "text", "text": text}] if text else []
        for name, inp in t.get("tools", []):
            blocks.append({"type": "tool_use", "id": f"tu_{next(_ids)}", "name": name, "input": inp})
        yield "final", {"content": blocks, "stop_reason": "tool_use" if t.get("tools") else "end_turn"}


class Via:
    """Test helper: a trivial orchestrator that calls ONE specialist with the user's message and returns its answer verbatim,
    so a test that scripts a specialist's own turns need not script the orchestrator too. `specialist` is docs, live,
    itinerary (read) or add (itinerary, mode "add"). Everything that is not the orchestrator goes to `inner`;
    `calls` are the inner model's calls only, so indexes in existing assertions are unchanged."""

    def __init__(self, inner, specialist="docs"):
        self.inner, self.specialist = inner, specialist

    @property
    def calls(self):
        return self.inner.calls

    async def turn(self, system, tools, messages, force_tool=None):
        if "You coordinate specialists" not in system:
            async for x in self.inner.turn(system, tools, messages, **({"force_tool": force_tool} if force_tool else {})):
                yield x
            return
        import re
        start = max(i for i, m in enumerate(messages) if m["role"] == "user" and isinstance(m["content"], str))
        results = [b for m in messages[start + 1:] if isinstance(m["content"], list) for b in m["content"] if b.get("type") == "tool_result"]
        if results:
            text = "\n\n".join(b["content"] for b in results if b["content"] != "(no answer)")
            for w in re.findall(r"\S+\s*", text):
                yield "text", w
            yield "final", {"content": [{"type": "text", "text": text}] if text else [], "stop_reason": "end_turn"}
            return
        name = {"docs": "ask_documents", "live": "ask_live"}.get(self.specialist, "ask_itinerary")
        args = {"request": messages[start]["content"]}
        if name == "ask_itinerary":
            args["mode"] = "add" if self.specialist == "add" else "read"
        yield "final", {"content": [{"type": "tool_use", "id": f"via_{next(_ids)}", "name": name, "input": args}], "stop_reason": "tool_use"}
