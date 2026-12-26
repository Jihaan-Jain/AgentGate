# Scaling AgentGate

AgentGate runs in two shapes. The design and its tradeoffs are in ADR-0018.

| | Single node (default) | Scale out |
|---|---|---|
| Config | `trace.backend: sqlite` | `trace.backend: postgres` |
| Replicas | exactly 1 | any number, with an HPA |
| Budgets and rate limits | in memory, rebuilt from traces at start | in Postgres, exact across replicas |
| Upgrades | Recreate (seconds of downtime) | rolling, zero downtime |
| Fits | a team, a pilot, one VM | a company, many teams and agents |

## Scale out in three steps
1. **Postgres 14 or newer.** Managed (RDS, Cloud SQL, Azure) or your own. Create a
   database and a user that owns it. AgentGate creates and migrates its tables on start,
   under a lock, so any number of replicas can start together.
2. **Config.** In your config, set:
   ```yaml
   trace:
     backend: postgres            # DSN from AGENTGATE_DATABASE_URL (trace.dsn_env)
     pool_size: 10                # connections per pool; 2 pools per worker
     retention_days: 30           # optional; purge older traces hourly
   ```
   Put the DSN in a Secret, never in the config file:
   `AGENTGATE_DATABASE_URL=postgresql://agentgate:<password>@db.internal:5432/agentgate?sslmode=require`
3. **Deploy.**
   - **Kubernetes:** `helm install agentgate deploy/helm/agentgate --set scaleOut.enabled=true --set existingSecret=agentgate-env -f my-values.yaml`.
     You get rolling updates, an HPA (3 to 10 pods at 70% CPU), a PodDisruptionBudget
     (min 2), readiness on `/readyz` and a 5 s `preStop`. The chart refuses to render
     unless the config says `backend: postgres` and a Secret is set.
   - **Docker Compose** (one host, a demo of the shape):
     `docker compose -f docker-compose.scale.yml up --build`. This runs 3 replicas,
     Postgres, a one-shot seed/migrate job and nginx on `127.0.0.1:${AGENTGATE_PORT:-8080}`.
     Scale with `--scale gateway=5`; add workers with `AGENTGATE_WORKERS=2`.
   - **VMs:** `agentgate serve --workers <cores> --host 0.0.0.0` behind your load
     balancer. Workers above 1 are refused on SQLite.

## Sizing
Measured on one laptop. Docker Desktop VM, 16 vCPU, shared by k6, nginx, the replicas and
Postgres; mock provider; one budgeted key; every feature on (redaction, injection scan,
routing, budgets, traces).

| Setup | Load | p50 | p95 | Errors |
|---|---|---|---|---|
| 3 replicas x 1 worker | 150 req/s | 10 ms | 37 ms | 0 |
| 3 replicas x 1 worker | 300 req/s | 85 ms | 116 ms | 0 |
| 3 replicas x 2 workers | 600 req/s | 258 ms | 417 ms | 0 |

- **Gateway:** about 100 requests a second per worker (one core). Plan 1 core per
  60-80 req/s of peak, to keep latency low.
- **Postgres:** about 2 cores at 600 req/s. Two round trips per request; trace writes
  and budget settlement are batched.
- **Concurrency, not rate, is the usual limit for LLM traffic.** A call takes seconds,
  so 100 req/s is already thousands of concurrent streams. Async workers hold those
  cheaply; streams cost memory, not CPU.
- **Connections:** `replicas x workers x 2 x trace.pool_size` must stay under Postgres
  `max_connections`. Lower `pool_size` or add PgBouncer (transaction mode is fine:
  AgentGate uses no session state).
- One key's admissions are serialised by design, so a budget can never be overspent.
  This was measured at 600 req/s on a single key.

**Reproduce:**
```
docker compose -f docker-compose.scale.yml up -d --build --wait
docker run --rm -i --network agentgate_agentgate-scale -e BASE_URL=http://lb:8080 \
  -e GATEWAY_KEY=ag-loadtest-key-change-me -e RATE=150 -e DURATION=30s \
  grafana/k6 run - < load/k6.js
```
The `loadtest` key exists only in `config/scale.yaml`; remove it outside load tests.

