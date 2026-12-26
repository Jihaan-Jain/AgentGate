# AgentGate

**A self-hosted, OpenAI-compatible gateway that makes AI agents safe, cheap and debuggable.**

Point an agent's `base_url` at AgentGate. Every call is redacted, checked against policy and
budget, routed to a cheap or a strong model, and recorded as a trace you can browse, diff and
replay. By default no data leaves the machine: only an offline mock provider and a local
Ollama are enabled.

## 60-second quickstart

**Docker** (gateway on `http://127.0.0.1:8080`, demo traces included):
```powershell
docker compose up -d --build                         # add --profile ollama for a local Ollama
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1   # or: make demo (Linux/macOS)
```

**Kubernetes:** `helm install agentgate deploy/helm/agentgate` gives one replica on SQLite.
Add `--set scaleOut.enabled=true` with a Postgres config for many replicas, rolling
updates and an HPA ([docs/SCALING.md](docs/SCALING.md)).

**Scale-out demo:** `docker compose -f docker-compose.scale.yml up --build` runs 3 replicas
on Postgres behind nginx.

**Local** (Python 3.12, gateway on `http://127.0.0.1:8000`):
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
agentgate seed      # optional: record demo traces
agentgate serve
```

Then send a request:
```powershell
$headers = @{ Authorization = "Bearer ag-demo-key-change-me"; "X-AgentGate-Run" = "my-run-1" }
$body = @{ model = "agentgate/auto"; messages = @(@{ role = "user"; content = "Hi, I am jane@example.com" }) } | ConvertTo-Json -Depth 5
(Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/chat/completions" -Headers $headers -ContentType "application/json" -Body $body).choices[0].message.content
```
Open `/ui/` on the same host and port and paste the admin key `ag-admin-demo-change-me`.
The dashboard shows requests, success rate, spend, latency and redactions over 24 hours,
7 days or 30 days; **Runs** lists every agent run with its timeline, replay and diff.
Both demo keys are public: the gateway logs a SECURITY WARNING until you replace them
(see [docs/DEPLOYING_AT_A_CUSTOMER.md](docs/DEPLOYING_AT_A_CUSTOMER.md)).

## Architecture

```mermaid
flowchart LR
    A[Agent / OpenAI SDK] -->|/v1/chat/completions<br/>gateway key| G
    subgraph G[AgentGate process]
        direction LR
        AU[Auth] --> R[Redact PII + secrets] --> RT[Route<br/>agentgate/auto] --> P[Policy] --> B[Budget + rpm]
        B --> PR[Provider call<br/>SSRF-guarded, 1 fallback]
        PR --> T[Trace recorder<br/>async queue]
        RP[Strict replay] -.->|recorded response| T
    end
    PR --> M[(mock)]
    PR --> O[(Ollama)]
    PR --> H[(Hosted API<br/>opt-in)]
    T --> DB[(SQLite WAL<br/>steps, runs)]
    U[Operator] -->|/ui, /admin<br/>admin key + IP allowlist| DB
    C[agentgate replay] -->|/admin/.../replay| RP
```
Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and the ADRs in [docs/adr/](docs/adr/).

## Features
- **Drop-in.** OpenAI chat completions, streaming and non-streaming, tools passed through.
- **Redaction.** Emails, phone numbers, cards (Luhn), IBANs, API keys and tokens become
  `[TYPE_n]` placeholders before anything is sent or stored. It fails closed.
- **Policy.** Allow and deny rules by key, team and model; deny overrides allow.
  Contradictions are rejected at startup.
- **Budgets.** A per-key sliding window on tokens and cost, plus requests per minute, with
  `Retry-After`. On Postgres they are exact across all replicas, and the gateway fails
  closed (503) if the database is unreachable.
- **Scale out.** SQLite for one node, or Postgres for any number of stateless replicas.
  Includes `/readyz`, Prometheus `/metrics`, graceful drain, trace retention, Helm HPA
  and PDB, and a k6 load test ([docs/SCALING.md](docs/SCALING.md)).
- **Routing.** `model: agentgate/auto` with first-match YAML rules: prompt length, keywords,
  tool use, and an `X-AgentGate-Route` header. Routing never picks a denied or over-budget
  model, and falls back once on timeout or provider error.
- **Traces.** One step per call, with tokens, cost, latency, TTFT, redaction counts, the chosen
  model and the routing rule. Runs and sessions are scoped per gateway key.
- **UI.** Run list, step timeline with cost and latency bars, and a run diff.
- **Replay.**
  - Strict: recorded responses served offline by request hash, with a clear `replay_miss`;
    usable in CI.
  - Rerun: live, optionally on another model, as a linked run you can diff.
  - Available through `agentgate replay`, the admin API, or request headers.
- **Prompt-injection tripwire.** Heuristic rules over user and tool messages flag (the default)
  or block well-known injection phrasings, with a UI badge. It is a signal, not a defence
  (ADR-0016).
- **Response secret scanning.** Keys, tokens and private keys in model output are flagged
  or redacted, before the client for non-stream replies and in the trace always (ADR-0017).
- **SSRF guard.** Every provider IP is checked and the connection pinned. Private networks
  are opt-in per CIDR.
- **Config, not code.** One YAML file; errors name the line and field.

## Benchmark
`python -m bench.run` compares always-strong with routed on 200 checkable prompts: cost,
p50/p95 latency and answer agreement. It runs on mock in CI and on real providers via
config. Methodology and results are in [docs/BENCHMARKS.md](docs/BENCHMARKS.md). The
committed numbers are **mock, not representative**; real-provider results go in their own
section.

## Security model
- Two separate secrets, both stored as SHA-256 in config:
  - gateway keys, for agents on `/v1`;
  - the admin key, for `/admin` and `/ui`, which are also limited to an IP allowlist
    (loopback by default).
- Prompts are redacted before they reach the provider, the trace DB or the logs. Logs carry
  an allow-list of fields only, never prompt text.
- Egress: hosted providers are disabled by default. Private, loopback, link-local and
  metadata addresses are blocked unless allow-listed. Redirects are refused.
- The UI renders with `textContent` only, under a strict CSP. API JSON is HTML-escaped.
- Threat model: [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md). To report a vulnerability, see
  [SECURITY.md](SECURITY.md).

## Known limitations
- **SQLite means one replica.** With the default backend, budgets live in memory and
  SQLite has one writer. For more replicas use `trace.backend: postgres`.
- **About 100 req/s per gateway core** with every feature on (measured; see
  [docs/SCALING.md](docs/SCALING.md)). Scale with workers and replicas.
- **Structured PII only.** Redaction is regex plus validators. Names, addresses and other
  free-text PII are not detected, and bare 10-digit phone numbers are missed.
- **Client-chosen run IDs.** `X-AgentGate-Run` is set by the client. Runs are scoped per
  gateway key, but within one key, reusing an ID merges calls into one run.
- **Pinned httpx.** The SSRF guard swaps a private httpx attribute, so httpx is pinned to
  `0.29.0` (ADR-0011). Upgrade it deliberately.
- **Stream replay is not byte-identical.** Strict replay re-chunks a recorded stream from the
  assembled response. Content, tool calls and usage match; chunk boundaries do not.
- **Heuristic injection detection.** Paraphrases, other languages and encodings get past
  it; security discussions trigger it. Keep tools least-privilege regardless.
- **Forward-only migrations.** A new version migrates the database on start. Rolling back
  the image needs a database backup taken before the upgrade.

## Roadmap
- Optional NER-based redaction for names and addresses.
- OpenTelemetry traces, and Prometheus multiprocess mode for `--workers > 1`.
- Real-provider benchmark numbers.

## Development
```powershell
pytest -q                   # coverage gate: 85%
ruff check src tests bench
mypy
```
See [CONTRIBUTING.md](CONTRIBUTING.md). Licensed under Apache-2.0 ([LICENSE](LICENSE)).
