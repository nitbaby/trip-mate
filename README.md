# TripMate

Mobile-first travel assistant (PWA + FastAPI + RAG + MCP tools). See `docs/` for the spec and overview; the LLM prompts are in `docs/AGENT_PROMPTS.md`.

## Layout
`backend/` API, ingestion, RAG, agent · `mcp-server/` tool server · `web/` React PWA · `samples/` demo docs · `eval/` · `e2e/` · `scripts/`

## Quickstart
```
make setup          # venv + deps, creates .env (add GEMINI_API_KEY; free key at aistudio.google.com/apikey)
.venv/bin/python scripts/llm_check.py --models   # verify key + model
make dev-backend    # http://localhost:8000/docs
make web-install && make dev-web   # PWA at http://localhost:5173 (needs Node 22; proxies /api to :8000)
make dev-backend-demo   # chat without any API key: deterministic stand-in model (not an AI), for demos/tests
make test && make test-web
```

## Run with a local model (no cloud LLM)
Runs Qwen3-8B (Q4_K_M, ~5 GB, about 6 GB of RAM) with llama.cpp on an Apple-silicon or similar machine with 16 GB RAM. Nothing leaves your machine and there are no rate limits.
```
brew install llama.cpp && .venv/bin/pip install -e "backend[local]"
make local-model      # downloads from ModelScope (~5 GB). If it fails with a certificate error: make local-model CA_BUNDLE=ca.pem (repo file with public root certificates; also fixes shells where CURL_CA_BUNDLE points at a company-only root)
make local-llm        # serves http://localhost:8080/v1 (leave it running)
```
Then set these in `.env` and restart the backend:
```
LLM_PROVIDER=openai
LLM_BASE_URL=http://localhost:8080/v1
LLM_MODEL=qwen3-8b
LLM_API_KEY=local
```
**Other model:** Llama 3.1 8B Instruct is also supported (`make local-model LOCAL_MODEL=llama31`, `make local-llm LOCAL_MODEL=llama31 PORT=8081`, then `LLM_MODEL=llama3.1-8b` and port 8081 in `.env`). It is faster (9-16 s) but clearly weaker in our six-question test (about 3 of 6 good vs 5 of 6 for Qwen3-8B), so Qwen3-8B is the recommended default.

### Default: Ollama (Qwen3.5 9B; Qwen3-8B or Llama 3.1 8B as lighter alternatives)
The recommended way to run TripMate is a local model through [Ollama](https://ollama.com) and its OpenAI-compatible API; no `make local-*` targets needed. `.env.example` already holds these values. Qwen3.5 9B is 7.6 GB on disk and uses about 8 GB of RAM (close memory-heavy apps first on a 16 GB machine); it scored 54 of 56 on the eval set (2026-11-30, thinking off, mock live data, mean 20 s per answer).
```
ollama pull qwen3.5:9b                          # once (skip if `ollama list` already shows it)
OLLAMA_CONTEXT_LENGTH=8192 ollama serve         # leave it running; skip `serve` if the Ollama desktop app is running (then its default context applies)
```
Then set these in `.env` and restart the backend (remove or empty `LLM_EXTRA_HEADERS` if you set it for a gateway):
```
LLM_PROVIDER=openai
LLM_BASE_URL=http://localhost:11434/v1
LLM_MODEL=qwen3.5:9b
LLM_API_KEY=ollama
LLM_REASONING_EFFORT=none     # thinking off (faster). Leave empty for Llama
LLM_TIMEOUT_SECONDS=180
```
For a lighter model use `qwen3:8b` (about 6 GB of RAM, same settings). For Llama 3.1 8B use `ollama pull llama3.1:8b`, `LLM_MODEL=llama3.1:8b` and an empty `LLM_REASONING_EFFORT` (the earlier 8-question check below was on Llama).
Check with `.venv/bin/python scripts/llm_check.py` (should print `OK`); the Settings page then shows the model name and "runs on this computer". The longer context matters: the prompts plus retrieved passages can exceed Ollama's small default window, and the start of the conversation would be cut silently. The first answer is slower while Ollama loads the model (about 10 s), then 3-25 s per answer.

Known weak spots (one 8-question check on 2026-11-30, not an evaluation): document questions, refusals and "add to my itinerary" requests worked, but flight-status questions did not call the flight tool, and a check-out question missed the standard time because that line was not among the retrieved passages (a retrieval issue, not specific to this model).

Expect roughly 6-20 s per answer with Qwen3-8B. The app always runs in multi-agent mode (orchestrator, specialists, verifier), which is what makes small models reliable: they are not left to skip the document search.

## Quality checks
```
make test && make test-web    # 119 backend + 16 web unit tests
make e2e                      # 5 browser flows (Playwright, system Chrome) on the demo LLM; starts its own servers on :8010/:5180
make demo-reset demo-backend  # throwaway backend :8010 with local Qwen3 (make local-llm first); then: make eval   (45 questions, ~8 min; see docs/EVAL.md)
```

## Live data
`LIVE_MODE=mock` (default) uses fixtures. `LIVE_MODE=real` uses Open-Meteo (weather), Frankfurter (exchange rates) and OpenStreetMap Nominatim (places, without hours or ratings). Flights have no real provider: they stay mock (`LIVE_FLIGHTS=mock`).

## Status
- [x] Phase 0 scaffold
- [x] Phase 1 backend core (trips, documents ingestion, itinerary)
- [x] Phase 2 RAG + agent (single and multi-agent modes)
- [x] Phase 3 MCP tool server + live tools
- [x] Phase 4 PWA UI (chat, itinerary, docs, settings), multi-agent mode, local open-weight model, LLM rate-limit handling
- [ ] Phase 5 offline + installable PWA (not planned: dropped from scope)
- [x] Phase 6 hardening (eval set, Playwright E2E, demo seed/reset)
