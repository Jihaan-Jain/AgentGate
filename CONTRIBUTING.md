# Contributing

Thanks for helping. AgentGate stays small on purpose: read `docs/ARCHITECTURE.md` and the
ADRs before proposing a large change.

## Setup
```powershell
python -m venv .venv            # Python 3.12
.\.venv\Scripts\Activate.ps1    # Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
```

## Before you open a pull request
```powershell
pytest -q                       # includes the 85% coverage gate on src/agentgate
ruff check src tests bench
mypy                            # strict
docker build -t agentgate:dev . # if you touched packaging or the Dockerfile
```
CI runs the same commands.

## Rules of the codebase
- **Small, typed modules.** Python 3.12, pydantic v2, mypy strict. No dead code, no
  speculative abstractions.
- **Every feature ships with tests**, including failure paths: provider timeouts, malformed
  streams, budget hits. Never lower the coverage gate.
- **Config over code.** New behaviour is switched and tuned in YAML. Validation errors must
  name the YAML line and field.
- **Privacy by default.**
  - Never log or store unredacted prompt text.
  - New log fields must be added to the allow-list in `logs.py` deliberately.
  - No new egress unless the config opts in.
- **Write an ADR** (`docs/adr/NNNN-title.md`) for any decision with a real tradeoff: the
  options, the choice, and its consequences.
- Keep `docs/PROGRESS.md` and `docs/HANDOFF.md` current when you finish a milestone.

## Commits and pull requests
- One logical change per pull request, with a description of the behaviour change and how
  you tested it.
- Security issues: do not open a public issue; see [SECURITY.md](SECURITY.md).
