"""OpenAI-compatible endpoint: POST /v1/chat/completions."""

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from agentgate.auth import authenticate
from agentgate.budgets import BudgetLedger, Denied, Reservation
from agentgate.config import ModelConfig
from agentgate.logs import log_event
from agentgate.policy import evaluate
from agentgate.pricing import cost_usd
from agentgate.providers.base import (
    ByteStream,
    Provider,
    ProviderError,
    ProviderTimeout,
    UpstreamHTTPError,
)
from agentgate.state import GatewayState
from agentgate.streaming import SSEAccumulator, sse_error_event
from agentgate.tokens import count_tokens, estimate_tokens, message_chars
from agentgate.trace.models import Step, StepStatus
from agentgate.trace.recorder import Recorder

SESSION_HEADER = "X-AgentGate-Session"
RUN_HEADER = "X-AgentGate-Run"
STEP_HEADER = "X-AgentGate-Step"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

router = APIRouter()


class ChatRequest(BaseModel):
    """Minimal validation; every other field is forwarded untouched."""

    model_config = ConfigDict(extra="allow")
    model: str
    messages: list[dict[str, Any]]
    stream: bool = False


def error_response(
    status: int, code: str, message: str, kind: str = "invalid_request_error",
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = {"error": {"message": message, "type": kind, "code": code}}
    return JSONResponse(body, status_code=status, headers=headers)


@dataclass
class _Call:
    """Accounting and recording for one in-flight step."""

    step: Step
    model: ModelConfig
    messages: list[Any]
    recorder: Recorder
    started: float
    reservation: Reservation | None = None

    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self.started) * 1000)

    def fail(self, status: StepStatus, error: str) -> None:
        self.step.status, self.step.error = status, error

    def reject(self, status: StepStatus, http_status: int, error: str) -> None:
        """Record a step that never reached the provider (no tokens, no cost)."""
        self.fail(status, error)
        self.step.http_status = http_status
        self.finish(None, billed=False)

    def finish(self, response: dict[str, Any] | None, billed: bool = True) -> None:
        step = self.step
        step.ended_at = datetime.now(UTC)
        step.latency_ms = self.elapsed_ms()
        if response is not None:
            step.response_json = json.dumps(response)
            model_used = response.get("model")
            step.model_used = model_used if isinstance(model_used, str) else None
        if billed:
            prompt, completion, source = count_tokens(self.messages, response)
            step.prompt_tokens, step.completion_tokens, step.token_source = (
                prompt, completion, source)
            step.cost_usd = cost_usd(self.model, prompt, completion)
        if self.reservation is not None:
            BudgetLedger.settle(self.reservation, step.prompt_tokens + step.completion_tokens,
                                step.cost_usd)
        self.recorder.record(step)
        for event in step.redactions:
            log_event("redaction.applied", step_id=step.id, path=event.path,
                      entity_type=event.entity_type, count=event.count, spans=event.spans)
        log_event(
            "step.finished", step_id=step.id, run_id=step.run_id, session_id=step.session_id,
            key_id=step.gateway_key_id, provider=step.provider, model=step.model_requested,
            status=step.status, http_status=step.http_status, stream=step.stream,
            latency_ms=step.latency_ms, ttft_ms=step.ttft_ms, prompt_tokens=step.prompt_tokens,
            completion_tokens=step.completion_tokens, token_source=step.token_source,
            cost_usd=step.cost_usd,
        )


def _max_tokens(body: dict[str, Any]) -> int | None:
    for field in ("max_completion_tokens", "max_tokens"):
        value = body.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _id_from(request: Request, header: str) -> str:
    value = request.headers.get(header)
    if value is None:
        return uuid.uuid4().hex
    if not _ID_RE.fullmatch(value):
        raise ValueError(header)
    return value


