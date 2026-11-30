# TripMate architecture

Last reviewed against the code: 2026-11-13. Diagrams are Mermaid: they render on GitHub and in VS Code (Markdown preview with a Mermaid extension).
Where this document and the code disagree, the code wins; fix the document.

## 1. Block diagram: all components

```mermaid
flowchart TB
  Client["<b>Browser: React 19 PWA</b><br/>Vite · Tailwind · TanStack Query · React Router<br/>Pages: Trips, Chat, Itinerary, Docs, Settings<br/>Chat: SSE reader, citation chips, Source Drawer, tool cards,<br/>banners (low confidence, verify, waiting), Undo toast"]

  subgraph Backend["FastAPI backend (Python 3.12, one process)"]
    REST["<b>REST + SSE API</b><br/>trips · documents · itinerary · chat (SSE)<br/>status · places · undo · chunks · reveal · health"]
    Ingest["<b>Ingestion pipeline</b> (background task per upload)<br/>parse PDF/TXT/MD → chunk ~450 chars → classify + key facts + mask<br/>→ embed (ONNX MiniLM, local)"]
    subgraph Runtime["<b>Agent runtime</b>"]
      direction LR
      Orch["<b>Orchestrator</b><br/>LLM loop; specialists are its tools<br/>(skipped when one rule settles the question)"]
      subgraph Spec["<b>Specialist agents</b> (own prompt + tool allowlist, run in parallel when called together)"]
        direction TB
        SD["<b>Documents agent</b><br/>tools: search_docs"]
        SL["<b>Live info agent</b><br/>tools: search_docs, get_flight_status,<br/>get_weather, search_places, convert_currency"]
        SI["<b>Itinerary agent</b><br/>tools: read_itinerary, write_itinerary"]
      end
      Ver["<b>Verifier</b><br/>citations, confidence,<br/>verify badge"]
      Orch -->|"ask_documents / ask_live / ask_itinerary"| SD & SL & SI
      SD & SL & SI -->|"results back to the orchestrator, which answers"| Orch
      Orch --> Ver
      SD & SL & SI -.->|"one rule settles it: streams directly"| Ver
    end
    Guard["<b>Guardrails + MCP client</b><br/>trip_id injection · 6 tools/turn · 30 external calls/chat<br/>redaction · one long-lived tool subprocess"]
    LLMA["<b>LLM adapters</b><br/>OpenAI-compatible · Anthropic · demo stand-in<br/>rate limiter · retry · daily budget"]
  end

  subgraph MCP["<b>MCP tool server</b> (stdio subprocess, 7 tools)"]
    direction LR
    T1["search_docs"]
    T2["read_itinerary<br/>write_itinerary"]
    T3["get_flight_status · get_weather<br/>search_places · convert_currency<br/>(TTL cache)"]
  end

  subgraph Storage["<b>Local storage</b> (data/)"]
    direction LR
    SQL[("<b>SQLite</b> tripmate.db<br/>trips, documents, chunks, itinerary,<br/>chat, undo, usage, api_cache")]
    CH[("<b>Chroma</b><br/>chunk vectors (384-d, cosine)<br/>+ raw chunk text")]
    UP[("<b>uploads/</b><br/>original files")]
  end

  subgraph Ext["External services"]
    direction LR
    LLMS["<b>LLM providers</b><br/>Gemini (default) · local llama.cpp<br/>Qwen3-8B on :8080 · Anthropic"]
    LIVE["<b>Live data</b> (LIVE_MODE=real)<br/>Open-Meteo · Nominatim/OSM · Frankfurter<br/>Flights: mock fixtures only"]
  end

  Client <-->|"REST JSON + SSE events"| REST
  REST -->|"upload"| Ingest
  REST -->|"chat turn"| Runtime
  REST -->|"CRUD"| SQL
  Ingest --> SQL
  Ingest --> CH
  Ingest --> UP
  Runtime --> LLMA --> LLMS
  Runtime --> Guard --> MCP
  T1 --> CH
  T1 --> SQL
  T2 --> SQL
  T3 --> SQL
  T3 --> LIVE

  %% Edges 7-9 are the three "single intent" specialist -> Verifier edges.
  %% GitHub's renderer drops the dotted style on one of them, so force it.
  linkStyle 7,8,9 stroke-dasharray:4 4
```

