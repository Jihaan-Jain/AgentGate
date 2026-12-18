# Progress

## Done
- Phase 0: architecture. ARCHITECTURE.md, ADR-0001 to 0006, THREAT_MODEL.md, repo
  skeleton (docstring-only modules, pyproject.toml, Dockerfile stub, tests/).

## Next
- **Phase 1: proxy, providers, trace capture.** `/v1/chat/completions` (stream and non-stream),
  openai_compat and mock providers, SSE tee, SQLite recorder. Chaos tests for timeouts and malformed streams.
- **Phase 2: redaction, policy, budgets.** Regex detectors with validators, policy checks,
  budget pre-check and ledger. Budget-hit tests.
- **Phase 3: trace store API, timeline UI, run diff.**
- **Phase 4: routing, replay, cost benchmark.**
- **Phase 5: docker compose, docs, demo.** Compose file, demo data, ops docs, install under 10 minutes.

## Decisions
- ADR-0001: Python 3.12, FastAPI, httpx, pydantic v2, stdlib sqlite3.
- ADR-0002: SQLite in WAL mode, single async writer. No Postgres in v1.
- ADR-0003: Regex plus validators. No NER. Requests only; response scanning is a stretch goal.
- ADR-0004: Tee streaming, one step record per call, written in `finally`.
- ADR-0005: Cassette replay keyed by canonical request hash; `strict` and `rerun` modes.
- ADR-0006: First-match YAML rules; single escalation fallback.
- Defaults that keep data local: mock/Ollama providers, remote providers off, UI bound to localhost.
- UI is static HTML/JS served by FastAPI. No Node build step.