@router.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    state: GatewayState = request.app.state.gateway
    key_id = authenticate(request.headers.get("authorization"), state.config.gateway_keys)
    if key_id is None:
        return error_response(401, "invalid_api_key", "Invalid or missing gateway key.",
                              "authentication_error")
    try:
        session_id, run_id = _id_from(request, SESSION_HEADER), _id_from(request, RUN_HEADER)
    except ValueError as exc:
        return error_response(400, "invalid_header", f"{exc} must match [A-Za-z0-9_-]{{1,64}}")
    try:
        body = await request.json()
        chat = ChatRequest.model_validate(body)
    except (ValueError, ValidationError):
        return error_response(400, "invalid_request", "Body must be a JSON chat request.")

    model = state.config.models.get(chat.model)
    provider = state.providers.get(model.provider) if model else None
    if model is None or provider is None:
        return error_response(404, "model_not_found", f"Model '{chat.model}' is not available.")

    # Redact first: nothing below (provider, trace, logs) ever sees raw values.
    try:
        redacted, events = state.redactor.redact_payload(body) if state.redactor else (body, [])
    except Exception as exc:  # fail closed: never forward or store unredacted content
        log_event("redaction.failed", logging.ERROR, key_id=key_id, error_type=type(exc).__name__)
        return error_response(500, "redaction_failed", "Request could not be redacted.",
                              "server_error")
    payload = {**redacted, "model": model.model}
    if chat.stream and "stream_options" not in body:
        payload["stream_options"] = {"include_usage": True}
    messages: list[Any] = payload["messages"]
    step = Step(
        id=uuid.uuid4().hex, session_id=session_id, run_id=run_id,
        seq=state.sequencer.next(run_id), gateway_key_id=key_id, provider=model.provider,
        model_requested=chat.model, started_at=datetime.now(UTC),
        request_json=json.dumps(payload), stream=chat.stream, redactions=events,
    )
    call = _Call(step, model, messages, state.recorder, time.perf_counter())
    headers = {SESSION_HEADER: session_id, RUN_HEADER: run_id, STEP_HEADER: step.id}

    decision = evaluate(state.config.policy, key_id, state.config.key(key_id).team, chat.model)
    if not decision.allowed:
        call.reject("policy_denied", 403, decision.reason)
        return error_response(403, "policy_denied", decision.reason, "permission_error", headers)

    prompt_est = estimate_tokens(message_chars(messages))
    completion_est = _max_tokens(body) or state.budgets.completion_estimate(key_id)
    verdict = state.budgets.reserve(key_id, prompt_est + completion_est,
                                    cost_usd(model, prompt_est, completion_est))
    if isinstance(verdict, Denied):
        call.reject(verdict.status, 429, verdict.message)
        log_event("budget.denied", key_id=key_id, reason=verdict.code,
                  retry_after=verdict.retry_after)
        return error_response(429, verdict.code, verdict.message, "rate_limit_error",
                              {**headers, "Retry-After": str(verdict.retry_after)})
    call.reservation = verdict

    if chat.stream:
        return await _stream(provider, payload, call, headers)
    return await _complete(provider, payload, call, headers)


async def _complete(
    provider: Provider, payload: dict[str, Any], call: _Call, headers: dict[str, str]
) -> Response:
    response: dict[str, Any] | None = None
    try:
        response = await provider.complete(payload)
        call.step.status, call.step.http_status = "ok", 200
        return JSONResponse(response, headers=headers)
    except BaseException as exc:
        response, reply = _handle_error(exc, call, headers)
        if reply is None:
            raise
        return reply
    finally:
        call.finish(response)


async def _stream(
    provider: Provider, payload: dict[str, Any], call: _Call, headers: dict[str, str]
) -> Response:
    try:
        upstream = await provider.open_stream(payload)
    except BaseException as exc:
        response, reply = _handle_error(exc, call, headers)
        call.finish(response)
        if reply is None:
            raise
        return reply
    call.step.http_status = 200
    return StreamingResponse(_relay(upstream, call), media_type="text/event-stream",
                             headers=headers)


def _handle_error(
    exc: BaseException, call: _Call, headers: dict[str, str]
) -> tuple[dict[str, Any] | None, Response | None]:
    """Map a provider failure to (body to record, reply). Reply None means re-raise."""
    step = call.step
    if isinstance(exc, UpstreamHTTPError):
        call.fail("upstream_error", str(exc))
        step.http_status = exc.status_code
        return exc.body, JSONResponse(exc.body, status_code=exc.status_code, headers=headers)
    if isinstance(exc, ProviderTimeout):
        call.fail("timeout", f"upstream timeout: {exc}")
        step.http_status = 504
        return None, error_response(504, "upstream_timeout", "Upstream provider timed out.",
                                    "upstream_error", headers)
    if isinstance(exc, ProviderError):
        call.fail("upstream_error", f"upstream failure: {exc}")
        step.http_status = 502
        return None, error_response(502, "upstream_error", "Upstream provider failed.",
                                    "upstream_error", headers)
    if isinstance(exc, asyncio.CancelledError):
        call.fail("client_cancelled", "client disconnected")
    else:
        call.fail("internal_error", type(exc).__name__)
    return None, None


async def _relay(upstream: ByteStream, call: _Call) -> AsyncIterator[bytes]:
    """Tee the upstream SSE stream to the client and the accumulator (ADR-0004)."""
    acc = SSEAccumulator()
    chunks = upstream.chunks()
    try:
        async for chunk in chunks:
            if call.step.ttft_ms is None:
                call.step.ttft_ms = call.elapsed_ms()
            out, error = acc.feed(chunk)
            if out:
                yield out
            if error:
                call.fail("stream_error", error)
                yield sse_error_event(error, "stream_error")
                return
        out, error = acc.finish()
        if out:
            yield out
        if error or not acc.done:
            message = error or "upstream stream ended before [DONE]"
            call.fail("stream_error", message)
            yield sse_error_event(message, "stream_error")
            return
        call.step.status = "ok"
    except ProviderTimeout as exc:
        call.fail("timeout", f"upstream timeout: {exc}")
        yield sse_error_event("Upstream provider timed out.", "upstream_timeout")
    except ProviderError as exc:
        call.fail("stream_error", f"upstream connection lost: {exc}")
        yield sse_error_event("Upstream connection lost.", "stream_error")
    except (asyncio.CancelledError, GeneratorExit):
        call.fail("client_cancelled", "client disconnected")
        raise
    except Exception as exc:
        call.fail("internal_error", type(exc).__name__)
        raise
    finally:
        call.finish(acc.result())  # synchronous: runs even while being cancelled
        with anyio.CancelScope(shield=True):
            await chunks.aclose()
            await upstream.aclose()
