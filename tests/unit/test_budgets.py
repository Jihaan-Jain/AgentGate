from datetime import UTC, datetime, timedelta
from pathlib import Path

from agentgate.budgets import BudgetLedger, Denied, Reservation
from agentgate.config import GatewayKey
from agentgate.trace.store import TraceStore
from tests.unit.test_recorder import make_step

HASH = "0" * 64


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def ledger(clock: Clock, **budget: object) -> BudgetLedger:
    keys = [GatewayKey(id="k", key_sha256=HASH, budget=budget or None),
            GatewayKey(id="free", key_sha256=HASH)]
    return BudgetLedger(keys, clock=clock)


def test_key_without_budget_is_unlimited() -> None:
    assert ledger(Clock(), max_tokens=1).reserve("free", 10**9, 10**6) is None


def test_exactly_at_limit_is_allowed_then_next_denied() -> None:
    led = ledger(Clock(), max_tokens=100)
    assert isinstance(led.reserve("k", 60, 0), Reservation)
    assert isinstance(led.reserve("k", 40, 0), Reservation)  # 100 == limit
    denied = led.reserve("k", 1, 0)
    assert isinstance(denied, Denied) and denied.status == "budget_exceeded"
    assert "100 used + 1 estimated > 100" in denied.message


def test_single_request_over_limit() -> None:
    denied = ledger(Clock(), max_tokens=100).reserve("k", 101, 0)
    assert isinstance(denied, Denied) and denied.retry_after == 1


def test_cost_budget() -> None:
    led = ledger(Clock(), max_cost_usd=1.0)
    assert isinstance(led.reserve("k", 0, 0.75), Reservation)
    denied = led.reserve("k", 0, 0.5)
    assert isinstance(denied, Denied) and "Cost budget" in denied.message


def test_settle_replaces_estimate_with_actual() -> None:
    led = ledger(Clock(), max_tokens=100)
    first = led.reserve("k", 90, 0)
    assert isinstance(first, Reservation)
    assert isinstance(led.reserve("k", 20, 0), Denied)
    led.settle(first, 10, 0)  # actual usage much lower than estimated
    assert isinstance(led.reserve("k", 20, 0), Reservation)
    led.settle(first, 500, 0)  # overrun is kept and blocks what follows
    assert isinstance(led.reserve("k", 1, 0), Denied)


def test_window_slides() -> None:
    clock = Clock()
    led = ledger(clock, max_tokens=100, window_seconds=60)
    led.reserve("k", 100, 0)
    denied = led.reserve("k", 1, 0)
    assert isinstance(denied, Denied) and denied.retry_after == 60
    clock.now += 60
    assert isinstance(led.reserve("k", 100, 0), Reservation)


def test_requests_per_minute() -> None:
    clock = Clock()
    led = ledger(clock, rpm=2)
    assert led.reserve("k", 1, 0) and led.reserve("k", 1, 0)
    clock.now += 10
    denied = led.reserve("k", 1, 0)
    assert isinstance(denied, Denied) and denied.status == "rate_limited"
    assert denied.retry_after == 50
    clock.now += 50
    assert isinstance(led.reserve("k", 1, 0), Reservation)


def test_completion_estimate() -> None:
    led = ledger(Clock(), max_tokens=10, default_completion_tokens=77)
    assert led.completion_estimate("k") == 77 and led.completion_estimate("free") == 0
    assert led.longest_window == 86_400


async def test_rebuild_from_store_skips_unbilled_steps(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "t.db")
    old = make_step("old", seq=0)
    old.started_at -= timedelta(days=2)
    billed = make_step("billed", seq=1)
    billed.gateway_key_id, billed.prompt_tokens, billed.completion_tokens = "k", 70, 20
    denied = make_step("denied", seq=2)
    denied.gateway_key_id, denied.status, denied.prompt_tokens = "k", "budget_exceeded", 999
    store.write_steps([old, billed, denied])
    rows = store.usage_since(datetime.now(UTC) - timedelta(days=1))
    assert [(r[0], r[2]) for r in rows] == [("k", 90)]
    led = ledger(Clock(), max_tokens=100)
    led._clock = lambda: rows[0][1] + 1
    led.load([*rows, ("unknown-key", rows[0][1], 5, 0.0)])
    assert isinstance(led.reserve("k", 10, 0), Reservation)
    assert isinstance(led.reserve("k", 1, 0), Denied)
