# Deploying AgentGate at a customer

A runbook for a forward-deployed engineer: from an empty host to agents running through
AgentGate, and back out again. Commands are PowerShell; bash equivalents are obvious.

## 1. Prerequisites
- One Linux or Windows host (2 vCPU and 2 GB RAM is plenty), with Docker Engine 24+ and the
  Compose v2.24+ plugin. Alternatively, Python 3.12 for a bare install.
- Outbound HTTPS to the chosen LLM providers only. Nothing else is needed: AgentGate never
  phones home.
- Agents that speak the OpenAI chat completions API and let you set `base_url` and the API key.
- A secret store or password manager for the gateway and admin keys.
- Decide up front:
  - which providers and models are allowed;
  - per-agent budgets;
  - who may see traces (admin key holders);
  - how long traces may be kept.

## 2. Network and security checklist
- [ ] The gateway port is reachable only from the agents' network. Compose publishes it on
      `127.0.0.1` by default: put a TLS reverse proxy (nginx, Caddy, an ingress) in front for
      remote agents. AgentGate itself speaks plain HTTP.
- [ ] `/admin` and `/ui` are limited by `admin.allow_clients` to operator addresses. Through
      a reverse proxy, the client address AgentGate sees is the proxy's, so restrict at the
      proxy too.
- [ ] Demo keys replaced (section 4). The gateway logs `SECURITY WARNING` while they are set.
- [ ] Only the providers you need have `enabled: true`. Hosted providers are off by default.
- [ ] `network.allow_private` lists only the exact private endpoints you need (an Ollama or
      vLLM host as a `/32`). Never list a whole private range without a reason.
- [ ] Provider API keys come from environment variables (`api_key_env`), never from YAML.
- [ ] The trace volume is on encrypted storage, and its backups are covered by the customer's
      data policy (it holds redacted prompts and responses as returned; see section 7).
- [ ] Consider `response_scan.mode: redact` so model-printed secrets never reach the trace.
- [ ] Logs are shipped to the customer's log system. They hold metadata only, never prompt
      text.
- [ ] SQLite backend: exactly **one** gateway process per trace database. For more
      replicas, use `trace.backend: postgres` ([SCALING.md](SCALING.md)).
- [ ] Postgres backend: the DSN is in a Secret (`AGENTGATE_DATABASE_URL`) with
      `sslmode=require`, and the database is backed up and encrypted at rest.
- [ ] `trace.retention_days` matches the customer's data policy.
- [ ] The load balancer uses `/readyz` for readiness; `/metrics` is scraped from inside the
      cluster only (or disabled with `server.metrics: false`).

## 3. Config guide
Everything lives in one YAML file (`config/agentgate.yaml`, or `config/docker.yaml` in
compose). An invalid file stops startup with the line and field, e.g.
`line 12, policy.rules[1].models[0]: unknown model 'gpt9'`. Sections:

| Section | What to set |
|---|---|
| `gateway_keys` | One entry per agent or team: `id`, `key_sha256`, optional `team`, `budget` (`window_seconds`, `max_tokens`, `max_cost_usd`, `rpm`). |
| `providers` | `type: openai_compat` with `base_url`, `api_key_env`, `enabled`, timeouts. `type: mock` for offline demos. |
| `models` | Alias, then provider, upstream model name and `usd_per_1k_in`/`usd_per_1k_out`. Agents ask for aliases, never for upstream names. |
| `policy` | `default: allow` or `deny`, plus rules over `keys`, `teams` and `models`. Deny overrides allow. |
| `routing` | `default` alias and first-match `rules` (`has_tools`, `prompt_tokens_gt/lt`, `keywords`, `route_header`, `any`), plus `fallback.to` and `on_errors`. Agents opt in with `model: agentgate/auto`. |
| `redaction` | `enabled` and `detectors` (null = all). Keep it on. |
| `response_scan` | `mode`: `off`, `flag` (default) or `redact`; `detectors` (secret detectors by default). See ADR-0017. |
| `injection` | `mode`: `off`, `flag` (default: record and show a badge) or `block` (400). Heuristic; see ADR-0016. |
| `network` | `allow_private`: exact CIDRs for private model servers. |
| `admin` | `key_sha256` (omit to disable the admin API and UI) and `allow_clients`. |
| `trace` | `db_path` and `queue_size`. |

