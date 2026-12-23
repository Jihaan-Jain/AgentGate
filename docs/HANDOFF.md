# AgentGate handoff

Self-contained. A fresh session (or another AI) with no prior context can continue from this file.
Keep it current: update it after **every** milestone (status, next actions, suggested commits).

## What AgentGate is
AgentGate is a self-hosted, OpenAI-compatible LLM gateway: agents change only `base_url` and
their API key. It redacts PII and secrets, enforces policies, budgets and rate limits, and
blocks SSRF to private networks. It records every call as a trace you can browse in a web UI,
diff between runs, routes between cheap and strong models, and replays runs. It runs as one
node on SQLite or as many stateless replicas on Postgres with exact shared budgets (Phase 6).

## Repo layout
```
config/agentgate.yaml          shipped config: demo keys, mock + Ollama providers, policy, budgets
src/agentgate/
  app.py                       FastAPI factory: lifespan, /healthz, /readyz, /metrics, retention task
  wiring.py                    builds the backend: sqlite (memory state) or postgres (shared state)
  backends.py                  Budgets / Sequencer / Occurrences protocols, StateUnavailable
  shared_state.py              Postgres budgets (agentgate_reserve), seq, occurrences (ADR-0018)
  metrics.py                   Prometheus metrics, bounded labels
  cli.py                       `agentgate serve`; `agentgate replay` (admin endpoint client)
  config.py                    pydantic config models; errors name YAML line + field
  state.py                     GatewayState dataclass held on app.state
  auth.py                      gateway-key and admin-key checks (SHA-256, constant time)
  policy.py                    allow/deny rules by key/team/model, deny overrides
  budgets.py                   per-key token/cost sliding window + rpm, reserve/settle
  routing.py                   first-match routing rules, fallback classification (ADR-0014)
  replay.py                    request hash, replay headers, occurrences, SSE re-chunking
  diff.py                      step-aligned run diff
  pricing.py                   cost from per-model USD/1k prices
  tokens.py                    provider usage or chars/4 estimate
  streaming.py                 SSE accumulator: byte-exact forwarding, malformed-chunk stop
  netguard.py                  SSRF guard: resolve, check every IP, pin connection
  logs.py                      JSON logs with an allow-list of fields
  api/openai.py                POST /v1/chat/completions: redact, policy, budget, call, record
  api/traces.py                /admin read-only trace API (admin key + client allowlist)
  api/replay.py                POST /admin/runs/{key}/{run}/replay driver (ADR-0015)
  providers/base.py            Provider / ByteStream protocols and errors
  providers/mock.py            deterministic offline provider
  providers/openai_compat.py   OpenAI-compatible upstream via guarded httpx transport
  redaction/detectors.py       regex + validator detectors
  redaction/engine.py          walks the payload, [TYPE_n] placeholders, events
  trace/models.py              Step model and statuses
  trace/store.py               SqlTraceStore (all queries) + TraceStore (SQLite WAL)
  trace/pg_store.py            PostgresTraceStore: pool, placeholders, locked migrations
  trace/migrations.py          numbered migrations for both backends (v2, v3, pg v4)
  trace/recorder.py            async queue, single writer task
  trace/sequencer.py           seq per (key, run) assigned at request start
  trace/views.py               StepView / RunSummary read shapes
  ui/__init__.py               /ui static mount, AdminGuard middleware (CSP, allowlist)
  ui/static/                   index.html, app.js, app.css (no build step)
  demo.py                      `agentgate seed`: demo runs through the real pipeline
  injection.py                 prompt-injection tripwire rules (flag/block)
bench/                         workload.py (200 tasks), run.py (always-strong vs routed), configs
config/docker.yaml            compose config: Ollama by service name, bridge allowlists
config/scale.yaml             scale-out config: postgres backend, loadtest key, retention
Dockerfile, docker-compose.yml, .env.example, Makefile, scripts/demo.ps1, scripts/demo.sh
docker-compose.scale.yml      3 replicas + Postgres + seed job + nginx (deploy/nginx.conf)
load/k6.js                    load test (constant arrival rate, mock provider)
deploy/helm/agentgate/         Helm chart: single node, or scaleOut (HPA, PDB, rolling)
.github/workflows/ci.yml       ruff, mypy, pytest gate, mock bench, docker build + probe
tests/unit, tests/integration (test_scale.py needs Postgres, test_ops.py), tests/chaos
docs/ARCHITECTURE.md, SCALING.md, THREAT_MODEL.md, PROGRESS.md, HANDOFF.md, adr/
```

