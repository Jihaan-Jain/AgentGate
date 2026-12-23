"""Run diff logic and step views."""

import json
from typing import Any

import pytest

from agentgate.diff import diff_runs
from agentgate.trace.views import StepView, output_text, prompt_text


def sv(seq: int, prompt: str = "p", output: str = "o", **over: Any) -> StepView:
    fields: dict[str, Any] = {
        "id": f"s{seq}", "seq": seq, "model": "m", "provider": "mock", "status": "ok",
        "http_status": 200, "error": None, "started_at": "t", "prompt_tokens": 10,
        "completion_tokens": 5, "total_tokens": 15, "cost_usd": 0.01, "latency_ms": 100,
        "ttft_ms": None, "model_requested": "m", "model_alias": None,
        "route_rule": None, "redactions": {}, "prompt": f"{prompt}{seq}",
        "output": f"{output}{seq}",
    }
    return StepView(**(fields | over))


def run(n: int) -> list[StepView]:
    return [sv(i) for i in range(n)]


def test_identical_runs() -> None:
    d = diff_runs(("k", "a"), run(3), ("k", "b"), run(3))
    assert d.first_divergence is None and d.matched == 3
    assert not any(s.first_divergence or s.changes for s in d.steps)
    assert d.tokens_delta == 0 and d.cost_delta_usd == 0
    assert all(s.tokens_delta == 0 and s.latency_delta_ms == 0 for s in d.steps)


@pytest.mark.parametrize("position", [0, 2, 4])  # first, middle, last step
def test_first_divergence_position(position: int) -> None:
    right = run(5)
    right[position] = sv(position, output="changed")
    for later in range(position + 1, 5):  # later steps differ too; only the first is flagged
        right[later] = sv(later, prompt="changed")
    d = diff_runs(("k", "a"), run(5), ("k", "b"), right)
    assert d.first_divergence == position
    assert [s.position for s in d.steps if s.first_divergence] == [position]
    assert d.steps[position].changes == ["output"]
    assert d.matched == position


def test_deltas_and_changed_fields() -> None:
    right = [sv(0, model="strong", status="timeout", total_tokens=40, cost_usd=0.05,
                latency_ms=350)]
    (step,) = diff_runs(("k", "a"), run(1), ("k", "b"), right).steps
    assert step.changes == ["model", "status"]
    assert step.tokens_delta == 25 and step.latency_delta_ms == 250
    assert step.cost_delta_usd == pytest.approx(0.04)


def test_latency_delta_unknown_when_missing() -> None:
    (step,) = diff_runs(("k", "a"), [sv(0, latency_ms=None)], ("k", "b"), run(1)).steps
    assert step.latency_delta_ms is None and step.changes == []


@pytest.mark.parametrize(("left", "right", "missing"), [(2, 4, "only_right"),
                                                        (4, 2, "only_left")])
def test_different_lengths(left: int, right: int, missing: str) -> None:
    d = diff_runs(("k", "a"), run(left), ("k", "b"), run(right))
    assert len(d.steps) == 4 and d.matched == 2
    assert d.first_divergence == 2 and d.steps[2].first_divergence
    assert [s.changes for s in d.steps[2:]] == [[missing], [missing]]
    assert d.steps[3].tokens_delta is None
    assert d.tokens_delta == (right - left) * 15


def test_empty_runs() -> None:
    both = diff_runs(("k", "a"), [], ("k", "b"), [])
    assert both.first_divergence is None and both.steps == [] and both.matched == 0
    one = diff_runs(("k", "a"), [], ("k", "b"), run(2))
    assert one.first_divergence == 0 and one.steps[0].changes == ["only_right"]
    assert one.steps[0].left is None


def test_prompt_text_renders_roles_and_parts() -> None:
    request = {"messages": [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url"}]},
        {"role": "assistant", "content": None}, "odd",
    ]}
    assert prompt_text(json.dumps(request)) == (
        'system: be brief\nuser: hi\n{"type": "image_url"}\nassistant: \n"odd"')
    assert prompt_text('{"model": "m", "withheld": "redaction failed"}') == (
        '{"model": "m", "withheld": "redaction failed"}')


def test_output_text_shapes() -> None:
    assert output_text(None) == ""
    message = {"content": "hi", "tool_calls": [{"id": "t1"}]}
    assert output_text(json.dumps({"choices": [{"message": message}]})) == 'hi\n[{"id": "t1"}]'
    assert output_text(json.dumps({"choices": [{"message": {"content": {"x": 1}}}]})) == (
        '{"x": 1}')
    error = '{"error": {"message": "nope"}}'
    assert output_text(error) == error
