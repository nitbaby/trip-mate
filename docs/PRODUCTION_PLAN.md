# TripMate: production readiness plan (AWS)

**This file is the handoff for the deployment work.** A new session should be able to continue from this file plus `CLAUDE.md` and `docs/PLAN.md`.
Written 2026-12-03 on branch `prod-readiness-plan`. It was cut from `orchestrator-and-chat-trip-creation`, whose PR #9 has since been **merged into `main`** (squash commit `af53252`; this branch was brought up to date with `main` the same day, and its code equals `main`). **Status: planning only. Nothing is deployed, no AWS resources exist, no AWS credentials have been used, and no deployment code (Dockerfile, Terraform) exists yet.**

Decision already made by the user: **implement Option 1 first** (section 5). Options 2 and 3 (sections 6 and 7) are planned so the work done now carries over, and so the design lessons are captured.

---

## 0. How to continue from this file

1. Read `CLAUDE.md`, `docs/PLAN.md`, then sections 1 to 4 here, then the section of the option being built (now: **section 5, Option 1**), then the tracker (section 10).
2. Extra hard rules for the cloud work (on top of `CLAUDE.md`):
   - **Never create, change or delete AWS resources, and never run `terraform apply/destroy` or any state-changing `aws` command, without the user's explicit OK in that same turn.** Read-only commands (`describe`, `list`, `get`) are fine once credentials are configured. Say what a command will cost before asking.
   - Never put credentials, keys or `.env` content in the repo, in logs, or in chat. Secrets go to SSM Parameter Store (SecureString) or Secrets Manager.
   - Deployment code lives in `deploy/` (container files) and `infra/` (Terraform). Tag every AWS resource `Project=tripmate`.
   - Keep using the local servers rules: own tests on :8010/:5180 with a temp data dir; the user's own servers are :8000/:5173. Use `LLM_PROVIDER=demo` for container smoke tests unless the task is the model.
3. Tick the tracker (section 10) and the decisions log (section 4) as you go. Add non-obvious learnings to section 12. Commit only when asked.
4. Facts below are tagged where it matters: **[code]** verified in this repo on 2026-12-03, **[S]** from a source checked on 2026-12-03 (links in section 13), **[M]** from memory and unverified, **[E]** an estimate. **Re-verify every [M] and [E] price in the AWS Pricing Calculator before spending money** (task 1.0.4).

---

## 1. Goal and constraints

- **Private testing only:** the owner, perhaps a few invited people. Use is about **3 to 4 hours a week**, so plan for about **20 billed hours a month** including start-up and shutdown.
- **Learn production design.** Build in stages, but each stage should use real production patterns (containers, infrastructure as code, secrets, backups, monitoring, CI).
- **Cost:** Option 1 should stay around **$2 to $4 a month** for infrastructure plus LLM usage [E]. Set a budget alarm (decision D8).
- **Easy to kill and bring back** with one command each way, and no forgotten running resources (auto-stop, section 5.3).
- **Keep the door open:** the container image, config through environment variables, health check, backups and CI should carry over to Options 2 and 3.
- **Out of scope for now:** public launch, multi-user accounts, native mobile builds (pointers in section 8.5).

---

## 2. The app today: deployment-relevant facts [code]

