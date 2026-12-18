from agentgate.providers.mock import MockProvider
from agentgate.streaming import SSEAccumulator

PAYLOAD = {"model": "mock-1", "messages": [{"role": "user", "content": "my secret is 42"}]}


async def test_complete_is_deterministic_and_does_not_echo() -> None:
    first = await MockProvider().complete(PAYLOAD)
    assert first == await MockProvider().complete(PAYLOAD)
    content = first["choices"][0]["message"]["content"]
    assert "secret" not in content
    assert first["usage"]["prompt_tokens"] == 4  # 15 chars / 4, rounded up


async def test_stream_matches_complete() -> None:
    provider = MockProvider()
    stream = await provider.open_stream({**PAYLOAD, "stream_options": {"include_usage": True}})
    acc = SSEAccumulator()
    async for chunk in stream.chunks():
        acc.feed(chunk)
    await stream.aclose()
    await provider.aclose()
    full = await provider.complete(PAYLOAD)
    assert acc.done
    assert acc.result()["choices"][0]["message"] == full["choices"][0]["message"]
    assert acc.usage == full["usage"]


async def test_stream_without_usage() -> None:
    stream = await MockProvider().open_stream(PAYLOAD)
    acc = SSEAccumulator()
    async for chunk in stream.chunks():
        acc.feed(chunk)
    assert acc.done and acc.usage is None
