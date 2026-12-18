"""Token counting: provider-reported usage, or a chars/4 estimate."""

import math
from typing import Any, Literal

TokenSource = Literal["provider", "estimated"]


def estimate_tokens(chars: int) -> int:
    return math.ceil(chars / 4)


def message_chars(messages: list[Any]) -> int:
    total = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            total += sum(
                len(p["text"]) for p in content
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
    return total


def completion_chars(response: dict[str, Any] | None) -> int:
    total = 0
    for choice in (response or {}).get("choices") or []:
        msg = (choice.get("message") if isinstance(choice, dict) else None) or {}
        if isinstance(msg.get("content"), str):
            total += len(msg["content"])
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") or {}
            total += len(fn.get("name") or "") + len(fn.get("arguments") or "")
    return total


def count_tokens(
    messages: list[Any], response: dict[str, Any] | None
) -> tuple[int, int, TokenSource]:
    usage = (response or {}).get("usage")
    if isinstance(usage, dict):
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if isinstance(prompt, int) and isinstance(completion, int):
            return prompt, completion, "provider"
    return (
        estimate_tokens(message_chars(messages)),
        estimate_tokens(completion_chars(response)),
        "estimated",
    )
