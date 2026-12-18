"""Non-streaming and streaming through the gateway."""

import json
import logging

import pytest
import respx

from agentgate.logs import JsonFormatter
from tests.conftest import GATEWAY_KEY, Gateway, chat, chunk, sse

URL = "/v1/chat/completions"


async def test_healthz(gateway: Gateway) -> None:
    resp = await gateway.client.get("/healthz")
    assert resp.json() == {"status": "ok", "trace_dropped": 0, "trace_failed": 0}


async def test_non_stream_mock_records_provider_usage(gateway: Gateway) -> None:
    resp = await gateway.client.post(URL, json=chat(model="mock"))
    assert resp.status_code == 200
    assert resp.json()["object"] == "chat.completion"
    (step,) = await gateway.steps()
    assert step["status"] == "ok" and step["token_source"] == "provider"
    assert step["model_requested"] == "mock" and step["model_used"] == "mock-1"
    assert step["latency_ms"] is not None and step["stream"] == 0
    assert step["id"] == resp.headers["x-agentgate-step"]


async def test_non_stream_upstream_estimates_tokens_and_cost(
    gateway: Gateway, upstream: respx.MockRouter
) -> None:
    body = {"model": "gpt-x-0613", "choices": [{"index": 0, "message": {
        "role": "assistant", "content": "12345678"}, "finish_reason": "stop"}]}
    route = upstream.post("/chat/completions").respond(200, json=body)
    resp = await gateway.client.post(URL, json=chat(text="abcdefgh"))
    assert resp.json() == body
    assert json.loads(route.calls.last.request.content)["model"] == "gpt-x"
    (step,) = await gateway.steps()
    assert (step["prompt_tokens"], step["completion_tokens"]) == (2, 2)
    assert step["token_source"] == "estimated"
    assert step["cost_usd"] == pytest.approx(0.006)  # 2*1/1000 + 2*2/1000


async def test_stream_mock(gateway: Gateway) -> None:
    resp = await gateway.client.post(URL, json=chat(stream=True, model="mock"))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.content.endswith(b"data: [DONE]\n\n")
    (step,) = await gateway.steps()
    assert step["status"] == "ok" and step["token_source"] == "provider"
    assert step["ttft_ms"] is not None
    assert json.loads(step["request_json"])["stream_options"] == {"include_usage": True}
    assert json.loads(step["response_json"])["choices"][0]["message"]["content"]


async def test_stream_bytes_pass_through_unchanged(
    gateway: Gateway, upstream: respx.MockRouter
) -> None:
    body = b": ping\r\n\r\n" + sse(chunk("Hi"), chunk(" there", "stop"))
    upstream.post("/chat/completions").respond(
        200, content=body, headers={"content-type": "text/event-stream"})
    resp = await gateway.client.post(URL, json={**chat(stream=True), "stream_options": {}})
    assert resp.content == body
    (step,) = await gateway.steps()
    assert step["status"] == "ok"
    assert json.loads(step["request_json"])["stream_options"] == {}  # client's choice kept
    assert json.loads(step["response_json"])["choices"][0]["message"]["content"] == "Hi there"


async def test_session_and_run_headers_are_echoed_and_stored(gateway: Gateway) -> None:
    headers = {"X-AgentGate-Session": "sess_1", "X-AgentGate-Run": "run-1"}
    for _ in range(2):
        resp = await gateway.client.post(URL, json=chat(model="mock"), headers=headers)
        assert resp.headers["x-agentgate-run"] == "run-1"
    steps = await gateway.steps()
    assert [s["seq"] for s in steps] == [0, 1]
    assert {s["run_id"] for s in steps} == {"run-1"}


@pytest.mark.parametrize("stream", [False, True])
async def test_upstream_http_error_passes_through(
    gateway: Gateway, upstream: respx.MockRouter, stream: bool
) -> None:
    upstream.post("/chat/completions").respond(400, json={"error": {"message": "bad param"}})
    resp = await gateway.client.post(URL, json=chat(stream=stream))
    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == "bad param"
    (step,) = await gateway.steps()
    assert step["status"] == "upstream_error" and step["http_status"] == 400


@pytest.mark.parametrize(
    ("kwargs", "status", "code"),
    [
        ({"headers": {"Authorization": "Bearer nope"}}, 401, "invalid_api_key"),
        ({"headers": {"X-AgentGate-Run": "bad id!"}}, 400, "invalid_header"),
        ({"content": b"{not json"}, 400, "invalid_request"),
        ({"json": {"model": "mock"}}, 400, "invalid_request"),
        ({"json": chat(model="unknown")}, 404, "model_not_found"),
        ({"json": chat(model="disabled")}, 404, "model_not_found"),
    ],
)
async def test_rejected_requests_are_not_recorded(
    gateway: Gateway, kwargs: dict, status: int, code: str
) -> None:
    resp = await gateway.client.post(URL, **kwargs)
    assert resp.status_code == status
    assert resp.json()["error"]["code"] == code
    assert await gateway.steps() == []


async def test_logs_never_contain_prompt_or_keys(
    gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "PROMPT-SECRET-4111111111111111"
    with caplog.at_level(logging.DEBUG):
        await gateway.client.post(URL, json=chat(model="mock", text=secret))
        await gateway.client.post(URL, json=chat(model="mock", stream=True, text=secret))
        await gateway.steps()
    formatted = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    assert "step.finished" in formatted
    assert secret not in formatted and GATEWAY_KEY not in formatted
