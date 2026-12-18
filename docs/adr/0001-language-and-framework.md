# ADR-0001: Language and framework

- **Status:** Accepted
- **Date:** 2026-12-19

## Context
AgentGate is I/O-bound. It proxies long-lived streaming HTTP calls and adds a few
milliseconds of CPU work for redaction and routing. It has to be easy for the people
running it to read, patch and extend, and it has to ship as one container.

## Options rejected
- **Go:** Better raw throughput and a single binary. Rejected because most target users
  (AI/agent teams) read Python, and the redaction and eval ecosystem is Python-first.
- **Node/TypeScript:** Good streaming support, but it would split the stack, and the
  test and coverage tooling is weaker for this team.
- **Flask/Django:** Synchronous by default, which is a poor fit for many concurrent SSE streams.
- **LiteLLM as the core:** Large surface and many transitive dependencies. Wrapping it would make
  redaction, trace and replay semantics harder to control and test.

## Decision
Python 3.12, FastAPI on uvicorn, `httpx.AsyncClient` for upstream calls, pydantic v2
for config and wire models, stdlib `sqlite3` for storage, and `pyyaml` for config. Typing is
checked with mypy (strict on `src/`). Linting uses ruff. Tests use pytest, pytest-asyncio
and respx.

## Consequences
- One async event loop handles thousands of idle streams. CPU-heavy work must stay small
  (regex only, see ADR-0003).
- The dependency set is small and auditable.
- Throughput is lower than Go. That's acceptable for a self-hosted, single-team gateway, and
  a cost benchmark in Phase 4 will check it.
