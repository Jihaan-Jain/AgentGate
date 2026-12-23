"""Benchmark harness: workload shape, scoring, and an end-to-end run on mock and on a
mocked "real" upstream."""

import json
from pathlib import Path

import httpx
import pytest
import respx
import yaml

from agentgate.config import load_config
from agentgate.redaction.engine import Redactor
from bench import run as bench
from bench.workload import CATEGORIES, build_workload, is_correct, normalize
from tests.conftest import UPSTREAM

DOC = """# B
<!-- BENCH:MOCK:START -->
old mock
<!-- BENCH:MOCK:END -->
<!-- BENCH:REAL:START -->
(no real run yet)
<!-- BENCH:REAL:END -->
"""


def test_workload_shape() -> None:
    tasks = build_workload()
    assert len(tasks) == 200 and len({t.id for t in tasks}) == 200
    assert {c: sum(t.category == c for t in tasks) for c in CATEGORIES} == dict.fromkeys(
        CATEGORIES, 50)
    assert build_workload() == tasks  # deterministic


def test_redaction_never_touches_the_workload() -> None:
    redactor = Redactor()
    for task in build_workload():
        _, events = redactor.redact_payload({"messages": [{"role": "user",
                                                           "content": task.prompt}]})
        assert events == [], task.id


@pytest.mark.parametrize(
    ("answer", "expected", "ok"),
    [
        ("Positive.", "positive", True),
        ("  PARIS  ", "Paris", True),
        ("Buenos   Aires", "Buenos Aires", True),
        ("'AG-12345'", "AG-12345", True),
        ("1230\nBecause 41 x 30 = 1230", "1230", True),
        ("negative", "positive", False),
        ("", "x", False),
    ],
)
def test_is_correct(answer: str, expected: str, ok: bool) -> None:
    assert is_correct(answer, expected) is ok


def test_normalize_and_percentile() -> None:
    assert normalize(' "Hello  World!" ') == "hello world"
    assert bench.percentile([], 50) == 0
    assert bench.percentile([5, 1, 3, 2, 4], 50) == 3
    assert bench.percentile(list(range(1, 101)), 95) == 95


def bench_config(tmp_path: Path, src: str = "bench/bench.yaml") -> Path:
    data = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
    data["trace"]["db_path"] = str(tmp_path / "bench.db")
    path = tmp_path / "bench.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_mock_run_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                             capsys: pytest.CaptureFixture[str]) -> None:
    doc = tmp_path / "BENCHMARKS.md"
    doc.write_text(DOC, encoding="utf-8")
    monkeypatch.setattr(bench, "DOCS", doc)
    out = tmp_path / "r.json"
    assert bench.main(["--config", str(bench_config(tmp_path)), "--json", str(out),
                       "--update-docs"]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    strong, routed = report["arms"]
    assert report["mock"] is True and report["tasks"] == 200
    assert strong["models_used"] == {"strong": 200}
    assert routed["models_used"] == {"cheap": 150, "strong": 50}
    assert routed["cost_usd"] < strong["cost_usd"] and strong["errors"] == 0
    text = doc.read_text(encoding="utf-8")
    assert "mock, not representative" in text and "old mock" not in text
    assert "(no real run yet)" in text  # mock never lands in the real section
    assert "relative to always-strong" not in capsys.readouterr().out  # no savings claim


def test_real_provider_run_writes_the_real_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = yaml.safe_load(Path("bench/bench.real.example.yaml").read_text(encoding="utf-8"))
    config["providers"]["openai"] = {"type": "openai_compat", "base_url": UPSTREAM}
    config["network"] = {"allow_private": []}
    config["trace"]["db_path"] = str(tmp_path / "real.db")
    path = tmp_path / "real.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    tasks = {t.prompt: t.expected for t in build_workload()}

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        expected = tasks[body["messages"][0]["content"]]
        right = body["model"] == "gpt-4o" or not expected.isdigit()  # cheap model can't multiply
        return httpx.Response(200, json={
            "model": body["model"], "usage": {"prompt_tokens": 40, "completion_tokens": 3},
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": expected if right else "0"}}]})

    doc = tmp_path / "BENCHMARKS.md"
    doc.write_text(DOC, encoding="utf-8")
    with respx.mock(base_url=UPSTREAM) as upstream:
        upstream.post("/chat/completions").mock(side_effect=answer)
        report = bench.render(load_report(path, limit=None))
        bench.update_docs(report, mock=False, path=doc)
    text = doc.read_text(encoding="utf-8")
    assert "real providers" in text and "Routed cost relative to always-strong" in text
    assert "old mock" in text  # the mock section is left alone
    assert "| routed | `agentgate/auto` | cheap x150, strong x50 |" in text
    assert "100.0%" in text  # routing sent every multiplication to the strong model


def load_report(path: Path, limit: int | None) -> bench.Report:
    import asyncio

    config = load_config(path)
    return asyncio.run(bench.run_bench(config, str(path), "bench", "strong",
                                       build_workload()[:limit]))


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--config", "missing.yaml"], "cannot read config"),
        (["--strong", "nope"], "--strong must be a model alias"),
        (["--key-id", "nope"], "--strong must be a model alias"),
    ],
)
def test_bad_arguments(argv: list[str], message: str,
                       capsys: pytest.CaptureFixture[str]) -> None:
    assert bench.main(argv) == 2 and message in capsys.readouterr().err


def test_config_without_routing_is_refused(tmp_path: Path,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    path = bench_config(tmp_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    del data["routing"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert bench.main(["--config", str(path)]) == 2
    assert "needs a routing section" in capsys.readouterr().err


def test_update_docs_needs_markers(tmp_path: Path) -> None:
    doc = tmp_path / "x.md"
    doc.write_text("# nothing\n", encoding="utf-8")
    with pytest.raises(ValueError, match="BENCH:MOCK:START"):
        bench.update_docs("x", mock=True, path=doc)
