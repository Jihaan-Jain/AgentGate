"""Chaos: every failure still produces exactly one step with the right status."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from tests.conftest import GATEWAY_KEY, Gateway, chat, chunk, sse

URL = "/v1/chat/completions"


class ScriptedStream(httpx.AsyncByteStream):
    """Upstream body that yields some chunks, then fails or stalls."""

    def __init__(self, chunks: list[bytes], then: BaseException | None = None,
                 stall: bool = False) -> None:
        self.chunks, self.then, self.stall, self.closed = chunks, then, stall, False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for c in self.chunks:
            yield c
        if self.then is not None:
            raise self.then
        if self.stall:
            await asyncio.sleep(30)

    async def aclose(self) -> None:
        self.closed = True


def stream_reply(stream: ScriptedStream) -> httpx.Response:
    return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})


def error_code(body: bytes) -> str:
    last = body.strip().split(b"\n")[-1]
    return str(json.loads(last.removeprefix(b"data: "))["error"]["code"])


@pytest.mark.parametrize("stream", [False, True])
async def test_provider_timeout_before_response(
    gateway: Gateway, upstream: respx.MockRouter, stream: bool
) -> None:
    upstream.post("/chat/completions").mock(side_effect=httpx.ReadTimeout("slow"))
    resp = await gateway.client.post(URL, json=chat(stream=stream))
    assert resp.status_code == 504
    assert resp.json()["error"]["code"] == "upstream_timeout"
    (step,) = await gateway.steps()
    assert step["status"] == "timeout" and step["http_status"] == 504
    assert step["prompt_tokens"] > 0 and step["token_source"] == "estimated"


async def test_provider_connection_refused(gateway: Gateway, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").mock(side_effect=httpx.ConnectError("refused"))
    resp = await gateway.client.post(URL, json=chat())
    assert resp.status_code == 502
    (step,) = await gateway.steps()
    assert step["status"] == "upstream_error"


async def test_provider_timeout_mid_stream(gateway: Gateway, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").mock(return_value=stream_reply(
        ScriptedStream([sse(chunk("par"), done=False)], then=httpx.ReadTimeout("idle"))))
    resp = await gateway.client.post(URL, json=chat(stream=True))
    assert resp.content.startswith(sse(chunk("par"), done=False))
    assert error_code(resp.content) == "upstream_timeout"
    (step,) = await gateway.steps()
    assert step["status"] == "timeout"
    assert json.loads(step["response_json"])["choices"][0]["message"]["content"] == "par"


async def test_mid_stream_disconnect(gateway: Gateway, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").mock(return_value=stream_reply(ScriptedStream(
        [sse(chunk("half"), done=False)], then=httpx.RemoteProtocolError("peer closed"))))
    resp = await gateway.client.post(URL, json=chat(stream=True))
    assert error_code(resp.content) == "stream_error"
    (step,) = await gateway.steps()
    assert step["status"] == "stream_error"
    assert "connection lost" in step["error"]
    assert json.loads(step["response_json"])["choices"][0]["message"]["content"] == "half"


async def test_stream_ends_without_done(gateway: Gateway, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").respond(200, content=sse(chunk("cut"), done=False))
    resp = await gateway.client.post(URL, json=chat(stream=True))
    assert error_code(resp.content) == "stream_error"
    (step,) = await gateway.steps()
    assert step["status"] == "stream_error" and "[DONE]" in step["error"]


async def test_malformed_sse_chunk(gateway: Gateway, upstream: respx.MockRouter) -> None:
    good = sse(chunk("ok"), done=False)
    upstream.post("/chat/completions").respond(
        200, content=good + b"data: {oops\n\n" + sse(chunk("never")))
    resp = await gateway.client.post(URL, json=chat(stream=True))
    assert resp.content.startswith(good)
    assert b"never" not in resp.content and b"oops" not in resp.content
    assert error_code(resp.content) == "stream_error"
    (step,) = await gateway.steps()
    assert step["status"] == "stream_error" and "malformed" in step["error"]
    assert json.loads(step["response_json"])["choices"][0]["message"]["content"] == "ok"


async def test_malformed_trailing_line_without_newline(
    gateway: Gateway, upstream: respx.MockRouter
) -> None:
    body = sse(chunk("a"), done=False) + b"data: {"
    upstream.post("/chat/completions").respond(200, content=body)
    resp = await gateway.client.post(URL, json=chat(stream=True))
    assert error_code(resp.content) == "stream_error"
    (step,) = await gateway.steps()
    assert step["status"] == "stream_error"


async def test_client_abort_mid_stream(gateway: Gateway, upstream: respx.MockRouter) -> None:
    upstream_body = ScriptedStream([sse(chunk("first"), done=False)], stall=True)
    upstream.post("/chat/completions").mock(return_value=stream_reply(upstream_body))
    request_body = json.dumps(chat(stream=True)).encode()
    got_first_chunk = asyncio.Event()
    request_sent = False

    async def receive() -> dict:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": request_body, "more_body": False}
        await got_first_chunk.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            got_first_chunk.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "POST", "scheme": "http", "path": URL,
        "raw_path": URL.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"authorization", f"Bearer {GATEWAY_KEY}".encode()),
                    (b"content-type", b"application/json")],
        "client": ("test", 1), "server": ("gw", 80),
    }
    await asyncio.wait_for(gateway.app(scope, receive, send), timeout=5)
    (step,) = await gateway.steps()
    assert step["status"] == "client_cancelled"
    assert json.loads(step["response_json"])["choices"][0]["message"]["content"] == "first"
    assert upstream_body.closed
