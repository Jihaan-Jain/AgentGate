"""First-match routing rules and single-step fallback (ADR-0006, ADR-0014).

Routing applies only when the client asks for `routing.auto_model` (default
`agentgate/auto`). It runs on the redacted payload, so keyword rules never see raw PII.
"""

import re
from dataclasses import dataclass
from typing import Any

from agentgate.config import RoutingConfig, When
from agentgate.providers.base import ProviderError, ProviderTimeout, UpstreamHTTPError
from agentgate.tokens import estimate_tokens, message_chars

ROUTE_HEADER = "X-AgentGate-Route"


def message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p["text"] for p in content
                        if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


@dataclass(frozen=True)
class Features:
    """What rules can look at. Cheap to compute, no model calls."""

    prompt_tokens: int
    has_tools: bool
    last_user_text: str
    route_header: str | None

    @classmethod
    def of(cls, payload: dict[str, Any], route_header: str | None) -> "Features":
        messages = payload.get("messages") or []
        last_user = next((m for m in reversed(messages)
                          if isinstance(m, dict) and m.get("role") == "user"), {})
        return cls(
            prompt_tokens=estimate_tokens(message_chars(messages)),
            has_tools=bool(payload.get("tools") or payload.get("functions")),
            last_user_text=message_text(last_user.get("content")),
            route_header=route_header.strip().lower() if route_header else None,
        )


def matches(when: When, f: Features) -> bool:
    """Every condition set in `when` must hold; `any` holds if one of its branches does."""
    checks = []
    if when.has_tools is not None:
        checks.append(f.has_tools == when.has_tools)
    if when.prompt_tokens_gt is not None:
        checks.append(f.prompt_tokens > when.prompt_tokens_gt)
    if when.prompt_tokens_lt is not None:
        checks.append(f.prompt_tokens < when.prompt_tokens_lt)
    if when.keywords is not None:
        pattern = r"\b(?:" + "|".join(re.escape(k.strip()) for k in when.keywords) + r")\b"
        checks.append(re.search(pattern, f.last_user_text, re.IGNORECASE) is not None)
    if when.route_header is not None:
        checks.append(f.route_header == when.route_header.strip().lower())
    if when.any is not None:
        checks.append(any(matches(branch, f) for branch in when.any))
    return all(checks)


@dataclass(frozen=True)
class Route:
    candidates: tuple[str, ...]  # model aliases in preference order
    rule: str  # matched rule name, or "default"


def route(cfg: RoutingConfig, f: Features) -> Route:
    """First matching rule wins; its target is tried first, then the default."""
    for i, rule in enumerate(cfg.rules):
        if matches(rule.when, f):
            candidates = tuple(dict.fromkeys((rule.route, cfg.default)))
            return Route(candidates, rule.name or f"rules[{i}]")
    return Route((cfg.default,), "default")


def fallback_reason(exc: BaseException) -> str | None:
    """The `routing.fallback.on` category of a provider failure, or None if not retryable."""
    if isinstance(exc, ProviderTimeout):
        return "timeout"
    if isinstance(exc, UpstreamHTTPError):
        return "upstream_error" if exc.status_code >= 500 or exc.status_code == 429 else None
    if isinstance(exc, ProviderError):
        return "connection_error"
    return None
