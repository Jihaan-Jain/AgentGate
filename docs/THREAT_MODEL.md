# AgentGate Threat Model (STRIDE-lite)

## Scope and trust boundaries
- **Assets:** prompt and response content, PII and secrets inside prompts, provider API keys,
  gateway keys, the trace DB, and budget integrity.
- **Boundaries:**
  1. Agent → gateway: untrusted input.
  2. Gateway → upstream provider: data egress.
  3. Trace DB → UI: stored content rendered in a browser.
  4. Operator → YAML config and env: trusted.
- **Out of scope for v1:** multi-tenant isolation, host compromise, and DoS beyond budgets and timeouts.

## Threats and mitigations

| # | Threat | STRIDE | Mitigation | Residual risk |
|---|---|---|---|---|
| T1 | PII/secrets in prompts sent to a remote provider | I | Request redaction before any upstream call; fail closed on detector error; remote providers `enabled: false` by default | Regex misses free-text PII (names, addresses). See ADR-0003 |
| T2 | PII leaks into traces or logs | I | Only post-redaction text is stored; redaction events store no values; app logs carry IDs, not bodies | Responses aren't scanned in v1, so a model can echo sensitive data it inferred |
| T3 | Prompt injection exfiltrates data via the response | I/T | Heuristic injection tripwire on request messages, flag or block (ADR-0016); response secret scanning (ADR-0017) | Paraphrased or encoded injections pass; mostly an agent-side concern |
| T4 | Provider API key disclosure | I | Keys come only from env (`api_key_env`), never YAML or DB; excluded from traces, errors and `/v1/models`; header redacted in debug logs | A host or container compromise exposes env |
| T5 | Gateway key theft or guessing | S | Keys are ≥32 random bytes (`ag-` prefix) stored as SHA-256 and compared in constant time; key ID logged per step | No rotation UI in v1 (edit YAML and reload) |
| T6 | SSRF via provider URL | T/E | `base_url` only from operator config, with no per-request override; every resolved IP is checked at connect time and the connection is pinned to it; private, loopback, link-local and metadata IPs are blocked unless in the `network.allow_private` CIDR list; redirects are never followed (ADR-0011) | A malicious operator config is trusted by design |
| T7 | Log/trace poisoning: stored XSS in the UI | T | UI renders content as text only (`textContent`, no `innerHTML`); strict CSP; trace API serves JSON with `nosniff` | None known |
| T8 | Log poisoning: forged entries / injection | T/R | Structured JSON logs (no string-built log lines); CR/LF in user-supplied headers escaped; session and run IDs validated (`[A-Za-z0-9_-]{1,64}`) | SQLite file is writable by whoever can reach the volume |
| T9 | Budget bypass (rotating session IDs) | E/D | Budgets enforced per gateway key per day as well as per run and session | Shared keys share a budget |
| T10 | Replay used to fetch another key's responses | I | Replay only allowed for runs owned by the same gateway key | n/a |
| T11 | Trace UI exposed on the network | I | Separate, required admin key for `/admin`; app-level client CIDR allowlist (loopback by default) on `/admin` and `/ui`, whatever the bind address (ADR-0012) | Operator opt-in exposure |
| T12 | Shared-state database unreachable or overloaded, used to bypass budgets | E/D | Fail closed: 503 `state_unavailable`, never serve without a budget check; `/readyz` drains the pod (ADR-0018) | An outage of Postgres is an outage of the gateway, by design |
| T13 | Database credentials disclosure | I | DSN only from env/Secret (`trace.dsn_env`), never YAML, logs or errors; `sslmode=require` recommended | Anyone with the DSN reads all traces: grant it to the gateway only |
| T14 | Metrics leak content or allow fingerprinting | I | `/metrics` labels are bounded (key id, model alias, status, entity type, rule); no prompt text; can be disabled (`server.metrics: false`) | Key ids and model names are visible to whoever can scrape: keep it cluster-internal |
| T15 | Memory exhaustion with huge bodies | D | `server.max_body_bytes` (4 MiB default) refused while reading, before parsing | Many concurrent large-but-allowed bodies still cost memory: also limit at the ingress |

## Security tests (SDET)
Each mitigation above gets a test. Examples: a key never appears in a trace or error body,
`base_url` pointing at a metadata IP fails config load, an XSS payload is stored and rendered
inert, and a detector exception produces no upstream call.
