# Progress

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

## Next
- **Phase 3: trace store API, timeline UI, run diff.**
- **Phase 4: routing, replay, cost benchmark.** Fill in `request_hash`.
- **Phase 5: docker compose, docs, demo.** Allowlist the compose network for Ollama
  (ADR-0011) and ship the config in the image.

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
- Phase 2 details:
  - The steps schema changed (`gateway_key_id` column, `redaction_events` table) with no
    migration. Delete any Phase 1 `data/agentgate.db`.
  - Rejected requests before redaction (401, 400, 404, 500 `redaction_failed`) are still not
    recorded as steps.
