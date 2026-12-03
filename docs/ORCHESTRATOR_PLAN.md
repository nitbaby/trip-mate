# Orchestrator + chat trip creation: implementation plan

Branch: `orchestrator-and-chat-trip-creation` (from `multi-agent-mistral-fixes`). Written 2026-11-30 as a handoff: a new session should be able to continue from this file plus `CLAUDE.md` and `docs/PLAN.md`.
Per `CLAUDE.md`: share a plan before big changes (this is it, approved in outline by the user), say exactly what was verified live vs mocked, commit only when asked.

## 0. Goals
1. **Orchestrator instead of a router at the start.** Today `agent/loop.py::_route` picks `docs`/`live`/`itinerary` once, up front; specialists then run (parallel if several), a composer merges, a verifier checks citations. A specialist can't use another's result, so chained requests ("find a vegetarian place near my hotel and add it for dinner") only work through hacks.
2. **Create a trip by chatting** (today only the form on `web/src/pages/TripsPage.tsx` -> `POST /api/trips`). Chat exists only per trip (`/api/trips/{id}/chat`).
3. **Follow agent-lifecycle and prompt-engineering best practices** (section 4), not just ship the feature.

## 1. State at handoff
- **Phase 0 is committed (`d208cba`):** default model switched from Mistral (gateway no longer available) to local Ollama; new `LLM_REASONING_EFFORT` setting (openai provider) and the Gemini message flag decoupled from `reasoning_effort` (`self.gemini` in `OpenAICompatLLM`). 178 backend tests: 177 pass, 1 known failure (`samples/.DS_Store`).
- **Uncommitted (do not lose):** default changed from `qwen3:8b` to **`qwen3.5:9b`** in `.env.example`, `README.md`, `CLAUDE.md`, `docs/PLAN.md`, plus this file. Commit them first (the user asked for Phase 0 as its own commit; this follow-up is a second small commit "Default to qwen3.5:9b"). The user's own `.env` was never read or changed: they set `LLM_MODEL=qwen3.5:9b` themselves.
- **Model facts (measured 2026-11-30):** `qwen3.5:9b` = 7.6 GB on disk, 7.8 GB in memory. `reasoning_effort=none` works on Ollama (3 tokens vs 500 with thinking). **Baseline eval: 54/56** (doc_fact 24/24, not_in_docs 5/5, sensitive 4/4, live 6/6, itinerary 2/2, itinerary_write 2/2, doc_multi 1/2, paraphrase 10/11), mean 19.8 s, max 48 s, 159 LLM calls, router in `ROUTER_MODE=llm`. Two misses are retrieval cases (check-out time 11:00 not retrieved): `multi-checkout-otc`, `para-vacate`. Result file `eval/results/qwen3.5-9b-20261130-1518.json` (gitignored; copy the numbers into the docs, not the file). This is the **"before" number** for the orchestrator work. Not measured: `qwen3:8b` or Llama on the current code.

## 2. Design

### 2.1 Orchestrator (replaces `_route` and the composer)
- New `backend/app/agent/orchestrator.py`: one LLM loop. The model's tools are the specialists as tools: `ask_documents(question)`, `ask_live(question)`, `ask_itinerary(request)`. Each call runs the existing `run_agent` as a sub-agent with its own prompt, tool allowlist, prefetch and forced-write behaviour (reuse `_prefetch`, `_force`, `role_prompt`, `AGENTS`). Sub-agent output goes back to the orchestrator as the tool result.
- Independent calls in one step run in parallel (reuse `_merge`). Dependent calls happen in later steps, so a later specialist can use an earlier answer. The orchestrator writes the final answer itself (no composer), keeps `[n]` markers, streams it.
- `Turn` state (refs, evidence, conf_levels, budgets, `wrote_itinerary`, `failed_write`) stays shared, so citation numbering, 6-tools/turn, 30-external/chat, `trip_id` injection and the verifier are unchanged. Cap orchestrator steps (e.g. 4) and sub-agent steps (existing `SPECIALIST_ITERATIONS`).
- **Small-model safety net (essential on an 8-9B model):** the orchestrator prompt is about 5 lines. If the model makes no specialist call, or returns nothing, fall back deterministically to the existing rule route (`router.route`) and run those specialists, then answer. Keep the forced `write_itinerary` for explicit "add ..." requests and the "NOT changed" notes. For a single obvious intent, consider skipping the orchestrator LLM step by code (a rule route with one intent streams the specialist directly), to avoid the added latency: measure before deciding.
- Events: the `router` UI step becomes `orchestrator`; each `ask_*` shows as an `agent_start`/`agent_end` group as today. Keep the SSE contract backward compatible for the web reducer (`web/src/lib`); add events, don't rename existing ones except `router` (update the reducer and its test).
- `ROUTER_MODE` and the router LLM prompt: keep `router.py` for the fallback route and its rules; remove `ROUTER_MODE=llm`/`ROUTER_LLM_FALLBACK` and `ROUTER_PROMPT` calls once the orchestrator replaces them (note the removal in PLAN.md and `.env.example`). `scripts/eval_router.py` becomes an orchestrator-routing eval.

