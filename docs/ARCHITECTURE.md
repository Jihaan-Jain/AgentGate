# AgentGate Architecture

A single FastAPI process sits between agents and LLM providers. Agents change only
their `base_url` and API key. Everything runs locally. The default provider is a
local mock or Ollama, so no data leaves the machine unless config enables a remote provider.

## 1. Components

```mermaid
flowchart LR
    A[Agent / SDK] -->|OpenAI API + gateway key| API[api.openai<br/>/v1/chat/completions]
    API --> AUTH[auth<br/>gateway keys]
    AUTH --> RED[redaction<br/>regex + validators]
    RED --> POL[policy<br/>allow/deny, caps]
    POL --> BUD[budgets<br/>pre-check]
    BUD --> RT[routing<br/>rules, first match]
    RT --> RP{replay mode?}
    RP -->|no| PRV[providers<br/>openai_compat, mock]
    RP -->|yes| CAS[replay<br/>cassette lookup]
    PRV --> UP[(Upstream LLM)]
    PRV --> STR[streaming<br/>tee + parse SSE]
    STR --> A
    STR --> REC[trace.recorder<br/>async queue]
    CAS --> A
    REC --> DB[(SQLite WAL or Postgres)]
    UI[ui: timeline + diff<br/>static HTML/JS] --> TAPI[api.traces]
    TAPI --> DB
    CFG[config.yaml] -.-> AUTH & RED & POL & BUD & RT & PRV
```

| Module | Responsibility |
|---|---|
| `config` | Load + validate YAML into pydantic models; refuse to start if invalid |
| `api/openai` | OpenAI-compatible endpoints: `POST /v1/chat/completions`, `GET /v1/models` |
| `api/traces` | Read-only JSON API under `/admin` (runs, steps, diff), admin key (ADR-0012) |
| `auth` | Map `Authorization: Bearer ag-…` to a gateway key + policy |
| `redaction` | Detect + mask PII/secrets in request messages |
| `policy` | Model allow-list, `max_tokens` cap, blocked patterns |
| `budgets` | Pre-call estimate check, post-call ledger update |
| `routing` | Resolve `agentgate/auto` or alias to a concrete provider model |
| `providers` | Upstream adapters behind one `Provider` protocol |
| `streaming` | Tee SSE to the client, assemble the response, time TTFT |
| `trace` | Migrations, async recorder, SQL store on SQLite or Postgres (ADR-0018) |
| `replay` / `diff` | Deterministic replay (ADR-0005); step-aligned run diff |
| `ui` | Static timeline + diff UI at `/ui`; CSP and client allowlist for `/ui` and `/admin` |
| `pricing` | Per-model USD/token table from YAML |

## 2. Request lifecycle

1. **Identify.** Read the session and run from the `X-AgentGate-Session` and `X-AgentGate-Run` headers. If they're absent, generate IDs and echo them back in the response headers.
2. **Auth.** Look up the gateway key by its SHA-256 and get its policy. Unknown key → 401.
3. **Redact.** Run the detectors over the message text. Masking is `mask` by default, e.g. `<EMAIL_1>`. Record each event without its value. A detector exception → 500 and no upstream call (fail closed).
4. **Policy.** Check the model allow-list, clamp `max_tokens` and apply blocked patterns. A violation → 403 `policy_violation`.
5. **Budget pre-check.** Estimate the cost as prompt tokens + `max_tokens` at the model's price. If that exceeds a run, session or key-day limit → 429 `budget_exceeded`, or a downgrade to cheap if the policy allows it.
6. **Route.** Take the first matching rule; otherwise use the default. Record the rule name on the step.
7. **Call.** Make one upstream call with per-provider connect/read timeouts. If replay mode is on, serve from the cassette instead.
8. **Stream.** Forward chunks as they arrive. Accumulate content, tool calls and usage, and time TTFT.
9. **Account.** Use provider-reported token usage if present, otherwise an estimate with `token_source=estimated`. Compute the cost and update the ledger.
10. **Record.** Enqueue the step to the recorder. The response never waits on SQLite (see failure modes).

## 3. Trace schema (same tables on SQLite and Postgres; Postgres adds shared-state tables, see ADR-0018)

