# ADR-0009: Redaction scope, placeholders and detector set

- **Status:** Accepted (amends ADR-0003)
- **Date:** 2026-12-19

## Context
ADR-0003 specified `<EMAIL_1>` placeholders, message text only, a standalone high-entropy
detector and `mask | block | off` modes. Implementation showed where these needed to change.

## Options rejected
- **Standalone high-entropy detector:** Redacts commit SHAs, UUIDs and hashes, which are common in
  agent prompts and useful for debugging.
- **Redacting `messages[].content` only:** Misses tool-call arguments, `user`, tool definitions
  and multimodal text parts.
- **Bare 10-digit numbers as phones:** Indistinguishable from order IDs and invoice numbers.

## Decision
- Placeholders are `[EMAIL_1]`, numbered per entity type in order of first appearance; the same
  value gets the same placeholder within a request. A growing chat history therefore keeps
  earlier placeholders stable.
- Every string in the request is scanned except the top-level `model`.
- Entropy is used only as a validator for the `secret_assignment` detector
  (`api_key=…`, `token: …`, `password=…`).
- Phones need a `+` country code or separators and 10–15 digits. Cards need a known issuer
  prefix and a valid Luhn check. IBANs need mod-97.
- Modes are `enabled: true|false` only. `block` is deferred.
- Each event stores path, entity type, count and spans in the original string, never the value.
- A redactor exception fails closed: 500 `redaction_failed`, no upstream call and no trace
  record (nothing safe to store).

## Consequences
- Fewer false positives on IDs, hashes, versions and timestamps (covered by table tests).
- Phones written as bare digit runs and free-text names or addresses are missed. These are documented gaps.
- Placeholders aren't stable across separate requests that mention values in a different order.
