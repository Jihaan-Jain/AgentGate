# ADR-0014: Routing implementation details

- **Status:** Accepted (refines ADR-0006)
- **Date:** 2026-12-23

## Context
ADR-0006 chose first-match YAML rules with one escalation fallback. Implementing it raised
questions it left open: what rules see, how routing meets policy and budgets, and what a
fallback looks like in the trace.

## Options rejected
- **Route on the raw request:** keyword rules would read unredacted PII.
- **Fail the request when the routed model is denied:** punishes the client for a routing
  choice it didn't make.
- **Record a fallback as two steps:** breaks "one step per client call" (ADR-0004) and makes
  strict replay (ADR-0005) count an attempt the client never saw.
- **A YAML key named `on`:** YAML 1.1 parses a bare `on` as the boolean `true`.

## Decision
- Routing applies only when the client sends `routing.auto_model` (default
  `agentgate/auto`). Explicit aliases are never re-routed and never fall back.
- Conditions in one `when` are ANDed: `has_tools`, `prompt_tokens_gt`, `prompt_tokens_lt`,
  `keywords` (case-insensitive whole words, last user message), `route_header` (value of
  `X-AgentGate-Route`), and `any` (an OR of nested `when`s). An empty `when`, blank keyword,
  unknown key or unknown model fails startup with the YAML line.
- Routing runs on the **redacted** payload.
- Candidates are the first matching rule's target, then `routing.default`. Each candidate is
  admitted by policy, then budget. A denied candidate is skipped; if all are refused the step
  is recorded as `policy_denied` or `budget_exceeded` (budget wins when both occurred). A rate
  limit stops the loop, because it is per request, not per model.
- Fallback: at most one switch to `routing.fallback.to`, on `on_errors` (`timeout`,
  `upstream_error` = 5xx or 429, `connection_error`). Only before any byte reaches the client
  (non-stream call, or stream open). Never to the same alias, and only if policy and budget
  admit the fallback model. The failed attempt's reservation is settled at its prompt estimate.
- The step records `model_requested` (`agentgate/auto`), `model_alias` (what was called last),
  and `route_rule`, e.g. `hard-task-words; skipped strong policy; fallback to strong after timeout`.

## Consequences
- Routing decisions are explainable from one trace field.
- A fallback's cost appears on one step; the failed attempt's prompt estimate is charged to the
  budget but not stored as a separate step, so a restart forgets that small charge.
- The shipped config routes between two priced mock tiers so the demo works offline.
