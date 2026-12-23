# ADR-0013: Runs and sessions are scoped by gateway key

- **Status:** Accepted (supersedes the run-sharing consequence in ADR-0012)
- **Date:** 2026-12-22

## Context
Run and session IDs come from client headers (`X-AgentGate-Run`, `X-AgentGate-Session`).
With a global `runs.id` primary key, two agents (two gateway keys) reusing an ID such as
`run-1` landed in the same run: interleaved `seq`, mixed steps in the timeline, and one
agent's prompts visible under the other's run.

## Options rejected
- **Gateway-generated run IDs only:** breaks agents that group calls by their own IDs.
- **Prefix the stored ID with the key (`key:run`):** leaks into every API shape and makes
  filtering by key a string operation.
- **Reject a run ID already used by another key:** lets one key block another, and reveals
  which run IDs exist.

## Decision
- `sessions` and `runs` have the primary key `(gateway_key_id, id)`; `steps` are unique on
  `(gateway_key_id, run_id, seq)`. The sequencer numbers steps per `(key, run)`.
- Admin API addresses runs by both parts: `/admin/runs/{key_id}/{run_id}` and
  `/admin/runs/{key_id}/{run_id}/diff/{other_key_id}/{other_run_id}`. The list cursor is
  `(started_at, key_id, run_id)`. The UI links by key and run.
- Replays stay under the original run's key (`replay_of_run_id` refers to the same key).
- The DB carries `PRAGMA user_version` (now 2). Opening a DB with another version fails with
  a message saying to move or delete it, instead of an SQL error mid-request.

## Consequences
- Two keys can no longer see or pollute each other's runs, whatever IDs clients pick.
- Admin URLs are longer, and the old `/admin/runs/{run_id}` shape is gone (no external users yet).
- Still no migrations: a schema change means moving the old DB aside.
