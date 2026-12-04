# TripMate

**Read `docs/PLAN.md` first.** It is the handoff: current state, how to run things, working agreements, decisions, backlog. Requirements: `docs/tripmate_spec.md`. Architecture: `docs/ARCHITECTURE.md`. Every LLM prompt and where the LLM is used: `docs/AGENT_PROMPTS.md`.

**Deploying to AWS:** read `docs/PRODUCTION_PLAN.md` (plan, decisions, tracker). Never create or change AWS resources without the user's explicit OK in that turn.

## Hard rules (details in PLAN.md section 2)
- Never read or commit `.env` (it holds the user's keys). Never read or change `data/` except a read-only copy of `tripmate.db`.
- The user's own servers run on :8000 (backend) and :5173 (web). Use :8010/:5180 with a temp `TRIPMATE_DATA_DIR` for your own. Use `LLM_PROVIDER=demo` for UI and e2e checks; use the real model only when the task is the model's behaviour.
- Share a plan before big changes. Say exactly what was verified (live vs mocks/fakes).
- Commit or push only when asked. Commit messages end with the attribution line given in the session.

## Commands
- `make test` (backend, about 3 min; run with no `LLM_*` or `TRIPMATE_DATA_DIR` exported), `make test-web`, `make e2e`. Python venv is `.venv` at the repo root; web/e2e need Node 22 (`make` handles it).
- Known failure: `test_all_sample_trips_have_a_folder` fails if `samples/.DS_Store` exists (macOS junk, not a bug).

## Things to know
- The app is always multi-agent: every message goes to an **orchestrator** LLM that calls the documents/live/itinerary specialists as tools (so one can use another's result) and writes the answer; then the verifier. There is **no keyword routing** (removed 2026-12-02): decisions live in the orchestrator prompt and tool schemas (`ask_itinerary` has a `mode` enum read/add; `add` forces the write tool). The router LLM and composer were removed on 2026-11-30 (single-agent mode on 2026-11-26). Small models need a careful prompt: judge any prompt change with the eval (`docs/EVAL.md`). Chat trip creation: `POST /api/chat` proposes, the UI button creates (`agent/trip_chat.py`). Prompts: `agent/prompt.py` (`PROMPT_VERSION`).
- The default model (from 2026-11-30) is a local open-weight model through Ollama: **Qwen3.5 9B** (`qwen3.5:9b`, `LLM_REASONING_EFFORT=none`; eval 54/56), with `qwen3:8b` (lighter) and Llama 3.1 8B (`llama3.1:8b`) as alternatives. Mistral-7B on the EG gateway is no longer available (its notes in PLAN.md are history). Small models are weak at tool calls with long prompts, so keep prompts short and re-test "add to itinerary" after any prompt change. Failed add attempts are kept out of the history sent to the model.
- A local model has no shared quota, but it is slow (6-20 s per answer) and memory-bound on 16 GB: keep real-LLM probing small anyway and report how many requests you made.
- The LLM request log is on by default (`data/llm_log.jsonl`, read with `scripts/show_llm_log.py`). It contains document text: never commit or share it.
