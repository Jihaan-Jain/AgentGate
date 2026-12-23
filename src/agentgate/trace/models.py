"""Pydantic models for trace records."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from agentgate.injection import InjectionFinding
from agentgate.redaction.engine import RedactionEvent
from agentgate.tokens import TokenSource

StepStatus = Literal[
    "ok", "timeout", "upstream_error", "stream_error", "client_cancelled", "internal_error",
    "policy_denied", "budget_exceeded", "rate_limited", "redaction_failed", "replay_miss",
    "injection_blocked", "state_unavailable",
]
# Steps that never reached a provider; they don't count toward budgets.
UNBILLED_STATUSES = (
    "policy_denied", "budget_exceeded", "rate_limited", "redaction_failed", "replay_miss",
    "injection_blocked", "state_unavailable")


class Step(BaseModel):
    """One LLM call. Mutable while the call is in flight, then recorded once."""

    id: str
    session_id: str
    run_id: str
    seq: int
    gateway_key_id: str
    provider: str
    model_requested: str  # what the client asked for, e.g. "agentgate/auto"
    model_alias: str | None = None  # config alias actually called (after routing/fallback)
    model_used: str | None = None
    route_rule: str | None = None
    started_at: datetime
    ended_at: datetime | None = None
    request_json: str
    request_hash: str | None = None
    response_json: str | None = None
    stream: bool
    status: StepStatus = "internal_error"
    http_status: int | None = None
    error: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    token_source: TokenSource = "estimated"  # noqa: S105  not a secret
    cost_usd: float = 0.0
    ttft_ms: int | None = None
    latency_ms: int | None = None
    redactions: list[RedactionEvent] = []
    injection_findings: list[InjectionFinding] = []
    response_redactions: list[RedactionEvent] = []  # secrets found in the output (ADR-0017)
    # Set on steps of a replayed run; stored on the run row (ADR-0005).
    replay_of_run_id: str | None = None
    replay_mode: Literal["strict", "rerun"] | None = None
