"""Read-side shapes of stored traces, for the admin API, the UI and the run diff."""

import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel


class StepView(BaseModel):
    id: str
    seq: int
    model: str
    model_requested: str
    model_alias: str | None  # config alias called (after routing)
    route_rule: str | None  # why that model: rule, skips, fallback, or replay
    provider: str
    status: str
    http_status: int | None
    error: str | None
    started_at: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    latency_ms: int | None
    ttft_ms: int | None
    redactions: dict[str, int]  # entity_type -> count, never values
    injection: list[str] = []  # prompt-injection rules that matched (ADR-0016)
    response_secrets: dict[str, int] = {}  # secrets found in the output (ADR-0017)
    prompt: str  # post-redaction messages as "role: text" lines
    output: str  # assistant text, else the raw stored response


class RunSummary(BaseModel):
    id: str
    session_id: str
    gateway_key_id: str
    status: str  # ok | error
    step_count: int
    total_tokens: int
    total_cost_usd: float
    started_at: str
    ended_at: str | None
    duration_ms: int | None
    replay_of_run_id: str | None = None  # same key; set on replayed runs (ADR-0005)
    replay_mode: str | None = None


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # content parts: keep text, show the rest as JSON
        return "\n".join(p["text"] if isinstance(p, dict) and isinstance(p.get("text"), str)
                         else json.dumps(p) for p in content)
    return "" if content is None else json.dumps(content)


def prompt_text(request_json: str) -> str:
    request = json.loads(request_json)
    messages = request.get("messages")
    if not isinstance(messages, list):
        return json.dumps(request)
    return "\n".join(
        f"{m.get('role', '?')}: {_text(m.get('content'))}" if isinstance(m, dict) else json.dumps(m)
        for m in messages
    )


def output_text(response_json: str | None) -> str:
    if response_json is None:
        return ""
    response = json.loads(response_json)
    choices = response.get("choices") if isinstance(response, dict) else None
    if not choices or not isinstance(choices[0], dict):
        return response_json  # error bodies and unknown shapes, shown verbatim
    message = choices[0].get("message") or {}
    text = _text(message.get("content"))
    if message.get("tool_calls"):
        text = "\n".join(filter(None, [text, json.dumps(message["tool_calls"])]))
    return text


def step_view(
    row: dict[str, Any], redactions: dict[str, int], injection: list[str] | None = None,
    response_secrets: dict[str, int] | None = None,
) -> StepView:
    return StepView(
        id=row["id"], seq=row["seq"], model=row["model_used"] or row["model_requested"],
        model_requested=row["model_requested"], model_alias=row["model_alias"],
        route_rule=row["route_rule"],
        provider=row["provider"], status=row["status"], http_status=row["http_status"],
        error=row["error"], started_at=row["started_at"], prompt_tokens=row["prompt_tokens"],
        completion_tokens=row["completion_tokens"],
        total_tokens=row["prompt_tokens"] + row["completion_tokens"], cost_usd=row["cost_usd"],
        latency_ms=row["latency_ms"], ttft_ms=row["ttft_ms"], redactions=redactions,
        injection=injection or [], response_secrets=response_secrets or {},
        prompt=prompt_text(row["request_json"]), output=output_text(row["response_json"]),
    )


def run_summary(row: dict[str, Any]) -> RunSummary:
    duration = None
    if row["ended_at"]:
        delta = datetime.fromisoformat(row["ended_at"]) - datetime.fromisoformat(row["started_at"])
        duration = int(delta.total_seconds() * 1000)
    return RunSummary(duration_ms=duration, **{
        k: row[k] for k in ("id", "session_id", "gateway_key_id", "status", "step_count",
                            "total_tokens", "total_cost_usd", "started_at", "ended_at",
                            "replay_of_run_id", "replay_mode")})
