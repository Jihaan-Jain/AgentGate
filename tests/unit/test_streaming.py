import json

from agentgate.streaming import SSEAccumulator, sse_error_event
from tests.conftest import chunk, sse


def test_assembles_content_usage_and_done() -> None:
    acc = SSEAccumulator()
    body = sse(chunk("Hel"), chunk("lo", "stop"),
               {"id": "c1", "choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
    out, err = acc.feed(body)
    assert (out, err) == (body, None)
    result = acc.result()
    assert result["choices"][0]["message"]["content"] == "Hello"
    assert result["choices"][0]["finish_reason"] == "stop"
    assert result["usage"]["completion_tokens"] == 2
    assert result["model"] == "gpt-x-0613"
    assert acc.done


def test_holds_partial_lines_until_complete() -> None:
    acc = SSEAccumulator()
    body = sse(chunk("abc"))
    assert acc.feed(body[:10]) == (b"", None)
    out, _ = acc.feed(body[10:])
    assert out == body


def test_finish_flushes_line_without_trailing_newline() -> None:
    acc = SSEAccumulator()
    acc.feed(b"data: " + json.dumps(chunk("x")).encode())
    out, err = acc.finish()
    assert out.startswith(b"data:") and err is None
    assert acc.result()["choices"][0]["message"]["content"] == "x"
    assert acc.finish() == (b"", None)


def test_ignores_comments_events_and_crlf() -> None:
    acc = SSEAccumulator()
    data = json.dumps(chunk("ok")).encode()
    body = b": keepalive\r\nevent: message\r\ndata: " + data + b"\r\n\r\n"
    assert acc.feed(body) == (body, None)
    assert acc.result()["choices"][0]["message"]["content"] == "ok"


def test_malformed_line_stops_and_returns_good_prefix() -> None:
    acc = SSEAccumulator()
    good = sse(chunk("a"), done=False)
    out, err = acc.feed(good + b"data: {broken\n\n" + sse(chunk("b")))
    assert out == good
    assert err == "malformed SSE chunk: invalid JSON"
    assert acc.result()["choices"][0]["message"]["content"] == "a"


def test_non_object_json_is_malformed() -> None:
    _, err = SSEAccumulator().feed(b"data: [1]\n")
    assert err == "malformed SSE chunk: expected a JSON object"


def test_tool_call_deltas_are_merged() -> None:
    acc = SSEAccumulator()
    calls = [
        {"index": 0, "id": "call_1", "function": {"name": "get_", "arguments": '{"a"'}},
        {"index": 0, "function": {"name": "weather", "arguments": ": 1}"}},
    ]
    events = [{"choices": [{"index": 0, "delta": {"tool_calls": [c]}}]} for c in calls]
    acc.feed(sse(*events, {"choices": ["junk"]}))
    message = acc.result()["choices"][0]["message"]
    assert message["content"] is None
    assert message["tool_calls"] == [{"id": "call_1", "type": "function",
                                      "function": {"name": "get_weather", "arguments": '{"a": 1}'}}]


def test_error_event_starts_on_fresh_line() -> None:
    event = sse_error_event("boom", "stream_error")
    assert event.startswith(b"\ndata: ") and event.endswith(b"\n\n")
    assert json.loads(event.strip()[5:])["error"]["code"] == "stream_error"
