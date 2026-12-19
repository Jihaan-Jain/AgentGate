import httpx
import pytest
import respx

from agentgate.netguard import EgressGuard
from agentgate.providers.base import ProviderError, ProviderTimeout, UpstreamHTTPError
from agentgate.providers.openai_compat import OpenAICompatProvider
from tests.conftest import UPSTREAM, chunk, sse

PAYLOAD = {"model": "gpt-x", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
async def provider() -> OpenAICompatProvider:
    return OpenAICompatProvider(UPSTREAM, "sk-secret", 1, 1, EgressGuard([]))


async def test_complete_sends_payload_and_key(provider, upstream: respx.MockRouter) -> None:
    route = upstream.post("/chat/completions").respond(200, json={"choices": []})
    assert await provider.complete(PAYLOAD) == {"choices": []}
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer sk-secret"
    assert request.url == f"{UPSTREAM}/chat/completions"


async def test_no_auth_header_without_key(upstream: respx.MockRouter) -> None:
    route = upstream.post("/chat/completions").respond(200, json={})
    await OpenAICompatProvider(UPSTREAM + "/", None, 1, 1, EgressGuard([])).complete(PAYLOAD)
    assert "authorization" not in route.calls.last.request.headers


async def test_http_error_passes_body(provider, upstream: respx.MockRouter) -> None:
    upstream.post("/chat/completions").respond(400, json={"error": {"message": "bad"}})
    with pytest.raises(UpstreamHTTPError) as err:
        await provider.complete(PAYLOAD)
    assert err.value.status_code == 400
    assert err.value.body == {"error": {"message": "bad"}}


async def test_http_error_with_text_body_is_wrapped(provider, upstream) -> None:
    upstream.post("/chat/completions").respond(503, text="overloaded")
    with pytest.raises(UpstreamHTTPError) as err:
        await provider.complete(PAYLOAD)
    assert err.value.body["error"]["message"] == "overloaded"


@pytest.mark.parametrize("content", [b"not json", b"[1, 2]"])
async def test_bad_success_body(provider, upstream, content: bytes) -> None:
    upstream.post("/chat/completions").respond(200, content=content)
    with pytest.raises(ProviderError):
        await provider.complete(PAYLOAD)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [(httpx.ConnectTimeout("t"), ProviderTimeout), (httpx.ConnectError("c"), ProviderError)],
)
async def test_transport_errors(provider, upstream, exc, expected) -> None:
    upstream.post("/chat/completions").mock(side_effect=exc)
    with pytest.raises(expected):
        await provider.complete(PAYLOAD)
    with pytest.raises(expected):
        await provider.open_stream(PAYLOAD)


async def test_stream_yields_bytes_unchanged(provider, upstream) -> None:
    body = sse(chunk("a"), chunk("b", "stop"))
    upstream.post("/chat/completions").respond(200, content=body)
    stream = await provider.open_stream(PAYLOAD)
    received = b"".join([c async for c in stream.chunks()])
    await stream.aclose()
    assert received == body


async def test_stream_http_error_raises_before_body(provider, upstream) -> None:
    upstream.post("/chat/completions").respond(429, json={"error": {"message": "slow down"}})
    with pytest.raises(UpstreamHTTPError) as err:
        await provider.open_stream(PAYLOAD)
    assert err.value.status_code == 429


async def test_aclose(provider) -> None:
    await provider.aclose()
