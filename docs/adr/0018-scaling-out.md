# ADR-0018: Scaling out to many gateway replicas

- **Status:** Accepted and implemented (Phase 6). Supersedes the single-process constraint
  of ADR-0002 and ADR-0008 for the Postgres backend only.
- **Date:** 2026-12-23

## Context
Until Phase 6, AgentGate was one process:
- Budgets, rate limits, run sequence numbers and replay occurrence counters were in memory.
- Traces went to SQLite with one writer.

That is fine for one team on one node. A company needs:
- several replicas behind a load balancer, for availability and throughput;
- rolling upgrades without downtime;
- budgets that hold across replicas;
- traces that survive a node loss;
- metrics for SREs.

## Options considered
| Option | Verdict |
|---|---|
| Keep one process, scale vertically | Rejected for company scale: no HA, and one Python process uses one core. Kept as the default for small installs. |
| Sticky sessions per gateway key | Rejected: budgets would still split when a pod dies; uneven load. |
| Redis for budgets and rpm, Postgres for traces | Viable, but two stateful dependencies to run and secure. |
| **Postgres for traces and shared counters** | **Chosen.** One dependency that customers already operate, with transactions for exact budgets. |

## Decision
1. **One SQL layer, two backends.**
   - `SqlTraceStore` holds every query in portable SQL. `TraceStore` (SQLite, the default)
     and `PostgresTraceStore` only connect and translate placeholders.
   - Selected with `trace.backend: sqlite | postgres`. The DSN comes from the environment
     (`trace.dsn_env`, default `AGENTGATE_DATABASE_URL`), never from the config file.
2. **Numbered migrations** (`trace/migrations.py`) for both backends.
   - SQLite records the version in `user_version`; Postgres in `agentgate_schema`.
   - On Postgres, migrations run under an advisory lock, so replicas that start together
     migrate exactly once.
   - Startup is refused for a schema newer than the code, or older than v2.
3. **Shared state on Postgres** (`shared_state.py`, migration 4). Every replica sees the
   same values.
   - **Budgets and rpm:** one call to `agentgate_reserve` per admission, under a per-key
     advisory lock, so racing replicas cannot overspend.
     - Usage lives in time buckets (window/60, at least 1 s; requests in 1 s buckets), so
       the cost per admission is constant however busy a key is. Summing raw per-request
       rows grew with traffic; we measured it and replaced it.
     - A bucket that overlaps the window counts whole: the window is up to ~1.7% longer.
       That is conservative and never an overspend.
   - **Settling** (actual minus estimate) is queued and applied in batches, one statement
     per batch, with rows locked in sorted order so replicas cannot deadlock.
   - **Sequence numbers and replay occurrences:** one upsert with `RETURNING` per call.
   - **Reservations commit asynchronously** (`synchronous_commit = off`, only inside
     `agentgate_reserve`). The per-key lock is held until commit, so waiting for a disk
     flush would cap each key at 1/fsync-latency; measured, p95 fell from 185 ms to 37 ms
     at 150 req/s. Cost: a database crash can lose the last few hundred milliseconds of
     reservations, a small undercount. Traces, sequence numbers and everything else keep
     synchronous commit.
   - The in-memory implementations remain for SQLite, behind the same interfaces
     (`backends.py`).
4. **Fail closed when shared state is unreachable.**
   - The request answers HTTP 503 `state_unavailable` with `Retry-After: 1`. A failed
     admission is recorded as a step with that status; a failed sequence allocation
     can't be recorded, because there is no seq.
   - `/readyz` turns 503, so the load balancer drains the pod.
   - A failed fallback admission keeps the original provider error.
   - Silently overspending is worse than a short outage. Not configurable: there is no
     safe "fail open" for a budget.
5. **Stateless pods.**
   - Helm `scaleOut.enabled` gives rolling updates, an HPA, a PodDisruptionBudget and no
     PVC. The chart refuses to render unless the config uses the Postgres backend and a
     Secret is set.
   - `agentgate serve --workers N` is allowed only on Postgres.
6. **Operability.**
   - `/readyz` checks storage and shared state, and returns 503 while draining. `/healthz`
     never touches the database.
   - Prometheus `/metrics` has bounded labels (key id, model alias, status) and never
     content.
   - Graceful shutdown: `preStop` sleep, uvicorn drain (`server.shutdown_timeout_seconds`),
     then queued traces and settlements are flushed.
   - `server.max_body_bytes` answers 413 before parsing.
   - `trace.retention_days` runs an hourly, idempotent purge on every replica.
7. **psycopg's native async pool** on the request path; a worker-thread fallback only on
   Windows' default event loop, which psycopg's async mode cannot use (development only).

## Measured (docs/SCALING.md has the method)
All on one laptop: Docker Desktop VM with 16 vCPU; k6, nginx, the replicas and Postgres
sharing it. Mock provider, one budgeted key, full pipeline on every request (redaction,
injection scan, routing, budgets, trace).

| Setup | Load | p50 | p95 | Errors |
|---|---|---|---|---|
| 3 replicas x 1 worker | 150 req/s | 10 ms | 37 ms | 0 |
| 3 replicas x 1 worker | 300 req/s | 85 ms | 116 ms | 0 |
| 3 replicas x 2 workers | 600 req/s | 258 ms | 417 ms | 0 |

- About 100 requests a second per gateway core.
- The planned target (p99 under 20 ms at 500 req/s on 3 replicas) was **not** met on this
  hardware: one Python worker saturates near 100 req/s.
- Capacity grows with workers and replicas; Postgres used about 2 cores at 600 req/s.
- Past capacity, the gateway sheds load with 503 `state_unavailable` (pool timeouts)
  instead of serving without limits. It was observed doing so.

## Consequences
- Small installs stay one container with SQLite. Large installs add Postgres and get HA and
  horizontal scale with exact budgets.
- Each request adds 2 database round trips: sequence and admission. Trace writes and
  settlement are batched off the request path.
- One key's admissions are serialised. That is fine for LLM traffic, since each call takes
  seconds, and was measured at 600 req/s on one key.
- Every gateway test runs against both backends (`AGENTGATE_TEST_BACKEND=postgres`), and
  multi-replica behaviour has its own tests. CI runs both, with Postgres as a service.
- Prometheus counters are per process. With `--workers > 1`, a scrape sees one worker's
  counters; on Kubernetes prefer more pods with one worker each (the Helm default).
