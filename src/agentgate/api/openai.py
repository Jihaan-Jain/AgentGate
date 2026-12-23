"""OpenAI-compatible endpoint: POST /v1/chat/completions."""

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from agentgate.auth import authenticate
from agentgate.backends import Budgets, StateUnavailable
from agentgate.budgets import Denied
from agentgate.config import ModelConfig
from agentgate.injection import InjectionFinding, scan
from agentgate.logs import log_event
from agentgate.metrics import Metrics
from agentgate.policy import Decision, evaluate
from agentgate.pricing import cost_usd
from agentgate.providers.base import (
    ByteStream,
    Provider,
    ProviderError,
    ProviderTimeout,
    UpstreamHTTPError,
)
from agentgate.redaction.engine import Redactor
from agentgate.replay import ReplaySpec, request_hash, sse_from
from agentgate.routing import ROUTE_HEADER, Features, fallback_reason, route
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
    model: ModelConfig | None  # None until a model is chosen
    messages: list[Any]
    recorder: Recorder
    budgets: Budgets
    started: float
    reservation: Any = None
    scanner: Redactor | None = None  # response secret scanning (ADR-0017)
    metrics: Metrics | None = None
    redact_output: bool = False
    scanned: bool = False

    def scan_response(self, response: dict[str, Any]) -> dict[str, Any]:
        """Scan the assistant choices once; return the redacted copy in redact mode."""
        choices = response.get("choices")
        if self.scanner is None or self.scanned or not isinstance(choices, list):
            return response
        self.scanned = True
        redacted, events = self.scanner.redact_payload({"choices": choices})
        self.step.response_redactions = events
        if events and self.redact_output:
            return {**response, "choices": redacted["choices"]}
        return response

    def use(self, alias: str, model: ModelConfig, reservation: Any) -> None:
        self.model, self.reservation = model, reservation
        self.step.model_alias, self.step.provider = alias, model.provider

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
            response = self.scan_response(response)
            step.response_json = json.dumps(response)
            model_used = response.get("model")
            step.model_used = model_used if isinstance(model_used, str) else None
        if billed and self.model is not None:
            prompt, completion, source = count_tokens(self.messages, response)
            step.prompt_tokens, step.completion_tokens, step.token_source = (
                prompt, completion, source)
            step.cost_usd = cost_usd(self.model, prompt, completion)
        if self.reservation is not None:
            self.budgets.settle(self.reservation, step.prompt_tokens + step.completion_tokens,
                                step.cost_usd)
        self.recorder.record(step)
        if self.metrics is not None:
            self.metrics.observe(step)
        for event in step.response_redactions:
            log_event("response.secret_detected", logging.WARNING, step_id=step.id,
                      path=event.path, entity_type=event.entity_type, count=event.count)
        for finding in step.injection_findings:
            log_event("injection.detected", logging.WARNING, step_id=step.id,
                      path=finding.path, rule=finding.rule)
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


def _id_from(headers: Mapping[str, str], header: str) -> str:
    value = headers.get(header)
    if value is None:
        return uuid.uuid4().hex
    if not _ID_RE.fullmatch(value):
        raise ValueError(header)
    return value


def _ids(step: Step) -> dict[str, str]:
    return {SESSION_HEADER: step.session_id, RUN_HEADER: step.run_id, STEP_HEADER: step.id}


class _TooLarge(Exception):
    pass


