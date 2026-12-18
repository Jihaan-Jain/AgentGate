"""Deterministic offline provider for demos and tests.

The reply never echoes prompt content, so demo traces stay free of user data.
"""

import hashlib
import json
from collections.abc import AsyncGenerator
from typing import Any

from agentgate.providers.base import JSON, ByteStream
from agentgate.tokens import estimate_tokens, message_chars


def _reply(payload: JSON) -> str:
    messages = payload.get("messages") or []
    digest = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()[:8]
    return f"Mock reply {digest}: received {len(messages)} message(s)."


def _usage(payload: JSON, reply: str) -> JSON:
    prompt = estimate_tokens(message_chars(payload.get("messages") or []))
    completion = estimate_tokens(len(reply))
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion}


def _sse(obj: Any) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


class _StaticStream:
    def __init__(self, events: list[bytes]) -> None:
        self._events = events

    async def chunks(self) -> AsyncGenerator[bytes]:
        for event in self._events:
            yield event

    async def aclose(self) -> None:
        return None


class MockProvider:
    async def complete(self, payload: JSON) -> JSON:
        reply = _reply(payload)
        return {
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "created": 0,
            "model": payload.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                         "finish_reason": "stop"}],
            "usage": _usage(payload, reply),
        }

    async def open_stream(self, payload: JSON) -> ByteStream:
        reply = _reply(payload)
        base = {"id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": 0,
                "model": payload.get("model")}

        def chunk(delta: JSON, finish: str | None = None) -> bytes:
            choice = {"index": 0, "delta": delta, "finish_reason": finish}
            return _sse({**base, "choices": [choice]})

        first, *rest = reply.split(" ")
        events = [chunk({"role": "assistant", "content": first})]
        events += [chunk({"content": " " + word}) for word in rest]
        events.append(chunk({}, "stop"))
        if (payload.get("stream_options") or {}).get("include_usage"):
            events.append(_sse({**base, "choices": [], "usage": _usage(payload, reply)}))
        events.append(b"data: [DONE]\n\n")
        return _StaticStream(events)

    async def aclose(self) -> None:
        return None
