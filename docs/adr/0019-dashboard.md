# ADR-0019: Dashboard from SQL aggregates

- **Status:** Accepted
- **Date:** 2026-12-23

## Context
Operators asked "how much, how often, how safe" before "what happened in run X". The UI only
listed runs. Prometheus `/metrics` answers live questions but needs a Prometheus server, and
it resets on restart. The trace store already holds every step.

## Decision
- `GET /admin/stats?range=24h|7d|30d&key=` (admin key) returns totals, a time series,
  per-model and per-key breakdowns, redaction types and injection rules.
- All grouping runs in SQL on the store (`SqlTraceStore.aggregate`), on SQLite and Postgres
  alike: five `GROUP BY` queries, no step rows reach Python.
- Time buckets are prefixes of the ISO `started_at` (hour or day, UTC), which both databases
  can group on without date functions. Empty buckets are filled in so quiet hours show as 0.
- Latency percentiles come from a fixed histogram (50 ms to 120 s edges) counted in SQL,
  so the UI shows them as upper bounds ("<= 250 ms"), not exact values.
- Outcomes are three groups: ok, blocked (policy, budget, rate limit, injection block, replay
  miss: the gateway refusing on purpose) and failed (everything else).
- The page is plain DOM and inline SVG under the existing CSP: no chart library, no build
  step, values rendered as text nodes. Light and dark colours are both chosen; status colours
  always come with a legend label, and the chart has a table view.

## Consequences
- Large ranges scan steps in the window; `ix_steps_time` (and `ix_steps_key_time` with a key filter) keep this an index range scan.
  At very large volume, add rollup tables; the API shape would not change.
- Percentiles are coarse by design. Exact ones belong in Prometheus.
