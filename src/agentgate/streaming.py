"""SSE accumulation with tolerant parsing (ADR-0004).

`feed` returns only complete lines, byte-for-byte as received, so the client sees the
upstream stream unchanged. Parsing stops at the first malformed data line.
"""

import json
from typing import Any

JSON = dict[str, Any]


def sse_error_event(message: str, code: str) -> bytes:
    payload = {"error": {"message": message, "type": "agentgate_error", "code": code}}
    return b"\ndata: " + json.dumps(payload).encode() + b"\n\n"


class _Choice:
    def __init__(self) -> None:
        self.content: list[str] = []
        self.tool_calls: dict[int, JSON] = {}
        self.finish_reason: str | None = None


class SSEAccumulator:
    def __init__(self) -> None:
        self._buf = b""
        self._choices: dict[int, _Choice] = {}
        self.done = False
        self.id: str | None = None
        self.model: str | None = None
        self.usage: JSON | None = None

    def feed(self, data: bytes) -> tuple[bytes, str | None]:
        """Return (bytes safe to forward, error if a malformed line was hit)."""
        self._buf += data
        cut = self._buf.rfind(b"\n")
        if cut < 0:
            return b"", None
        complete, self._buf = self._buf[: cut + 1], self._buf[cut + 1 :]
        return self._consume(complete)

    def finish(self) -> tuple[bytes, str | None]:
        rest, self._buf = self._buf, b""
        return self._consume(rest) if rest else (b"", None)

    def _consume(self, block: bytes) -> tuple[bytes, str | None]:
        forwarded = 0
        for line in block.splitlines(keepends=True):
            error = self._parse_line(line)
            if error:
                return block[:forwarded], error
            forwarded += len(line)
        return block, None

    def _parse_line(self, line: bytes) -> str | None:
        text = line.strip()
        if not text.startswith(b"data:"):
            return None  # blank line, comment, event:, id:, retry:
        payload = text[5:].strip()
        if payload == b"[DONE]":
            self.done = True
            return None
        try:
            obj = json.loads(payload)
        except ValueError:
            return "malformed SSE chunk: invalid JSON"
        if not isinstance(obj, dict):
            return "malformed SSE chunk: expected a JSON object"
        self._apply(obj)
        return None

    def _apply(self, obj: JSON) -> None:
        self.id = obj.get("id") or self.id
        self.model = obj.get("model") or self.model
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
        for raw in obj.get("choices") or []:
            if not isinstance(raw, dict):
                continue
            choice = self._choices.setdefault(raw.get("index", 0), _Choice())
            delta = raw.get("delta") or {}
            if isinstance(delta.get("content"), str):
                choice.content.append(delta["content"])
            for call in delta.get("tool_calls") or []:
                slot = choice.tool_calls.setdefault(
                    call.get("index", 0),
                    {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
                )
                slot["id"] = call.get("id") or slot["id"]
                fn = call.get("function") or {}
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
            if raw.get("finish_reason"):
                choice.finish_reason = raw["finish_reason"]

    def result(self) -> JSON:
        """The stream so far, assembled as a non-streaming chat.completion object."""
        choices = []
        for index in sorted(self._choices):
            choice = self._choices[index]
            message: JSON = {"role": "assistant", "content": "".join(choice.content) or None}
            if choice.tool_calls:
                message["tool_calls"] = [choice.tool_calls[i] for i in sorted(choice.tool_calls)]
            choices.append(
                {"index": index, "message": message, "finish_reason": choice.finish_reason}
            )
        out: JSON = {"id": self.id, "object": "chat.completion", "model": self.model,
                     "choices": choices}
        if self.usage is not None:
            out["usage"] = self.usage
        return out
