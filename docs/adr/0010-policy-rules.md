# ADR-0010: Policy as allow/deny rules with deny-overrides

- **Status:** Accepted (amends ARCHITECTURE §4)
- **Date:** 2026-12-19

## Context
ARCHITECTURE sketched named policies attached to keys (`allow_models`, `max_tokens_cap`,
`block_patterns`). Phase 2 scope is allow/deny by key, team and model. Contradictory rules must
be detectable, and errors must name the YAML line.

## Options rejected
- **First-match-wins ordering:** Rule order silently changes outcomes. Easy to break by
  appending a rule.
- **Named policy bundles per key:** More concepts than needed for allow/deny.

## Decision
- `policy.default: allow|deny` plus `policy.rules[]`, each with `effect` and optional `keys`,
  `teams` and `models` selectors. An unset selector matches anything. Keys get an optional `team`.
- **Deny overrides allow**, independent of order. If no rule matches, the default applies.
- Startup validation rejects unknown keys, teams, models and detectors, and two rules with
  identical selectors but opposite effects. Every error names the YAML line and field path
  (e.g. `line 10, policy.rules[1]: contradicts rule 'a'`).
- Denied requests → 403 `policy_denied`, recorded as a step (redacted, zero tokens).

## Consequences
- Rule outcomes are order-independent and explainable by rule name.
- `max_tokens_cap` and `block_patterns` are deferred.
- Overlapping (not identical) allow/deny rules are legal. Deny wins.
