# ADR-0003: Redaction approach

- **Status:** Accepted
- **Date:** 2026-12-19

## Context
Prompts can carry PII (emails, phones, card numbers, IBANs) and secrets (cloud keys,
tokens, private keys). They must be masked before leaving the gateway and must never be
stored. Redaction sits on the hot path for every request, including streaming ones.

## Options rejected
- **NER models (spaCy or Presidio with transformers):** Catch names and addresses, but they add hundreds of MB,
  10–100 ms per call and a non-deterministic model version. That would break
  deterministic replay (ADR-0005) and slow down the install.
- **LLM-based redaction:** Sends the sensitive data to another model, which defeats the purpose.
- **Full response scanning in v1:** Scanning a stream needs buffering across chunk
  boundaries, which either delays tokens or misses split matches. The value is low for v1
  because the threat model is mainly data going *to* the provider.

## Decision
- Compiled regex detectors plus validators to cut false positives: Luhn for cards,
  mod-97 for IBAN, known prefixes for keys (`AKIA`, `ghp_`, `sk-`, `xox`), PEM headers,
  JWT shape, and a Shannon-entropy check on long tokens (threshold configurable).
- Modes per policy: `mask` (typed placeholders such as `<EMAIL_1>`, numbered per request),
  `block` (403) and `off`.
- The redaction event stores the detector, entity type, count and placeholder, never the value.
- **Responses are not scanned in v1.** `scan_responses: true` is reserved for a Phase 2+
  stretch: non-streaming responses only at first, then streaming with a sliding window
  that holds back at most N chars.
- The detector set is a list of functions, so an optional NER detector can be added later
  without changing the engine.

## Consequences
- Fast (well under 1 ms per typical request) and deterministic. Behaviour is fully testable with fixtures.
- It misses free-text PII such as names and addresses. This is documented as a known gap in THREAT_MODEL.
- Placeholders change what the model sees. Answers that refer to masked values come back with
  the placeholders, and v1 doesn't restore them.
