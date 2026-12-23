"""Replay (ADR-0005, ADR-0015): strict cassette, mismatch, rerun linking, admin endpoint."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from agentgate.replay import REPLAY_HEADER, REPLAY_MODE_HEADER, REPLAY_MODEL_HEADER
from tests.conftest import ADMIN_KEY, Gateway, chat, chunk, make_config, open_gateway, sse

URL = "/v1/chat/completions"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
SRC = "src"
EMAIL = "email jane@example.com"


def config(tmp_path: Path) -> Any:
    base = make_config(tmp_path).model_dump()
    base["models"]["denied"] = {"provider": "mock", "model": "mock-9"}
    base["policy"] = {"rules": [{"name": "no-denied", "effect": "deny", "models": ["denied"]}]}
    return type(make_config(tmp_path)).model_validate(base)


def upstream_reply(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    if body.get("stream"):
        return httpx.Response(200, content=sse(chunk("str"), chunk("eamed", finish="stop"),
                                               chunk(usage={"prompt_tokens": 3,
                                                            "completion_tokens": 2})))
    return httpx.Response(200, json={
        "id": "r1", "model": "gpt-x-0613", "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "upstream says hi"},
                     "finish_reason": "stop"}]})


SOURCE_CALLS = [
    chat(model="mock", text=EMAIL),
    chat(model="strong", text="hi"),
    chat(model="mock", text=EMAIL),  # same request again: second occurrence of one hash
    chat(model="denied"),  # policy_denied step
    chat(stream=True, model="strong", text="stream please"),
]


async def record_source(gw: Gateway) -> list[dict[str, Any]]:
    for body in SOURCE_CALLS:
        resp = await gw.client.post(URL, json=body, headers={"X-AgentGate-Run": SRC})
        await resp.aread()
    await gw.state.recorder.flush()
    return gw.state.store.fetch_steps(SRC, "test-agent")


async def admin_replay(gw: Gateway, body: dict[str, Any], run: str = SRC) -> httpx.Response:
    return await gw.client.post(f"/admin/runs/test-agent/{run}/replay", json=body, headers=ADMIN)


async def test_source_steps_carry_redacted_hashes(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    upstream.post("/chat/completions").mock(side_effect=upstream_reply)
    async with open_gateway(config(tmp_path)) as gw:
        steps = await record_source(gw)
    assert [s["status"] for s in steps] == ["ok", "ok", "ok", "policy_denied", "ok"]
    assert all(s["request_hash"] and len(s["request_hash"]) == 64 for s in steps)
    assert steps[0]["request_hash"] == steps[2]["request_hash"]
    assert "jane@example.com" not in steps[0]["request_json"]


async def test_strict_replay_is_identical_twenty_times_and_offline(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=upstream_reply)
    async with open_gateway(config(tmp_path)) as gw:
        source = await record_source(gw)
        calls_before = route.call_count
        for _ in range(20):
            resp = await admin_replay(gw, {"mode": "strict"})
            result = resp.json()
            assert resp.status_code == 200, result
            assert (result["identical"], result["steps"], result["changes"]) == (True, 5, [])
            replayed = gw.state.store.fetch_steps(result["run_id"], "test-agent")
            assert [s["response_json"] for s in replayed[:4]] == [
                s["response_json"] for s in source[:4]]
            assert [s["status"] for s in replayed] == [s["status"] for s in source]
            assert all(s["cost_usd"] == 0 and s["provider"] == "replay" for s in replayed)
        run = (await gw.client.get(f"/admin/runs/test-agent/{result['run_id']}",
                                   headers=ADMIN)).json()["run"]
    assert route.call_count == calls_before  # strict never reaches a provider
    assert (run["replay_of_run_id"], run["replay_mode"]) == (SRC, "strict")


async def test_strict_replay_of_policy_denied_step_returns_recorded_denial(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    upstream.post("/chat/completions").mock(side_effect=upstream_reply)
    async with open_gateway(config(tmp_path)) as gw:
        source = await record_source(gw)
        headers = {REPLAY_HEADER: SRC, "X-AgentGate-Run": "r2"}
        for body in SOURCE_CALLS[:3]:
            await gw.client.post(URL, json=body, headers=headers)
        resp = await gw.client.post(URL, json=SOURCE_CALLS[3], headers=headers)
        streamed = await gw.client.post(URL, json=SOURCE_CALLS[4], headers=headers)
        replayed = await gw.steps()
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "policy_denied"
    assert replayed[-2]["error"] == source[3]["error"]
    assert streamed.status_code == 200 and streamed.text.endswith("data: [DONE]\n\n")
    assert '"content": "streamed"' in streamed.text


async def test_strict_mismatch_fails_clearly(tmp_path: Path, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").mock(side_effect=upstream_reply)
    async with open_gateway(config(tmp_path)) as gw:
        source = await record_source(gw)
        headers = {REPLAY_HEADER: SRC, "X-AgentGate-Run": "r3"}
        changed = await gw.client.post(URL, json=chat(model="mock", text="different prompt"),
                                       headers=headers)
        for _ in range(2):
            await gw.client.post(URL, json=SOURCE_CALLS[0], headers=headers)
        extra = await gw.client.post(URL, json=SOURCE_CALLS[0], headers=headers)  # 3rd: none left
        steps = gw.state.store.fetch_steps("r3", "test-agent") if await gw.steps() else []
    error = changed.json()["error"]
    assert changed.status_code == 409 and error["code"] == "replay_miss"
    assert error["seq"] == source[0]["seq"] and error["expected_hash"] == source[0]["request_hash"]
    assert error["actual_hash"] != error["expected_hash"]
    assert extra.status_code == 409 and extra.json()["error"]["occurrence"] == 2
    assert [s["status"] for s in steps] == ["replay_miss", "ok", "ok", "replay_miss"]
    assert all(s["cost_usd"] == 0 for s in steps)


async def test_rerun_with_model_override_links_runs_for_diff(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=upstream_reply)
    async with open_gateway(config(tmp_path)) as gw:
        await record_source(gw)
        calls_before = route.call_count
        resp = await admin_replay(gw, {"mode": "rerun", "model": "mock"})
        result = resp.json()
        new_run = (await gw.client.get(f"/admin/runs/test-agent/{result['run_id']}",
                                       headers=ADMIN)).json()
        diff = await gw.client.get(
            f"/admin/runs/test-agent/{SRC}/diff/test-agent/{result['run_id']}", headers=ADMIN)
    assert resp.status_code == 200 and result["mode"] == "rerun" and result["steps"] == 5
    assert route.call_count == calls_before  # every call went to the overridden mock model
    assert (new_run["run"]["replay_of_run_id"], new_run["run"]["replay_mode"]) == (SRC, "rerun")
    assert {s["model_requested"] for s in new_run["steps"]} == {"mock"}
    denied = next(c for c in result["changes"] if c["source_status"] == "policy_denied")
    assert denied["status"] == "ok"  # the override turned the denied model into an allowed one
    assert diff.status_code == 200 and len(diff.json()["steps"]) == 5


async def test_rerun_without_override_goes_live(tmp_path: Path, upstream: respx.MockRouter) -> None:
    route = upstream.post("/chat/completions").mock(side_effect=upstream_reply)
    async with open_gateway(config(tmp_path)) as gw:
        await record_source(gw)
        before = route.call_count
        result = (await admin_replay(gw, {"mode": "rerun"})).json()
    assert route.call_count == before + 2 and result["identical"] is True


async def test_redaction_failed_steps_are_skipped(
    tmp_path: Path, upstream: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with open_gateway(config(tmp_path)) as gw:
        await gw.client.post(URL, json=chat(model="mock"), headers={"X-AgentGate-Run": SRC})
        assert gw.state.redactor is not None
        monkeypatch.setattr(gw.state.redactor, "redact_payload",
                            lambda _: (_ for _ in ()).throw(RuntimeError("boom")))
        await gw.client.post(URL, json=chat(model="mock"), headers={"X-AgentGate-Run": SRC})
        monkeypatch.undo()
        result = (await admin_replay(gw, {"mode": "strict"})).json()
    assert (result["skipped"], result["steps"], result["identical"]) == ([1], 1, False)


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ({REPLAY_HEADER: "bad id!"}, 400, "invalid_header"),
        ({REPLAY_HEADER: SRC, REPLAY_MODE_HEADER: "loose"}, 400, "invalid_header"),
        ({REPLAY_HEADER: SRC, REPLAY_MODEL_HEADER: "mock"}, 400, "invalid_header"),
        ({REPLAY_HEADER: "nope"}, 404, "replay_run_not_found"),
    ],
)
async def test_replay_header_errors(
    tmp_path: Path, headers: dict[str, str], status: int, code: str
) -> None:
    async with open_gateway(config(tmp_path)) as gw:
        await gw.client.post(URL, json=chat(model="mock"), headers={"X-AgentGate-Run": SRC})
        await gw.state.recorder.flush()
        resp = await gw.client.post(URL, json=chat(model="mock"), headers=headers)
    assert (resp.status_code, resp.json()["error"]["code"]) == (status, code)


@pytest.mark.parametrize(
    ("run", "body", "status"),
    [
        ("nope", {"mode": "strict"}, 404),
        (SRC, {"mode": "strict", "model": "mock"}, 400),
        (SRC, {"mode": "sideways"}, 422),
    ],
)
async def test_admin_replay_errors(
    tmp_path: Path, run: str, body: dict[str, Any], status: int
) -> None:
    async with open_gateway(config(tmp_path)) as gw:
        await gw.client.post(URL, json=chat(model="mock"), headers={"X-AgentGate-Run": SRC})
        await gw.state.recorder.flush()
        assert (await admin_replay(gw, body, run)).status_code == status
        assert (await gw.client.post(f"/admin/runs/test-agent/{SRC}/replay",
                                     json={"mode": "strict"})).status_code == 401
