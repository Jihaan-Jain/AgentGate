# ADR-0017: Response-side secret scanning

- **Status:** Accepted (extends ADR-0003 and ADR-0009, which redact requests only)
- **Date:** 2026-12-23

## Context
Responses are stored as returned (needed for replay and debugging). A model can still emit
secrets:
- regurgitated from training data;
- echoed from tool results;
- leaked from context that redaction did not cover.

Those secrets would then sit in the trace DB and reach the agent. Operators asked to at
least see when that happens, and optionally to stop it.

## Options rejected
- **Run the full request detector set on responses:** emails, phone numbers and IBANs are
  legitimate in many answers (support replies, forms). Flagging them would bury real
  findings.
- **Redact streams in flight:** chunks are forwarded byte-exactly as they arrive
  (ADR-0004). Redacting them would mean buffering the whole stream, which kills TTFT, or
  matching across chunk boundaries with a sliding window, which is complex and fragile.
- **Scan every field of the response:** ids and metadata produce false positives; secrets
  that matter are in what the assistant says.

## Decision
- `response_scan.mode`: `off`, `flag` (default) or `redact`. `response_scan.detectors`
  defaults to the secret detectors only: `private_key`, `jwt`, `aws_access_key`,
  `aws_secret_key`, `api_key`, `secret_assignment`. Unknown names fail startup with the
  YAML line.
- Only `choices` of successful responses are scanned: message content and tool-call
  arguments, assembled for streams. Upstream error bodies are not.
- Findings reuse `redaction_events` with `direction = 'response'`. They store path, type,
  count and spans, never values. No schema change.
  - They appear as `response_secrets` on each step and as an "output TYPE xN" badge in the
    UI.
  - They are logged as `response.secret_detected`.
- `redact`:
  - Non-stream responses are redacted before the client receives them, and in the trace.
  - Streams are redacted **in the trace only**: the client already received the chunks.

## Consequences
- The trace DB no longer keeps secrets the model printed, in `redact` mode.
- `flag` mode leaves the response untouched (byte-for-byte replay still works) but makes
  leaks visible.
- Limits: the same as regex redaction. Unknown secret formats, secrets split oddly across
  tool-call argument fragments, and encoded secrets are missed. Streams in `redact` mode
  still leak to the client; agents that need that guarantee should not stream.