Validate a config without starting anything:
```powershell
python -c "from agentgate.config import load_config; load_config('config/agentgate.yaml'); print('ok')"
```
Then point an agent at it: `OPENAI_BASE_URL=http://<gateway>/v1` and
`OPENAI_API_KEY=<its gateway key>`. Add `X-AgentGate-Run: <unique id>` per task, so traces
group into runs.

## 4. Replacing the demo keys
Generate a strong key per agent and one admin key, store them in the secret store, and put
only their SHA-256 hashes in the config:
```powershell
$key = python -c "import secrets;print('ag-' + secrets.token_urlsafe(32))"   # CSPRNG
$key                                     # give this to the agent owner, once
python -c "import hashlib,sys;print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" $key
```
- Replace `key_sha256` in `gateway_keys` (and rename `demo-agent`), and in `admin`. The
  admin key must differ from every gateway key; startup enforces this.
- Restart the gateway. The `SECURITY WARNING` lines must be gone from the startup logs.
- Rotation: add the new key as a second entry, move the agent across, then remove the old one.

## 5. Install, upgrade and rollback
**Install (compose):**
```powershell
copy .env.example .env      # set AGENTGATE_PORT and provider keys
docker compose up -d --build
docker compose ps           # gateway must show (healthy)
```
**Upgrade:**
1. Note the current image id (`docker compose images`).
2. Back up the trace volume (below).
3. Pull or build the new version and run `docker compose up -d`.
4. Check health, `/ui` and one agent request.

**Rollback:** restore the previous image tag in `docker-compose.yml` (or `git checkout` the
previous release and rebuild), restore the backed-up volume if the trace schema changed,
then run `docker compose up -d`.

Schema migrations run automatically on start (forward only; on Postgres under a lock, so
replicas can start together). An older AgentGate refuses a newer schema with a clear
`SchemaError`: to roll back across a migration, restore the backup taken in step 2.
**Postgres backend:** back up with your usual Postgres tooling (`pg_dump` or managed
snapshots). The section below is for SQLite.

**Backup the trace DB** (consistent while running, because SQLite is in WAL mode):
```powershell
docker compose exec gateway python -c "import sqlite3;s=sqlite3.connect('/data/agentgate.db');d=sqlite3.connect('/data/backup.db');s.backup(d)"
docker compose cp gateway:/data/backup.db .\agentgate-backup.db
```
**Taking AgentGate out:** point the agents' `base_url` back at the provider. Nothing else
depends on the gateway.

