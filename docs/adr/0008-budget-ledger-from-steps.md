# ADR-0008: Budget ledger derived from steps, per gateway key

- **Status:** Accepted (amends ARCHITECTURE §3–4)
- **Date:** 2026-12-19

## Context
ARCHITECTURE planned a `budget_ledger` table with run, session and key-day scopes, plus an
`on_budget_exceeded: downgrade` option. Phase 2 scope is per-key token/cost budgets over a
window, plus requests-per-minute, and they must hold under concurrent requests.

## Options rejected
- **`budget_ledger` table updated per call:** A second source of truth that can drift from
  `steps`, and a DB write on the hot path before the response.
- **Check-then-update without reservation:** Concurrent requests all pass the check and overspend.
- **Fixed calendar windows (per day):** Allow 2× the budget across a window boundary.

## Decision
- Budgets are configured per gateway key (`gateway_keys[].budget`): `window_seconds` (sliding),
  `max_tokens`, `max_cost_usd`, `rpm`, and `default_completion_tokens` for the estimate when
  the request has no `max_tokens`.
- In-memory ledger. `reserve()` is synchronous (atomic on the event loop): it checks
  `used + estimate <= limit` and appends a reservation, and `settle()` replaces the estimate with
  actual usage. Overruns (for example a long stream) are kept, so they block the next request.
- At startup the ledger is rebuilt from `steps` in the window, so a restart doesn't reset spend.
  Unbilled statuses (`policy_denied`, `budget_exceeded`, `rate_limited`) are excluded.
- Budget hit → 429 `budget_exceeded`. RPM hit → 429 `rate_limit_exceeded` with step status
  `rate_limited`. Both send `Retry-After`.

## Consequences
- `steps` is the single source of truth, so there's no ledger table to migrate.
- Single process only. Multiple replicas would each enforce their own budget.
- RPM state isn't rebuilt after a restart (at most one extra minute of requests).
- Run- and session-level budgets and `downgrade` are deferred until there's a need.
