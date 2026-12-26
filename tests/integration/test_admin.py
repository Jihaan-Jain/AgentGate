"""Admin trace API, UI serving and UI security headers."""

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from agentgate.app import DEMO_ADMIN_SHA256, warn_on_demo_key
from agentgate.auth import hash_key
from agentgate.config import Config
from agentgate.redaction.engine import RedactionEvent
from agentgate.trace.models import Step
from agentgate.ui import CSP, STATIC
from tests.conftest import ADMIN_KEY, GATEWAY_KEY, Gateway, chat, make_config, open_gateway

ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def step(run: str, seq: int, at: datetime, **over: Any) -> Step:
    fields: dict[str, Any] = {
        "id": f"{run}-{seq}", "session_id": "sess", "run_id": run, "seq": seq,
        "gateway_key_id": "test-agent", "provider": "mock", "model_requested": "mock",
        "model_used": "mock-1", "started_at": at, "ended_at": at + timedelta(milliseconds=250),
        "request_json": json.dumps({"messages": [{"role": "user", "content": f"q{seq}"}]}),
        "response_json": json.dumps({"choices": [{"message": {"content": f"a{seq}"}}]}),
        "stream": False, "status": "ok", "http_status": 200, "prompt_tokens": 10,
        "completion_tokens": 5, "cost_usd": 0.001, "latency_ms": 250,
    }
    return Step(**(fields | over))


async def seed(gw: Gateway, steps: list[Step]) -> None:
    gw.state.store.write_steps(steps)