## 6. Common failures and fixes
| Symptom | Cause | Fix |
|---|---|---|
| `invalid config ...: line N, field: ...` at startup | YAML error or a reference to an unknown model, key or detector | Fix that line; the message names it. |
| `SchemaError ... newer than this AgentGate` | Rolled back the image after a migration | Run the newer version, or restore the pre-upgrade backup. |
| `SchemaError ... predates v2` | Trace DB from before the first supported schema | Move the DB file aside (keep it for audit) and restart. |
| `MissingDsn: trace.backend is postgres: set AGENTGATE_DATABASE_URL` | Postgres backend without its DSN | Put the DSN in the env or Secret named by `trace.dsn_env`. |
| 503 `state_unavailable`, `/readyz` 503 | Postgres unreachable, or the pool saturated under overload (`state.unavailable` in logs: `PoolTimeout`) | Restore the database or the network; add workers or replicas; check `max_connections`. Budgets are never skipped. |
| 413 `request_too_large` | Body above `server.max_body_bytes` | Raise the limit, together with the ingress limit. |
| `--workers > 1 needs trace.backend: postgres` | Several workers on SQLite | Use one worker, or the Postgres backend. |
| `ports are not available` / `bind: forbidden` on Windows | Port reserved by Hyper-V | Set `AGENTGATE_PORT=18080` in `.env`. |
| UI or `/admin` returns 403 "Client address not in admin.allow_clients" | Request arrives from an address not on the list (proxy, Docker Desktop) | Read `admin.client_denied` in the logs for the address and add it as a `/32`. |
| 401 `invalid_api_key` | Wrong key, or a missing `Bearer ` prefix | Check the hash in config; the header is `Authorization: Bearer <key>`. |
| 404 `model_not_found` | Alias not in `models`, or its provider is disabled | Use an alias; enable the provider. |
| 403 `policy_denied` | A deny rule matches the key, team or model | See `error` in the trace; adjust `policy`. |
| 429 `budget_exceeded` or `rate_limit_exceeded` | Budget window or rpm reached | Wait `Retry-After`, or raise the budget. |
| 502 `upstream_error`; step error says "resolves to ... add it to network.allow_private" | Provider resolves to a private or metadata IP (SSRF guard) | Add the exact IP as a `/32` to `network.allow_private`, if intended. |
| 504 `timeout` | Provider slower than `read_timeout` | Raise `read_timeout`, or configure `routing.fallback`. |
| 504 `timeout` on the first Ollama call only | The model is loading into memory (a 3B model took about 2 minutes on CPU) | Warm it once: `docker compose exec ollama ollama run llama3.2:3b "hi"`; or raise the `local` provider's `read_timeout`. Later calls take about 1 s. |
| 500 `redaction_failed` | Redactor error (fails closed) | Report it with the step id; nothing was sent upstream. |
| 400 `prompt_injection_detected` | `injection.mode: block` and a rule matched | The message names the rules; check the step in the UI, or use `flag` mode. |
| 409 `replay_miss` | Agent sent a different request during strict replay | The error names the seq and hashes; diff the runs in the UI. |
| Gateway restarts, budgets "reset" | Not a reset: on SQLite the ledger is rebuilt from steps at startup; on Postgres it is never in the process | None needed. Recent windows are preserved. |

## 7. What data is stored where
| Data | Where | Contents | Retention |
|---|---|---|---|
| Trace steps | SQLite `trace.db_path` (`/data/agentgate.db` in compose) | **Redacted** request JSON; the provider response as returned, except secrets when `response_scan.mode: redact` (emails and other PII in responses are kept); model, tokens, cost, latency, status, error, routing rule, request hash | `trace.retention_days` (hourly purge) or, if unset, until deleted. |
| Redaction events | Same DB, `redaction_events` (`direction` request or response) | JSON path, entity type, count and character spans. **Never the original values.** | Same as steps |
| Injection findings | Same DB, `injection_findings` | JSON path and rule name, never the matched text | Same as steps |
| Runs and sessions | Same DB | IDs, key id, timestamps, replay links | Same as steps |
| Budget ledger | Process memory, rebuilt from steps | Token and cost totals per key and window | Lost on restart, then rebuilt |
| Original (unredacted) prompts | **Nowhere.** Redaction happens before the provider call, trace or log | n/a | n/a |
| Logs | stdout (Docker logs) | JSON events with an allow-list of fields: ids, model, status, tokens, cost, latency, entity types | Per the customer's log pipeline |
| Gateway and admin keys | Config file | SHA-256 hashes only | Until rotated |
| Provider API keys | Environment (`.env` / secret store) | Plaintext in the process environment | Until rotated |
| Benchmark runs | `data/bench*.db` on the machine that ran them | Benchmark prompts only (no customer data) | Delete freely |

Responses are stored as returned (apart from secrets in `redact` mode) because they are
needed for replay and debugging. If
providers may echo sensitive data, restrict trace access (admin key and allowlist) and set a
purge schedule.