```
sessions(id TEXT PK, gateway_key_id, label, created_at, metadata_json)
runs(id TEXT PK, session_id FK, started_at, ended_at, status,
     replay_of_run_id NULL FK, replay_mode NULL)        -- strict|rerun
steps(id TEXT PK, run_id FK, seq INT, started_at, ended_at,
      provider, model_requested, model_used, route_rule,
      request_json,          -- post-redaction, canonical
      request_hash,          -- sha256(canonical request), replay key
      response_json,         -- assembled; partial if stream broke
      stream BOOL, status,   -- ok|timeout|upstream_error|stream_error|
                             -- client_cancelled|budget_exceeded|policy_denied|
                             -- rate_limited|redaction_failed|internal_error
      http_status, error,
      prompt_tokens, completion_tokens, token_source,  -- provider|estimated
      cost_usd, ttft_ms, latency_ms,
      UNIQUE(run_id, seq))
redaction_events(id PK, step_id FK, direction,  -- request|response
                 detector, entity_type, count, placeholder)
policy_events(id PK, step_id FK, policy, action, reason)  -- block|clamp|downgrade
budget_ledger(scope, scope_id, period, tokens, cost_usd,
              PRIMARY KEY(scope, scope_id, period))
```

Secret values and raw pre-redaction text are never stored. Indexes are on
`steps(run_id, seq)`, `steps(request_hash)`, `runs(session_id)`.

## 4. Config: policy format (YAML)

> Superseded in Phase 2: policy rules (ADR-0010), per-key budgets (ADR-0008), egress
> allowlist (ADR-0011). The live reference is `config/agentgate.yaml`. The sketch below is
> kept for history.

```yaml
version: 1
gateway_keys:
  - id: demo-agent
    key_sha256: "9f86d0…"          # never the plaintext key
    policy: default
providers:
  mock:   { type: mock }
  local:  { type: openai_compat, base_url: "http://ollama:11434/v1" }
  openai: { type: openai_compat, base_url: "https://api.openai.com/v1",
            api_key_env: OPENAI_API_KEY, enabled: false }   # opt-in egress
models:
  cheap:  { provider: local,  model: "llama3.2:3b", usd_per_1k_in: 0, usd_per_1k_out: 0 }
  strong: { provider: openai, model: "gpt-4o", usd_per_1k_in: 0.0025, usd_per_1k_out: 0.01 }
policies:
  default:
    allow_models: [cheap, strong, "agentgate/auto"]
    max_tokens_cap: 4096
    block_patterns: ["(?i)ignore previous instructions"]
    redaction:
      mode: mask                    # mask | block | off
      detectors: [email, phone, credit_card, iban, aws_key, github_token,
                  openai_key, private_key, jwt, high_entropy]
      scan_responses: false         # stretch goal, ADR-0003
    budgets:
      per_run:     { usd: 0.50, tokens: 200000 }
      per_session: { usd: 5.00 }
      per_key_day: { usd: 20.00 }
    on_budget_exceeded: reject      # reject | downgrade
```

## 5. Routing rule format

The client sends `model: agentgate/auto`. Explicit aliases bypass routing.

```yaml
routing:
  default: cheap
  rules:                                  # first match wins
    - name: has-tools
      when: { has_tools: true }
      route: strong
    - name: long-context
      when: { prompt_tokens_gt: 6000 }
      route: strong
    - name: hard-task-keywords
      when: { last_user_matches: "(?i)\\b(prove|refactor|debug|plan)\\b" }
      route: strong
  fallback:                               # one escalation, never a loop
    on: [timeout, upstream_5xx, malformed_stream_before_first_token]
    to: strong
```

The `when` keys are `has_tools`, `prompt_tokens_gt`, `last_user_matches`,
`header_equals` and `any`/`all`. Unknown keys fail config validation.

## 6. Failure modes
Scale-out failure behaviour (Postgres down, overload, pod drain) is in docs/SCALING.md.

| Failure | Detection | Client sees | Trace status | Notes |
|---|---|---|---|---|
| Provider connect/read timeout | httpx timeout | 504 `upstream_timeout` (or fallback result) | `timeout` | Fallback once if routing allows |
| Provider 5xx / 429 | HTTP status | Pass-through status, OpenAI error shape | `upstream_error` | Fallback only on 5xx |
| Malformed SSE chunk | JSON parse fails | SSE `error` event, stream closed | `stream_error` | Partial content kept |
| Stream stalls mid-way | Idle read timeout | SSE `error` event | `timeout` | Usage estimated from partial content |
| Client disconnects | `CancelledError` | n/a | `client_cancelled` | Upstream cancelled, tokens so far billed |
| Budget hit pre-call | Estimate > remaining | 429 `budget_exceeded` | `budget_exceeded` | No upstream call |
| Budget overrun post-call | Actual > estimate | Response served | `ok` + policy_event | Next call blocked |
| Redaction error | Exception | 500 `redaction_failed` | `redaction_failed` | Fail closed: no upstream call |
| SQLite busy/full | Recorder error | Unaffected | Dropped and counted | `trace.required: true` → fail closed |
| Replay miss (strict) | Hash not in cassette | 409 `replay_miss` | `replay_miss` | Shows the divergence point |
| Invalid config | pydantic validation | Process won't start | n/a | Error names the YAML path |
