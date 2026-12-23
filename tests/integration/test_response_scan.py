"""Response-side secret scanning (ADR-0017): flag, redact, off; streams; config errors."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from pydantic import ValidationError

from tests.conftest import ADMIN_KEY, chat, chunk, make_config, open_gateway, sse

URL = "/v1/chat/completions"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
LEAK = "Use AKIAZ7QH3K9M2XW4PL6T and contact ops@example.com"


def reply(content: str) -> dict[str, Any]:
    return {"id": "r", "model": "gpt-x", "usage": {"prompt_tokens": 2, "completion_tokens": 9},
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}]}


async def run_once(tmp_path: Path, upstream: respx.MockRouter, mode: str,
                   stream: bool = False) -> tuple[httpx.Response, dict[str, Any], list[Any]]:
    if stream:
        upstream.post("/chat/completions").respond(
            200, content=sse(chunk("Use AKIAZ7QH3K9M2XW4"), chunk("PL6T now", finish="stop")))
    else:
        upstream.post("/chat/completions").respond(200, json=reply(LEAK))
    async with open_gateway(make_config(tmp_path, response_scan={"mode": mode})) as gw:
        resp = await gw.client.post(URL, json=chat(stream=stream),
                                    headers={"X-AgentGate-Run": "r1"})
        await resp.aread()
        await gw.state.recorder.flush()
        (step,) = gw.state.store.fetch_steps("r1", "test-agent")
        view = (await gw.client.get("/admin/runs/test-agent/r1", headers=ADMIN)).json()
    return resp, step, view["steps"]


async def test_flag_mode_records_without_changing_the_reply(
    tmp_path: Path, upstream: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    resp, step, (view,) = await run_once(tmp_path, upstream, "flag")
    assert resp.json()["choices"][0]["message"]["content"] == LEAK
    assert "AKIAZ7QH3K9M2XW4PL6T" in step["response_json"]
    assert view["response_secrets"] == {"AWS_KEY": 1}  # emails are not secrets
    assert view["redactions"] == {}  # request-side counts stay separate
    logged = [r.fields for r in caplog.records if r.getMessage() == "response.secret_detected"]
    assert logged == [{"step_id": step["id"], "path": "choices[0].message.content",
                       "entity_type": "AWS_KEY", "count": 1}]


async def test_redact_mode_hides_the_secret_from_client_and_trace(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    resp, step, (view,) = await run_once(tmp_path, upstream, "redact")
    content = resp.json()["choices"][0]["message"]["content"]
    assert content == "Use [AWS_KEY_1] and contact ops@example.com"
    assert "AKIAZ7QH3K9M2XW4PL6T" not in step["response_json"]
    assert view["response_secrets"] == {"AWS_KEY": 1}


async def test_redact_mode_on_streams_redacts_only_the_stored_copy(
    tmp_path: Path, upstream: respx.MockRouter
) -> None:
    resp, step, (view,) = await run_once(tmp_path, upstream, "redact", stream=True)
    assert "AKIAZ7QH3K9M2XW4" in resp.text  # chunks were already forwarded byte-exactly
    stored = json.loads(step["response_json"])["choices"][0]["message"]["content"]
    assert stored == "Use [AWS_KEY_1] now" and view["response_secrets"] == {"AWS_KEY": 1}


async def test_off_mode_skips_scanning(tmp_path: Path, upstream: respx.MockRouter) -> None:
    _, step, (view,) = await run_once(tmp_path, upstream, "off")
    assert view["response_secrets"] == {} and "AKIAZ7QH3K9M2XW4PL6T" in step["response_json"]


async def test_error_bodies_are_not_scanned(tmp_path: Path, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").respond(400, json={"error": {"message": LEAK}})
    async with open_gateway(make_config(tmp_path, response_scan={"mode": "redact"})) as gw:
        resp = await gw.client.post(URL, json=chat())
        (step,) = await gw.steps()
    assert resp.status_code == 400 and step["status"] == "upstream_error"


def test_unknown_response_detector_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="unknown detector 'nope'"):
        make_config(tmp_path, response_scan={"detectors": ["api_key", "nope"]})
