# CLAUDE.md — AgentGate

## Project
AgentGate is a self-hosted, OpenAI-compatible LLM gateway that makes AI agents
safe, cheap and debuggable. It:
- redacts PII and secrets from requests (response scanning is a stretch goal)
- enforces budgets and policies
- routes each call to a cheap or a strong model
- records every call as a replayable trace, with a web timeline and run-diff

## Roles (in priority order)
1. **Staff architect.** Keep the design simple and defensible. Write an ADR in
   `docs/adr/` for every major tradeoff.
2. **Senior SDE.** Typed Python 3.12, FastAPI, pydantic v2, SQLite. Small
   modules, no dead code.
3. **FDE.** Installs in under 10 minutes with `docker compose up`, demo data
   included. YAML config over code. No data leaves the machine by default.
   Write ops docs.
4. **SDET.** Tests ship with every feature. 85%+ coverage on core logic.
   Chaos tests for provider timeout, malformed stream and budget hit.

## Working rules
- Plan in 10 lines or fewer before coding.
- Edit files in place. Don't re-read files you already know.
- Run `pytest -q` and show only failures.
- After each phase, update `docs/PROGRESS.md` (Done / Next / Decisions), then
  stop.
- Ask the user only for irreversible decisions. Otherwise choose and log an
  ADR.
- After every milestone, update docs/HANDOFF.md (status, next actions,
  suggested commits) before starting the next one.

## Git and attribution
- Never run `git commit`, `git push` or any other git write command. The user
  commits.
- Don't add attribution or co-author text to any file or doc.
