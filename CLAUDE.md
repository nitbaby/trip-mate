# TripMate

**Read `docs/PLAN.md` first.** It is the handoff: current state, how to run things, working agreements, decisions, backlog. Requirements: `docs/tripmate_spec.md`. Architecture: `docs/ARCHITECTURE.md`. Every LLM prompt and where the LLM is used: `docs/AGENT_PROMPTS.md`.

## Hard rules (details in PLAN.md section 2)
- Never read or commit `.env` (it holds the user's keys). Never read or change `data/` except a read-only copy of `tripmate.db`.
- The user's own servers run on :8000 (backend) and :5173 (web). Use :8010/:5180 with a temp `TRIPMATE_DATA_DIR` for your own. Use `LLM_PROVIDER=demo` for UI and e2e checks; use the real model only when the task is the model's behaviour.
- Share a plan before big changes. Say exactly what was verified (live vs mocks/fakes).
- Commit or push only when asked. Commit messages end with the attribution line given in the session.

## Commands
- `make test` (backend, about 3 min; run with no `LLM_*` or `TRIPMATE_DATA_DIR` exported), `make test-web`, `make e2e`. Python venv is `.venv` at the repo root; web/e2e need Node 22 (`make` handles it).
- Known failure: `test_all_sample_trips_have_a_folder` fails if `samples/.DS_Store` exists (macOS junk, not a bug).

## Things to know
- The app is always multi-agent: router, documents/live/itinerary specialists, composer (only for several intents), verifier. Single-agent mode was removed on 2026-11-26.
- The user's model is Mistral-7B through the EG gateway (`LLM_PROVIDER=openai`). It is weak at tool calls with long prompts, so keep prompts short and re-test "add to itinerary" on it after any prompt change. Failed add attempts are kept out of the history sent to the model.
- The gateway is shared: about 20,000 tokens per 5 minutes for the whole team (a 429 appeared on 2026-11-26). Keep real-LLM probing small and report how many requests you made.
- The LLM request log is on by default (`data/llm_log.jsonl`, read with `scripts/show_llm_log.py`). It contains document text: never commit or share it.
