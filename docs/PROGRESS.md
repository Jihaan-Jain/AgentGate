# Progress

> Rule: after every milestone, update docs/HANDOFF.md (status, next actions, suggested
> commits) before starting the next one.

## Done
- **Phase 0: architecture.** ARCHITECTURE.md, ADR-0001 to 0006, THREAT_MODEL.md, repo skeleton.
- **Phase 1: proxy, providers, trace capture.**
  - `/v1/chat/completions` (stream and non-stream) and `/healthz`.
  - mock and openai_compat providers.
  - Byte-for-byte SSE tee, one step per call written in `finally`, single SQLite WAL writer.
  - Hashed gateway keys, allow-listed JSON logs.
- **Phase 2: redaction, policy, budgets.**
  - **Redaction:** 10 detectors (email, phone, Luhn card, IBAN, JWT, AWS key and secret, API
    keys, secret assignments, private keys). Runs on every request string before the provider,
    trace store and logs. `[TYPE_n]` placeholders. Events (path, type, count, spans) go to
    `redaction_events` and the logs, never values. Fails closed.
  - **Policy:** allow/deny by key, team and model; deny overrides. Startup validation names the
    YAML line and field, and rejects contradictory rules. Denials → 403, recorded as
    `policy_denied`.
  - **Budgets:** per key, tokens and cost over a sliding window, plus rpm. Synchronous
    reservations prevent concurrent overspend, and settle uses actual usage. The ledger is
    rebuilt from `steps` on restart. 429 with `Retry-After`; steps are recorded as
    `budget_exceeded` or `rate_limited`.
  - **SSRF:** resolve-check-pin network backend, CIDR allowlist, exact entries required for
    metadata IPs, redirects refused, startup check for IP-literal and localhost URLs.
  - **Ordering:** `seq` is assigned at request start (continues across restarts).
    Runs are ordered by `seq`.
  - **Demo key:** startup logs a SECURITY WARNING while the demo key is configured.
  - **Tests:** 197 passing, 98.15% coverage (gate 85%), mypy strict and ruff clean. Chaos tests green.
- **Phase 3: trace API, timeline UI, run diff.**
  - **API** (`/admin`, separate admin key): runs list with status, steps, tokens, cost and
    duration; filters (status, key, since/until); keyset cursor pagination. Run detail (steps
    by seq, with redaction counts per entity type). Step-level diff: changed fields
    (prompt/output/model/status), token/cost/latency deltas, `only_left`/`only_right` for
    unequal lengths, and the first diverging step flagged.
  - **UI** at `/ui`: static HTML + vanilla JS, no build step. Runs list, run timeline (cost and
    latency bars, status colours, redaction badges, expandable prompt/output), side-by-side diff
    with the first divergence outlined.
  - **Security (T7, T11):** text nodes only, strict CSP with no inline script or style,
    `nosniff`, HTML-safe JSON, app-level client allowlist (loopback by default).
  - **Redaction crashes** are now recorded as `redaction_failed` steps (unbilled). The request is
    withheld and the error carries only the exception type.
  - httpx pinned to `==0.29.0`, and httpcore declared (ADR-0011).
  - **Tests:** 243 passing, 98.27% coverage. mypy strict and ruff clean. Chaos tests green.
- **Local run:** `agentgate serve` CLI (`--host`, `--port`, `--config`; defaults 127.0.0.1:8000
  and `config/agentgate.yaml`). It fails before binding if the config is invalid. README covers
  running on Windows PowerShell and known limitations. Boot was checked by hand (chat, admin,
  UI).
- **Phase 4.1: runs scoped by gateway key.** Runs and sessions keyed by (key, id); seq per
  (key, run); admin paths `/admin/runs/{key}/{run}` and `.../diff/{key}/{run}`; cursor carries
  the key. Trace schema v2 with `PRAGMA user_version`; an older DB fails with `SchemaError`.
  Regression test: two keys, same run id, never merged.
