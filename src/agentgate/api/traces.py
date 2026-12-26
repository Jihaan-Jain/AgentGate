"""Read-only trace API for the UI, behind the admin key (ADR-0012).

Responses are HTML-safe JSON: `<`, `>` and `&` are escaped as \\u003c etc., so stored prompts
can't form markup even if a response is ever rendered as HTML.
"""

import base64
import binascii
import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from agentgate.auth import is_admin
from agentgate.diff import RunDiff, diff_runs
from agentgate.state import GatewayState
from agentgate.stats import Range, Stats, build
from agentgate.trace.store import RunFilter, SqlTraceStore
from agentgate.trace.views import RunSummary, StepView, run_summary, step_view


class SafeJSONResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        for char, escaped in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e")):
            text = text.replace(char, escaped)
        return text.encode()


def _state(request: Request) -> GatewayState:
    state: GatewayState = request.app.state.gateway
    return state


def require_admin(request: Request) -> None:
    admin_sha256 = _state(request).config.admin.key_sha256
    if admin_sha256 is None:
        raise HTTPException(503, "Admin API is disabled: set admin.key_sha256 in config.")
    if not is_admin(request.headers.get("authorization"), admin_sha256):
        raise HTTPException(401, "Invalid or missing admin key.",
                            headers={"WWW-Authenticate": "Bearer"})


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)],
                   default_response_class=SafeJSONResponse)


class RunPage(BaseModel):
    runs: list[RunSummary]
    next_cursor: str | None


class RunDetail(BaseModel):
    run: RunSummary
    steps: list[StepView]


def _encode_cursor(row: dict[str, Any]) -> str:
    last = [row["started_at"], row["gateway_key_id"], row["id"]]
    return base64.urlsafe_b64encode(json.dumps(last).encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, str, str]:
    try:
        started_at, key_id, run_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if all(isinstance(v, str) for v in (started_at, key_id, run_id)):
            return started_at, key_id, run_id
    except (ValueError, TypeError, binascii.Error):
        pass
    raise HTTPException(400, "Invalid cursor.")


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


@router.get("/runs")
def list_runs(
    request: Request,
    status: Literal["ok", "error"] | None = None,
    key: Annotated[str | None, Query(max_length=64)] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> RunPage:
    flt = RunFilter(status=status, key_id=key, since=_utc(since), until=_utc(until),
                    after=_decode_cursor(cursor) if cursor else None)
    rows = _state(request).store.list_runs(flt, limit + 1)
    page = rows[:limit]
    next_cursor = _encode_cursor(page[-1]) if len(rows) > limit else None
    return RunPage(runs=[run_summary(r) for r in page], next_cursor=next_cursor)


def _run(store: SqlTraceStore, key_id: str, run_id: str) -> RunDetail:
    rows = store.list_runs(RunFilter(run_id=run_id, key_id=key_id), 1)
    if not rows:
        raise HTTPException(404, "Run not found.")
    counts = store.redaction_counts(key_id, run_id)
    flagged = store.injection_rules(key_id, run_id)
    secrets = store.redaction_counts(key_id, run_id, "response")
    steps = [step_view(s, counts.get(s["id"], {}), flagged.get(s["id"]), secrets.get(s["id"]))
             for s in store.fetch_steps(run_id, key_id)]
    return RunDetail(run=run_summary(rows[0]), steps=steps)


# Runs are addressed by (gateway key id, run id): run IDs are client-chosen (ADR-0013).
@router.get("/runs/{key_id}/{run_id}")
def get_run(request: Request, key_id: str, run_id: str) -> RunDetail:
    return _run(_state(request).store, key_id, run_id)


@router.get("/runs/{key_id}/{run_id}/diff/{other_key_id}/{other_run_id}")
def diff(request: Request, key_id: str, run_id: str, other_key_id: str,
         other_run_id: str) -> RunDiff:
    store = _state(request).store
    left, right = _run(store, key_id, run_id), _run(store, other_key_id, other_run_id)
    return diff_runs((key_id, run_id), left.steps, (other_key_id, other_run_id), right.steps)


@router.get("/stats")
def stats(
    request: Request,
    range_: Annotated[Range, Query(alias="range")] = "24h",
    key: Annotated[str | None, Query(max_length=64)] = None,
) -> Stats:
    """Dashboard aggregates for one time range, optionally for one gateway key."""
    return build(_state(request).store, range_, key)
