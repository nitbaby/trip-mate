import type { AssistantMessage, ChatEvent } from "../types";

export const newAssistant = (id: string): AssistantMessage => ({
  id, role: "assistant", text: "", tools: [], agents: [], citations: {}, itinerary: [], status: "streaming",
});

/** Pure: fold one streamed event into the assistant message (spec 5.2 client behaviour). */
export function applyEvent(m: AssistantMessage, e: ChatEvent): AssistantMessage {
  // any progress (not another wait) means the wait is over
  const next = fold(e.type === "waiting" ? m : m.waiting ? { ...m, waiting: undefined } : m, e);
  return next;
}

function fold(m: AssistantMessage, e: ChatEvent): AssistantMessage {
  switch (e.type) {
    case "waiting":
      return { ...m, waiting: { seconds: e.seconds, reason: e.reason } };
    case "token":
      return { ...m, text: m.text + e.text };
    case "agent_start":
      // the orchestrator plans in several steps: one block, set running again, not a duplicate (the UI keys blocks by name)
      return m.agents.some((a) => a.name === e.agent)
        ? { ...m, agents: m.agents.map((a) => (a.name === e.agent ? { ...a, status: "running" } : a)) }
        : { ...m, agents: [...m.agents, { name: e.agent, label: e.label, status: "running" }] };
    case "agent_end":
      return { ...m, agents: m.agents.map((a) => (a.name === e.agent ? { ...a, status: "done" } : a)) };
    case "verified":
      return { ...m, verification: { checked: e.checked, unsupported: e.unsupported } };
    case "tool_start":
      return { ...m, tools: [...m.tools, { id: e.toolCallId, name: e.name, label: e.label, status: "running", agent: e.agent }] };
    case "tool_result":
      return {
        ...m,
        tools: m.tools.map((t) => (t.id === e.toolCallId ? { ...t, status: e.ok ? "ok" : "failed", summary: e.summary } : t)),
      };
    case "citation":
      return { ...m, citations: { ...m.citations, [e.marker]: { marker: e.marker, docId: e.docId, chunkId: e.chunkId, label: e.label } } };
    case "confidence":
      return { ...m, confidence: e.level };
    case "verify":
      return { ...m, verify: e.reason };
    case "itinerary_updated":
      return { ...m, itinerary: [...m.itinerary, { itemId: e.itemId, action: e.action, undoId: e.undoId }] };
    case "error":
      return { ...m, status: "error", error: { message: e.message, retryable: e.retryable } };
    case "trip_proposed":
      return { ...m, proposal: e.trip };
    case "done":
      return { ...m, id: e.messageId ?? m.id, status: "done", quota: e.quota };
  }
}

/** Plain text of an answer for the screen-reader announcement (markers and markdown removed). */
export function plainText(text: string): string {
  return text.replace(/\[\d+\]/g, "").replace(/\*\*?([^*]+)\*\*?/g, "$1").replace(/^\s*[*-]\s+/gm, "").replace(/\s+/g, " ").trim();
}

/** The banner shows for low/none confidence (CHAT-02). */
export const needsBanner = (m: AssistantMessage) => m.confidence === "low" || m.confidence === "none";
