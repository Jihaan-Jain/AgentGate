"""Benchmark: always-strong vs routed, through an in-process gateway.

    python -m bench.run --config bench/bench.yaml --update-docs

Both arms go through the full gateway (redaction, policy, budgets, routing, tracing), so cost
and latency come from the recorded steps. Real providers: copy bench/bench.real.example.yaml,
set the API key variable, and pass it as --config.
"""

import argparse
import asyncio
import json
import math
import re
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from starlette.datastructures import Headers

from agentgate.api.openai import RUN_HEADER, handle_chat
from agentgate.app import create_app
from agentgate.config import Config, ConfigError, load_config
from agentgate.state import GatewayState
from bench.workload import CATEGORIES, Task, build_workload, is_correct, normalize

DOCS = Path("docs/BENCHMARKS.md")
MOCK_LABEL = "mock, not representative"


@dataclass
class Arm:
    name: str
    model: str  # what the client sent: a model alias or the routing auto model
    calls: int = 0
    errors: int = 0
    cost_usd: float = 0.0
    p50_ms: int = 0
    p95_ms: int = 0
    correct: int = 0
    correct_by_category: dict[str, int] = field(default_factory=dict)
    models_used: dict[str, int] = field(default_factory=dict)  # alias -> calls


@dataclass
class Report:
    date: str
    config: str
    mock: bool  # any model this benchmark can reach is served by the mock provider
    tasks: int
    tasks_by_category: dict[str, int]
    arms: list[Arm]
    agreement: float  # share of tasks where routed and strong answers match after normalizing


def percentile(values: Sequence[int], pct: float) -> int:
    """Nearest-rank percentile; 0 for no values."""
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def reachable_providers(config: Config, models: Sequence[str]) -> set[str]:
    aliases = set()
    for model in models:
        if config.routing is not None and model == config.routing.auto_model:
            aliases |= {config.routing.default, *(r.route for r in config.routing.rules)}
            if config.routing.fallback is not None:
                aliases.add(config.routing.fallback.to)
        else:
            aliases.add(model)
    return {config.providers[config.models[a].provider].type for a in aliases}


