"""Dashboard aggregates: /admin/stats on the gateway's own store (SQLite or Postgres)."""

from datetime import UTC, datetime, timedelta

import pytest

from agentgate.injection import InjectionFinding
from agentgate.redaction.engine import RedactionEvent
from agentgate.stats import LATENCY_EDGES_MS, build, outcome, percentile
from tests.conftest import Gateway
from tests.integration.test_admin import ADMIN, get, seed, step

NOW = datetime.now(UTC)


def email(n: int) -> RedactionEvent:
    return RedactionEvent(path="messages[0].content", entity_type="EMAIL", count=n, spans=[])


async def test_stats_totals_breakdowns_and_series(gateway: Gateway) -> None:
    recent = NOW - timedelta(minutes=30)
    await seed(gateway, [
        step("r1", 0, recent, redactions=[email(2)],
             injection_findings=[InjectionFinding(path="messages[0].content",
                                                  rule="ignore_instructions")]),
        step("r1", 1, recent, model_alias="cheap", latency_ms=40),
        step("r1", 2, recent, status="timeout", latency_ms=None, cost_usd=0),
        step("r2", 0, recent, status="rate_limited", cost_usd=0, latency_ms=1,
             gateway_key_id="other"),
        step("r3", 0, recent, response_redactions=[
            RedactionEvent(path="choices[0]", entity_type="AWS_KEY", count=1, spans=[])]),
        step("old", 0, NOW - timedelta(days=3)),  # outside 24h, inside 7d
    ])
    s = await get(gateway, "/admin/stats")
    assert s["range"] == "24h" and s["bucket"] == "hour"
    t = s["totals"]
    assert (t["requests"], t["ok"], t["errors"], t["blocked"]) == (5, 3, 1, 1)
    assert t["tokens"] == 75 and t["cost_usd"] == pytest.approx(0.003)
    assert (t["redactions"], t["output_secrets"], t["injection_flags"]) == (2, 1, 1)
    assert (t["p50_ms"], t["p95_ms"]) == (50, 250)  # 1, 40, 250, 250 ms
    assert s["redactions"] == {"EMAIL": 2}
    assert s["injection_rules"] == {"ignore_instructions": 1}
    # every hour of the range is present, quiet ones as zero
    assert len(s["series"]) in (24, 25)
    assert sum(b["ok"] + b["errors"] + b["blocked"] for b in s["series"]) == 5
    models = {m["name"]: m for m in s["by_model"]}
    assert models["cheap"]["requests"] == 1 and models["cheap"]["p95_ms"] == 50
    assert models["mock"]["requests"] == 4 and models["mock"]["errors"] == 1
    assert [k["name"] for k in s["by_key"]] == ["test-agent", "other"]  # by cost

    week = await get(gateway, "/admin/stats", range="7d")
    assert week["totals"]["requests"] == 6
    month = await get(gateway, "/admin/stats", range="30d")
    assert month["bucket"] == "day" and len(month["series"]) in (30, 31)


async def test_stats_key_filter(gateway: Gateway) -> None:
    await seed(gateway, [step("a", 0, NOW), step("b", 0, NOW, gateway_key_id="other")])
    s = await get(gateway, "/admin/stats", key="other")
    assert s["totals"]["requests"] == 1 and [k["name"] for k in s["by_key"]] == ["other"]


async def test_stats_empty_store(gateway: Gateway) -> None:
    s = await get(gateway, "/admin/stats")
    assert s["totals"]["requests"] == 0 and s["totals"]["p95_ms"] is None
    assert s["by_model"] == [] and all(b["ok"] == 0 for b in s["series"])


@pytest.mark.parametrize("params", [{"range": "1y"}, {"key": "k" * 65}])
async def test_stats_bad_params(gateway: Gateway, params: dict[str, str]) -> None:
    resp = await gateway.client.get("/admin/stats", params=params, headers=ADMIN)
    assert resp.status_code == 422


async def test_stats_requires_admin(gateway: Gateway) -> None:
    assert (await gateway.client.get("/admin/stats")).status_code == 401


def test_outcome_groups_statuses() -> None:
    assert [outcome(s) for s in ("ok", "budget_exceeded", "injection_blocked", "timeout",
                                 "state_unavailable")] == ["ok", "blocked", "blocked",
                                                           "error", "error"]


def test_percentile_uses_bucket_upper_edges() -> None:
    counts = [0] * (len(LATENCY_EDGES_MS) + 1)
    assert percentile(counts, 0.5) is None
    counts[0], counts[3] = 90, 10  # 90 under 50 ms, 10 under 500 ms
    assert percentile(counts, 0.5) == 50 and percentile(counts, 0.95) == 500
    counts[-1] = 1000  # beyond the last edge reports the last edge
    assert percentile(counts, 0.99) == LATENCY_EDGES_MS[-1]


async def test_build_fills_day_buckets(gateway: Gateway) -> None:
    now = datetime(2026, 12, 23, 10, 30, tzinfo=UTC)
    gateway.state.store.write_steps([step("r", 0, now - timedelta(days=2))])
    s = build(gateway.state.store, "30d", None, now=now)
    assert s.series[0].start == "2026-11-23" and s.series[-1].start == "2026-12-23"
    assert next(b for b in s.series if b.start == "2026-12-21").ok == 1