async def _read_body(request: Request, limit: int) -> bytes:
    """The body, refusing more than `limit` bytes without buffering the excess."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _TooLarge
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _TooLarge
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    state: GatewayState = request.app.state.gateway
    key_id = authenticate(request.headers.get("authorization"), state.config.gateway_keys)
    if key_id is None:
        return error_response(401, "invalid_api_key", "Invalid or missing gateway key.",
                              "authentication_error")
    try:
        raw = await _read_body(request, state.config.server.max_body_bytes)
    except _TooLarge:
        return error_response(413, "request_too_large",
                              f"Body exceeds {state.config.server.max_body_bytes} bytes.")
    try:
        body = json.loads(raw)
    except ValueError:
        body = None  # rejected by handle_chat, after the header checks
    return await handle_chat(state, key_id, body, request.headers)


def state_unavailable() -> JSONResponse:
    """Shared state (budgets, sequence numbers) is unreachable: refuse rather than serve
    without limits (ADR-0018). Clients should retry."""
    return error_response(503, "state_unavailable", "Gateway state is unavailable; retry.",
                          "server_error", {"Retry-After": "1"})


async def handle_chat(
    state: GatewayState, key_id: str, body: Any, headers: Mapping[str, str]
) -> Response:
    """Everything after authentication; also driven directly by admin replay."""
    try:
        return await _handle_chat(state, key_id, body, headers)
    except StateUnavailable:
        return state_unavailable()


async def _handle_chat(
    state: GatewayState, key_id: str, body: Any, headers: Mapping[str, str]
) -> Response:
    try:
        session_id, run_id = _id_from(headers, SESSION_HEADER), _id_from(headers, RUN_HEADER)
    except ValueError as exc:
        return error_response(400, "invalid_header", f"{exc} must match [A-Za-z0-9_-]{{1,64}}")
    try:
        replay = ReplaySpec.from_headers(headers)
    except ValueError as exc:
        return error_response(400, "invalid_header", str(exc))
    if replay is not None:
        if not await _io(state.store.run_exists, key_id, replay.source_run_id):
            return error_response(404, "replay_run_not_found",
                                  f"Run '{replay.source_run_id}' not found for this key.")
        if replay.model is not None and isinstance(body, dict):
            body = {**body, "model": replay.model}
    try:
        chat = ChatRequest.model_validate(body)
    except ValidationError:
        return error_response(400, "invalid_request", "Body must be a JSON chat request.")

    routing = state.config.routing
    routed = routing is not None and chat.model == routing.auto_model
    if not routed and (chat.model not in state.config.models
                       or state.config.models[chat.model].provider not in state.providers):
        return error_response(404, "model_not_found", f"Model '{chat.model}' is not available.")

    findings: list[InjectionFinding] = []  # filled after redaction; read by new_call

    async def new_call(alias: str | None, request_json: str, messages: list[Any],
                       events: list[Any]) -> _Call:
        model = state.config.models[alias] if alias else None
        step = Step(
            id=uuid.uuid4().hex, session_id=session_id, run_id=run_id,
            seq=await state.sequencer.next(key_id, run_id), gateway_key_id=key_id,
            provider=model.provider if model else "-", model_requested=chat.model,
            model_alias=alias, started_at=datetime.now(UTC), request_json=request_json,
            stream=chat.stream, redactions=events, injection_findings=findings,
            replay_of_run_id=replay.source_run_id if replay else None,
            replay_mode=replay.mode if replay else None,
        )
        return _Call(step, None, messages, state.recorder, state.budgets,  # use() sets model
                     time.perf_counter(),
                     scanner=state.response_scanner, metrics=state.metrics,
                     redact_output=state.config.response_scan.mode == "redact")

    # Redact first: nothing below (routing, provider, trace, logs) ever sees raw values.
    try:
        redacted, events = state.redactor.redact_payload(body) if state.redactor else (body, [])
    except Exception as exc:  # fail closed: never forward or store unredacted content
        error_type = type(exc).__name__  # never the message: it may quote the raw input
        log_event("redaction.failed", logging.ERROR, key_id=key_id, error_type=error_type)
        call = await new_call(None if routed else chat.model,
                        json.dumps({"model": chat.model, "withheld": "redaction failed"}), [], [])
        call.reject("redaction_failed", 500, f"redactor crashed: {error_type}")
        return error_response(500, "redaction_failed", "Request could not be redacted.",
                              "server_error", _ids(call.step))

    digest = request_hash(redacted, chat.model)
    mode = state.config.injection.mode
    findings = scan(redacted) if mode != "off" else []
    if findings and mode == "block":
        call = await new_call(None, json.dumps({**redacted, "model": chat.model}),
                              redacted["messages"], events)
        call.step.request_hash = digest
        rules = sorted({f.rule for f in findings})
        call.reject("injection_blocked", 400, f"prompt injection rules: {', '.join(rules)}")
        return error_response(400, "prompt_injection_detected",
                              f"Request blocked by prompt-injection rules: {', '.join(rules)}.",
                              headers=_ids(call.step))
    if replay is not None and replay.mode == "strict":
        call = await new_call(None, json.dumps({**redacted, "model": chat.model}),
                              redacted["messages"], events)
        call.step.request_hash = digest
        return await _serve_cassette(state, call, replay.source_run_id)

    rule: str | None = None
    candidates: tuple[str, ...] = (chat.model,)
    if routing is not None and routed:
        chosen_route = route(routing, Features.of(redacted, headers.get(ROUTE_HEADER)))
        rule = chosen_route.rule
        candidates = tuple(a for a in chosen_route.candidates
                           if state.config.models[a].provider in state.providers)
        if not candidates:
            return error_response(404, "model_not_found",
                                  f"No enabled model for route '{rule}'.")
    messages: list[Any] = redacted["messages"]
    call = await new_call(candidates[0], json.dumps({**redacted, "model": chat.model}),
                          messages, events)
    call.step.request_hash = digest
    headers = _ids(call.step)

    team = state.config.key(key_id).team
    estimate = (estimate_tokens(message_chars(messages)),
                _max_tokens(body) or state.budgets.completion_estimate(key_id))
    skipped: list[str] = []
    denial: Decision | Denied | None = None
    for alias in candidates:
        try:
            reservation, denied = await _admit(state, key_id, team, alias, estimate)
        except StateUnavailable:
            call.reject("state_unavailable", 503, "shared state unavailable")
            return state_unavailable()
        if denied is None:
            call.use(alias, state.config.models[alias], reservation)
            break
        skipped.append(f"{alias} {'policy' if isinstance(denied, Decision) else denied.status}")
        if denial is None or isinstance(denial, Decision):  # report budget over policy
            denial = denied
        if isinstance(denied, Denied) and denied.status == "rate_limited":
            break  # per request, not per model: no other candidate can help
    call.step.route_rule = _rule_note(rule, skipped)
    if call.model is None:  # every candidate was refused
        if isinstance(denial, Denied):
            call.reject(denial.status, 429, denial.message)
            log_event("budget.denied", key_id=key_id, reason=denial.code,
                      retry_after=denial.retry_after)
            return error_response(429, denial.code, denial.message, "rate_limit_error",
                                  {**headers, "Retry-After": str(denial.retry_after)})
        reason = denial.reason if denial is not None else "no model allowed"
        call.reject("policy_denied", 403, reason)
        return error_response(403, "policy_denied", reason, "permission_error", headers)

    payload = {**redacted, "model": call.model.model}
    if chat.stream and "stream_options" not in body:
        payload["stream_options"] = {"include_usage": True}
    call.step.request_json = json.dumps(payload)
    fallback = None
    if routing is not None and routed and routing.fallback is not None:
        to = routing.fallback.to
        if to != call.step.model_alias and state.config.models[to].provider in state.providers:
            fallback = _Fallback(state, key_id, team, to, list(routing.fallback.on_errors),
                                 estimate)
    provider = state.providers[call.model.provider]
    if chat.stream:
        return await _stream(provider, payload, call, headers, fallback)
    return await _complete(provider, payload, call, headers, fallback)


async def _io(fn: Any, *args: Any) -> Any:
    """Run a blocking store call off the event loop."""
    return await asyncio.to_thread(fn, *args)


async def _serve_cassette(state: GatewayState, call: _Call, source_run_id: str) -> Response:
    """Strict replay: answer from the source run's recording, never from a provider."""
    step, headers = call.step, _ids(call.step)
    digest = step.request_hash or ""
    occurrence = await state.occurrences.take(step.gateway_key_id, step.run_id, digest)
    recorded = await _io(state.store.fetch_steps_by_hash, step.gateway_key_id, source_run_id,
                         digest)
    if occurrence >= len(recorded):
        source = await _io(state.store.fetch_steps, source_run_id, step.gateway_key_id)
        expected = next((s for s in source if s["seq"] == step.seq), None)
        detail = {"seq": step.seq, "actual_hash": digest, "occurrence": occurrence,
                  "expected_hash": expected["request_hash"] if expected else None}
        call.reject("replay_miss", 409, json.dumps(detail))
        message = (f"No recorded response in run '{source_run_id}' for this request "
                   f"(seq {step.seq}, occurrence {occurrence}).")
        body = {"error": {"message": message, "type": "invalid_request_error",
                          "code": "replay_miss", **detail}}
        return JSONResponse(body, status_code=409, headers=headers)
    rec = recorded[occurrence]
    step.status, step.http_status, step.error = rec["status"], rec["http_status"], rec["error"]
    step.provider = "replay"
    step.model_alias, step.model_used = rec["model_alias"], rec["model_used"]
    step.route_rule = f"replay strict of seq {rec['seq']}"
    step.response_json = rec["response_json"]
    call.finish(None, billed=False)  # nothing was spent: zero tokens and cost
    response = json.loads(rec["response_json"]) if rec["response_json"] else None
    if rec["status"] != "ok" or response is None:
        body = response if isinstance(response, dict) else {"error": {
            "message": rec["error"] or rec["status"], "type": "replayed_error",
            "code": rec["status"]}}
        return JSONResponse(body, status_code=rec["http_status"] or 500, headers=headers)
    if step.stream:
        return Response(sse_from(response), media_type="text/event-stream", headers=headers)
    return JSONResponse(response, headers=headers)


