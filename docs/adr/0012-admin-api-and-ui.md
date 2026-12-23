# ADR-0012: Admin trace API and UI access

- **Status:** Accepted (amends THREAT_MODEL T11 and ARCHITECTURE `api/traces`)
- **Date:** 2026-12-19

## Context
T11 planned an *optional* admin token for `/ui` and `/api/traces` and relied on binding to
`127.0.0.1`. But the shipped Dockerfile has to bind `0.0.0.0` to be reachable through a port
mapping, so the bind address is not a reliable control. And traces hold every
post-redaction prompt, so read access to them is as sensitive as the gateway itself.

## Options rejected
- **Reuse gateway keys for reads:** any agent could read every other agent's traces.
- **Rely only on the bind address:** see above; it doesn't hold in containers.
- **Session cookies and a login page:** adds CSRF handling and server-side state for one operator.

## Decision
- The API lives under `/admin` (`/admin/runs`, `/admin/runs/{id}`, `/admin/runs/{id}/diff/{other}`).
  It is read-only JSON.
- It needs a **separate admin key** (`admin.key_sha256`, as `Authorization: Bearer`). Config
  validation rejects an admin key equal to a gateway key. Without a key the API returns 503.
  The UI keeps the key in `sessionStorage` and sends it as a header, so there is no cookie and
  no CSRF.
- **App-level client allowlist:** `admin.allow_clients` (CIDRs, default loopback only) applies to
  `/admin` and `/ui` whatever the bind address. Others → 403. The UI's static files (no data)
  are served without the key but behind this allowlist.
- **Rendering untrusted content (T7):** the UI uses text nodes only. Responses on `/admin` and
  `/ui` carry a strict CSP (`default-src 'none'; script-src 'self'; style-src 'self'; ...`, no
  inline script or style), `nosniff`, `X-Frame-Options: DENY` and `no-store`. Admin JSON is
  HTML-safe: `<`, `>` and `&` go out as `\u003c` and so on.
- A pure ASGI middleware adds the headers and enforces the allowlist, so `/v1` streaming and
  cancellation never go through `BaseHTTPMiddleware`.
- **Run status** is derived: `ok` if every step is `ok`, otherwise `error`. The list uses keyset
  pagination on `(started_at, id)`, newest first, with an opaque base64 cursor.

## Consequences
- In Docker (Phase 5), the compose network's gateway IP has to be added to `allow_clients`, or
  the port published on `127.0.0.1` only and the range allowlisted.
- The demo admin key logs a SECURITY WARNING, like the demo gateway key.
- Runs are keyed by client-chosen run IDs, so two keys reusing one run ID share a run. The run's
  key is reported as the smallest key ID seen.