async def get(gw: Gateway, path: str, **params: Any) -> Any:
    resp = await gw.client.get(path, params=params, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- auth and access ---------------------------------------------------------------------

@pytest.mark.parametrize("headers", [
    {},                                                   # no key
    {"Authorization": f"Bearer {GATEWAY_KEY}"},           # a gateway key is not an admin key
    {"Authorization": "Bearer ag-admin-wrong"},           # wrong key
    {"Authorization": ADMIN_KEY},                         # missing Bearer scheme
])
@pytest.mark.parametrize("path", [
    "/admin/runs", "/admin/runs/test-agent/r1", "/admin/runs/test-agent/r1/diff/test-agent/r2",
    "/admin/stats",
])
async def test_admin_key_required(gateway: Gateway, headers: dict[str, str], path: str) -> None:
    await seed(gateway, [step("r1", 0, T0), step("r2", 0, T0)])
    gateway.client.headers.pop("Authorization")
    resp = await gateway.client.get(path, headers=headers)
    assert resp.status_code == 401
    assert "r1" not in resp.text and resp.headers["Content-Security-Policy"] == CSP


async def test_admin_disabled_without_key(tmp_path: Path) -> None:
    async with open_gateway(make_config(tmp_path, admin={})) as gw:
        resp = await gw.client.get("/admin/runs", headers=ADMIN)
    assert resp.status_code == 503 and "admin.key_sha256" in resp.json()["detail"]


async def test_client_allowlist_blocks_admin_and_ui_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = make_config(tmp_path, admin={"key_sha256": hash_key(ADMIN_KEY),
                                          "allow_clients": ["10.0.0.0/8"]})
    async with open_gateway(config) as gw:  # the test client connects from 127.0.0.1
        for path in ("/admin/runs", "/ui/", "/ui/app.js"):
            resp = await gw.client.get(path, headers=ADMIN)
            assert resp.status_code == 403, path
            assert resp.headers["Content-Security-Policy"] == CSP
        assert (await gw.client.post("/v1/chat/completions", json=chat(model="mock"))
                ).status_code == 200
        assert (await gw.client.get("/healthz")).status_code == 200
    denied = [r for r in caplog.records if r.getMessage() == "admin.client_denied"]
    assert denied and denied[0].fields == {"path": "/admin/runs", "client": "127.0.0.1"}


def test_admin_key_must_differ_from_gateway_keys(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="admin key must differ"):
        make_config(tmp_path, admin={"key_sha256": hash_key(GATEWAY_KEY)})
    with pytest.raises(ValidationError, match="not an IP address"):
        make_config(tmp_path, admin={"allow_clients": ["localhost"]})


def test_demo_admin_key_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config: Config = make_config(tmp_path, admin={"key_sha256": DEMO_ADMIN_SHA256})
    with caplog.at_level(logging.WARNING, logger="agentgate"):
        warn_on_demo_key(config)
    assert "demo admin key" in caplog.text


# --- runs list ---------------------------------------------------------------------------

async def test_pagination_walks_every_run_once(gateway: Gateway) -> None:
    # r0..r4 one minute apart; rA and rB share a start time to exercise the id tie-break.
    steps = [step(f"r{i}", 0, T0 + timedelta(minutes=i)) for i in range(5)]
    steps += [step("rA", 0, T0 - timedelta(minutes=1)), step("rB", 0, T0 - timedelta(minutes=1))]
    await seed(gateway, steps)
    seen, cursor, pages = [], None, 0
    while True:
        params: dict[str, Any] = {"limit": 3} | ({"cursor": cursor} if cursor else {})
        page = await get(gateway, "/admin/runs", **params)
        seen += [r["id"] for r in page["runs"]]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == ["r4", "r3", "r2", "r1", "r0", "rB", "rA"] and pages == 3


async def test_exact_page_has_no_next_cursor(gateway: Gateway) -> None:
    await seed(gateway, [step(f"r{i}", 0, T0 + timedelta(minutes=i)) for i in range(2)])
    page = await get(gateway, "/admin/runs", limit=2)
    assert len(page["runs"]) == 2 and page["next_cursor"] is None


@pytest.mark.parametrize("params", [{"cursor": "!!notbase64"}, {"cursor": "WzFd"},
                                    {"limit": 0}, {"limit": 201}, {"status": "weird"},
                                    {"since": "yesterday"}])
async def test_bad_list_params_rejected(gateway: Gateway, params: dict[str, Any]) -> None:
    resp = await gateway.client.get("/admin/runs", params=params, headers=ADMIN)
    assert resp.status_code in (400, 422)


async def test_run_summary_aggregates(gateway: Gateway) -> None:
    await seed(gateway, [step("r1", 0, T0), step("r1", 1, T0 + timedelta(seconds=2),
                                                 cost_usd=0.004, prompt_tokens=20)])
    (run,) = (await get(gateway, "/admin/runs"))["runs"]
    assert run == {
        "id": "r1", "session_id": "sess", "gateway_key_id": "test-agent", "status": "ok",
        "step_count": 2, "total_tokens": 40, "total_cost_usd": pytest.approx(0.005),
        "started_at": T0.isoformat(timespec="milliseconds"),
        "ended_at": (T0 + timedelta(seconds=2.25)).isoformat(timespec="milliseconds"),
        "duration_ms": 2250, "replay_of_run_id": None, "replay_mode": None,
    }


async def test_filters(gateway: Gateway) -> None:
    await seed(gateway, [
        step("ok1", 0, T0),
        step("bad", 0, T0 + timedelta(hours=1)),
        step("bad", 1, T0 + timedelta(hours=1, seconds=1), status="timeout"),
        step("other", 0, T0 + timedelta(hours=2), gateway_key_id="other-agent"),
    ])

    async def ids(**params: Any) -> list[str]:
        return [r["id"] for r in (await get(gateway, "/admin/runs", **params))["runs"]]

    assert await ids(status="error") == ["bad"]
    assert await ids(status="ok") == ["other", "ok1"]
    assert await ids(key="other-agent") == ["other"]
    assert await ids(key="nobody") == []
    assert await ids(since=(T0 + timedelta(minutes=30)).isoformat()) == ["other", "bad"]
    assert await ids(until=(T0 + timedelta(minutes=30)).isoformat()) == ["ok1"]
    # naive datetimes are read as UTC
    assert await ids(since="2026-12-01T12:30:00", until="2026-12-01T13:30:00") == ["bad"]
    assert await ids(status="ok", key="test-agent") == ["ok1"]


# --- run detail and diff -----------------------------------------------------------------

async def test_run_detail_orders_steps_and_summarises_redactions(gateway: Gateway) -> None:
    redacted = step("r1", 0, T0, redactions=[
        RedactionEvent(path="messages[0].content", entity_type="EMAIL", count=2, spans=[]),
        RedactionEvent(path="user", entity_type="EMAIL", count=1, spans=[]),
        RedactionEvent(path="messages[0].content", entity_type="PHONE", count=1, spans=[]),
    ])
    await seed(gateway, [step("r1", 2, T0 + timedelta(seconds=2), status="timeout",
                              response_json=None, latency_ms=None),
                         step("r1", 1, T0 + timedelta(seconds=1)), redacted])
    detail = await get(gateway, "/admin/runs/test-agent/r1")
    assert detail["run"]["status"] == "error"
    steps = detail["steps"]
    assert [s["seq"] for s in steps] == [0, 1, 2]
    assert steps[0]["redactions"] == {"EMAIL": 3, "PHONE": 1}
    assert steps[1]["redactions"] == {}
    assert steps[0] | {"redactions": None} == steps[0] | {
        "model": "mock-1", "status": "ok", "prompt_tokens": 10, "completion_tokens": 5,
        "total_tokens": 15, "cost_usd": 0.001, "latency_ms": 250, "prompt": "user: q0",
        "output": "a0", "redactions": None}
    assert steps[2]["status"] == "timeout" and steps[2]["output"] == ""


@pytest.mark.parametrize("path", ["/admin/runs/test-agent/nope",
                                  "/admin/runs/test-agent/nope/diff/test-agent/r1",
                                  "/admin/runs/test-agent/r1/diff/test-agent/nope"])
async def test_unknown_run_404(gateway: Gateway, path: str) -> None:
    await seed(gateway, [step("r1", 0, T0)])
    resp = await gateway.client.get(path, headers=ADMIN)
    assert resp.status_code == 404 and resp.json() == {"detail": "Run not found."}


async def test_diff_endpoint_through_gateway(gateway: Gateway) -> None:
    async def call(run: str, text: str) -> None:
        resp = await gateway.client.post("/v1/chat/completions", json=chat(model="mock",
                                         text=text), headers={"X-AgentGate-Run": run})
        assert resp.status_code == 200

    for text in ("plan", "search", "answer"):
        await call("base", text)
    for text in ("plan", "search harder"):
        await call("variant", text)
    await gateway.state.recorder.flush()
    d = await get(gateway, "/admin/runs/test-agent/base/diff/test-agent/variant")
    assert d["first_divergence"] == 1 and d["matched"] == 1
    assert (d["left_steps"], d["right_steps"]) == (3, 2)
    assert [s["first_divergence"] for s in d["steps"]] == [False, True, False]
    assert d["steps"][1]["changes"] == ["prompt", "output"]
    assert d["steps"][1]["right"]["prompt"] == "user: search harder"
    assert d["steps"][2]["changes"] == ["only_left"] and d["steps"][2]["right"] is None


async def test_redaction_failure_appears_in_trace(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(payload: dict[str, Any]) -> Any:
        raise RuntimeError("crash")
    monkeypatch.setattr(gateway.state.redactor, "redact_payload", boom)
    resp = await gateway.client.post("/v1/chat/completions", json=chat(model="mock"),
                                     headers={"X-AgentGate-Run": "rf"})
    assert resp.status_code == 500
    await gateway.state.recorder.flush()
    detail = await get(gateway, "/admin/runs/test-agent/rf")
    assert detail["run"]["status"] == "error"
    (only,) = detail["steps"]
    assert only["status"] == "redaction_failed" and only["prompt"] == (
        '{"model": "mock", "withheld": "redaction failed"}')


# --- XSS / log poisoning (THREAT_MODEL T7) -------------------------------------------------

PAYLOADS = [
    "<script>alert(1)</script>",
    '<img src=x onerror="alert(1)">',
    "</pre><svg onload=alert(1)>",
    "<a href=\"javascript:alert(1)\">x</a> & '\"",
]


async def test_stored_xss_comes_back_escaped(gateway: Gateway) -> None:
    text = "\n".join(PAYLOADS)
    resp = await gateway.client.post("/v1/chat/completions", json=chat(model="mock", text=text),
                                     headers={"X-AgentGate-Run": "xss"})
    assert resp.status_code == 200
    await gateway.state.recorder.flush()
    for path in ("/admin/runs/test-agent/xss",
                 "/admin/runs/test-agent/xss/diff/test-agent/xss", "/admin/runs"):
        api = await gateway.client.get(path, headers=ADMIN)
        assert api.status_code == 200
        assert api.headers["content-type"] == "application/json"
        assert api.headers["X-Content-Type-Options"] == "nosniff"
        assert api.headers["Content-Security-Policy"] == CSP
        assert not re.search(r"[<>&]", api.text)  # no raw markup characters at all
    assert "\\u003cscript\\u003e" in (await gateway.client.get(
        "/admin/runs/test-agent/xss", headers=ADMIN)).text
    # ...yet the JSON still decodes to the exact stored prompt
    detail = await get(gateway, "/admin/runs/test-agent/xss")
    assert detail["steps"][0]["prompt"] == f"user: {text}"


async def test_ui_served_with_strict_csp(gateway: Gateway) -> None:
    page = await gateway.client.get("/ui/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    csp = page.headers["Content-Security-Policy"]
    assert csp == CSP and "'unsafe-inline'" not in csp and "'unsafe-eval'" not in csp
    assert "script-src 'self'" in csp and "default-src 'none'" in csp
    assert page.headers["X-Frame-Options"] == "DENY"
    # every script is external; no inline handlers or style blocks
    assert re.findall(r"<script[^>]*>", page.text) == ['<script src="app.js" defer>']
    assert not re.search(r"\son\w+=|<style|style=", page.text)
    js = await gateway.client.get("/ui/app.js")
    assert js.status_code == 200 and js.headers["Content-Security-Policy"] == CSP
    assert (await gateway.client.get("/ui/app.css")).status_code == 200


def test_ui_js_has_no_html_sinks() -> None:
    source = (STATIC / "app.js").read_text(encoding="utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                 "new Function"):
        assert sink not in source


# --- run scoping (ADR-0013) --------------------------------------------------------------

async def test_two_keys_same_run_id_never_share_a_run(tmp_path: Path) -> None:
    other = "ag-other-key-9876543210"
    keys = [{"id": "test-agent", "key_sha256": hash_key(GATEWAY_KEY)},
            {"id": "other-agent", "key_sha256": hash_key(other)}]
    url, run = "/v1/chat/completions", {"X-AgentGate-Run": "shared"}
    async with open_gateway(make_config(tmp_path, gateway_keys=keys)) as gw:
        await gw.client.post(url, json=chat(model="mock", text="from a"), headers=run)
        await gw.client.post(url, json=chat(model="mock", text="from b"),
                             headers=run | {"Authorization": f"Bearer {other}"})
        await gw.client.post(url, json=chat(model="mock", text="a again"), headers=run)
        await gw.steps()
        runs = (await get(gw, "/admin/runs"))["runs"]
        a = await get(gw, "/admin/runs/test-agent/shared")
        b = await get(gw, "/admin/runs/other-agent/shared")
        only_b = (await get(gw, "/admin/runs", key="other-agent"))["runs"]
        d = await get(gw, "/admin/runs/test-agent/shared/diff/other-agent/shared")
    assert sorted((r["gateway_key_id"], r["id"], r["step_count"]) for r in runs) == [
        ("other-agent", "shared", 1), ("test-agent", "shared", 2)]
    assert [s["seq"] for s in a["steps"]] == [0, 1] and [s["seq"] for s in b["steps"]] == [0]
    assert "from b" not in json.dumps(a) and "from a" not in json.dumps(b)
    assert [(r["gateway_key_id"], r["id"]) for r in only_b] == [("other-agent", "shared")]
    assert (d["left_key_id"], d["right_key_id"], d["left_steps"], d["right_steps"]) == (
        "test-agent", "other-agent", 2, 1)


def test_old_schema_is_refused_with_a_clear_message(tmp_path: Path) -> None:
    import sqlite3

    from agentgate.trace.store import SchemaError, TraceStore
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY)")
    with pytest.raises(SchemaError, match="schema v0, which predates v2"):
        TraceStore(db)
    TraceStore(tmp_path / "new.db").close()
    TraceStore(tmp_path / "new.db").close()  # reopening a current DB is fine