- **Processes:** one FastAPI backend (`uvicorn app.main:app`, port 8000, health at `GET /api/health`). It starts an **MCP tool server as a stdio subprocess** lazily on the first chat (`agent/hub.py`, `mcp-server/tripmate_mcp`, 7 tools, about 80 lines). Both must see the same data folder.
- **State on disk, all under one folder** (`TRIPMATE_DATA_DIR`, default `<repo>/data`): `tripmate.db` (SQLite: trips, documents, chunks, itinerary, chat, usage, cache), `uploads/` (original files), `chroma/` (vector store), `llm_log.jsonl` (**contains document text; on by default; turn off or redact in any shared environment**).
- **Vectors are derived data.** Chunk text is also in SQLite; `scripts/reindex.py` re-embeds everything. Chroma is one collection `chunks`, cosine, metadata `trip_id`, `doc_type`, `document_id` (`backend/app/vectors.py`, 60 lines). Two processes touch it; `_reopen()` works around Chroma not seeing another process's new vectors.
- **Embeddings:** all-MiniLM-L6-v2 through Chroma's bundled ONNX runner, about 80 MB, **downloaded on first use** from AWS S3 into `~/.cache/chroma`. Bake it into the image or keep the cache on the data disk.
- **Web:** React 19 + Vite PWA in `web/`. It calls relative paths (`/api/...`). In development Vite proxies `/api` to the backend. **The backend does not serve the built web app** (no `StaticFiles` mount), so a deployment needs either a mount or a reverse proxy. `make build-web` builds `web/dist` (Node 22).
- **Config** is read from environment variables or `.env` (`backend/app/config.py`): `LLM_PROVIDER` (openai | anthropic | gemini | demo), `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_REASONING_EFFORT`, `LLM_EXTRA_HEADERS`, `LLM_TIMEOUT_SECONDS`, `ANTHROPIC_API_KEY`, `LIVE_MODE`, `LIVE_FLIGHTS`, `EMBEDDINGS`, `TRIPMATE_DATA_DIR`, `LLM_LOG`, `LLM_MAX_RPM`, `LLM_DAILY_LIMIT`, and others. **Never read or commit the user's `.env`.** `.env.example` is the safe reference.
- **LLM adapters exist** for any OpenAI-compatible server, Anthropic, Gemini and a demo stand-in (`agent/llm.py`). **There is no Bedrock adapter.** The default model (Qwen3.5 9B through Ollama) cannot be shipped to a server for free and was the model the prompts were tuned and evaluated on.
- **Agent flow:** every message goes to an orchestrator LLM that calls documents/live/itinerary specialists as tools (`agent/orchestrator.py`, no keyword routing), then a citation verifier. A question costs about **3.8 LLM calls and roughly 2.8k input and 0.15k output tokens** measured from the eval log (excluding tool definitions, so budget **3 to 5k input and 0.2 to 0.4k output**) [code/E]. See `docs/ARCHITECTURE.md` and `docs/orchestrator_flow.gif`.
- **In-process state that matters for scaling:** the LLM rate limiter's sliding window (per process memory), ingestion as FastAPI `BackgroundTasks` (lost if the process restarts mid-upload), TTL cache for live data (SQLite table `api_cache`), daily LLM budget (SQLite table `llm_usage`).
- **SQLite coupling:** about **50 raw `execute(` calls in 11 files** (`db.py`, `tools/cache.py`, `tools/impl.py`, `ingest/pipeline.py`, `agent/ratelimit.py`, `agent/loop.py`, `routes/documents.py`, `routes/chat.py`, `routes/live.py`, `routes/trips.py`, `services/itinerary.py`). SQLite-specific bits: `?` placeholders, `INSERT OR REPLACE`, `ON CONFLICT`, ordering by `rowid`, `PRAGMA foreign_keys`, `sqlite3.Row`. Tables are created with `CREATE TABLE IF NOT EXISTS` (no migrations).
- **Security today:** no authentication and no user model (trips have no owner); CORS allows only `localhost:5173`; no upload size or type limit was found in `routes/documents.py`; sensitive values (passport, booking reference, card) are masked in API output and redacted before reaching the model, with a reveal endpoint.
- **Not present:** Dockerfile, compose file, Terraform/CDK, CI workflow, structured logging, metrics.
- **Tests:** `make test` (backend, about 2 to 3 min, 168 pass plus the known `samples/.DS_Store` failure), `make test-web` (18), `make e2e` (7 flows on the demo provider), `scripts/eval.py` (core 38 cases on a real model; last result **37/38** on Qwen3.5 9B, see `docs/EVAL.md`). The development machine is **Apple Silicon (arm64)**, which matches AWS Graviton (`t4g`) so images built locally run there without cross-compiling.
- **Small leftovers to clean up:** `backend/app/config.py` still has stale comments about the removed `ROUTER_MODE`; `fastembed` is listed in `backend/pyproject.toml` although the default embedder is Chroma's ONNX runner (check whether it can be dropped to shrink the image).

---

## 3. Production-readiness gaps and which option closes them

| Area | Today | Option 1 (private test) | Options 2 and 3 (production-shaped) |
|---|---|---|---|
| Packaging | Run from source | Dockerfile + compose (arm64) | Same image on Fargate or Lambda |
| Infrastructure | None | Terraform: instance, disk, IAM, ECR, S3, budget | Plus ALB/ECS/RDS (2) or Lambda/API/DB (3) |
| Access control | None | **No public port**: reach it through an SSM Session Manager port-forward | Real auth (Cognito or similar) + per-user ownership checks |
| Data | SQLite + Chroma on disk | Same, on a persistent EBS volume with snapshots | Postgres + pgvector, files in S3 |
| Secrets | `.env` file | SSM Parameter Store (SecureString) pulled at boot | Secrets Manager, no secrets on disk |
| Observability | `llm_log.jsonl`, print logs | Container logs to CloudWatch (optional), budget alarm | Structured logs, metrics, traces, alarms |
| Ingestion | In-process background task | Same (single instance) | Queue + worker (2) or S3-triggered Lambda (3) |
| Rate limits / budgets | In-process | Same | Shared store (database) |
| Backups | Manual | EBS snapshots (daily, keep 7) + restore drill | RDS snapshots, S3 versioning |
| Uploads | No limit | Add size/type limits | Add malware scan, per-user quotas |
| CI/CD | None | GitHub Actions: tests + image build | Plus deploy pipeline and an eval gate |
| LLM | Ollama on the laptop | A hosted model (decision D3), eval it first | Same, plus per-user cost caps |
| Live data | Mock flights; free weather/places APIs | Keep mock for testing | Real providers and licences (check Open-Meteo and Nominatim terms [M]) |
| Privacy/legal | n/a | Private data only, owner's own | Privacy policy, retention, delete/export |

