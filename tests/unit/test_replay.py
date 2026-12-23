"""Replay primitives: canonical hash, header parsing, occurrence counting, re-streaming."""

import json

import pytest

from agentgate.replay import Occurrences, ReplaySpec, request_hash, sse_from

MSGS = [{"role": "user", "content": "hi"}]


def test_hash_ignores_key_order_and_volatile_fields() -> None:
    a = request_hash({"messages": MSGS, "temperature": 0}, "m")
    b = request_hash({"temperature": 0, "messages": MSGS, "user": "u1",
                      "stream_options": {"include_usage": True}}, "m")
    assert a == b


@pytest.mark.parametrize("change", [
    {"temperature": 1}, {"stream": True}, {"messages": [{"role": "user", "content": "hi!"}]},
])
def test_hash_changes_with_content(change: dict) -> None:
    base = {"messages": MSGS, "temperature": 0}
    assert request_hash(base, "m") != request_hash(base | change, "m")


def test_hash_uses_requested_model_not_body_model() -> None:
    assert request_hash({"model": "x", "messages": MSGS}, "m") == request_hash(
        {"model": "y", "messages": MSGS}, "m")
    assert request_hash({"messages": MSGS}, "m") != request_hash({"messages": MSGS}, "n")


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, None),
        ({"X-AgentGate-Replay": "r1"}, ReplaySpec("r1", "strict", None)),
        ({"X-AgentGate-Replay": "r1", "X-AgentGate-Replay-Mode": "rerun",
          "X-AgentGate-Replay-Model": "cheap"}, ReplaySpec("r1", "rerun", "cheap")),
    ],
)
def test_replay_spec(headers: dict[str, str], expected: ReplaySpec | None) -> None:
    assert ReplaySpec.from_headers(headers) == expected


async def test_occurrences_count_per_run_and_evict() -> None:
    occ = Occurrences(capacity=2)
    assert [await occ.take("k", "r", "h") for _ in range(3)] == [0, 1, 2]
    assert await occ.take("k", "other", "h") == 0
    await occ.take("k", "third", "h")  # evicts the oldest entry ("r")
    assert await occ.take("k", "r", "h") == 0


def test_sse_from_rebuilds_chunks() -> None:
    response = {"id": "c1", "model": "m", "usage": {"prompt_tokens": 1},
                "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": None,
                    "tool_calls": [{"id": "t", "type": "function",
                                    "function": {"name": "f", "arguments": "{}"}}]}}]}
    events = [line[6:] for line in sse_from(response).decode().split("\n\n") if line]
    assert events[-1] == "[DONE]"
    first, usage = json.loads(events[0]), json.loads(events[1])
    assert first["object"] == "chat.completion.chunk"
    assert first["choices"][0]["delta"]["tool_calls"][0]["index"] == 0
    assert first["choices"][0]["finish_reason"] == "tool_calls"
    assert usage == {"id": "c1", "object": "chat.completion.chunk", "model": "m",
                     "choices": [], "usage": {"prompt_tokens": 1}}
    assert sse_from({"choices": []}) == b"data: [DONE]\n\n"