Reading the diagram:
- **The browser only talks to the REST/SSE layer.** Everything the model can do goes through the guardrails and the MCP tool server. The agent code reads only the chat history and the traveler's itinerary list directly (to put them in the prompt); it never reads the vector store.
- **One backend process plus one subprocess.** The FastAPI app contains the ingestion task and the agent runtime and spawns the MCP tool server over stdio. SQLite and Chroma are files on disk; there are no database servers.
- **Solid vs dotted arrows (specialists):** solid arrows go through the Orchestrator, which calls specialists as tools, reads their results (possibly calling more) and writes the answer; dotted arrows skip it and stream straight to the Verifier (one rule settles the question, or one read-only specialist is the whole job).
- **Agent internals** (prefetch, forced write, parallel specialists, verification) are in section 2.
- **Not built:** offline PWA (service worker, local cache), map screen, real flight provider. Settings still shows "offline not enabled".

## 2. One chat turn (always multi-agent)

```mermaid
flowchart TD
  Q["User question + conversation id"] --> L["Load history, trip, preferences, itinerary list"]
  L --> R{"One rule settles it?<br/>(matched_any, single intent)"}
  R -->|"yes"| S1["Specialist runs and streams its answer to the user"]
  R -->|"no / several intents"| O["Orchestrator (LLM, max 5 steps): calls ask_documents / ask_live / ask_itinerary,<br/>reads the results, may call more (a later call can use an earlier answer), then answers"]
  O -->|"one read-only specialist is the whole job"| S1
  O -->|"several / dependent calls"| P["Specialists run (parallel when called together; not streamed)"]
  P --> O
  O --> C["Final answer, keeps [n] markers, streamed"]
  subgraph Spec["Each specialist"]
    direction TB
    PF["Step 0 (no LLM): prefetch<br/>docs agent: search_docs(question)<br/>live agent, 'my ...': search_docs<br/>itinerary agent: read_itinerary"]
    FT["'add ...' request: first LLM step forced to write_itinerary<br/>(only that tool offered, create fields required)"]
    LP["Loop (max 8 steps): LLM -> tools via MCP -> results -> LLM ..."]
    PF --> LP
    FT --> LP
  end
  S1 --- Spec
  P --- Spec
  S1 --> V
  C --> V["Verifier: each [n] must be supported by its passage or live result;<br/>unsupported citations dropped"]
  V --> E["Events: citation, verified, confidence (high/low), verify badge, itinerary_updated,<br/>'NOT changed' note, done (llmCalls, toolCalls, quota)"]
```

Rules worth knowing:
- Orchestrator (`agent/orchestrator.py`): when one rule clearly settles a question (`is_simple`: a single intent matched), that specialist answers directly with no extra LLM call. Otherwise the orchestrator model calls specialists as tools. What the code guarantees whatever the model does: (1) no specialist call on the first step -> the specialists the rules pick run anyway; (2) information before action: if the rules say a lookup is needed (documents or live) and the model went straight to the itinerary, the lookup runs first; (3) coverage: before answering, any documents/live lookup the rules require but never called is run; (4) one read-only specialist called for a one-intent message -> it answers the traveler directly (its citations are kept; a rewrite lost them); (5) an "add" request that stopped to ask "which one?" after the lookups is nudged once to finish; (6) at most 5 steps, the last offers no tools; (7) the "NOT changed" note, budgets and `trip_id` injection are unchanged because all specialists share one `Turn`. The demo provider has no model that can plan, so it keeps a fixed rule route and joins the answers itself. The UI shows the orchestrator as an agent step.
- Every agent's prompt also lists the traveler's own itinerary (marked as *not a document*, never cited) so plan questions work even when routed elsewhere.
- Prefetching and forcing exist because small local models sometimes skip a lookup or copy an earlier "not found" reply from the history; a fresh tool result is always in front of the model.
- Budgets (6 tools per turn, 30 external lookups per conversation), `trip_id` injection and tool allowlists are enforced by the backend, not the model.
- Confidence: document confidence comes from retrieval (section 3); an answer built only on live tool data shows no document-confidence badge; itinerary writes skip it too.
- There is no single-agent mode any more (removed 2026-11-26: one agent with all tools skipped document searches on small models). The prompts of every LLM call are listed in `docs/AGENT_PROMPTS.md`.

## 3. RAG

```mermaid
flowchart LR
  subgraph Upload
    F["file (PDF/TXT/MD)"] --> Pa["parse (pages)"] --> Ch["chunk ~450 chars, 80 overlap"] --> Cl["classify (confirmation / itinerary / rules / guide)<br/>+ key facts + mask sensitive values"]
    Cl --> Em["embed: ONNX all-MiniLM-L6-v2 (local, 384-d)"] --> CHr[("Chroma: raw chunk text + vector + trip/doc metadata")]
    Ch --> Sq[("SQLite chunks")]
  end
  subgraph Ask
    Qe["query"] --> Eq["embed"] --> Kn["top-k in Chroma, filtered by trip (and doc_type)"]
    Kn --> Cf["confidence: score >= 0.40 high (or >= 0.35 + a second hit in the same doc),<br/>>= 0.18 low, else none"]
    Cf --> Sib["same-document sibling chunks within 0.10 below the low threshold are kept"]
    Sib --> Rd["redact sensitive values"] --> Nm["number passages [1] [2] ..."] --> Ag["agent answers with [n] markers"]
  end
```

