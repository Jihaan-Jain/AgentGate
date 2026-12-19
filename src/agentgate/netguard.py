"""SSRF protection for upstream connections.

Every connection resolves the host, checks *every* resolved IP and then connects to that
validated IP. Re-resolving between the check and the connect (DNS rebinding) is therefore
impossible. Private, loopback, link-local, reserved and cloud-metadata addresses are blocked
unless covered by `network.allow_private`. Metadata IPs need an exact (/32 or /128) entry.
"""

import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable, Sequence
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[str]]]

METADATA_IPS = frozenset(ipaddress.ip_address(ip) for ip in (
    "169.254.169.254",  # AWS, GCP, Azure, OpenStack
    "fd00:ec2::254",  # AWS IPv6
    "100.100.100.200",  # Alibaba
))


class EgressBlocked(Exception):
    """A connection to a disallowed address was refused."""


async def system_resolve(host: str, port: int) -> list[str]:
    infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class EgressGuard:
    def __init__(self, allow_private: Iterable[str], resolver: Resolver = system_resolve) -> None:
        self._allow = [ipaddress.ip_network(n, strict=False) for n in allow_private]
        self._resolver = resolver

    def blocked_reason(self, ip: IPAddress) -> str | None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip in METADATA_IPS:
            exact = any(ip in n and n.prefixlen == n.max_prefixlen for n in self._allow)
            return None if exact else "cloud metadata address"
        if any(ip in n for n in self._allow):
            return None
        for label, flag in (("loopback", ip.is_loopback), ("link-local", ip.is_link_local),
                            ("private", ip.is_private), ("reserved", ip.is_reserved),
                            ("multicast", ip.is_multicast), ("unspecified", ip.is_unspecified)):
            if flag:
                return label
        return None

    def check(self, host: str, ips: Sequence[str]) -> None:
        if not ips:
            raise EgressBlocked(f"{host} resolved to no addresses")
        for ip in ips:
            reason = self.blocked_reason(ipaddress.ip_address(ip))
            if reason:
                raise EgressBlocked(
                    f"{host} resolves to {ip} ({reason}); add it to network.allow_private to permit"
                )

    async def resolve(self, host: str, port: int) -> list[str]:
        host = host.strip("[]")
        try:
            ips = [str(ipaddress.ip_address(host))]
        except ValueError:
            try:
                ips = await self._resolver(host, port)
            except OSError as exc:
                raise httpcore.ConnectError(f"cannot resolve {host}") from exc
        self.check(host, ips)
        return ips


def literal_host_problem(url: str, allow_private: Iterable[str]) -> str | None:
    """Startup check for IP-literal and localhost URLs (no DNS needed)."""
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        ips = ["127.0.0.1", "::1"]
    else:
        try:
            ips = [str(ipaddress.ip_address(host))]
        except ValueError:
            return None  # hostnames are checked at connect time
    try:
        EgressGuard(allow_private).check(host, ips)
    except EgressBlocked as exc:
        return str(exc)
    return None


class GuardedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, guard: EgressGuard, inner: httpcore.AsyncNetworkBackend | None = None):
        self._guard = guard
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            with anyio.fail_after(timeout):
                ips = await self._guard.resolve(host, port)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"resolving {host} timed out") from exc
        error: Exception = httpcore.ConnectError(f"cannot connect to {host}")
        for ip in ips:
            try:
                return await self._inner.connect_tcp(
                    ip, port, timeout=timeout, local_address=local_address,
                    socket_options=socket_options)
            except httpcore.ConnectError as exc:
                error = exc
        raise error

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise EgressBlocked("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def guarded_transport(guard: EgressGuard) -> httpx.AsyncHTTPTransport:
    transport = httpx.AsyncHTTPTransport()
    # httpx has no public hook for the network backend; swap the pool it built.
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=httpx.create_ssl_context(), network_backend=GuardedBackend(guard))
    return transport