- **Phase 4.2: routing.** `routing.py` + config `routing:` (`auto_model`, `default`, `rules`
  with `has_tools`, `prompt_tokens_gt/lt`, `keywords`, `route_header`, `any`; `fallback.to`
  and `on_errors`). Startup errors name the YAML line. Candidates admitted by policy then
  budget; one fallback only. Steps record `model_alias` and `route_rule`. Shipped config
  routes between two priced mock tiers.
- **Phase 4.3: replay.** Every step gets `request_hash` (canonical redacted request).
  Header-driven strict replay (cassette by hash + occurrence, 409 `replay_miss` naming the
  seq and hashes) and rerun (live, optional model override). `POST /admin/runs/{key}/{run}/replay`
  and `agentgate replay` (exit 1 when strict differs) create a linked run; the UI links
  replay and source with a diff. StepView now carries `model_alias` and `route_rule`.
- **Phase 4.4: benchmark.** `bench/`: 200 deterministic checkable tasks, always-strong vs
  routed through the in-process gateway; cost, p50/p95, accuracy, agreement. Mock results
  are labelled "mock, not representative" with no savings line; a marked section awaits real runs.
- **Phase 5.1: Docker and demo.** Two-stage non-root image with healthcheck; compose with a
  fixed bridge subnet (gateway allowed to /admin, only Ollama allowed for egress), loopback
  port, read-only rootfs; `agentgate seed` demo data; `scripts/demo.ps1`, `make demo`.
- **Phase 5.2: README** rewritten (quickstart, mermaid diagram, features, security model,
  known limitations incl. non-byte-identical stream replay, roadmap).
- **Phase 5.3: docs/DEPLOYING_AT_A_CUSTOMER.md** (checklist, config guide, key rotation,
  upgrade/rollback/backup, failure table, data inventory).
- **Phase 5.4:** GitHub Actions CI (ruff, mypy, pytest gate, mock bench smoke, docker build
  and probe), Apache-2.0 LICENSE, CONTRIBUTING.md, SECURITY.md. Final verification in a fresh
  non-editable venv: suite green at 98.61%, `agentgate serve` boot, mock request, UI 200.

- **E1: prompt-injection tripwire** (`injection.py`): five heuristic rules over non-system
  messages; `flag` (default) or `block` (400, `injection_blocked`); `injection_findings` table
  (schema v3, v2 upgraded in place); UI badge; table-driven tests incl. benign negatives.
- **E2: Helm chart** `deploy/helm/agentgate` (single node by default; scale-out in Phase 6; non-root,
  read-only rootfs, probes, config checksum); linted and rendered with helm 3.16.
- **E3: response secret scanning**: `response_scan` flag/redact over assistant choices with
  secret detectors; findings as `redaction_events` direction `response`; UI badge.

- **Phase 6: scale-out (ADR-0018).**
  - 6.1: `SqlTraceStore` with SQLite and Postgres backends; numbered migrations, under a lock
    on Postgres; the whole gateway suite runs on both (`AGENTGATE_TEST_BACKEND=postgres`).
  - 6.2: shared budgets and rpm (bucketed, per-key advisory lock, batched settlement), plus
    sequence numbers and replay occurrences, on Postgres. Fail closed with 503
    `state_unavailable`. Tests: exact rate limit and no overspend across replicas, gapless
    seq, outage and recovery.
  - 6.3: `/readyz`, `/metrics`, graceful drain, 413 body limit, `trace.retention_days`,
    `serve --workers`, Helm `scaleOut` (HPA, PDB, rolling), `docker-compose.scale.yml`,
    k6 load test, docs/SCALING.md. CI gains postgres, helm and scale-smoke jobs.
  - Measured on a laptop: 150 req/s p95 37 ms; 600 req/s p95 417 ms with 6 workers;
    0 errors; about 100 req/s per core.