- Chroma stores the **raw** chunk text; masking happens on the way out (search results, chunk endpoint, API). Only the explicit reveal endpoint returns a raw value, for 30 seconds.
- Thresholds live in `config.py` and were calibrated on the sample documents only; they are re-tuned by the Phase 6 eval set.
- Embedding backend: `EMBEDDINGS=onnx` (default; model downloaded once from AWS S3), `fastembed` (needs huggingface.co), `hash` (tests only). Changing it requires `scripts/reindex.py` (dimensions differ).
- Inspect the store with `scripts/inspect_rag.py` (HTML report, read-only) or by opening a **copy** of `data/chroma/chroma.sqlite3`; vectors live in the HNSW `.bin` files and are not visible in SQLite.

## 4. LLM layer

| Provider (`LLM_PROVIDER`) | Adapter | Notes |
|---|---|---|
| `gemini` (default) | OpenAI-compatible endpoint of the Gemini API | `gemini-3.5-flash-lite`; `reasoning_effort=low`; schemas sanitized (no `anyOf`-null/`title`/`default`, parameters named `title` kept); thought signatures echoed back, dummy signature for app-made calls; 12 requests/min and 500/day client-side limits |
| `openai` | OpenAI-compatible (Groq, llama.cpp, Ollama, ...) | the local model path: `llama-server` with Qwen3-8B, `LLM_BASE_URL=http://localhost:8080/v1`; read timeout `LLM_TIMEOUT_SECONDS` |
| `anthropic` | Anthropic SDK | internal canonical message format is Anthropic-shaped blocks |
| `demo` | rule-based stand-in | not an AI; for tests, E2E and demos without a key |

Common behaviour: a process-wide per-minute limiter queues requests (a `waiting` SSE event drives an amber banner), `Retry-After` / `retryDelay` are honoured, daily exhaustion is detected, a persistent daily counter lives in `llm_usage`, and SDK retries are disabled so every request is counted.

## 5. Data model (SQLite `tripmate.db`)

| Table | Purpose |
|---|---|
| `trips` | name, destinations, dates, timezone |
| `documents` | upload metadata, status (queued/processing/ready/failed), type, key facts (sensitive ones masked) |
| `chunks` | chunk text and page per document (mirror of what is in Chroma; ids match) |
| `itinerary_items` | items with `source` = `user` or `agent`, optional time range, conflict detection on read |
| `conversations`, `messages` | chat history (last 20 messages go to the model) |
| `undo_log` | what is needed to reverse an agent write (`/undo/{id}`) |
| `llm_usage` | per-day, per-model LLM request counter (the daily quota) |
| `usage` | external tool calls per conversation (the 30-per-chat budget) |
| `api_cache` | TTL cache for live tool results (also serves stale results if a provider fails) |

## 6. Configuration switches (`.env`, real environment variables win)

| Variable | Values | Effect |
|---|---|---|
| `LLM_PROVIDER` | gemini / openai / anthropic / demo | which model backs the agents |
| `VERIFIER_LLM_RESCUE` | true / false | one batched LLM check of citations the word-overlap verifier rejected; it can only restore a citation, and every number/time in the statement must still appear in the passage |
| `LIVE_MODE` | mock / real | fixtures vs Open-Meteo, Frankfurter, Nominatim |
| `LIVE_FLIGHTS` | mock / real | flights stay mock even in real mode (no real provider; `real` fails clearly) |
| `EMBEDDINGS` | onnx / fastembed / hash | embedder for ingestion and search |
| `LLM_MAX_RPM`, `LLM_DAILY_LIMIT`, `LLM_MAX_WAIT_SECONDS`, `LLM_TIMEOUT_SECONDS` | numbers | rate-limit and timeout handling |
| `TRIPMATE_DATA_DIR` | path | where SQLite, Chroma and uploads live (resolved against the repo root) |

## 7. Repository map

`backend/app/` (`routes/`, `services/`, `ingest/`, `agent/` = router (rules), orchestrator, trip_chat, prompt, loop, llm, ratelimit, verify, hub, demo_llm, guardrails; `tools/` = tool implementations and providers; `vectors.py`, `confidence.py`, `db.py`, `config.py`) · `mcp-server/tripmate_mcp/` · `web/src/` (`pages/`, `components/`, `lib/` incl. the SSE reducer, `api/`) · `scripts/` (llm_check, chat_cli, inspect_rag, debug_itinerary, demo_seed, mcp_call, reindex) · `samples/` · `docs/` · `e2e/`.
