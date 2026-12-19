"""Adapter for OpenAI-compatible upstreams (OpenAI, Ollama, vLLM)."""

from collections.abc import AsyncGenerator

import httpx

from agentgate.netguard import EgressBlocked, EgressGuard, guarded_transport
from agentgate.providers.base import (
    JSON,
    ByteStream,
    ProviderError,
    ProviderTimeout,
    UpstreamHTTPError,
)

_PATH = "chat/completions"


def _check_status(resp: httpx.Response) -> None:
    if resp.is_redirect:  # never follow: a redirect could point at a private address
        raise ProviderError(f"upstream redirect refused (HTTP {resp.status_code})")
    if resp.status_code >= 400:
        raise UpstreamHTTPError(resp.status_code, _error_body(resp))


def _error_body(resp: httpx.Response) -> JSON:
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        return body
    return {"error": {"message": resp.text[:500], "type": "upstream_error"}}


class _HttpxStream:
    def __init__(self, resp: httpx.Response) -> None:
        self._resp = resp

    async def chunks(self) -> AsyncGenerator[bytes]:
        try:
            async for chunk in self._resp.aiter_bytes():
                yield chunk
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(type(exc).__name__) from exc

    async def aclose(self) -> None:
        await self._resp.aclose()


class OpenAICompatProvider:
    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        connect_timeout: float,
        read_timeout: float,
        guard: EgressGuard,
    ) -> None:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers=headers,
            timeout=httpx.Timeout(
                connect=connect_timeout,
                read=read_timeout,
                write=read_timeout,
                pool=connect_timeout,
            ),
            follow_redirects=False,
            transport=guarded_transport(guard),
        )

    async def complete(self, payload: JSON) -> JSON:
        try:
            resp = await self._client.post(_PATH, json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(type(exc).__name__) from exc
        except EgressBlocked as exc:
            raise ProviderError(f"egress blocked: {exc}") from exc
        _check_status(resp)
        try:
            body = resp.json()
        except ValueError as exc:
            raise ProviderError("upstream returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise ProviderError("upstream returned non-object JSON")
        return body

    async def open_stream(self, payload: JSON) -> ByteStream:
        request = self._client.build_request("POST", _PATH, json=payload)
        try:
            resp = await self._client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(type(exc).__name__) from exc
        except EgressBlocked as exc:
            raise ProviderError(f"egress blocked: {exc}") from exc
        if resp.is_redirect or resp.status_code >= 400:
            try:
                await resp.aread()
            finally:
                await resp.aclose()
            _check_status(resp)
        return _HttpxStream(resp)

    async def aclose(self) -> None:
        await self._client.aclose()
