"""Routing through the gateway: choice, policy and budget interaction, single fallback."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from agentgate.auth import hash_key
from tests.conftest import GATEWAY_KEY, UPSTREAM, Gateway, make_config, open_gateway

URL = "/v1/chat/completions"
AUTO = "agentgate/auto"
MODELS = {
    "cheap": {"provider": "up", "model": "gpt-cheap", "usd_per_1k_in": 0.1,
              "usd_per_1k_out": 0.2},
    "strong": {"provider": "up", "model": "gpt-x", "usd_per_1k_in": 1.0, "usd_per_1k_out": 2.0},
}
ROUTING = {
    "default": "cheap",
    "rules": [
        {"name": "forced", "when": {"route_header": "strong"}, "route": "strong"},
        {"name": "tools", "when": {"has_tools": True}, "route": "strong"},
        {"name": "long", "when": {"prompt_tokens_gt": 50}, "route": "strong"},
        {"name": "hard-words", "when": {"keywords": ["prove", "refactor"]}, "route": "strong"},
    ],
    "fallback": {"to": "strong"},
}
PROVIDERS = {"up": {"type": "openai_compat", "base_url": UPSTREAM, "connect_timeout": 1,
                    "read_timeout": 1}}


def config(tmp_path: Path, **over: Any) -> Any:
    return make_config(tmp_path, providers=PROVIDERS, models=MODELS,
                       **({"routing": ROUTING} | over))


def body(text: str = "hello", **extra: Any) -> dict[str, Any]:
    return {"model": AUTO, "messages": [{"role": "user", "content": text}], **extra}


def reply(model: str) -> dict[str, Any]:
    return {"model": model, "usage": {"prompt_tokens": 2, "completion_tokens": 2},
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}]}


def sent_models(route: respx.Route) -> list[str]:
    return [json.loads(c.request.content)["model"] for c in route.calls]


def echo(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=reply(json.loads(request.content)["model"]))


@pytest.mark.parametrize(
    ("kwargs", "headers", "alias", "rule"),
    [
        ({}, {}, "cheap", "default"),
        ({"text": "please refactor this"}, {}, "strong", "hard-words"),
        ({"text": "x" * 400}, {}, "strong", "long"),
        ({"tools": [{"type": "function", "function": {"name": "f"}}]}, {}, "strong", "tools"),
        ({}, {"X-AgentGate-Route": "strong"}, "strong", "forced"),
    ],
)
async def test_routes_easy_to_cheap_and_hard_to_strong(
    tmp_path: Path, upstream: respx.MockRouter, kwargs: dict, headers: dict, alias: str,
    rule: str,
) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=echo)
    text = kwargs.pop("text", "hello")
    async with open_gateway(config(tmp_path)) as gw:
        resp = await gw.client.post(URL, json=body(text, **kwargs), headers=headers)
        (step,) = await gw.steps()
    assert resp.status_code == 200
    assert sent_models(route) == [MODELS[alias]["model"]]
    assert (step["model_requested"], step["model_alias"], step["route_rule"]) == (AUTO, alias,
                                                                                 rule)
    assert step["model_used"] == MODELS[alias]["model"]


async def test_routed_request_is_redacted_before_keyword_matching(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=echo)
    rules = {**ROUTING, "rules": [{"name": "mail", "when": {"keywords": ["example"]},
                                   "route": "strong"}]}
    async with open_gateway(config(tmp_path, routing=rules)) as gw:
        await gw.client.post(URL, json=body("mail jane@example.com"))
    assert sent_models(route) == ["gpt-cheap"]  # the email became [EMAIL_1] before routing


async def test_policy_denied_model_is_never_chosen(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=echo)
    keys = [{"id": "test-agent", "key_sha256": hash_key(GATEWAY_KEY), "team": "ops"}]
    policy = {"rules": [{"name": "no-strong", "effect": "deny", "models": ["strong"]}]}
    async with open_gateway(config(tmp_path, gateway_keys=keys, policy=policy)) as gw:
        resp = await gw.client.post(URL, json=body("prove it"))
        (step,) = await gw.steps()
    assert resp.status_code == 200 and sent_models(route) == ["gpt-cheap"]
    assert step["route_rule"] == "hard-words; skipped strong policy"
    assert step["model_alias"] == "cheap"


async def test_all_candidates_denied_is_recorded(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=echo)
    policy = {"default": "deny", "rules": []}
    async with open_gateway(config(tmp_path, policy=policy)) as gw:
        resp = await gw.client.post(URL, json=body("prove it"))
        (step,) = await gw.steps()
    assert resp.status_code == 403 and not route.called
    assert step["status"] == "policy_denied"
    assert step["route_rule"] == "hard-words; skipped strong policy, cheap policy"


async def test_budget_downgrades_to_cheap_then_429(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=echo)
    # strong estimate: 3 in + 10 out = $0.023 > $0.01; cheap: $0.0023
    keys = [{"id": "test-agent", "key_sha256": hash_key(GATEWAY_KEY),
             "budget": {"max_cost_usd": 0.005}}]
    async with open_gateway(config(tmp_path, gateway_keys=keys)) as gw:
        async def call() -> int:
            code = (await gw.client.post(URL, json=body("prove this", max_tokens=10))).status_code
            # Postgres settles in the background (ADR-0018): until then the larger estimate
            # holds the budget. Wait for it, so each call sees the previous one's real cost.
            flush = getattr(gw.state.budgets, "flush", None)
            if flush is not None:
                await flush()
            return code

        first = await call()
        codes = [await call() for _ in range(6)]  # each settles at $0.0006: the 6th has no room
        steps = await gw.steps()
    assert first == 200 and sent_models(route)[0] == "gpt-cheap"
    assert steps[0]["route_rule"] == "hard-words; skipped strong budget_exceeded"
    assert codes[-1] == 429 and steps[-1]["status"] == "budget_exceeded"


async def test_rate_limit_stops_routing(tmp_path: Path, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").mock(side_effect=echo)
    keys = [{"id": "test-agent", "key_sha256": hash_key(GATEWAY_KEY), "budget": {"rpm": 1}}]
    async with open_gateway(config(tmp_path, gateway_keys=keys)) as gw:
        await gw.client.post(URL, json=body())
        resp = await gw.client.post(URL, json=body("prove"))
        steps = await gw.steps()
    assert resp.status_code == 429 and resp.json()["error"]["code"] == "rate_limit_exceeded"
    assert steps[-1]["route_rule"] == "hard-words; skipped strong rate_limited"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "failure",
    [httpx.ReadTimeout("slow"), httpx.ConnectError("down"), httpx.Response(503, json={})],
)
async def test_fallback_once_then_succeeds(
    tmp_path: Path, upstream: respx.MockRouter, stream: bool, failure: Any
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        if model == "gpt-cheap":
            if isinstance(failure, httpx.Response):
                return failure
            raise failure
        if stream:
            return httpx.Response(200, content=b'data: {"choices": []}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json=reply(model))
    route = upstream.post("/chat/completions").mock(side_effect=respond)
    async with open_gateway(config(tmp_path)) as gw:
        resp = await gw.client.post(URL, json=body(stream=stream))
        (step,) = await gw.steps()
    assert resp.status_code == 200
    assert sent_models(route) == ["gpt-cheap", "gpt-x"]
    assert step["status"] == "ok" and step["model_alias"] == "strong"
    assert step["route_rule"].startswith("default; fallback to strong after ")


async def test_fallback_never_loops(tmp_path: Path, upstream: respx.MockRouter) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=httpx.ReadTimeout("down"))
    async with open_gateway(config(tmp_path)) as gw:
        resp = await gw.client.post(URL, json=body())
        (step,) = await gw.steps()
    assert resp.status_code == 504
    assert sent_models(route) == ["gpt-cheap", "gpt-x"]  # exactly two attempts
    assert step["status"] == "timeout" and step["model_alias"] == "strong"


@pytest.mark.parametrize(
    ("text", "model", "failure", "calls"),
    [
        ("hello", AUTO, httpx.Response(400, json={"error": {"message": "bad"}}), 1),  # client error
        ("prove it", AUTO, httpx.ReadTimeout("t"), 1),  # already on the fallback model
        ("hello", "cheap", httpx.ReadTimeout("t"), 1),  # explicit model: no routing, no fallback
    ],
)
async def test_no_fallback_cases(
    tmp_path: Path, upstream: respx.MockRouter, text: str, model: str, failure: Any, calls: int
) -> None:
    route = upstream.post("/chat/completions")
    if isinstance(failure, httpx.Response):
        route.mock(return_value=failure)
    else:
        route.mock(side_effect=failure)
    async with open_gateway(config(tmp_path)) as gw:
        await gw.client.post(URL, json={**body(text), "model": model})
    assert route.call_count == calls


async def test_fallback_respects_policy(tmp_path: Path, upstream: respx.MockRouter) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=httpx.ReadTimeout("t"))
    policy = {"rules": [{"effect": "deny", "models": ["strong"]}]}
    async with open_gateway(config(tmp_path, policy=policy)) as gw:
        resp = await gw.client.post(URL, json=body())
    assert resp.status_code == 504 and sent_models(route) == ["gpt-cheap"]


async def test_auto_model_without_routing_is_unknown(gateway: Gateway) -> None:
    resp = await gateway.client.post(URL, json=body())
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "model_not_found"
