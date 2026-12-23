"""Cassette replay primitives (ADR-0005, ADR-0015): canonical hashing, replay headers,
occurrence counting and re-streaming a recorded response.

Recorded requests are post-redaction, so replay never needs, or sees, the original values.
"""

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

REPLAY_HEADER = "X-AgentGate-Replay"
REPLAY_MODE_HEADER = "X-AgentGate-Replay-Mode"
REPLAY_MODEL_HEADER = "X-AgentGate-Replay-Model"
VOLATILE_FIELDS = frozenset({"user", "stream_options"})  # never part of the hash
_RUN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

ReplayMode = Literal["strict", "rerun"]


def request_hash(redacted: Mapping[str, Any], model_requested: str) -> str:
    """SHA-256 of the canonical, redacted client request (model as the client named it)."""
    canonical = {k: v for k, v in redacted.items() if k not in VOLATILE_FIELDS}
    canonical["model"] = model_requested
    text = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class ReplaySpec:
    source_run_id: str
    mode: ReplayMode
    model: str | None  # rerun only: send to this model alias instead

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> "ReplaySpec | None":
        """None when the request is not a replay; ValueError names the bad header."""
        source = headers.get(REPLAY_HEADER)
        if source is None:
            return None
        if not _RUN_RE.fullmatch(source):
            raise ValueError(f"{REPLAY_HEADER} must match [A-Za-z0-9_-]{{1,64}}")
        mode = headers.get(REPLAY_MODE_HEADER, "strict")
        if mode not in ("strict", "rerun"):
            raise ValueError(f"{REPLAY_MODE_HEADER} must be strict or rerun")
        model = headers.get(REPLAY_MODEL_HEADER)
        if model is not None and mode != "rerun":
            raise ValueError(f"{REPLAY_MODEL_HEADER} needs {REPLAY_MODE_HEADER}: rerun")
        return cls(source, "strict" if mode == "strict" else "rerun", model)


class Occurrences:
    """How many times a hash was already served in a replaying run (bounded, in memory)."""

    def __init__(self, capacity: int = 10_000) -> None:
        self._seen: OrderedDict[tuple[str, str, str], int] = OrderedDict()
        self._capacity = capacity

    async def take(self, key_id: str, run_id: str, digest: str) -> int:
        key = (key_id, run_id, digest)
        index = self._seen.pop(key, 0)
        self._seen[key] = index + 1
        while len(self._seen) > self._capacity:
            self._seen.popitem(last=False)
        return index


def sse_from(response: Mapping[str, Any]) -> bytes:
    """Re-stream a recorded (assembled) completion as OpenAI chunks; not byte-identical."""
    base = {"id": response.get("id"), "object": "chat.completion.chunk",
            "model": response.get("model")}
    events: list[dict[str, Any]] = []
    for choice in response.get("choices") or []:
        message = choice.get("message") or {}
        delta: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
        if message.get("tool_calls"):
            delta["tool_calls"] = [{**call, "index": i}
                                   for i, call in enumerate(message["tool_calls"])]
        events.append({**base, "choices": [{"index": choice.get("index", 0), "delta": delta,
                                            "finish_reason": choice.get("finish_reason")}]})
    if response.get("usage") is not None:
        events.append({**base, "choices": [], "usage": response["usage"]})
    body = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
    return body + b"data: [DONE]\n\n"
