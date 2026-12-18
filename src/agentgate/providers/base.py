"""Provider protocol shared by all adapters."""

from collections.abc import AsyncGenerator
from typing import Any, Protocol

JSON = dict[str, Any]


class ProviderError(Exception):
    """Transport or protocol failure talking to the upstream (maps to 502)."""


class ProviderTimeout(ProviderError):
    """Upstream connect or read timed out (maps to 504)."""


class UpstreamHTTPError(ProviderError):
    """Upstream answered with an HTTP error status; body is passed through."""

    def __init__(self, status_code: int, body: JSON) -> None:
        super().__init__(f"upstream returned HTTP {status_code}")
        self.status_code = status_code
        self.body = body


class ByteStream(Protocol):
    """An open upstream response body. `aclose` must be safe to call at any time."""

    def chunks(self) -> AsyncGenerator[bytes]: ...

    async def aclose(self) -> None: ...


class Provider(Protocol):
    async def complete(self, payload: JSON) -> JSON: ...

    async def open_stream(self, payload: JSON) -> ByteStream:
        """Send the request; raise before returning if the upstream rejects it."""
        ...

    async def aclose(self) -> None: ...
