# ADR-0006: Routing heuristic

- **Status:** Accepted
- **Date:** 2026-12-19

## Context
Most agent calls are simple (summarise, extract, format) and can go to a cheap model.
Some calls need a strong one (tool planning, long context, hard reasoning). Routing must
be predictable, explainable in the trace, and configurable without code.

## Options rejected
- **Learned classifier router:** Needs labelled data we don't have, adds a model
  dependency, and gives decisions that are hard to explain.
- **LLM-as-router (ask a small model first):** Adds latency and cost to every call and is
  non-deterministic.
- **Cascade (try cheap, judge quality, retry strong):** Doubles latency on hard calls, and
  judging quality is itself an unsolved problem.

## Decision
Declarative YAML rules evaluated **first match wins** against cheap features of the
request: `has_tools`, `prompt_tokens_gt` (estimated), `last_user_matches` (regex) and
`header_equals`, combined with `any`/`all`. If nothing matches → `default`. Routing applies only
when the client asks for `agentgate/auto`, and explicit aliases bypass it. **Fallback:**
on timeout, upstream 5xx or a stream failure before the first token, escalate once to the
configured target. Escalation is never chained. Each step records `route_rule` and any fallback.

## Consequences
- Every routing decision is explainable from the trace ("rule `has-tools` → strong").
- The heuristics are crude. Keyword rules mis-route some calls. The Phase 4 cost benchmark
  measures the cost saved against quality on a fixed task set to tune the defaults.
- The rule engine stays simple enough to add a classifier-based condition later if data
  justifies it.
