import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api/client";
import { applyEvent, newAssistant } from "../lib/chatReducer";
import { streamNewTripChat } from "../lib/sse";
import type { AssistantMessage, ChatMessage, TripProposal } from "../types";
import { Button, ErrorNote, field } from "./ui";

const YES = /^\s*(yes|yep|yeah|ok|okay|sure|confirm|create( it| this trip)?|go ahead|looks good)\W*$/i;

/** Describe a trip in your own words; the assistant proposes it and the trip is created only when you press the button. */
export default function NewTripChat() {
  const nav = useNavigate();
  const qc = useQueryClient();
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const ctl = useRef<AbortController | null>(null);
  const n = useRef(0);

  const create = useMutation({
    mutationFn: (t: TripProposal) => api.createTrip(t),
    onSuccess: (t) => { qc.invalidateQueries({ queryKey: ["trips"] }); nav(`/trips/${t.id}/docs`); },
  });
  const pending = [...messages].reverse().find((m): m is AssistantMessage => m.role === "assistant" && !!m.proposal)?.proposal;
  const lastIsProposal = messages.length > 0 && (messages[messages.length - 1] as AssistantMessage).proposal !== undefined;

  async function send(text: string) {
    const history = [...messages, { id: `u${++n.current}`, role: "user" as const, text }];
    const reply = newAssistant(`a${++n.current}`);
    setMessages([...history, reply]);
    setBusy(true); setError(null);
    ctl.current = new AbortController();
    let cur = reply;
    try {
      const wire = history.filter((m) => m.text.trim()).map((m) => ({ role: m.role, content: m.text }));
      for await (const ev of streamNewTripChat(wire, ctl.current.signal)) {
        cur = applyEvent(cur, ev);
        setMessages([...history, cur]);
      }
    } catch (e) {
      if ((e as Error).name !== "AbortError") setError(e);
    } finally {
      setBusy(false);
    }
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    const text = draft.trim();
    if (!text || busy) return;
    setDraft("");
    if (pending && lastIsProposal && YES.test(text)) create.mutate(pending); // a typed "yes" to the last proposal = the button
    else void send(text);
  }

  return (
    <section aria-label="Create a trip by chatting" className="mt-4 rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
      <h2 className="mb-1 font-semibold">Plan a new trip</h2>
      <p className="mb-3 text-sm text-slate-500">Tell me where and when, for example “a week in Tokyo from 10 December 2026”.</p>
      <div className="space-y-2" aria-live="polite">
        {messages.map((m) => (
          <div key={m.id} className={m.role === "user" ? "text-right" : ""}>
            {m.text && <p className={`inline-block max-w-[90%] whitespace-pre-wrap rounded-lg px-3 py-2 text-left text-sm ${m.role === "user" ? "bg-indigo-600 text-white" : "bg-slate-100 dark:bg-slate-800"}`}>{m.text}</p>}
            {m.role === "assistant" && m.proposal && (
              <div className="mt-2 rounded-lg border border-indigo-300 p-3 text-sm dark:border-indigo-700" data-testid="trip-proposal">
                <p className="font-semibold">{m.proposal.name}</p>
                <p className="text-slate-600 dark:text-slate-300">{m.proposal.destinations.join(", ")} · {m.proposal.start_date} → {m.proposal.end_date} · {m.proposal.timezone}</p>
                <Button className="mt-2 w-full" disabled={create.isPending || busy} onClick={() => create.mutate(m.proposal!)}>
                  {create.isPending ? "Creating…" : "Create this trip"}
                </Button>
              </div>
            )}
            {m.role === "assistant" && m.status === "streaming" && !m.text && <p className="text-sm text-slate-500">Thinking…</p>}
            {m.role === "assistant" && m.status === "error" && <ErrorNote error={m.error} />}
          </div>
        ))}
      </div>
      <ErrorNote error={error} />
      <ErrorNote error={create.error} />
      <form onSubmit={submit} className="mt-3 flex gap-2">
        <label htmlFor="new-trip-msg" className="sr-only">Describe your trip</label>
        <input id="new-trip-msg" className={field} value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Describe your trip" />
        <button type="submit" disabled={busy || !draft.trim()} className="min-h-11 rounded-lg bg-indigo-600 px-4 font-medium text-white disabled:bg-indigo-300">Send</button>
      </form>
    </section>
  );
}
