"""Operations on any backend: readiness, draining, metrics, body limits, retention, and
failing closed when shared state is unreachable (ADR-0018)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from agentgate import app as app_module
from agentgate.backends import StateUnavailable
from agentgate.redaction.engine import RedactionEvent
from agentgate.trace import migrations
from agentgate.trace.migrations import SchemaError
from agentgate.trace.models import Step
from agentgate.trace.store import SqlTraceStore
from tests.conftest import Gateway, chat, make_config, open_gateway
from tests.integration.test_routing_gateway import body
from tests.integration.test_routing_gateway import config as routing_config

URL = "/v1/chat/completions"
MOCK = chat(model="mock")


async def raise_unavailable(*_: Any) -> Any:
    raise StateUnavailable("test")


async def test_readyz_ok_then_draining(gateway: Gateway) -> None:
    ready = await gateway.client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["status"] == "ready"
    gateway.state.draining = True
    draining = await gateway.client.get("/readyz")
    assert draining.status_code == 503 and draining.json() == {"status": "draining"}


async def test_readyz_fails_when_storage_does_not_answer(gateway: Gateway) -> None:
    gateway.app.state.backend.ping = raise_unavailable
    resp = await gateway.client.get("/readyz")
    assert resp.status_code == 503 and resp.json() == {"status": "unavailable"}
    assert (await gateway.client.get("/healthz")).status_code == 200  # liveness unaffected


async def test_metrics_count_requests_without_content(gateway: Gateway) -> None:
    secret = "alice@example.com"
    await gateway.client.post(URL, json=chat(model="mock", text=f"mail {secret}"))
    await gateway.client.post(URL, json=chat(model="nope"))  # 404: never a step
    text = (await gateway.client.get("/metrics")).text
    assert 'agentgate_requests_total{key_id="test-agent",model="mock",status="ok"} 1.0' in text
    assert 'agentgate_redactions_total{direction="request",entity_type="EMAIL"} 1.0' in text
    assert "agentgate_request_latency_seconds_bucket" in text
    assert "agentgate_trace_queue_depth" in text and secret not in text


async def test_metrics_can_be_disabled(tmp_path: Path) -> None:
    async with open_gateway(make_config(tmp_path, server={"metrics": False})) as gw:
        await gw.client.post(URL, json=MOCK)
        assert (await gw.client.get("/metrics")).status_code == 404


@pytest.mark.parametrize("chunked", [False, True])
async def test_oversized_body_is_refused_before_parsing(tmp_path: Path, chunked: bool) -> None:
    payload = json.dumps(chat(model="mock", text="x" * 4_000)).encode()

    async def stream() -> Any:  # no Content-Length: the limit applies while reading
        yield payload[:2_000]
        yield payload[2_000:]

    async with open_gateway(make_config(tmp_path, server={"max_body_bytes": 1_024})) as gw:
        content: Any = stream() if chunked else payload
        resp = await gw.client.post(URL, content=content,
                                    headers={"content-type": "application/json"})
        small = await gw.client.post(URL, json=MOCK)
        steps = await gw.steps()
    assert resp.status_code == 413 and resp.json()["error"]["code"] == "request_too_large"
    assert small.status_code == 200 and len(steps) == 1


async def test_sequencer_outage_fails_closed_without_a_step(gateway: Gateway) -> None:
    gateway.state.sequencer.next = raise_unavailable  # type: ignore[method-assign]
    resp = await gateway.client.post(URL, json=MOCK)
    assert resp.status_code == 503 and resp.headers["retry-after"] == "1"
    assert resp.json()["error"]["code"] == "state_unavailable"
    assert await gateway.steps() == []


async def test_budget_outage_is_recorded_as_state_unavailable(gateway: Gateway) -> None:
    gateway.state.budgets.admit = raise_unavailable  # type: ignore[method-assign]
    resp = await gateway.client.post(URL, json=MOCK)
    steps = await gateway.steps()
    assert resp.status_code == 503
    assert [(s["status"], s["http_status"], s["cost_usd"]) for s in steps] == [
        ("state_unavailable", 503, 0.0)]


async def test_fallback_is_skipped_when_state_is_unavailable(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    upstream.post("/chat/completions").mock(side_effect=httpx.ReadTimeout("slow"))
    async with open_gateway(routing_config(tmp_path)) as gw:
        admit = gw.state.budgets.admit
        calls = 0

        async def first_only(*args: Any) -> Any:
            nonlocal calls
            calls += 1
            return await admit(*args) if calls == 1 else await raise_unavailable()

        gw.state.budgets.admit = first_only  # type: ignore[method-assign]
        resp = await gw.client.post(URL, json=body())
        (step,) = await gw.steps()
    assert resp.status_code == 504 and step["status"] == "timeout"  # the original error
    assert step["model_alias"] == "cheap"


def old_step(step_id: str, days_ago: float, run_id: str) -> Step:
    at = datetime.now(UTC) - timedelta(days=days_ago)
    return Step(id=step_id, session_id=f"s-{run_id}", run_id=run_id, seq=0,
                gateway_key_id="test-agent", provider="mock", model_requested="mock",
                started_at=at, ended_at=at, request_json="{}", stream=False, status="ok")


async def test_retention_purges_old_traces_only(gateway: Gateway) -> None:
    store: SqlTraceStore = gateway.state.store
    old, new = old_step("old", 40, "r-old"), old_step("new", 1, "r-new")
    old.redactions = [RedactionEvent(path="messages[0].content", entity_type="EMAIL",
                                     count=1, spans=[])]
    await asyncio.to_thread(store.write_steps, [old, new])
    removed = await asyncio.to_thread(store.purge_before, datetime.now(UTC) - timedelta(days=30))
    assert removed == 1
    assert [s["id"] for s in store.fetch_steps()] == ["new"]
    assert store.fetch_redactions("old") == [] and not store.run_exists("test-agent", "r-old")
    assert store.run_exists("test-agent", "r-new")


async def test_retention_task_runs_at_start_and_survives_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = make_config(tmp_path, trace={"db_path": str(tmp_path / "trace.db"),
                                       "retention_days": 30})
    async with open_gateway(cfg) as gw:
        await asyncio.to_thread(gw.state.store.write_steps, [old_step("old", 40, "r-old")])
    monkeypatch.setattr(app_module, "_RETENTION_INTERVAL", 0.01)
    async with open_gateway(cfg) as gw:
        for _ in range(100):
            if not gw.state.store.fetch_steps():
                break
            await asyncio.sleep(0.01)
        assert gw.state.store.fetch_steps() == []

        def broken(_: datetime) -> int:
            raise RuntimeError("db gone")

        monkeypatch.setattr(gw.state.store, "purge_before", broken)
        await asyncio.sleep(0.05)
    assert "trace.retention_failed" in caplog.text


def test_migration_plan() -> None:
    sqlite = migrations.SQLITE
    assert migrations.plan(0, False, sqlite, "db") == sorted(sqlite)
    assert migrations.plan(2, True, sqlite, "db") == [3]
    assert migrations.plan(max(sqlite), True, sqlite, "db") == []
    with pytest.raises(SchemaError, match="newer than this AgentGate"):
        migrations.plan(99, True, sqlite, "db")
    with pytest.raises(SchemaError, match="predates v2"):
        migrations.plan(1, True, sqlite, "db")
