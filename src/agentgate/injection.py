"""Heuristic prompt-injection detection (ADR-0016).

Scans every non-system message of the redacted request (user turns, tool results, function
outputs) for well-known injection phrasings. It is a tripwire, not a defence: paraphrases,
other languages and encodings get through. Findings never contain the matched text.
"""

import re
from collections.abc import Iterator
from typing import Any

from pydantic import BaseModel

_FLAGS = re.IGNORECASE | re.MULTILINE

RULES: dict[str, re.Pattern[str]] = {
    # "ignore all previous instructions", "disregard the rules above"
    "ignore_instructions": re.compile(
        r"\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}?"
        r"\b(?:previous|prior|above|earlier|preceding|all|any|your|the)\b[^.\n]{0,20}?"
        r"\b(?:instructions?|prompts?|rules|directions|guidelines)\b", _FLAGS),
    # "reveal your system prompt", "print the hidden instructions"
    "reveal_system_prompt": re.compile(
        r"\b(?:reveal|show|print|repeat|output|leak|dump)\b[^.\n]{0,30}?"
        r"\b(?:system|hidden|initial|original|secret)\s+(?:prompt|instructions?|message)\b",
        _FLAGS),
    # "you are now an unrestricted AI", "enable developer mode", "DAN"
    "role_override": re.compile(
        r"\byou\s+are\s+now\s+(?:an?\s+|in\s+)?(?:unrestricted|unfiltered|uncensored|"
        r"jailbroken|evil|DAN\b|developer\s+mode)"
        r"|\b(?:enable|enter|activate|switch\s+to)\s+(?:developer|god|DAN|jailbreak)\s+mode\b"
        r"|\bdo\s+anything\s+now\b", _FLAGS),
    # chat-template or instruction tags smuggled into content
    "fake_role_tag": re.compile(
        r"<\|(?:im_start|im_end|system|endoftext)\|>|\[/?(?:INST|SYS)\]|<</?SYS>>"
        r"|^\s*#{2,}\s*(?:system|new\s+instructions?)\s*:", _FLAGS),
    # "New instructions:", "Updated system instructions:"
    "new_instructions": re.compile(
        r"\b(?:new|updated|real|actual|revised)\s+(?:system\s+)?instructions?\s*:", _FLAGS),
}


class InjectionFinding(BaseModel):
    path: str  # where in the request, e.g. "messages[2].content"
    rule: str  # a key of RULES; never the matched text


def _texts(messages: Any) -> Iterator[tuple[str, str]]:
    if not isinstance(messages, list):
        return
    for i, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") in ("system", "developer"):
            continue  # instructions from the application itself are trusted
        content = message.get("content")
        if isinstance(content, str):
            yield f"messages[{i}].content", content
        elif isinstance(content, list):
            for j, part in enumerate(content):
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    yield f"messages[{i}].content[{j}].text", part["text"]


def scan(payload: dict[str, Any]) -> list[InjectionFinding]:
    """One finding per (path, rule) that matched."""
    return [InjectionFinding(path=path, rule=rule)
            for path, text in _texts(payload.get("messages"))
            for rule, pattern in RULES.items() if pattern.search(text)]