- UI dashboard (ADR-0019): `/admin/stats` (24h/7d/30d, per-key filter) aggregated in SQL on
  both backends; dashboard page with KPI tiles, requests-per-hour chart by outcome (tooltip,
  table view), safety card, per-model and per-key tables. Light and dark themes, responsive.
  UI restyled throughout. Checked in headless Chrome at desktop and 720 px widths.
- CI fixes: SQLite connection lock + cooperative retention stop (shutdown segfault on Linux),
  recorder flush before replay. Kubernetes and Ollama verified (docs/SCALING.md, HANDOFF.md).
- Verification pass (2026-12-27): gateway suite on Postgres 175 passed (dashboard included);
  real-model benchmark on local Ollama (llama3.2 1B vs 3B): accuracy 79.5% always-strong vs
  75.5% routed, 87% agreement; laptop latency unreliable (swapping). New manual `Load test`
  workflow runs k6 and the Ollama benchmark on a GitHub-hosted server.
- CI fix (2026-12-27): `test_budget_downgrades_to_cheap_then_429` was flaky on Postgres
  (8 of 40 runs) because budget settlement is asynchronous there (ADR-0018); the test now
  waits for settlement between calls (0 of 40). Test schemas are salted per session and
  dropped at the end, so a reused database can't leak rows between sessions. Failing tests
  now appear as GitHub annotations (pytest-github-actions-annotate-failures).

## Next
- Commit and push; watch the first run of the new CI jobs.
- Run the `Load test` workflow from the Actions tab; record its numbers in SCALING.md
  and BENCHMARKS.md.
- Paid-provider benchmark (`bench/bench.real.example.yaml`) when an API key is available.

## Decisions
- ADR-0001: Python 3.12, FastAPI, httpx, pydantic v2, stdlib sqlite3.
- ADR-0002: SQLite in WAL mode, single async writer.
- ADR-0003: Regex plus validators, requests only. Amended by ADR-0009.
- ADR-0004: Tee streaming, one step per call in `finally`. Amended by ADR-0007.
- ADR-0005: Cassette replay keyed by canonical request hash.
- ADR-0006: First-match YAML routing rules, single fallback.
- ADR-0007: Two upstream timeouts (connect and read).
- ADR-0008: Per-key budgets; in-memory ledger rebuilt from `steps`, no ledger table.
- ADR-0009: `[TYPE_n]` placeholders, whole-payload scan, entropy only as a validator.
- ADR-0010: Policy rules with deny-overrides; contradictions rejected at startup.
- ADR-0011: SSRF guard with a CIDR allowlist and connections pinned to checked IPs.
- ADR-0012: Admin API under `/admin` with a separate required key, a client CIDR allowlist,
  strict CSP and HTML-safe JSON; run status is `ok` or `error`.
- ADR-0013: Runs keyed by (gateway key, run id); trace schema v2 refuses older DBs.
- ADR-0014: Routing on the redacted payload; policy/budget-aware candidates; one fallback
  recorded on the same step.
- ADR-0015: Replay hash before routing; header, admin endpoint and CLI share one handler.
- ADR-0016: Prompt-injection detection is a heuristic tripwire, flag by default.
- ADR-0017: Response secret scanning; streams redacted in the trace only.
- ADR-0018: Scale out on Postgres (traces + shared state, bucketed budgets, fail closed);
  SQLite stays the single-node default. Implemented and measured.
- ADR-0019: Dashboard from SQL aggregates (ISO-prefix buckets, histogram percentiles, no
  chart library).
- Phase 2 details:
  - The steps schema changed (`gateway_key_id` column, `redaction_events` table) with no
    migration. Delete any Phase 1 `data/agentgate.db`.
  - Rejected requests before redaction (401, 400, 404) are still not recorded as steps.
- Phase 3 details:
  - Diff pairs steps by position in seq order, not by request hash. Hash alignment comes with
    replay in Phase 4.
  - Only the runs list is paginated. Run detail and diff return every step.