## Run, test, lint, type-check (Windows PowerShell 5.1)
```powershell
cd C:\Users\jainj\OneDrive\Desktop\agentgate
uv venv -p 3.12 .venv
uv pip install -p .venv -e ".[dev]"
.venv\Scripts\agentgate.exe serve                 # http://127.0.0.1:8000, UI at /ui
.venv\Scripts\python.exe -m pytest -q             # coverage gate 85% runs by default
.venv\Scripts\python.exe -m ruff check src tests bench
.venv\Scripts\python.exe -m mypy
$env:AGENTGATE_ADMIN_KEY = "ag-admin-demo-change-me"
.venv\Scripts\agentgate.exe replay <run_id> --key-id demo-agent --mode strict   # exit 1 if it differs
docker compose up -d --build                     # http://127.0.0.1:8080 ($env:AGENTGATE_PORT to change)
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1
.venv\Scripts\python.exe -m bench.run --update-docs  # mock benchmark into docs/BENCHMARKS.md
# Postgres tests (any Postgres 14+; a throwaway one:)
docker run -d --name agentgate-test-pg -e POSTGRES_PASSWORD=agentgate -e POSTGRES_DB=agentgate -p 127.0.0.1:55432:5432 postgres:16-alpine
$env:AGENTGATE_TEST_PG_DSN = "postgresql://postgres:agentgate@127.0.0.1:55432/agentgate"
.venv\Scripts\python.exe -m pytest -q -o addopts="" tests\integration\test_scale.py
$env:AGENTGATE_TEST_BACKEND = "postgres"; .venv\Scripts\python.exe -m pytest -q -o addopts="" tests\integration
Remove-Item Env:AGENTGATE_TEST_BACKEND
$env:AGENTGATE_PORT = "18080"; docker compose -f docker-compose.scale.yml up -d --build --wait
```
Demo keys (public, change before exposing): gateway `ag-demo-key-change-me`,
admin `ag-admin-demo-change-me`.

## Status
| Phase | State | Last milestone completed |
|---|---|---|
| 0 Architecture | done | ADR-0001..0006, threat model, skeleton |
| 1 Proxy + trace capture | done | stream/non-stream proxy, chaos tests |
| 2 Redaction, policy, budgets, SSRF | done | ADR-0008..0011 |
| 3 Trace API, UI, diff, `agentgate serve` | done | ADR-0012, 243 tests, 98.27% coverage |
| 4 Routing, replay, benchmark | done | 4.4 benchmark (bench/, docs/BENCHMARKS.md) |
| 5 Docker, README, ops docs, CI | done | 5.4 CI, LICENSE, CONTRIBUTING, SECURITY; fresh-venv verification 98.61% |
| Extras E1-E3 | done | E1 injection tripwire (ADR-0016), E2 Helm chart, E3 response secret scan (ADR-0017) |
| 6 Scale-out (multi-replica) | done | 6.1 Postgres backend + migrations, 6.2 shared state, 6.3 ops + load test (docs/SCALING.md) |

## Key decisions
- ADR-0001: Python 3.12, FastAPI, httpx, pydantic v2, stdlib sqlite3.
- ADR-0002: SQLite in WAL mode, single async writer.
- ADR-0003: regex plus validators, requests only (amended by 0009).
- ADR-0004: tee streaming, one step per call written in `finally` (amended by 0007).
- ADR-0005: cassette replay keyed by canonical request hash; strict and rerun modes.
- ADR-0006: first-match YAML routing rules, single escalation fallback.
- ADR-0007: two upstream timeouts (connect, read).
- ADR-0008: per-key budgets; in-memory ledger rebuilt from `steps`.
- ADR-0009: `[TYPE_n]` placeholders, whole-payload scan, entropy only as a validator.
- ADR-0010: policy rules with deny-overrides; contradictions rejected at startup.
- ADR-0011: SSRF guard, CIDR allowlist, pinned connections; httpx pinned exactly.
- ADR-0012: admin API under `/admin` with a separate key, client allowlist, strict CSP.
- ADR-0013: runs keyed by (gateway key, run id); admin paths `/admin/runs/{key}/{run}`;
  trace schema v2 refuses older DBs with a clear error.
- ADR-0014: routing on the redacted payload for `agentgate/auto`; candidates admitted by
  policy then budget; one fallback (`on_errors`), recorded on the same step's `route_rule`.
