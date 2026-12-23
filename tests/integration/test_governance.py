"""Redaction, policy, budgets and step ordering through the gateway."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from agentgate.app import DEMO_KEY_SHA256, warn_on_demo_key
from agentgate.auth import hash_key
from agentgate.logs import JsonFormatter
from tests.conftest import GATEWAY_KEY, Gateway, chat, chunk, make_config, open_gateway, sse
from tests.unit.test_redaction import JWT, PRIVATE_KEY

URL = "/v1/chat/completions"
RAW_VALUES = [
    "jane.doe@example.com", "4111 1111 1111 1111", "+1 415-555-2671",
    "DE89 3704 0044 0532 0130 00", JWT, "AKIAIOSFODNN7EXAMPLE",
    "sk-proj-abcdefghijklmnopqrstuvwx1234", "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo",
]
PII_TEXT = ("Contact jane.doe@example.com or +1 415-555-2671, card 4111 1111 1111 1111, "
            f"iban DE89 3704 0044 0532 0130 00, jwt {JWT}, aws AKIAIOSFODNN7EXAMPLE, "
            f"key sk-proj-abcdefghijklmnopqrstuvwx1234\n{PRIVATE_KEY}")
USAGE = {"prompt_tokens": 2, "completion_tokens": 8}


def completion(usage: dict[str, int] = USAGE) -> dict[str, Any]:
    return {"model": "gpt-x", "usage": usage, "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}


def budget_keys(**budget: Any) -> list[dict[str, Any]]:
    return [{"id": "test-agent", "key_sha256": hash_key(GATEWAY_KEY), "team": "ops",
             "budget": budget}]


@pytest.mark.parametrize("stream", [False, True])
async def test_trace_db_never_holds_raw_pii(
    tmp_path: Path, gateway: Gateway, upstream: respx.MockRouter,
    caplog: pytest.LogCaptureFixture, stream: bool,
) -> None:
    route = upstream.post("/chat/completions")
    route.respond(200, content=sse(chunk("ok", "stop"))) if stream else route.respond(
        200, json=completion())
    with caplog.at_level(logging.INFO, logger="agentgate"):
        resp = await gateway.client.post(URL, json={**chat(stream=stream, text=PII_TEXT),
                                                    "user": "jane.doe@example.com"})
        (step,) = await gateway.steps()
    assert resp.status_code == 200
    sent = route.calls.last.request.content.decode()
    db_bytes = b"".join(p.read_bytes() for p in tmp_path.glob("trace.db*"))
    logs = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    for raw in RAW_VALUES:
        assert raw not in sent
        assert raw.encode() not in db_bytes
        assert raw not in logs
    assert "[EMAIL_1]" in sent and "[PRIVATE_KEY_1]" in sent
    events = gateway.state.store.fetch_redactions(step["id"])
    types = {e["entity_type"] for e in events}
    assert {"EMAIL", "PHONE", "CARD", "IBAN", "JWT", "AWS_KEY", "API_KEY",
            "PRIVATE_KEY"} <= types
    assert {e["path"] for e in events} == {"messages[0].content", "user"}
    assert all(json.loads(e["spans_json"]) for e in events)
    assert "redaction.applied" in logs and '"spans"' in logs


async def test_redaction_failure_fails_closed(
    gateway: Gateway, upstream: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = upstream.post("/chat/completions").respond(200, json=completion())

    def boom(payload: dict[str, Any]) -> Any:
        raise RuntimeError("detector crashed")
    monkeypatch.setattr(gateway.state.redactor, "redact_payload", boom)
    resp = await gateway.client.post(URL, json=chat(text=PII_TEXT))
    assert resp.status_code == 500 and resp.json()["error"]["code"] == "redaction_failed"
    assert not route.called
    (step,) = await gateway.steps()
    assert step["status"] == "redaction_failed" and step["http_status"] == 500
    assert step["error"] == "redactor crashed: RuntimeError"
    assert step["cost_usd"] == 0 and step["prompt_tokens"] == 0
    assert resp.headers["X-AgentGate-Step"] == step["id"]
    stored = json.dumps(step)
    assert all(raw not in stored for raw in RAW_VALUES)
    assert "detector crashed" not in stored


async def test_redaction_can_be_disabled(tmp_path: Path, upstream: respx.MockRouter) -> None:
    route = upstream.post("/chat/completions").respond(200, json=completion())
    async with open_gateway(make_config(tmp_path, redaction={"enabled": False})) as gw:
        await gw.client.post(URL, json=chat(text="a@b.com"))
    assert "a@b.com" in route.calls.last.request.content.decode()


async def test_policy_denied_is_recorded(tmp_path: Path, upstream: respx.MockRouter) -> None:
    route = upstream.post("/chat/completions").respond(200, json=completion())
    config = make_config(
        tmp_path,
        gateway_keys=[{"id": "test-agent", "key_sha256": hash_key(GATEWAY_KEY), "team": "ops"}],
        policy={"rules": [{"name": "ops-no-strong", "effect": "deny", "teams": ["ops"],
                           "models": ["strong"]}]},
    )
    async with open_gateway(config) as gw:
        denied = await gw.client.post(URL, json=chat(text="mail a@b.com"))
        allowed = await gw.client.post(URL, json=chat(model="mock"))
        steps = await gw.steps()
    assert denied.status_code == 403
    assert denied.json()["error"] == {
        "message": "denied by policy rule 'ops-no-strong'", "type": "permission_error",
        "code": "policy_denied"}
    assert allowed.status_code == 200 and not route.called
    assert [s["status"] for s in steps] == ["policy_denied", "ok"]
    assert steps[0]["http_status"] == 403 and steps[0]["cost_usd"] == 0
    assert "a@b.com" not in steps[0]["request_json"]


async def test_exactly_at_limit_then_over(tmp_path: Path, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").respond(200, json=completion())  # 10 tokens actual
    body = {**chat(text="abcdefgh"), "max_tokens": 8}  # estimate 2 + 8 = 10
    async with open_gateway(make_config(tmp_path, gateway_keys=budget_keys(max_tokens=10))) as gw:
        first = await gw.client.post(URL, json=body)
        second = await gw.client.post(URL, json=body)
        steps = await gw.steps()
    assert first.status_code == 200
    assert second.status_code == 429 and second.json()["error"]["code"] == "budget_exceeded"
    assert int(second.headers["retry-after"]) > 0
    assert [s["status"] for s in steps] == ["ok", "budget_exceeded"]
    assert steps[1]["prompt_tokens"] == 0 and steps[1]["http_status"] == 429


async def test_concurrent_requests_cannot_overspend(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=completion())
    upstream.post("/chat/completions").mock(side_effect=slow)
    body = {**chat(text="abcdefgh"), "max_tokens": 8}
    async with open_gateway(make_config(tmp_path, gateway_keys=budget_keys(max_tokens=30))) as gw:
        responses = await asyncio.gather(*(gw.client.post(URL, json=body) for _ in range(5)))
        steps = await gw.steps()
    assert sorted(r.status_code for r in responses) == [200, 200, 200, 429, 429]
    assert sorted(s["status"] for s in steps).count("budget_exceeded") == 2


async def test_budget_exhausted_mid_run(tmp_path: Path, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").respond(200, json=completion())
    body = {**chat(text="abcdefgh"), "max_tokens": 8}
    headers = {"X-AgentGate-Run": "agent-run-1"}
    async with open_gateway(make_config(tmp_path, gateway_keys=budget_keys(max_tokens=25))) as gw:
        codes = [(await gw.client.post(URL, json=body, headers=headers)).status_code
                 for _ in range(4)]
        steps = gw.state.store.fetch_steps("agent-run-1") if await gw.steps() else []
    assert codes == [200, 200, 429, 429]
    assert [(s["seq"], s["status"]) for s in steps] == [
        (0, "ok"), (1, "ok"), (2, "budget_exceeded"), (3, "budget_exceeded")]


async def test_streamed_overrun_blocks_next_call(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    big = {"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 500}}
    upstream.post("/chat/completions").respond(200, content=sse(chunk("x", "stop"), big))
    body = {**chat(stream=True, text="abcdefgh"), "max_tokens": 5}
    async with open_gateway(make_config(tmp_path, gateway_keys=budget_keys(max_tokens=100))) as gw:
        first = await gw.client.post(URL, json=body)
        second = await gw.client.post(URL, json=body)
        steps = await gw.steps()
    assert first.status_code == 200 and first.content.endswith(b"data: [DONE]\n\n")
    assert second.status_code == 429
    assert steps[0]["completion_tokens"] == 500 and steps[1]["status"] == "budget_exceeded"


async def test_cost_budget_and_rate_limit(tmp_path: Path, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").respond(200, json=completion())
    async with open_gateway(make_config(tmp_path, gateway_keys=budget_keys(rpm=2))) as gw:
        codes = [(await gw.client.post(URL, json=chat())).status_code for _ in range(3)]
        last = await gw.client.post(URL, json=chat())
        steps = await gw.steps()
    assert codes == [200, 200, 429]
    assert last.json()["error"]["code"] == "rate_limit_exceeded"
    assert [s["status"] for s in steps][-2:] == ["rate_limited", "rate_limited"]


async def test_budget_survives_restart(tmp_path: Path, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").respond(200, json=completion())
    config = make_config(tmp_path, gateway_keys=budget_keys(max_cost_usd=0.02))
    body = {**chat(), "max_tokens": 8}  # estimate and actual: 2 in + 8 out = $0.018
    async with open_gateway(config) as gw:
        assert (await gw.client.post(URL, json=body)).status_code == 200
    async with open_gateway(config) as gw:  # a fresh ledger must reload usage from the DB
        resp = await gw.client.post(URL, json=body)
    assert resp.status_code == 429 and "Cost budget" in resp.json()["error"]["message"]


async def test_seq_follows_start_order_not_finish_order(
    gateway: Gateway, upstream: respx.MockRouter
) -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        if b"slow" in request.content:
            await asyncio.sleep(0.2)
        return httpx.Response(200, json=completion())
    upstream.post("/chat/completions").mock(side_effect=respond)
    headers = {"X-AgentGate-Run": "r"}

    async def send(text: str, delay: float) -> httpx.Response:
        await asyncio.sleep(delay)
        return await gateway.client.post(URL, json=chat(text=text), headers=headers)
    slow, fast = await asyncio.gather(send("slow", 0), send("fast", 0.05))
    await gateway.steps()
    steps = gateway.state.store.fetch_steps("r")
    assert [s["id"] for s in steps] == [slow.headers["x-agentgate-step"],
                                        fast.headers["x-agentgate-step"]]
    assert steps[0]["ended_at"] > steps[1]["ended_at"]


async def test_seq_continues_after_restart(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    headers = {"X-AgentGate-Run": "r"}
    for _ in range(2):
        async with open_gateway(config) as gw:
            await gw.client.post(URL, json=chat(model="mock"), headers=headers)
    async with open_gateway(config) as gw:
        assert [s["seq"] for s in gw.state.store.fetch_steps("r")] == [0, 1]


async def test_redirect_to_private_ip_through_gateway(
    gateway: Gateway, upstream: respx.MockRouter
) -> None:
    upstream.post("/chat/completions").respond(
        307, headers={"Location": "http://169.254.169.254/latest/meta-data"})
    resp = await gateway.client.post(URL, json=chat())
    assert resp.status_code == 502
    (step,) = await gateway.steps()
    assert step["status"] == "upstream_error" and "redirect refused" in step["error"]


def test_demo_key_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    demo = make_config(tmp_path, gateway_keys=[{"id": "demo", "key_sha256": DEMO_KEY_SHA256}])
    with caplog.at_level(logging.WARNING, logger="agentgate"):
        warn_on_demo_key(make_config(tmp_path))
        assert not caplog.records
        warn_on_demo_key(demo)
    (record,) = caplog.records
    assert record.levelno == logging.WARNING and "SECURITY WARNING" in record.getMessage()
