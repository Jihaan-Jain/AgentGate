# ADR-0015: Replay implementation details

- **Status:** Accepted (refines ADR-0005)
- **Date:** 2026-12-23

## Context
ADR-0005 defines cassette replay driven by the agent (`X-AgentGate-Replay` header). Phase 4.3
also asks for `agentgate replay <run_id> --mode strict|rerun [--model X]` and an admin
endpoint, so operators can replay a run without re-running the agent.

## Options rejected
- **CLI opens the SQLite file and calls providers itself:** a second writer process, a
  second budget ledger and a second set of provider credentials.
- **CLI takes a gateway key:** only key hashes are stored, so the CLI could not act for the
  key that owns the run.
- **Byte-exact stream replay:** only the assembled response is stored; storing raw chunks
  doubles trace size for little value.

## Decision
- **Hash.** On every step after redaction: SHA-256 of canonical JSON (sorted keys,
  `user` and `stream_options` dropped, `model` = the name the client sent, e.g.
  `agentgate/auto`). Hashing before routing keeps strict replay stable when routing changes.
- **Header mode (agent-driven).** `X-AgentGate-Replay: <run>` plus optional
  `X-AgentGate-Replay-Mode: strict|rerun` (default strict) and, for rerun only,
  `X-AgentGate-Replay-Model: <alias>`. The source run must belong to the same gateway key.
  - strict: lookup by (hash, occurrence) in the source run. A hit returns the recorded
    status and body (errors such as `policy_denied` included; streams are re-chunked from the
    assembled response). It is recorded with `provider = "replay"` and zero tokens and cost.
    No policy, budget or provider is involved.
  - Miss: 409 `replay_miss` with `seq`, `occurrence`, `actual_hash` and the source's
    `expected_hash` at that seq. Recorded as status `replay_miss` (unbilled), so the run
    shows as an error.
  - rerun: the normal pipeline (routing, policy, budgets, provider), linked to the source.
- **Admin endpoint.** `POST /admin/runs/{key}/{run}/replay {"mode", "model"}` re-sends each
  stored (already redacted) request in seq order through the same in-process handler, as a
  new run `replay-<16 hex>` under the source key and session. The response lists steps whose
  status or output changed and sets `identical`. Steps with no stored request
  (`redaction_failed`) are listed in `skipped`.
- **CLI.** `agentgate replay` is a thin client of that endpoint. It takes the admin key from
  `AGENTGATE_ADMIN_KEY`, never a flag. Exit 0 when done (strict: identical), 1 when a strict
  replay differs, 2 on errors. That makes it CI-usable.
- Links: `runs.replay_of_run_id` and `runs.replay_mode`. The UI shows "strict replay of X"
  with a diff link.

## Consequences
- Strict replay is offline, free and deterministic; mismatches name the exact step.
- The admin endpoint can spend money in rerun mode: it is behind the admin key and client
  allowlist, and the rerun steps count against the source key's budget.
- Occurrence counters are in memory: restarting the gateway mid-replay restarts counting.
- The `X-AgentGate-Route` header is not stored, so a rerun of a header-routed step routes by
  its other rules. Strict replay is unaffected.
