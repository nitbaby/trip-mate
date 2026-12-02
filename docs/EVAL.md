# TripMate eval set

56 questions (45 + 11 paraphrase) with automatic checks, to measure answer quality and to re-tune thresholds or compare models with numbers instead of a few hand-run questions. Everything is based on the fictional `samples/` documents and `LIVE_MODE=mock`, so results are repeatable. Questions and checks: `eval/questions.json`. Runner: `scripts/eval.py`.

## Run it
Use a throwaway backend with its own data dir (never `data/`, never :8000):
```bash
make local-llm                       # terminal 1 (Qwen3-8B on :8080)
make demo-reset demo-backend         # terminal 2 (backend :8010, data in /tmp/tm-demo, mock live data)
make eval EVAL_LABEL=qwen3-8b        # terminal 3: creates its own trip, ~10-15 minutes on Qwen3-8B
```
Options: `--only hotel` (id or category substring), `--agent-mode single|multi`, `--trip ID` (reuse a trip), `--url`. A cloud LLM needs `--yes` (the full set uses about 100 requests; Gemini's free tier is 12/min and 500/day). Results are written to `eval/results/<label>-<time>.json` (git-ignored) with the answer text, tools, citations and failure reasons for every question.

## What is checked (no LLM judge, plain rules)
| Check | Meaning |
|---|---|
| `all` | each entry (`a\|b` = alternatives) appears in the answer, case-insensitive |
| `none` | forbidden strings, used for sensitive values (passport, card, booking reference) |
| `cite` | a citation label contains this document name |
| `tools_any` / `tools_all` | the agent really called the live or document tool |
| `refuse` | answer says the information is not available (questions the documents cannot answer) |
| `write` | exactly the expected new agent itinerary item exists (title, start time) |
| every other case | the itinerary must not change |
| `mock_only` | value checks skipped when `LIVE_MODE=real` |

Categories: `doc_fact` (24), `doc_multi` (2), `not_in_docs` (5), `sensitive` (4), `live` (6), `itinerary` (2), `itinerary_write` (2), `paraphrase` (11: wording no routing rule matches, e.g. "brolly", "50 bucks in yen", "morning meal"; run with `--only paraphrase`). `orchestration` (7, added 2026-11-30 before the orchestrator work: chained requests that need one specialist's result in another (place search -> itinerary add, document fact -> itinerary add), compound doc+live questions, plan+add, an ambiguous add that must not write, a request for another trip's data; run with `--only orch`). `write.title` accepts alternatives separated by `|`. Create-trip cases are not here yet: they need the trip-less chat endpoint (Phase 2). The checks are strict on purpose: a failure is either an app/model problem or a check that is too narrow. Read the reason before deciding which; fix the check if the answer is actually right.

## Limits
- One run per question. Local models are not deterministic: expect ±2 questions between runs.
- Only the sample documents. Thresholds tuned here may not hold for other real documents.
- String matching can reject a correct answer worded unexpectedly and cannot judge fluency or completeness.

## Results so far (Qwen3-8B via llama.cpp, multi mode, mock live data, 2026-11-11)
| Run | Change before the run | Passed |
|---|---|---|
| 1 | baseline | 34/45 |
| 2 | router word boundaries + guide/flight docs routing, `conf_high` 0.40 | 35/45 |
| 3 | verifier (attribution sentence, ISO dates), "my hotel" prefetch | 39/45 |
| 4 | `conf_low` 0.18 | 42/45 |

Remaining failures: the two-fact check-out + medicine question, the visa fee (model answers from memory; the app now appends a "Not found in your documents as written" note, after run 4), a correct answer citing the wrong passage. `gemini-3.5-flash-lite` on 10 of the questions (before run 4's threshold change) failed the same retrieval-limited ones.

## (History: the router and `scripts/eval_router.py` were removed 2026-11-30) Router fallback + verifier rescue (Qwen3-8B, multi mode, mock live data, paraphrase category, 2026-11-11)
| Flags (`ROUTER_LLM_FALLBACK`, `VERIFIER_LLM_RESCUE`) | Passed |
|---|---|
| off | 4/11 |
| on | 8/11 |
| on, plus: prompt steers customs/tipping/etiquette to docs; a live-only fallback route also gets the docs agent; "hotel" + proximity phrase reaches the fallback | 8/11 |

Single run each (local model, expect +-2). Gains: weather, currency, nearby-places and itinerary paraphrases now reach the right specialist. Remaining failures: `para-coffee` ("close to my hotel": the weak docs word "hotel" counts as a rule match, so the fallback never asks); `para-vacate` (retrieval does not find the check-out passage for "vacate", same with the flags off); `para-gratuity` (passed off, failed on: the router sent a tipping question to the live agent, which answered from memory without searching the documents, confirmed by the event stream). The rescue was not isolated by this run: it is not recorded in the result file, so its effect on citations is unmeasured.

Third run (same model): `para-gratuity` is fixed (docs now answers and cites the guide). Two others moved: `para-coffee` now reaches the fallback (confirmed from the event stream) but the model routes it to docs, and `para-jacket` also went to docs where the earlier run sent it to live. So the net score did not change: the stricter "unsure means docs" prompt trades live misses for docs misses on this model. Mean latency rose from 8.5 s to 13.8 s because a live-only route now runs docs + live + composer (the earlier runs of `para-brolly`, `para-yen`, `para-sushi` took 22-38 s). Single runs, +-2 questions is noise.

## Orchestration cases, baseline before the orchestrator (qwen3.5:9b via Ollama, router in `ROUTER_MODE=llm`, mock live data, 2026-11-30)
One run of the 7 `orchestration` cases on the current code (router -> specialists -> composer): **3/7 pass** (mean 27.5 s, max 48 s, 23 LLM calls). Passing: `orch-doc-live`, `orch-flight-doc-live`, `orch-ambiguous-add` (no write). Failing, each a real limitation the orchestrator should fix: `orch-chain-place-add` (only `search_docs` ran; the places search never happened, nothing was added), `orch-chain-doc-add` (check-out time was never looked up, no add), `orch-plan-add` (read the plan, then said "I've added lunch" while no write happened; the "NOT changed" guard caught it, which is the safety net working). `orch-other-trip` failed on a too-narrow check (the refusal was correct: "I can only show the itinerary for your current trip"); the check was fixed afterwards, so count it as a pass in the comparison (4/7 effective). Result file: `eval/results/qwen3.5-9b-orch-baseline-20261130-1530.json` (git-ignored).

## Core set and extras (2026-11-30)
To cut LLM time, 25 of the 63 cases carry `"extra": true` (redundant: the same retrieval, refusal, masking or tool path as a kept case, e.g. fifteen of the 24 document-fact questions that differ only in which sentence they read). `scripts/eval.py` runs the **38 core cases** by default (`--all` runs all 63; `--only` ignores the flag). `eval_retrieval.py` still reads all 63 (no LLM cost, and the confidence thresholds were calibrated on the full set). To compare with an older run, score the same core ids from the old result file. Results of the 2026-11-30 run on the full 56 (54/56) stay valid as the baseline for the core ids.

## Orchestrator gate (qwen3.5:9b via Ollama, mock live data, 2026-11-30)
Before: router (LLM) -> specialists -> composer: **54/56** on the original cases, 159 LLM calls, and **3/7** (effectively 4/7) on the new `orchestration` cases. After (core set of 38, last full run `qwen3.5-9b-orchestrator6`): **36/38**: every non-orchestration category matches or beats the baseline (doc_fact 9/9, not_in_docs 3/3, sensitive 3/3, live 3/3, itinerary 2/2, itinerary_write 2/2, paraphrase 7/7; the one miss is the known retrieval case `multi-checkout-otc`), orchestration **6/7**; the 7th (`orch-chain-place-add`) hit a single 580 s provider timeout and passed alone on a re-run (10 LLM calls, 92 s). On the original 56 cases the first orchestrator run used 124 LLM calls vs 159 (-22%): the router call is gone. Run-to-run noise is about +-2 and prompt edits moved which orchestration case failed, so treat 6/7 vs 7/7 as the same result. What it took beyond the prompt (each found by reading `llm_log.jsonl`): answer the traveler directly when one read-only specialist is the whole job (rewriting its answer dropped citations); run required lookups before an itinerary call; coverage of rule-required lookups before answering; one nudge to finish an add; retry a forced write once when the model claims it without calling the tool; a mock-places bug (an address containing "Tokyo" resolved to the city centre).

## Rule-free orchestrator (qwen3.5:9b via Ollama, mock live data, core 38 cases, 2026-12-02)
All keyword routing and guards removed (see `ARCHITECTURE.md`). Run 1 (prompt `2026-12-02.1`): **32/38**, 141 LLM calls, mean 29.3 s. Failures: `live-delay` and `orch-flight-doc-live` (the model folded "is it delayed?" into a documents request and never called the live agent), `para-trouble` (a weakly reworded documents request found nothing, then the answer was filled from memory), `nodocs-seat` and `orch-other-trip` (correct refusals that the eval's refusal wording list did not cover: "do not show", "There is no itinerary for ..."; the check was widened, the answers were not changed), and the known `multi-checkout-otc`. Run 2 (prompt `2026-12-02.2`, after prompt fixes only): **37/38**, orchestration **7/7**, doc_fact 9/9, not_in_docs 3/3, sensitive 3/3, live 3/3, itinerary 2/2, itinerary_write 2/2, paraphrase 7/7; the one miss is `multi-checkout-otc` (retrieval, unchanged). 146 LLM calls, mean 36.8 s (max 98 s). Against the guarded version (36/38, 95 calls, mean 22.0 s; on the 37 cases both ran without a timeout: 24.7 s vs 34.7 s): accuracy is equal within the noise (+-2), but latency is about 40% higher and live questions use 5 LLM calls instead of 2. One run each, so the 37 vs 36 difference is not a real improvement. Note the refusal-check widening applies to run 2 only; run 1's two refusal failures would have passed with it.