---

## 4. Decisions log

### Made
- **D0. Cloud: AWS.** Private testing, about 3 to 4 hours a week. (user, 2026-12-03)
- **D1. Implement Option 1 first**, then decide on 2 or 3. (user, 2026-12-03)
- **D2. The plan lives on branch `prod-readiness-plan`;** implementation work should branch from it or merge it.

### Open (recommendation first)
- **D3. LLM for the cloud.** Options: (a) existing `anthropic` provider with an API key in SSM, simplest; (b) any OpenAI-compatible hosted provider through the existing `openai` provider (paid tier, not a free tier, because free tiers can use prompts for training and the data includes passports [S]); (c) **Amazon Bedrock**, which needs a **new adapter** (Converse API, IAM role instead of a key) and is the most AWS-native. Recommendation: start with (a) or (b) to keep moving, spike (c) later. **Whatever is chosen, run the core eval (`scripts/eval.py --yes`) and compare with 37/38 before relying on it** (task 1.2.2). Confirm the user is comfortable sending document text to that provider.
- **D4. IaC tool:** Terraform (recommended: widely used, plain files) or AWS CDK in Python/TypeScript.
- **D5. Region:** default `us-east-1` for price and feature availability; choose a closer region if latency or data residency matters.
- **D6. Access to the app:** recommended **SSM Session Manager port-forward** (no inbound ports, no auth needed for one owner). Alternative later: public HTTPS behind a domain with real auth (needs Option 2 changes).
- **D7. Serving the web app:** recommended **add an optional `StaticFiles` mount** in FastAPI (`SERVE_WEB=true`, serves `web/dist` with an SPA fallback), giving one origin and no CORS. Alternative: a reverse-proxy container (Caddy/nginx).
- **D8. Budget ceiling and alert email:** suggest alarm at **$10 a month** for Option 1.
- **D9. Which AWS account:** personal or a company sandbox? If this is an EG-owned system, apply the EG security policies (a skill `anthropic-skills:eg-security-policies` exists in the Claude Code environment) and use the approved account/SSO. **Ask the user.**
- **D10. Instance size:** start `t4g.small` (2 GB) and **measure memory** (task 1.1.3); fall back to `t4g.medium` (4 GB).
- **D11. Credit and free-tier status of the AWS account** (new accounts: up to $200 credits, free plan up to 6 months; the sources disagree on when credits expire, so read the Credits page in the billing console [S]).

---

## 5. OPTION 1: one EC2 instance, stopped between sessions (build this first)

**What it is:** the app exactly as it runs today, in Docker Compose on one small ARM EC2 instance. SQLite, uploads and Chroma live on a separate persistent EBS volume. You start the instance for a session, reach the app through an SSM port-forward, and stop it afterwards. **Cost: about $2 to $4 a month** infrastructure at about 20 hours [E] (t4g.small compute about $0.3 to $0.7 [M], 20 GB gp3 disk about $1.60 [M], public IPv4 only while running [M]), plus LLM usage (about $0.02 a question at Claude Sonnet 5 rates [S]).

**Why:** least code change, teaches containers, IAM, disks, snapshots, SSM and infrastructure as code, and has the safest teardown story.

### 5.1 Target layout

```
laptop --SSM port-forward--> EC2 t4g.small (no inbound ports)
                              docker compose: app (FastAPI + MCP subprocess + built web)
                              /data  <-- separate EBS gp3 volume (prevent_destroy), daily snapshots
ECR repo: image   S3 bucket: backups/exports   SSM Parameter Store: LLM key, env
Budgets: alarm    systemd timer: auto-stop after N hours
```

Two Terraform roots so "kill everything" never deletes your data:
- `infra/persistent/`: ECR repository, S3 backup bucket, the **EBS data volume**, SSM parameters, DLM snapshot policy, budget alarm. Rarely destroyed.
- `infra/instance/`: security group, IAM instance profile, EC2 instance, volume attachment. `terraform destroy` here = "kill the compute"; `stop-instances` = "pause".

### 5.2 Phases

**Phase 1.0: AWS account and guard rails** (about half a day)
- 1.0.1 Account choice (D9), MFA on the root user, a named admin identity (IAM Identity Center or an IAM user), region (D5). Create an AWS CLI profile `tripmate` (never commit credentials).
- 1.0.2 **Budget first:** monthly budget with alerts at 50%, 80%, 100% of the ceiling (D8) and cost anomaly detection, before creating anything else.
- 1.0.3 Install locally: Docker, Terraform (or CDK), AWS CLI v2, the **Session Manager plugin**.
- 1.0.4 **Verify prices** in the AWS Pricing Calculator for t4g.small/medium, gp3, public IPv4, ECR storage, snapshot storage; update section 9.
- Acceptance: budget alert email received on a test; `aws sts get-caller-identity --profile tripmate` works.