def _answer(body: bytes) -> str:
    try:
        content = json.loads(body)["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return ""
    return content if isinstance(content, str) else ""


async def _run_arm(
    state: GatewayState, key_id: str, arm: Arm, tasks: Sequence[Task], run_id: str
) -> list[str]:
    answers = []
    for task in tasks:
        body = {"model": arm.model, "temperature": 0, "max_tokens": 32,
                "messages": [{"role": "user", "content": task.prompt}]}
        response = await handle_chat(state, key_id, body, Headers({RUN_HEADER: run_id}))
        answer = _answer(bytes(response.body)) if response.status_code == 200 else ""
        answers.append(answer)
        arm.calls += 1
        arm.errors += response.status_code != 200
        if is_correct(answer, task.expected):
            arm.correct += 1
            arm.correct_by_category[task.category] = (
                arm.correct_by_category.get(task.category, 0) + 1)
    await state.recorder.flush()
    steps = state.store.fetch_steps(run_id, key_id)
    arm.cost_usd = round(sum(s["cost_usd"] for s in steps), 6)
    latencies = [s["latency_ms"] or 0 for s in steps]
    arm.p50_ms, arm.p95_ms = percentile(latencies, 50), percentile(latencies, 95)
    arm.models_used = dict(Counter(s["model_alias"] or "-" for s in steps))
    return answers


async def run_bench(
    config: Config, config_path: str, key_id: str, strong: str, tasks: Sequence[Task]
) -> Report:
    if config.routing is None:
        raise ValueError("the benchmark config needs a routing section")
    auto = config.routing.auto_model
    arms = [Arm("always-strong", strong), Arm("routed", auto)]
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    app = create_app(config)
    async with app.router.lifespan_context(app):
        state: GatewayState = app.state.gateway
        answers = [await _run_arm(state, key_id, arm, tasks, f"bench-{arm.name}-{stamp}")
                   for arm in arms]
    agree = sum(normalize(a) == normalize(b) for a, b in zip(*answers, strict=True))
    return Report(
        date=datetime.now(UTC).date().isoformat(), config=config_path,
        mock="mock" in reachable_providers(config, [strong, auto]), tasks=len(tasks),
        tasks_by_category=dict(Counter(t.category for t in tasks)), arms=arms,
        agreement=round(agree / len(tasks), 4) if tasks else 0.0,
    )


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def render(report: Report) -> str:
    """Markdown for docs/BENCHMARKS.md. Mock runs are labelled and never claim savings."""
    title = f"### {report.date}: {MOCK_LABEL if report.mock else 'real providers'}"
    lines = [title, ""]
    if report.mock:
        lines += [f"> **{MOCK_LABEL}.** The mock provider returns the same placeholder reply "
                  "for every model (so accuracy is 0% and agreement trivially 100%) and the "
                  "prices are invented. These numbers only show that the harness and the routing "
                  "split work; they say nothing about real cost, latency or quality.", ""]
    mix = ", ".join(f"{report.tasks_by_category.get(c, 0)} {c}" for c in CATEGORIES)
    lines += [f"Config `{report.config}`; {report.tasks} tasks ({mix}).", "",
              "| Arm | Client model | Models used | Cost (USD) | p50 ms | p95 ms | Accuracy |"
              " Errors |",
              "|---|---|---|---:|---:|---:|---:|---:|"]
    for arm in report.arms:
        used = ", ".join(f"{k} x{v}" for k, v in sorted(arm.models_used.items()))
        lines.append(f"| {arm.name} | `{arm.model}` | {used} | {arm.cost_usd:.4f} | "
                     f"{arm.p50_ms} | {arm.p95_ms} | {_pct(arm.correct, arm.calls)} | "
                     f"{arm.errors} |")
    lines += ["", "| Category | " + " | ".join(a.name for a in report.arms) + " |",
              "|---|" + "---:|" * len(report.arms)]
    for category in CATEGORIES:
        total = report.tasks_by_category.get(category, 0)
        lines.append(f"| {category} | " + " | ".join(
            _pct(a.correct_by_category.get(category, 0), total) for a in report.arms) + " |")
    lines += ["", f"Routed answers matching always-strong answers (normalized): "
              f"{100 * report.agreement:.1f}%."]
    strong, routed = report.arms
    if not report.mock and strong.cost_usd > 0:
        lines.append(f"Routed cost relative to always-strong: "
                     f"{100 * routed.cost_usd / strong.cost_usd:.1f}%.")
    return "\n".join(lines) + "\n"


def update_docs(markdown: str, mock: bool, path: Path = DOCS) -> None:
    """Replace the generated mock section; real results go only in the user's section."""
    name = "MOCK" if mock else "REAL"
    start, end = f"<!-- BENCH:{name}:START -->", f"<!-- BENCH:{name}:END -->"
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.DOTALL)
    if not pattern.search(text):
        raise ValueError(f"{path} has no {start} ... {end} section")
    path.write_text(pattern.sub(lambda _: f"{start}\n{markdown}{end}", text), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bench.run")
    parser.add_argument("--config", default="bench/bench.yaml")
    parser.add_argument("--key-id", default="bench", help="gateway key id in the config")
    parser.add_argument("--strong", default="strong", help="model alias for the strong arm")
    parser.add_argument("--limit", type=int, help="run only the first N tasks")
    parser.add_argument("--json", type=Path, help="also write the raw report as JSON here")
    parser.add_argument("--update-docs", action="store_true",
                        help=f"write the result into {DOCS} (mock or real section)")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.strong not in config.models or args.key_id not in {k.id for k in
                                                               config.gateway_keys}:
        print("--strong must be a model alias and --key-id a gateway key id in the config",
              file=sys.stderr)
        return 2
    tasks = build_workload()[: args.limit]
    try:
        report = asyncio.run(run_bench(config, args.config, args.key_id, args.strong, tasks))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    markdown = render(report)
    print(markdown)
    if args.json:
        args.json.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    if args.update_docs:
        update_docs(markdown, report.mock, DOCS)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

