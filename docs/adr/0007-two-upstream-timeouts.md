# ADR-0007: Two upstream timeouts instead of three

- **Status:** Accepted (amends ADR-0004)
- **Date:** 2026-12-19

## Context
ADR-0004 specified three per-provider timeouts: connect, first-token and idle-between-chunks.
httpx exposes connect and read timeouts. Its read timeout already bounds the wait for the
first response bytes *and* each gap between chunks.

## Options rejected
- **A separate first-token timer** (`asyncio.timeout` around the first chunk): it adds a second
  timing mechanism and a config knob, and it would differ from the read timeout only for
  providers that send headers long before the first token. That's rare for OpenAI-compatible servers.

## Decision
Each provider has `connect_timeout` (default 5 s) and `read_timeout` (default 120 s, long enough
for a cold Ollama model load). Both map to `httpx.Timeout`. A timeout before the response → 504
`upstream_timeout`. A timeout mid-stream → an SSE error event, with the step recorded as `timeout`.

## Consequences
- One less config key and code path.
- A long `read_timeout` also tolerates long stalls mid-stream. If that becomes a problem,
  add an `idle_timeout` then.