- ADR-0015: hash = canonical redacted client request; header-driven strict/rerun; admin
  endpoint + `agentgate replay` CLI (admin key from `AGENTGATE_ADMIN_KEY`; exit 1 = differs).
- ADR-0016: prompt-injection tripwire on non-system messages; flag by default, block = 400;
  findings are (path, rule) only; schema v3 adds a table, v2 upgrades in place.
- ADR-0017: response secret scanning (secret detectors only); flag or redact; streams are
  redacted in the trace only.
- ADR-0018 (implemented): Postgres backend for traces and shared state. Budgets are bucketed
  and reserved under a per-key advisory lock with async commit; settlement batched; fail
  closed with 503 `state_unavailable`. Native async psycopg pool (thread fallback on the
  Windows Proactor loop). `--workers` only on Postgres. Measured about 100 req/s per core.

## Known limitations and assumptions to check
- SQLite backend = one replica. Postgres backend = any number (ADR-0018).
- Load numbers come from one laptop (Docker Desktop, everything co-located); repeat on
  real hardware before quoting them. p99 < 20 ms at 500 req/s was NOT met there.
- /metrics counters are per process: with --workers > 1 a scrape sees one worker.
- Redaction is regex-based structured PII only: no names or addresses; bare 10-digit phones missed.
- Run IDs are client-chosen, scoped per gateway key (ADR-0013).
- netguard swaps httpx's private `_pool`; httpx is pinned to 0.29.0.
- Numbered migrations, forward only: SQLite v3, Postgres v4. A DB older than v2 or newer than
  the code is refused with `SchemaError`. Pre-release DBs from this session: just delete them.
- Routing keyword rules match the last user message only; token counts are chars/4 estimates.
- Port 8080 is reserved on the dev machine (Hyper-V range); the demo was verified on 18080.
- Ollama profile verified with llama3.2:3b: streaming and non-streaming work, email redacted
  before Ollama. The first call after start loads the model (about 2 min on CPU, beyond read_timeout).
- Kubernetes verified on Docker Desktop (both chart modes; rolling restart, pod kill and
  Postgres outage under traffic): see docs/SCALING.md. Image loaded into the node with ctr.
- Docker Desktop may present a client IP other than 172.28.0.1; check `admin.client_denied` logs.
- Budget estimates assume 512 output tokens when a request has no `max_tokens`.

## NEXT ACTIONS
All planned phases (0-6) and extras E1-E3 are done; CI, Kubernetes and Ollama are verified.
Remaining work needs the user or real infrastructure:
1. Commit and push (below); confirm all 6 CI jobs are green on GitHub.
2. Real-provider benchmark (`bench/bench.real.example.yaml`, needs OPENAI_API_KEY; costs money).
3. Load test on real servers with a managed Postgres; record numbers in docs/SCALING.md.
4. Performance, if needed: one DB round trip per request instead of two; Prometheus
   multiprocess mode for --workers.

## Hard rules
- Never run git write commands (add, commit, push, tag, init). The user commits.
- No attribution or co-author text in any file, doc or commit message.
- Coverage gate is 85% (`fail_under` in pyproject). Never lower it; exclude only empty
  later-phase modules if needed.
- Ask the user only for irreversible decisions; otherwise choose and write an ADR.
- After every milestone: pytest -q, mypy, ruff (show only failures), then update this file.

## Suggested commits (uncommitted work)
Everything since the Phase 2 commit is uncommitted. One commit, pushed once (PowerShell):
```powershell
cd C:\Users\jainj\OneDrive\Desktop\agentgate
git status
git add -A
git commit -m "Add trace UI, routing, replay, benchmark, safety checks, Postgres scale-out, Docker, Helm, CI and docs"
git push
```
`.gitignore` already excludes `data/`, `*.db*`, `.env` and caches; `git status` shows only
source, tests, docs and deployment files. Before running locally: delete `data\agentgate.db*`
(trace schema is now v3; a v2 DB upgrades in place, older ones are refused).
Clean up the throwaway test database when done: `docker rm -f agentgate-test-pg`.

## RESUME PROMPT
```
You are continuing the AgentGate project in C:\Users\jainj\OneDrive\Desktop\agentgate.
Read docs/HANDOFF.md first, then CLAUDE.md. Follow the Hard rules there (no git write
commands, no attribution text, keep the 85% coverage gate). Continue from NEXT ACTIONS in
order, one milestone at a time. After each milestone run pytest -q, mypy and ruff (show only
failures) and update docs/HANDOFF.md before starting the next one.
```