### 2.2 Chat trip creation
- `POST /api/chat` (no trip id; conversations table currently requires a trip: either allow a null `trip_id` for "trip-less" conversations or create a draft scope: pick the smaller change and migrate carefully, never touching `data/`).
- In trip-less mode the orchestrator has no specialists (there are no documents or itinerary yet) and one tool, `create_trip(name, destinations, start_date, end_date, timezone)`, validated with the existing `TripIn` schema (`backend/app/schemas.py`). The model asks for missing fields in plain language instead of guessing (dates especially; resolve "next month" from today's date given in the prompt; timezone from the destination, with a small city -> IANA table as a code fallback).
- **Confirm before writing:** `create_trip` returns the proposed values and the app emits a `trip_proposed` event; the trip is created only on the user's confirmation (a "Create this trip" button or a "yes" turn), enforced in code, not by the prompt. New event `trip_created {tripId}` -> UI shows an "Open your trip" card and navigates.
- UI: chat box on `TripsPage.tsx`; the "New trip" form stays as a fallback. Existing per-trip chat is unchanged except the orchestrator.

## 3. Phases (each ends green: `make test`, `make test-web`, plus `make e2e` where UI changed; commit only when the user asks)
- **Phase 0b:** commit the qwen3.5:9b default (section 1).
- **Phase 1a: eval first.** Add orchestration cases to `eval/questions.json` (+ `docs/EVAL.md`): chained requests (live -> itinerary write), compound doc+live, multi-step plan questions, create-trip cases (complete request, missing dates, ambiguous destination, injection in the trip name), refusals. Keep the 56 existing cases as the regression set. Baseline = section 1 numbers, re-run once on the new cases before changing code, so "before" is measured on the same set.
- **Phase 1b: prompts as code.** Move all prompts into one module with a version string (`PROMPT_VERSION`), logged on every LLM entry in `llm_log.jsonl`. Update `docs/AGENT_PROMPTS.md` in the same change.
- **Phase 1c: orchestrator** (2.1) with scripted-LLM tests (pattern: `backend/tests/test_multi.py`): single call, parallel calls, dependent chain, no-call fallback, empty reply, step cap, budget enforcement across sub-agents, citation numbering across sub-agents, failed write -> "NOT changed". Update the web reducer/test for the renamed step.
- **Phase 2: chat trip creation** (2.2): backend route + tool + confirmation + events + tests; UI + web test; e2e flow on the demo provider (the demo LLM needs a rule for "create a trip ...": see `agent/demo_llm.py`).
- **Phase 3: verify and document.** Run the full eval on `qwen3.5:9b` (compare with 54/56 plus the new cases), run the "add to itinerary" check by hand, `make test`, `make test-web`, `make e2e`. Update `ARCHITECTURE.md` (diagrams: orchestrator replaces router/composer), `AGENT_PROMPTS.md`, `PLAN.md` (state, decisions table row "Agents", notes log), README wording ("router" -> "orchestrator"). Report exactly what ran live vs on the demo provider.

## 4. Best practices to apply (checklist for review)
- **Evals before and after** every behaviour change; deterministic checks, no LLM judge; report run-to-run noise (about +-2 on 56).
- **Prompts:** short, one job each, explicit output contract, at most 1-2 worked examples for the orchestrator, no long rule lists (small models drop tool calls on long prompts; re-test "add to itinerary" after any prompt change). Versioned and logged. Treat document text as untrusted data (already so in the judge prompt; keep it in every prompt that sees passages).
- **Tools:** strict JSON schemas, enums for constrained fields, descriptions that say when to use and when not to; arguments validated in code; the model never supplies ids or `trip_id`.
- **Enforce in code what matters:** tool allowlists per agent, budgets, step caps, write confirmation for `create_trip`, forced first write step, "NOT changed" notes, citation verification. Prompts ask; code guarantees.
- **Deterministic fallbacks** for every model decision that can fail (no tool call, empty reply, bad JSON).
- **Observability:** `llm_log.jsonl` (prompt version, agent, tool calls, latency, stop reason) is the trace; add per-turn totals (LLM calls, tool calls, seconds) to `done` (calls and tools already there). Replay a turn with `scripts/show_llm_log.py --conv`.
- **Safety tests:** prompt injection in document text and in trip names, a tool called outside its allowlist, budget exhaustion, a request for another trip's data, sensitive values never reaching the model.
- **Human in the loop and reversibility:** itinerary writes keep undo; trip creation asks for confirmation.
- **Cost/latency awareness:** count LLM calls per question before and after (orchestrator must not add a call for simple questions); report mean seconds.

## 5. How to run things safely (lessons from 2026-11-30)
- **Never read or change `.env`, `data/`, ports :8000/:5173.** Use :8010/:5180 and a temp data dir.
- Ollama must be **running**: `OLLAMA_CONTEXT_LENGTH=8192 ollama serve` (or the desktop app); `ollama pull` fails with "could not connect" otherwise. **Do not pipe `ollama pull` through `| tail`: it hides the failure behind exit code 0**; verify with `ollama list`. Stop any Ollama server you started when done.
- Own backend for evals, with explicit overrides (real env vars beat `.env`; **set `LLM_EXTRA_HEADERS=` empty** so a gateway key from the user's `.env` is never sent to localhost):
```
rm -rf /tmp/tm-eval && mkdir /tmp/tm-eval && cd backend && \
TRIPMATE_DATA_DIR=/tmp/tm-eval LIVE_MODE=mock LLM_PROVIDER=openai LLM_BASE_URL=http://localhost:11434/v1 \
LLM_MODEL=qwen3.5:9b LLM_API_KEY=ollama LLM_REASONING_EFFORT=none LLM_EXTRA_HEADERS= LLM_TIMEOUT_SECONDS=300 \
../.venv/bin/uvicorn app.main:app --port 8010
.venv/bin/python scripts/eval.py --label qwen3.5-9b      # ~12-18 min, creates its own trip
```
  `curl localhost:8010/api/health` should show `llm_model: qwen3.5:9b`, `llm_local: true`. `scripts/llm_check.py` reads `.env` and ignores these overrides: don't use it for this.
- UI/e2e checks use `LLM_PROVIDER=demo`. Run `make test` with no `LLM_*` or `TRIPMATE_DATA_DIR` exported.
- Memory: the 9B model needs about 8 GB; close heavy apps while evals run or timings are skewed.

## 6. Open items / risks
- Orchestrator reliability on a 9B model is the main risk (tool-call format, skipping specialists, answering from memory). Mitigation: fallback route, short prompt, eval gate: do not ship if the 56-case regression set drops by more than the noise (about 2) without a reason.
- Latency: an extra orchestrator step per question could add several seconds; measure the "single obvious intent" shortcut.
- Same-code comparison with `qwen3:8b` / `llama3.1:8b` is optional and not done.
- Retrieval misses (`multi-checkout-otc`, `para-vacate`) are separate from this work; the orchestrator can help `multi-checkout-otc` by issuing two document searches (one per fact): note whether it does.
- Decisions the user made: Ollama + Qwen3.5 9B default; orchestrator calls specialists as tools; chat box on the Trips home screen; Phase 0 as its own first commit; follow best practices above.

## 7. Status (end of 2026-11-30)
Phases 0, 0b, 1a, 1b, 1c, 2 and the router/composer removal are done; Phase 3 (docs, final full eval) mostly done: eval results in `docs/EVAL.md` (last section), `ARCHITECTURE.md`, `AGENT_PROMPTS.md`, `PLAN.md` updated. Deviations from section 2: (a) `trip_created` is not emitted: the UI button creates the trip through `POST /api/trips`, the chat only proposes; (b) trip-less chat keeps history in the client, no DB change; (c) a rule-settled single intent skips the orchestrator call, and a one-read-only-specialist call passes through; (d) 5 orchestrator steps, not 4 (one is the add nudge). Not done: a re-run of all 63 cases on the final code (the 38-case core set was re-run; `--all` runs the rest), e2e flows 6-7 on the final code, optional qwen3:8b / llama3.1:8b comparison.

## 8. Update 2026-12-02
All keyword rules and the guards that depended on them were removed (user decision). The result is in `docs/EVAL.md` (last section): 37/38 core, equal accuracy, about 40% slower. `router.py` is gone; `agents.py` holds the specialist table; `ask_itinerary` has a `mode` enum; the demo provider has a stand-in orchestrator with its own keyword table in `demo_llm.py`.
