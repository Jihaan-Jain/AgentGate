# Progress

## Done
- **Phase 0: architecture.** ARCHITECTURE.md, ADR-0001 to 0006, THREAT_MODEL.md, repo skeleton.
- **Phase 1: proxy, providers, trace capture.**
  - `POST /v1/chat/completions` (stream and non-stream) and `GET /healthz`.
  - Providers behind the `Provider`/`ByteStream` protocol: `mock` (deterministic, no echo) and
    `openai_compat` (OpenAI, Ollama, vLLM). Configured in `config/agentgate.yaml`.
  - SSE tee: complete lines are forwarded byte-for-byte, and parsing stops at a malformed chunk
    with an SSE error event.
  - Trace: one `Step` per call, recorded in `finally` via a non-blocking queue. A single writer
    does batched SQLite WAL writes. Tokens come from provider usage, or are a chars/4 estimate
    flagged `estimated`. Cost uses the per-model price.
  - Hashed gateway keys (constant-time compare). Session and run ID headers are validated and echoed.
  - JSON logs with an allow-list of fields (no content, no keys).
  - Tests: 71 passing, 97.6% coverage (gate 85%), mypy strict and ruff clean.
    Chaos tests cover provider timeout (pre-response and mid-stream), connection refused,
    mid-stream disconnect, stream without `[DONE]`, malformed SSE and client abort.

## Next
- **Phase 2: redaction, policy, budgets.** Until this lands, prompts are stored **unredacted**
  in the local trace DB.
  - Also: the SSRF checks for `base_url` from THREAT_MODEL T6.
- **Phase 3: trace store API, timeline UI, run diff.**
- **Phase 4: routing, replay, cost benchmark.** Fill in `request_hash`.
- **Phase 5: docker compose, docs, demo.** Ship the config in the image and the compose file.

## Decisions
- ADR-0001: Python 3.12, FastAPI, httpx, pydantic v2, stdlib sqlite3.
- ADR-0002: SQLite in WAL mode, single async writer. No Postgres in v1.
- ADR-0003: Regex plus validators. No NER. Requests only; response scanning is a stretch goal.
- ADR-0004: Tee streaming, one step record per call, written in `finally`.
- ADR-0005: Cassette replay keyed by canonical request hash; `strict` and `rerun` modes.
- ADR-0006: First-match YAML rules; single escalation fallback.
- ADR-0007: Two timeouts (connect and read), not three. Amends ADR-0004.
- Defaults that keep data local: mock/Ollama providers, remote providers off, UI bound to localhost.
- UI is static HTML/JS served by FastAPI. No Node build step.
- Phase 1 details:
  - `stream_options.include_usage` is added only when the client didn't send `stream_options`.
  - Requests rejected before reaching a provider (401, 400, 404) are logged, not recorded as steps.
  - Step `seq` follows the order calls finish within a run.
  - An unknown or disabled model returns 404 `model_not_found`, as OpenAI does.
