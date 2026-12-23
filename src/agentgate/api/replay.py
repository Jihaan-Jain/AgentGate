"""Admin replay: re-drive a recorded run through the gateway as a new, linked run (ADR-0015).

Runs in-process via `handle_chat`, so no gateway key is needed: admin auth covers it, and the
replayed steps are billed (rerun) or not (strict) under the source run's gateway key.
"""

import asyncio
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.datastructures import Headers

from agentgate.api.openai import RUN_HEADER, SESSION_HEADER, handle_chat
from agentgate.api.traces import SafeJSONResponse, require_admin
from agentgate.replay import REPLAY_HEADER, REPLAY_MODE_HEADER, REPLAY_MODEL_HEADER, ReplayMode
from agentgate.state import GatewayState
from agentgate.trace.store import RunFilter
from agentgate.trace.views import output_text

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)],
                   default_response_class=SafeJSONResponse)


class ReplayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: ReplayMode = "strict"
    model: str | None = None  # rerun only: model alias (or the routing auto model)


class RunNotFoundError(Exception):
    pass


class StepChange(BaseModel):
    seq: int
    source_status: str
    status: str | None  # None: the step was not replayed (see `skipped`)
    output_changed: bool


class ReplayResult(BaseModel):
    key_id: str
    run_id: str
    replay_of_run_id: str
    mode: ReplayMode
    model: str | None
    steps: int
    skipped: list[int]  # seqs whose request was never stored (redaction failed)
    changes: list[StepChange]  # steps whose status or output differ from the source
    identical: bool  # every replayed step has the source's status and output


async def replay_run(
    state: GatewayState, key_id: str, source_run_id: str, mode: ReplayMode,
    model: str | None = None,
) -> ReplayResult:
    """Re-send each recorded (already redacted) request in seq order, then compare."""
    await state.recorder.flush()  # steps of a run that just finished may still be queued
    runs = await asyncio.to_thread(state.store.list_runs,
                                   RunFilter(run_id=source_run_id, key_id=key_id), 1)
    if not runs:
        raise RunNotFoundError(source_run_id)
    source = await asyncio.to_thread(state.store.fetch_steps, source_run_id, key_id)
    run_id = f"replay-{uuid.uuid4().hex[:16]}"
    skipped: list[int] = []
    for step in source:
        body: dict[str, Any] = json.loads(step["request_json"])
        if step["request_hash"] is None:  # redaction failed: only a placeholder was stored
            skipped.append(step["seq"])
            continue
        body["model"] = step["model_requested"]
        headers = {RUN_HEADER: run_id, SESSION_HEADER: runs[0]["session_id"],
                   REPLAY_HEADER: source_run_id, REPLAY_MODE_HEADER: mode}
        if model is not None:
            headers[REPLAY_MODEL_HEADER] = model
        response = await handle_chat(state, key_id, body, Headers(headers))
        if isinstance(response, StreamingResponse):  # drain so the step is recorded
            async for _ in response.body_iterator:
                pass
    await state.recorder.flush()
    replayed = await asyncio.to_thread(state.store.fetch_steps, run_id, key_id)
    by_source = [s for s in source if s["seq"] not in skipped]
    changes = []
    for old, new in zip(by_source, replayed, strict=False):
        output_changed = output_text(old["response_json"]) != output_text(new["response_json"])
        if old["status"] != new["status"] or output_changed:
            changes.append(StepChange(seq=old["seq"], source_status=old["status"],
                                      status=new["status"], output_changed=output_changed))
    changes += [StepChange(seq=old["seq"], source_status=old["status"], status=None,
                           output_changed=True) for old in by_source[len(replayed):]]
    return ReplayResult(
        key_id=key_id, run_id=run_id, replay_of_run_id=source_run_id, mode=mode, model=model,
        steps=len(replayed), skipped=skipped, changes=changes,
        identical=not changes and not skipped,
    )


@router.post("/runs/{key_id}/{run_id}/replay")
async def replay(request: Request, key_id: str, run_id: str, body: ReplayBody) -> ReplayResult:
    if body.model is not None and body.mode != "rerun":
        raise HTTPException(400, "model needs mode rerun.")
    state: GatewayState = request.app.state.gateway
    try:
        return await replay_run(state, key_id, run_id, body.mode, body.model)
    except RunNotFoundError:
        raise HTTPException(404, "Run not found.") from None
