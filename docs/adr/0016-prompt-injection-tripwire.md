# ADR-0016: Prompt-injection detection as a heuristic tripwire

- **Status:** Accepted
- **Date:** 2026-12-23

## Context
Agents feed untrusted text (web pages, emails, tool results) back into the model. Operators
want to see when that text tries to take over the agent, and sometimes to stop it. The
gateway sees every message, so it is a natural place for a check, but it cannot see the
agent's intent or its tools' permissions.

## Options rejected
- **A classifier model on every call:** extra cost and latency, plus a second model whose
  data handling must be reviewed. It also contradicts "no data leaves the machine by default".
- **Block by default:** false positives on legitimate security discussions would break
  agents silently.
- **Scanning system messages:** they come from the application itself; flagging them is
  noise.

## Decision
- `injection.mode`: `off`, `flag` (default) or `block`.
- Five regex rules run over the redacted text of every non-system, non-developer message
  (user turns, tool and function results, text parts):
  - `ignore_instructions`;
  - `reveal_system_prompt`;
  - `role_override`;
  - `fake_role_tag` (chat-template tokens, `[INST]`, `### System:`);
  - `new_instructions`.
- Findings are `(path, rule)` only, never the matched text. They are stored in the
  `injection_findings` table, logged as `injection.detected`, returned as `injection` on
  each step, and shown in the UI as an "injection?" badge.
- `block` refuses the request before routing and any provider call, with
  400 `prompt_injection_detected`. The step is recorded as `injection_blocked` (unbilled).
- The table is additive: schema v3 upgrades a v2 DB in place (the first migration).

## Honest limits
- **Trivially bypassed.** Paraphrase, another language, typos, encodings (base64,
  homoglyphs), or instructions split across messages get through. A clean scan proves
  nothing.
- **False positives.** Security research, prompt-engineering discussions and quoted attacks
  are flagged. That is why the default is `flag`.
- **Request-side only.** Instructions that arrive in a model's own output, or through channels
  the gateway never sees (the agent's local files, tool side effects), are not scanned.
- **No substitute** for least-privilege tools, human confirmation of risky actions, and
  keeping secrets out of prompts.

## Consequences
- Operators get a cheap, explainable signal in traces, with no extra model calls.
- Rules are code, not config, so changing them needs a release. Making them configurable
  is deferred until there is demand.
