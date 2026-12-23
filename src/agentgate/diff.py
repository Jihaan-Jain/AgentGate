"""Step-aligned run diff.

Steps are paired by position in seq order. A pair diverges when the prompt, output, model or
status differ, or when one run has no step at that position. Deltas are right minus left.
"""

from itertools import zip_longest

from pydantic import BaseModel

from agentgate.trace.views import StepView

COMPARED = ("prompt", "output", "model", "status")


class StepDiff(BaseModel):
    position: int  # 0-based index in seq order
    left: StepView | None
    right: StepView | None
    changes: list[str]  # changed fields, or "only_left" / "only_right"
    first_divergence: bool
    tokens_delta: int | None
    cost_delta_usd: float | None
    latency_delta_ms: int | None


class RunDiff(BaseModel):
    left_key_id: str
    left_run_id: str
    right_key_id: str
    right_run_id: str
    left_steps: int
    right_steps: int
    matched: int  # positions present in both runs with no changes
    first_divergence: int | None  # position of the first diverging step; None = identical
    tokens_delta: int
    cost_delta_usd: float
    steps: list[StepDiff]


def _pair(position: int, left: StepView | None, right: StepView | None) -> StepDiff:
    if left is None or right is None:
        return StepDiff(position=position, left=left, right=right,
                        changes=["only_right" if left is None else "only_left"],
                        first_divergence=False, tokens_delta=None, cost_delta_usd=None,
                        latency_delta_ms=None)
    latency = (None if left.latency_ms is None or right.latency_ms is None
               else right.latency_ms - left.latency_ms)
    return StepDiff(
        position=position, left=left, right=right,
        changes=[f for f in COMPARED if getattr(left, f) != getattr(right, f)],
        first_divergence=False, tokens_delta=right.total_tokens - left.total_tokens,
        cost_delta_usd=right.cost_usd - left.cost_usd, latency_delta_ms=latency,
    )


def diff_runs(left_ref: tuple[str, str], left: list[StepView], right_ref: tuple[str, str],
              right: list[StepView]) -> RunDiff:
    """Each ref is (gateway key id, run id)."""
    steps = [_pair(i, a, b) for i, (a, b) in enumerate(zip_longest(left, right))]
    first = next((s.position for s in steps if s.changes), None)
    if first is not None:
        steps[first].first_divergence = True
    return RunDiff(
        left_key_id=left_ref[0], left_run_id=left_ref[1], right_key_id=right_ref[0],
        right_run_id=right_ref[1], left_steps=len(left),
        right_steps=len(right), matched=sum(1 for s in steps if not s.changes),
        first_divergence=first,
        tokens_delta=sum(s.total_tokens for s in right) - sum(s.total_tokens for s in left),
        cost_delta_usd=sum(s.cost_usd for s in right) - sum(s.cost_usd for s in left),
        steps=steps,
    )