**On a real Linux server:** the `Load test` workflow (`.github/workflows/loadtest.yml`) runs
the same stack and k6 script on a GitHub-hosted machine and writes a p50/p95/p99 table to
the run's summary. Start it from the Actions tab ("Run workflow"); choose the rates, the
duration and workers per replica. It also runs the benchmark on local Ollama models.
Locally (Windows, Docker Desktop) the workflow's k6 step gave: 50 req/s p95 18 ms,
100 req/s p95 38 ms, 0 failures. Measured on 2026-12-27.

## Verified on Kubernetes
Docker Desktop's Kubernetes (v1.34) with the chart in both modes, Postgres 16 in-cluster:
| Check | Result |
|---|---|
| Single node: install, `/healthz`, `/readyz`, chat, UI, demo seed | all OK; uid 10001, read-only root filesystem |
| Scale out: HPA brings the Deployment to its minimum of 3; PDB minAvailable 2 | OK (CPU scaling needs a metrics-server, which managed clusters have) |
| 70 requests on a 60 rpm key through the Service, spread over 3 pods (21/26/23) | exactly 60 accepted, 10 limited |
| `kubectl rollout restart` under continuous streaming traffic | 2,279 requests, 0 failed |
| Postgres refuses the gateway mid-traffic, then comes back | 503 `state_unavailable`, then all pods NotReady (no traffic routed); all Ready again within 15 s of recovery, no restarts |
| Pod force-killed (`--grace-period=0`) under traffic | 1,425 requests, 0 failed |

## Failure behaviour
| Event | What happens |
|---|---|
| Postgres unreachable | Requests get 503 `state_unavailable` with `Retry-After: 1`; budgets are never skipped. `/readyz` turns 503. Traces queue in memory (`trace.queue_size`), and drops are counted in `/healthz` and `/metrics`. When the database returns, everything resumes and the pool reconnects. |
| Overload | Pool waits time out after 2 s: 503 `state_unavailable`. The gateway sheds load instead of queueing without bound. Add workers or replicas. |
| Pod stopped (deploy, scale-in, node drain) | `/readyz` goes 503. The `preStop` sleep lets endpoints update, then uvicorn stops accepting and drains in-flight requests and streams (`server.shutdown_timeout_seconds`, default 50 s, inside the 60 s grace period). Queued traces and budget settlements are flushed. |
| Pod killed hard (OOM, node loss) | In-flight requests fail. Their reserved estimates stay counted until the window ends (conservative). Queued traces are lost. |
| Postgres crash | Reservations from the last few hundred ms may be lost (asynchronous commit, ADR-0018). Everything else is durable. |
| Clock skew between pods | Harmless: all budget times come from the database clock. |

## Operating it
- **Probes:** `/healthz` is liveness and never touches the database. `/readyz` is
  readiness (storage, shared state, not draining).
- **Metrics:** `/metrics` (Prometheus) exposes:
  - `agentgate_requests_total{key_id,model,status}`
  - `agentgate_request_latency_seconds`
  - `agentgate_tokens_total`
  - `agentgate_cost_usd_total`
  - `agentgate_redactions_total`
  - `agentgate_injection_flags_total`
  - `agentgate_trace_queue_depth`, `agentgate_trace_dropped`, `agentgate_trace_write_failed`

  Labels are bounded and never content. Turn it off with `server.metrics: false`. With
  `--workers > 1` each scrape sees one worker; on Kubernetes keep one worker per pod.
- **Alerts:**
  - `rate(agentgate_requests_total{status="state_unavailable"}[5m]) > 0`
  - `agentgate_trace_dropped > 0`
  - p95 latency
  - spend per key from `agentgate_cost_usd_total`
- **Retention:** `trace.retention_days` deletes older steps, runs, sessions and their
  findings hourly, from every replica (idempotent). Size the database for the retention
  period: roughly 2-5 KB per step, plus the prompt size.
- **Backups:** standard Postgres backups. Everything AgentGate knows is in that database
  and the config file.
- **Upgrades:** roll the Deployment. A new version migrates on start under a lock. An old
  version refuses to start on a newer schema, so roll back the image only together with a
  database restore taken before the upgrade.
- **Body limit:** `server.max_body_bytes` (default 4 MiB) answers 413 before parsing.
  Match your ingress limit.