**Phase 1.1: Containerise** (1 to 2 days)
- 1.1.1 `deploy/Dockerfile`, multi-stage: stage 1 builds `web/dist` with Node 22; stage 2 `python:3.12-slim`, installs `backend/` and `mcp-server/` (check how the repo installs both; the tool server must be importable by the backend's subprocess), copies `web/dist`, **bakes the MiniLM model** (run an `embed(["warmup"])` at build time), runs as a **non-root user**, `HEALTHCHECK` on `/api/health`, `EXPOSE 8000`.
- 1.1.2 Backend change: optional `StaticFiles` mount for `web/dist` with SPA fallback behind `SERVE_WEB` (D7), plus a test. CORS origins from an env var `CORS_ORIGINS` (default the current localhost values).
- 1.1.3 `deploy/docker-compose.yml`: service `app`, volume `/data` (`TRIPMATE_DATA_DIR=/data`), `env_file: /etc/tripmate.env`, `restart: unless-stopped`, port published to `127.0.0.1:8000` only. **Smoke test locally** with `LLM_PROVIDER=demo`: upload the sample docs, ask the five demo questions, restart the container, confirm data persists. Run `docker stats` during upload and chat to **measure memory** for D10.
- 1.1.4 Build for arm64 locally (matches the Mac and Graviton); record the image size. If it is large, check whether `fastembed` can be removed.
- Acceptance: `docker compose up` works from a clean checkout; `make e2e`-style flows pass against the container; memory number recorded.

**Phase 1.2: LLM for the cloud** (1 to 2 days, can run in parallel)
- 1.2.1 Decide D3. For (a) or (b): only configuration, no code. For (c) Bedrock: write an adapter class in `agent/llm.py` using the Converse API with tool use, plus scripted tests (pattern: `tests/test_llm.py`).
- 1.2.2 **Eval gate:** run `scripts/eval.py --yes --label <model>` (core 38) against the chosen model through a throwaway local backend (see `docs/ORCHESTRATOR_PLAN.md` section 5 for the safe invocation, with `LLM_EXTRA_HEADERS=` empty). Compare with **37/38 (Qwen3.5 9B)**; accept if within noise (about plus or minus 2). If it fails, fix the **prompt** from the failures (`docs/AGENT_PROMPTS.md`, bump `PROMPT_VERSION`), re-run, and record in `docs/EVAL.md`. Count requests and cost, and report them.
- 1.2.3 Put the key in SSM (task 1.3), never in the image.
- Acceptance: eval result recorded; per-question cost measured from the `done` event and the provider dashboard.

**Phase 1.3: Terraform: persistent layer** (1 day)
- ECR repo (scan on push, lifecycle: keep last 5 images); S3 bucket (block public access, versioning, encryption, lifecycle); **EBS gp3 data volume** with `prevent_destroy = true`; SSM SecureString parameters for the LLM key and the rest of the env; DLM policy (daily snapshots, keep 7); budget and alarm (if not already created by hand in 1.0.2, import it); all resources tagged.
- Acceptance: `terraform plan` shows only what you expect; user approves `apply`; `terraform destroy` of the persistent root is blocked on the volume (by design).

**Phase 1.4: Terraform: instance layer** (1 to 2 days)
- Security group with **no inbound rules**, outbound allowed (LLM, weather, model download). IAM instance profile: `AmazonSSMManagedInstanceCore`, ECR pull, SSM parameter read for the `/tripmate/*` path, S3 backup write. EC2 `t4g.small` (D10), Amazon Linux 2023 arm64 AMI looked up by data source, **instance-initiated shutdown behaviour = stop**, IMDSv2 required, root volume encrypted, data volume attached.
- `user_data`: install Docker + compose, mount the data volume (format only if empty), log in to ECR, write `/etc/tripmate.env` from SSM, `docker compose up -d`.
- **Auto-stop** (section 5.3).
- Acceptance: `apply` creates a running instance; the app is healthy inside it (check through SSM); `stop-instances` and `start-instances` keep the data.

**Phase 1.5: Access and daily commands** (half a day)
- SSM port-forward: `aws ssm start-session --target <id> --document-name AWS-StartPortForwardingSession --parameters portNumber=8000,localPortNumber=8080` then open `http://localhost:8080`. Wrap in Makefile targets: `cloud-build` (build and push image), `cloud-up` (start the instance and wait for health), `cloud-connect` (port-forward), `cloud-down` (stop), `cloud-status`, `cloud-destroy-instance` (destroy the instance root only), `cloud-cost` (read-only Cost Explorer summary).
- Acceptance: from a stopped state, `make cloud-up cloud-connect` gets you a working app in a few minutes; `make cloud-down` stops it.

**Phase 1.6: Backups and the restore drill** (half a day)
- Daily DLM snapshots exist; stopping the app before the instance stops (section 5.3) keeps SQLite consistent. Document two restores: (a) from an EBS snapshot into a new volume; (b) from the original files: re-run `scripts/reindex.py` to rebuild Chroma from stored chunks. **Actually perform restore (a) once** and record the time.
- Acceptance: a deliberately deleted test trip can be recovered from a snapshot.

**Phase 1.7: Hardening quick wins in the app** (1 to 2 days)
- Upload limits (size cap, allowed types, reject others) with tests; `LLM_LOG=false` (or redaction and a short retention) in the cloud env; dependency lock files and `pip-audit` / `npm audit` in CI; container scan on push to ECR; request ids and JSON logs; readiness check that the data directory is writable; clean up the stale `ROUTER_MODE` comments in `config.py`.
- Acceptance: tests added and passing; audit output reviewed.

**Phase 1.8: CI and cost verification** (1 day)
- GitHub Actions: lint, `make test`, `make test-web`, `make e2e`, build the image (no deploy). Optional manual workflow for the eval.
- After one real week of use: check Cost Explorer against the estimate; update section 9; run a **teardown audit** (list resources by tag `Project=tripmate`; anything unexpected is a leak).
- Acceptance: CI green on a PR; first weekly cost review written into section 12.

### 5.3 Auto-stop (so it can never run all month)
A systemd timer on the instance runs `docker compose stop` and then `shutdown -h now` after **N hours of uptime** (default 4, configurable in the Terraform variable). With shutdown behaviour = stop this ends compute billing. Add a second line of defence: a budget alarm, and `make cloud-status` printing instance state. (Optional later: an EventBridge schedule that stops the instance at a fixed time.)

### 5.4 Option 1 gotchas
- **No Elastic IP** (it bills while the instance is stopped [M]). Use the normal public IP, which exists only while running.
- Disks, snapshots, S3, ECR images, SSM parameters keep billing while "off": small but not zero.
- Never create a NAT gateway (about $33 a month [S]).
- Stopping with the app mid-write: always `docker compose stop` first.
- The first start on a fresh instance downloads the MiniLM model unless baked into the image.
- `prevent_destroy` on the data volume means `terraform destroy` fails on the persistent root on purpose; remove the guard deliberately only when you want the data gone.
- Resources made by hand in the console escape teardown; create everything through Terraform.

### 5.5 Option 1 definition of done
`make cloud-up`, open the app through the tunnel, upload sample documents, ask the five demo questions on the chosen LLM with correct citations, restart the instance with data intact, `make cloud-down`; budget alert tested; a snapshot restore performed; CI green; one week of costs reviewed; this file updated.

---

## 6. OPTION 2: ECS Fargate + ALB + RDS Postgres (pgvector), destroyed between sessions

**What it is:** the classic production-shaped stack. About **$6 to $10 a month** if created and destroyed each session at 20 billed hours [E]; **about $55 to $65 always on** [E] (Fargate 0.5 vCPU / 2 GB about $21, ALB about $16, RDS t4g.micro about $14, extras about $5 to $10; add NAT $33 if used [S]). **Restart takes roughly 15 to 25 minutes** (database restore dominates) [E].

**Why do it:** teaches networking, load balancing, rolling deploys, managed databases, secrets, autoscaling. It is the stage where the app becomes multi-user capable.

### 6.1 Code prerequisites (this is the real work, an estimate of several weeks for one developer)
1. **Database: SQLite to Postgres** (3 to 5 days [E]). Introduce a thin database layer (psycopg 3 or SQLAlchemy Core) and replace the 50 raw `execute(` calls in the 11 files listed in section 2. Replace `?` placeholders, `INSERT OR REPLACE` and `ON CONFLICT` upserts, `ORDER BY rowid` (add an explicit `seq` column on messages and chunks), and `PRAGMA foreign_keys`. Add **Alembic migrations** (replace `CREATE TABLE IF NOT EXISTS`). Run the whole backend suite against Postgres (a service container in CI).
2. **Vectors: Chroma to pgvector** (1 to 2 days [E]). Replace `vectors.py` (same three functions: `add_chunks`, `delete_document`, `query`) with a `chunks.embedding vector(384)` column and a cosine query filtered by `trip_id`. Keep MiniLM so scores stay comparable. **Re-run `scripts/eval_retrieval.py` on both stores and compare scores and misses** before trusting the thresholds (`conf_high` 0.40, `conf_low` 0.18). For one trip's few hundred chunks an exact scan with a `trip_id` index is enough; an approximate (HNSW) index may return fewer rows under a selective filter [M], so test it. The `_reopen()` stale-index workaround disappears.
3. **Auth and isolation** (3 to 5 days [E]). A `users` table, `trips.user_id`, a `current_user` dependency (Cognito or similar for tokens), **ownership checks on every route that takes a trip id**, and ensure the orchestrator only ever runs for a trip the caller owns (the backend already injects `trip_id` into tool calls). Extend the existing "conversation cannot cross trips" tests to cross-user tests; consider Postgres row-level security as a second layer.
4. **Files to S3** (1 day [E]): uploads and the reveal flow through S3 with server-side encryption.
5. **Ingestion off the request path** (1 to 2 days [E]): a queue (SQS) and a worker process or service, replacing `BackgroundTasks`.
6. **Shared counters** for the rate limiter and daily LLM budget (database table), since several tasks may run.
7. **Per-user cost and rate caps**, and an upload quota.

### 6.2 Infrastructure
- Two layers again. **Persistent:** ECR, S3, Secrets Manager, Route 53 zone and ACM certificate if a domain is used, and the RDS **final snapshot identifier**. **Ephemeral:** VPC pieces, ALB + target group + listener, ECS cluster/service/task definition, RDS instance restored from the snapshot, autoscaling policy (min 1, max N: no cost at idle).
- **No NAT:** run tasks in public subnets with locked-down security groups, or add VPC endpoints only if needed.
- `make cloud-up` = apply ephemeral root (restoring RDS from the snapshot); `make cloud-down` = **take a final snapshot, then destroy**. Deleting the database without a snapshot loses the data.
- The ALB DNS name changes on every create unless a domain and alias record exist (about $12 a year plus about $0.50 a month for the zone [M]); HTTPS needs a certificate on a domain.

### 6.3 Acceptance
All backend tests pass on Postgres; retrieval eval matches within tolerance; cross-user access tests pass; core eval on the chosen LLM within noise; `make cloud-up` to a working HTTPS or HTTP endpoint; `make cloud-down` leaves only the persistent layer; data survives a full destroy/create cycle; cost for a month of 20-hour use reviewed.

---

## 7. OPTION 3: AWS Lambda (scale to zero)

**What it is:** compute that costs about nothing when idle. Lambda's free tier is 1 million requests and 400,000 GB-seconds a month [S]; one 30 to 90 second answer at 2 GB uses 60 to 180 GB-seconds, so 150 test questions use about 9,000 to 27,000 [E]. **Total about $3 to $15 a month, set by the database** [E]. No teardown is needed for compute, but the data store still needs a plan.

### 7.1 What works and what does not
- **Streaming (SSE):** Lambda's native response streaming is for Node.js; for Python/FastAPI use the **Lambda Web Adapter** with a **Function URL** in `RESPONSE_STREAM` mode [S]. Streaming through API Gateway is reported to be fragile (buffering) [S]; prefer the Function URL. **Prove streaming works with a spike before committing** (task 3.2).
- **Time limits:** 15 minutes for Lambda [M]; API Gateway's integration timeout (29 seconds [M], possibly raised since 2024 [M]) is the reason to avoid it for chat. Verify both on the AWS quotas pages.
- **No persistent local disk:** SQLite and Chroma on local disk do not work; a network file system is not reliable for them. Use Postgres + pgvector (RDS, or **Aurora Serverless v2 with scale-to-zero auto-pause**, which pauses only when minimum capacity is 0 ACU and needs connection retries on resume [S]; I do not have its per-ACU price: use the Pricing Calculator), **or** skip a vector database: a trip has only a few hundred chunks (about 0.5 MB of vectors), so load that trip's vectors and score them in the function (exact cosine, same thresholds).
- **Connections:** many Lambda instances can overwhelm a small Postgres; keep concurrency low for testing, use a pooler (RDS Proxy costs extra) only if needed. New accounts can have low concurrency quotas [M].
- **Cold starts:** a few seconds with the ONNX model in the image [E]; provisioned concurrency would remove it but costs money.
- **Needs code changes:** database (as Option 2, items 1 and 2, or the brute-force variant), shared rate limiter and budget in the database, ingestion as an S3-triggered function, tool calls in-process (drop the MCP subprocess), auth as in Option 2 if more than one user.

### 7.2 Phases (numbers match the tracker)
- **3.1 Hybrid first (recommended entry point):** keep the chat on the Option 1 instance but move **ingestion to an S3-triggered Lambda** (parse, chunk, embed, write). It teaches events, IAM and container-image Lambdas without streaming risk. Requires the chunk store to be reachable from Lambda (so it needs the Postgres step, or ingestion writes the chunks to S3 for the instance to pick up).
- **3.2 Streaming spike:** FastAPI + Lambda Web Adapter + Function URL returning an SSE stream from a stub; measure first-byte time and cold start; confirm no buffering through CloudFront if used.
- **3.3 Full chat on Lambda:** container image (arm64), data layer chosen above, shared counters, secrets from SSM, Function URL with IAM or a shared secret header, CloudFront for the web app (S3 static) as an optional later step.
- **3.4 Acceptance:** core eval within noise through the deployed endpoint; streaming verified from a browser; cost for a month at 20 hours reviewed; documented cold-start numbers.

---

## 8. Cross-cutting work (all options)

### 8.1 Security checklist
IAM least privilege (no `*` actions, instance role scoped to `/tripmate/*`), MFA, encryption at rest (EBS/RDS/S3) and in transit, no public ports in Option 1, IMDSv2, non-root container, dependency and image scanning, secrets only in SSM/Secrets Manager, upload validation, `LLM_LOG` off or redacted (it contains document text), sensitive-field masking kept, data deletion and export for a user, retention rules, a short threat model (documents with passports are the crown jewels), prompt-injection tests already exist (document text and trip names). **If this is an EG system, follow the EG security policies and ask the user which account/process applies (D9).**

### 8.2 Observability
Container logs to CloudWatch (structured JSON, request id), a per-question cost and latency figure from the `done` event (`llmCalls`, `toolCalls`) pushed to metrics, LLM traces stored somewhere safe instead of a local file (they contain documents), an alarm on error rate, and the budget alarm. `scripts/show_llm_log.py` remains the local debugging tool.

### 8.3 CI/CD and the eval gate
GitHub Actions on every PR: lint, backend tests, web tests, e2e on the demo provider, image build and scan. A **manual** workflow (or local run) for `scripts/eval.py --yes` against the production model; the rule from `docs/ORCHESTRATOR_PLAN.md`: do not ship a prompt or model change that drops the core set by more than the noise (about 2) without a reason. Deploy remains a manual `make` step for Option 1.

### 8.4 Cost guard rails
Budget alarm first, tags on everything, auto-stop, a weekly look at Cost Explorer, `make cloud-cost`, and a teardown audit by tag. LLM spend is the variable part: about 3.8 calls a question [code]; cap per-user daily requests before opening the app to anyone else.

### 8.5 Mobile and the web app (not part of Option 1)
Installable PWA first (manifest, icons, service worker: the old "Phase 5" in `docs/PLAN.md` was dropped), then optionally a Capacitor wrapper for the Play Store. Keeping all data only on the phone is a separate, larger rewrite (see the discussion of local-first in the session notes: the backend is about 3,200 lines of Python that would move to Kotlin or TypeScript, and a 9B model does not fit on most phones). Not planned.

---

## 9. Cost model and assumptions (checked 2026-12-03)

| Item | Assumption | Tag | Source / note |
|---|---|---|---|
| Fargate | $0.04048 per vCPU-hour, $0.004445 per GB-hour (us-east-1, Linux/x86) | S | [DEV guide](https://dev.to/dspv/what-does-aws-fargate-actually-cost-per-environment-5538); ARM is cheaper [M] |
| ALB | $0.0225 per hour base | S (unconfirmed on an AWS page) | same guide |
| NAT gateway | $0.045 per hour per AZ plus $0.045 per GB | S | [AWS VPC pricing](https://aws.amazon.com/vpc/pricing/) |
| RDS db.t4g.micro (PostgreSQL) | about $11.68 a month on demand | S (aggregator) | [Bytebase](https://www.bytebase.com/dbcost/rds/instance/db.t4g.micro.md) |
| RDS storage and snapshot storage | gp3 about $0.115 per GB-month; snapshots about $0.095 | M | verify |
| EC2 t4g.small / t4g.medium | about $0.0168 / $0.0336 per hour | M | verify |
| EBS gp3 | about $0.08 per GB-month | M | verify |
| Public IPv4 | $0.005 per hour while in use; Elastic IP bills while stopped | M | verify |
| Lambda | 1M requests + 400,000 GB-s free a month; about $0.0000167 per GB-s after (x86) | S | [Lambda pricing](https://aws.amazon.com/lambda/pricing/) |
| Aurora Serverless v2 | auto-pause only at minimum 0 ACU; per-ACU price unknown | S (behaviour) | [AWS docs](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html) |
| Bedrock, Claude Sonnet 5 | $3 / $15 per million input/output tokens (standard); promo ended 2026-08-31 | S | [Bedrock pricing](https://aws.amazon.com/bedrock/pricing/); **cheaper-model prices not found: check** |
| LLM tokens per question | 3 to 5k input, 0.2 to 0.4k output (about 3.8 calls) | E | measured 2.8k/0.15k excluding tool definitions |
| Per-question cost at Sonnet 5 rates | about $0.017 to $0.02 | E | `(4,000 x 3 + 300 x 15) / 1,000,000` |
| New-account credits | up to $200 and a free plan up to 6 months; expiry date sources disagree | S | [AWS announcement](https://aws.amazon.com/about-aws/whats-new/2025/07/aws-free-tier-credits-month-free-plan), [FAQ](https://aws.amazon.com/free/faqs/) |

**Monthly summary at about 20 billed hours** (excluding LLM): Option 1 about **$2 to $4**; Option 2 destroyed between sessions about **$6 to $10**, always on about **$55 to $65** (about $90 to $100 with high availability and no NAT, about $33 more with NAT); Option 3 about **$3 to $15** depending on the database. LLM adds about $2 to $4 for 150 questions at Sonnet 5 rates. All [E]: confirm in the Pricing Calculator (task 1.0.4).

---

## 10. Progress tracker

Status of each phase: `[ ]` not started, `[~]` in progress, `[x]` done.

**Option 1**
- [ ] 1.0 AWS account, MFA, CLI profile, budget alarm, prices verified
- [ ] 1.1 Dockerfile, compose, `SERVE_WEB` mount, CORS env, local smoke test, memory measured
- [ ] 1.2 LLM chosen (D3), eval gate run, recorded in `docs/EVAL.md`
- [ ] 1.3 Terraform persistent layer (ECR, S3, data volume, SSM, snapshots, budget)
- [ ] 1.4 Terraform instance layer + auto-stop
- [ ] 1.5 Access through SSM + Makefile targets
- [ ] 1.6 Backups and a performed restore drill
- [ ] 1.7 Hardening quick wins (upload limits, LLM_LOG off, audits, stale comments)
- [ ] 1.8 CI workflow, one-week cost review, teardown audit

**Option 2** (start only after Option 1 is done and the user decides)
- [ ] 2.1 Postgres migration + Alembic + tests on Postgres
- [ ] 2.2 pgvector + retrieval eval comparison
- [ ] 2.3 Auth + per-user isolation + cross-user tests
- [ ] 2.4 S3 uploads, queue and worker, shared counters
- [ ] 2.5 Terraform persistent + ephemeral layers, `cloud-up/down` with snapshot
- [ ] 2.6 Full eval and a month-of-use cost review

**Option 3**
- [ ] 3.1 Hybrid: S3-triggered ingestion Lambda
- [ ] 3.2 Streaming spike (Web Adapter + Function URL)
- [ ] 3.3 Full chat on Lambda + data layer decision
- [ ] 3.4 Eval, cold-start numbers, cost review

---

## 11. Risks and open questions

- **LLM privacy and eval risk:** the prompts were tuned on Qwen3.5 9B; a different model can change tool-calling behaviour. Always re-run the core eval; report cost and request counts.
- **Data sent to a third party:** document text (including booking details) goes to the LLM provider on every question. Confirm acceptable (D3). Free-tier providers may train on prompts [S].
- **Memory sizing unknown** until measured (1.1.3).
- **Price numbers** tagged M or E may be wrong; verify before spending.
- **EG policy/account questions** (D9) could change the whole approach (approved platform, SSO, review).
- **Option 2 effort is the largest unknown** (auth and the database migration dominate).

---

## 12. Notes log (non-obvious learnings; add as you go)

- 2026-12-03: Plan written. Only reading, `git switch -c prod-readiness-plan`, and web searches for price checks were done; no AWS access, no code changes. Vectors in this app are derived data (SQLite holds the chunk text), so the vector store never has to be the only copy of anything. The MCP tool server runs as a subprocess of the backend, so the tool layer scales with the backend, not separately.

## 13. Sources (web searches on 2026-12-03; some are third-party and disagree in places)

- [Render: FastAPI hosting](https://render.com/hosting/fastapi), [Render: platforms with a real free tier](https://render.com/articles/platforms-with-a-real-free-tier-for-developers-in-2026)
- [DEV: what Fargate costs per environment](https://dev.to/dspv/what-does-aws-fargate-actually-cost-per-environment-5538)
- [AWS VPC pricing (NAT gateway)](https://aws.amazon.com/vpc/pricing/)
- [Bytebase: db.t4g.micro pricing](https://www.bytebase.com/dbcost/rds/instance/db.t4g.micro.md)
- [AWS Lambda pricing](https://aws.amazon.com/lambda/pricing/), [Lambda response streaming](https://docs.aws.amazon.com/lambda/latest/dg/configuration-response-streaming.html), [Lambda Web Adapter streaming](https://aws.github.io/aws-lambda-web-adapter/configuration/response-streaming.html), [SSE on Lambda (Builder Center)](https://builder.aws.com/content/39iqpehwjnn2TuNmGnHAnsMcHmP/the-curious-case-of-sse-streaming-agent-responses-on-aws-lambda)
- [Aurora Serverless v2 auto-pause](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html)
- [Amazon Bedrock pricing](https://aws.amazon.com/bedrock/pricing/)
- [AWS Free Tier credits announcement](https://aws.amazon.com/about-aws/whats-new/2025/07/aws-free-tier-credits-month-free-plan), [AWS Free Tier FAQs](https://aws.amazon.com/free/faqs/)
- [Groq free limits guide](https://neuraplus-ai.github.io/blog/groq-api-free-limits.html), [OpenRouter free models (Requesty)](https://www.requesty.ai/blog/openrouter-free-models), [OpenRouter: free LLM APIs compared](https://openrouter.ai/blog/tutorials/free-llm-apis-compared/)
