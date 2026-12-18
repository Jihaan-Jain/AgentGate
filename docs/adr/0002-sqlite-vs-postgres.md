# ADR-0002: SQLite vs Postgres

- **Status:** Accepted
- **Date:** 2026-12-19

## Context
Every LLM call writes one step row plus its events. Reads come from the UI and the replay engine.
The install target is under 10 minutes with `docker compose up`, and nothing should leave the machine.
The expected load is one team: up to roughly 50 writes/s at peak.

## Options rejected
- **Postgres:** Better concurrent writes and scale-out. Rejected because it adds a
  second container, migrations tooling, credentials and backups to the install path,
  for load we don't have.
- **DuckDB:** Good for analytics but weak for many small concurrent writes.
- **JSONL files:** Trivial to write but no indexes, so the UI and replay lookups would get slow.

## Decision
SQLite in WAL mode, a single file on a mounted volume (`/data/agentgate.db`). One writer task
drains an `asyncio.Queue` in small batched transactions. Reads use separate
connections. Access goes through `trace/store.py` only, in plain SQL with no ORM.

## Consequences
- Zero extra services. A backup is a file copy (`sqlite3 .backup`).
- Single-node only, with one writer. That's fine at the target load. Above it, the store module is
  the single seam for a Postgres port (logged as future work, not built).
- Trace writes are async, so a write failure can't slow or break a response unless
  `trace.required: true` (see the failure modes in ARCHITECTURE).