def _rule_note(rule: str | None, skipped: list[str]) -> str | None:
    if not skipped:
        return rule
    return f"{rule or 'direct'}; skipped {', '.join(skipped)}"


async def _admit(
    state: GatewayState, key_id: str, team: str | None, alias: str, estimate: tuple[int, int]
) -> tuple[Any, Decision | Denied | None]:
    """Policy, then budget, for one candidate model. Returns (reservation, denial)."""
    decision = evaluate(state.config.policy, key_id, team, alias)
    if not decision.allowed:
        return None, decision
    model = state.config.models[alias]
    verdict = await state.budgets.admit(key_id, sum(estimate), cost_usd(model, *estimate))
    if isinstance(verdict, Denied):
        return None, verdict
    return verdict, None


@dataclass
class _Fallback:
    """One escalation to `alias` after a retryable failure, before any byte reached the client."""

    state: GatewayState
    key_id: str
    team: str | None
    alias: str
    on: list[str]
    estimate: tuple[int, int]

    async def switch(
        self, call: _Call, payload: dict[str, Any], exc: ProviderError
    ) -> tuple[Provider, dict[str, Any]] | None:
        reason = fallback_reason(exc)
        if reason is None or reason not in self.on:
            return None
        try:
            reservation, denied = await _admit(self.state, self.key_id, self.team,
                                               self.alias, self.estimate)
        except StateUnavailable:  # no shared state: keep the original error, no escalation
            return None
        if denied is not None:
            return None
        if call.reservation is not None and call.model is not None:
            # the failed attempt may still have consumed the prompt: bill that estimate
            prompt = self.estimate[0]
            call.budgets.settle(call.reservation, prompt, cost_usd(call.model, prompt, 0))
        model = self.state.config.models[self.alias]
        call.use(self.alias, model, reservation)
        call.step.route_rule = f"{call.step.route_rule}; fallback to {self.alias} after {reason}"
        payload = {**payload, "model": model.model}
        call.step.request_json = json.dumps(payload)
        log_event("routing.fallback", step_id=call.step.id, model=self.alias, reason=reason)
        return self.state.providers[model.provider], payload


async def _complete(
    provider: Provider, payload: dict[str, Any], call: _Call, headers: dict[str, str],
    fallback: _Fallback | None = None,
) -> Response:
    response: dict[str, Any] | None = None
    try:
        try:
            response = await provider.complete(payload)
        except ProviderError as exc:
            switched = await fallback.switch(call, payload, exc) if fallback else None
            if switched is None:
                raise
            provider, payload = switched
            response = await provider.complete(payload)  # second and last attempt
        call.step.status, call.step.http_status = "ok", 200
        response = call.scan_response(response)  # redact mode: the client never sees it
        return JSONResponse(response, headers=headers)
    except BaseException as exc:
        response, reply = _handle_error(exc, call, headers)
        if reply is None:
            raise
        return reply
    finally:
        call.finish(response)


async def _stream(
    provider: Provider, payload: dict[str, Any], call: _Call, headers: dict[str, str],
    fallback: _Fallback | None = None,
) -> Response:
    try:
        try:
            upstream = await provider.open_stream(payload)
        except ProviderError as exc:
            switched = await fallback.switch(call, payload, exc) if fallback else None
            if switched is None:
                raise
            provider, payload = switched
            upstream = await provider.open_stream(payload)  # second and last attempt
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
