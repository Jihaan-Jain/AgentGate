# ADR-0005: Deterministic replay

- **Status:** Accepted
- **Date:** 2026-12-19

## Context
Debugging an agent means re-running it exactly and then varying one thing, such as the model,
prompt or policy, to compare outcomes. LLM output isn't deterministic even at temperature 0.

## Options rejected
- **Seed + temperature 0 against the live provider:** Not guaranteed by providers, and it costs money.
- **Replay the client's script inside the gateway:** The gateway doesn't own agent code.
- **Fuzzy matching of requests:** Hides divergence, which is exactly what we want to see.

## Decision
The recorded run acts as a **cassette**. The agent re-runs normally with the header
`X-AgentGate-Replay: <run_id>` and a mode:
- **`strict`:** Each request is canonicalised (sorted keys; volatile fields like `user`
  and `stream_options` dropped; post-redaction) and hashed with SHA-256. Lookup is
  `(request_hash, occurrence_index)` within the source run. A hit returns the recorded
  response, re-streamed in the original chunk shape when the request streams. A miss →
  409 `replay_miss` with the expected and actual hash plus the step seq where they diverged. No upstream call.
- **`rerun`:** Requests go live, optionally with a model override
  (`X-AgentGate-Replay-Model`). The new run links to the source via `replay_of_run_id`
  for diffing.
- **Diff:** Align steps by `seq` and show request hash match, response text diff, tokens,
  cost and latency deltas.

## Consequences
- Strict replay is free, offline and deterministic, so it suits CI regression tests for agents.
- Any change in agent-side prompt construction shows up as an immediate `replay_miss`. That's intended.
- Because recorded requests are post-redaction, replay never needs the original secrets.
- Seq alignment is weak when runs branch. Smarter alignment is deferred.
