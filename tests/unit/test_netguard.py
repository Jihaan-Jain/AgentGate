"""SSRF protection: address classes, allowlist, DNS rebinding, redirects, real sockets."""

import asyncio
import ipaddress
from pathlib import Path

import httpcore
import pytest
import respx

from agentgate.config import ConfigError, load_config
from agentgate.netguard import (
    EgressBlocked,
    EgressGuard,
    GuardedBackend,
    literal_host_problem,
    system_resolve,
)
from agentgate.providers.base import ProviderError
from agentgate.providers.openai_compat import OpenAICompatProvider
from tests.conftest import UPSTREAM

PAYLOAD = {"model": "x", "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize(
    ("ip", "reason"),
    [
        ("127.0.0.1", "loopback"),
        ("::1", "loopback"),
        ("::ffff:127.0.0.1", "loopback"),
        ("10.0.0.1", "private"),
        ("172.16.5.4", "private"),
        ("192.168.1.1", "private"),
        ("fc00::1", "private"),
        ("169.254.1.1", "link-local"),
        ("fe80::1", "link-local"),
        ("169.254.169.254", "cloud metadata address"),
        ("fd00:ec2::254", "cloud metadata address"),
        ("100.100.100.200", "cloud metadata address"),
        ("0.0.0.0", "private"),  # noqa: S104
        ("224.0.0.1", "multicast"),
        ("8.8.8.8", None),
        ("2606:4700:4700::1111", None),
    ],
)
def test_blocked_reason(ip: str, reason: str | None) -> None:
    assert EgressGuard([]).blocked_reason(ipaddress.ip_address(ip)) == reason


def test_allowlist() -> None:
    guard = EgressGuard(["127.0.0.1/32", "169.254.0.0/16", "10.1.0.0/16"])
    assert guard.blocked_reason(ipaddress.ip_address("127.0.0.1")) is None
    assert guard.blocked_reason(ipaddress.ip_address("10.1.2.3")) is None
    assert guard.blocked_reason(ipaddress.ip_address("10.2.0.1")) == "private"
    # a broad range never unlocks metadata; only an exact entry does
    assert guard.blocked_reason(ipaddress.ip_address("169.254.169.254")) == "cloud metadata address"
    exact = EgressGuard(["169.254.169.254"])
    assert exact.blocked_reason(ipaddress.ip_address("169.254.169.254")) is None


@pytest.mark.parametrize(
    ("url", "allow", "blocked"),
    [
        ("http://[::1]:11434/v1", [], True),
        ("http://169.254.169.254/latest", [], True),
        ("http://localhost:11434/v1", [], True),
        ("http://localhost:11434/v1", ["127.0.0.1/32"], True),  # ::1 still blocked
        ("http://localhost:11434/v1", ["127.0.0.1/32", "::1/128"], False),
        ("https://api.openai.com/v1", [], False),  # hostnames are checked at connect time
        ("http://8.8.8.8/v1", [], False),
    ],
)
def test_literal_host_problem(url: str, allow: list[str], blocked: bool) -> None:
    assert (literal_host_problem(url, allow) is not None) is blocked


def test_config_rejects_metadata_base_url(tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("providers:\n  evil:\n    type: openai_compat\n"
                    "    base_url: http://169.254.169.254/v1\nmodels: {}\n")
    with pytest.raises(ConfigError, match=r"line 4, providers.evil.base_url: .*metadata"):
        load_config(path)


class FakeInner(httpcore.AsyncNetworkBackend):
    def __init__(self, fail: set[str] | None = None) -> None:
        self.connected: list[str] = []
        self.fail = fail or set()

    async def connect_tcp(self, host, port, timeout=None, local_address=None,
                          socket_options=None):  # type: ignore[no-untyped-def]
        if host in self.fail:
            raise httpcore.ConnectError("refused")
        self.connected.append(host)
        return "stream"  # type: ignore[return-value]

    async def sleep(self, seconds: float) -> None:
        self.connected.append(f"sleep {seconds}")


def scripted_resolver(*answers: list[str]):  # type: ignore[no-untyped-def]
    queue = list(answers)

    async def resolve(host: str, port: int) -> list[str]:
        return queue.pop(0)
    return resolve


async def test_dns_rebinding_is_blocked_and_ip_is_pinned() -> None:
    inner = FakeInner()
    backend = GuardedBackend(EgressGuard([], scripted_resolver(["8.8.8.8"], ["127.0.0.1"])), inner)
    await backend.connect_tcp("rebind.attacker.test", 80)
    assert inner.connected == ["8.8.8.8"]  # connects to the checked IP, not the hostname
    with pytest.raises(EgressBlocked, match="127.0.0.1 .loopback"):
        await backend.connect_tcp("rebind.attacker.test", 80)
    assert inner.connected == ["8.8.8.8"]


async def test_mixed_answers_are_blocked() -> None:
    backend = GuardedBackend(EgressGuard([], scripted_resolver(["8.8.8.8", "10.0.0.5"])),
                             FakeInner())
    with pytest.raises(EgressBlocked, match="private"):
        await backend.connect_tcp("multi.attacker.test", 80)


async def test_hostname_resolving_to_metadata_is_blocked() -> None:
    backend = GuardedBackend(EgressGuard([], scripted_resolver(["169.254.169.254"])), FakeInner())
    with pytest.raises(EgressBlocked, match="metadata"):
        await backend.connect_tcp("metadata.attacker.test", 80)


async def test_empty_and_failed_resolution() -> None:
    with pytest.raises(EgressBlocked, match="no addresses"):
        await GuardedBackend(EgressGuard([], scripted_resolver([])), FakeInner()).connect_tcp(
            "empty.test", 80)

    async def broken(host: str, port: int) -> list[str]:
        raise OSError("nxdomain")
    with pytest.raises(httpcore.ConnectError, match="cannot resolve"):
        await GuardedBackend(EgressGuard([], broken), FakeInner()).connect_tcp("nx.test", 80)


async def test_resolution_timeout() -> None:
    async def slow(host: str, port: int) -> list[str]:
        await asyncio.sleep(5)
        return ["8.8.8.8"]
    with pytest.raises(httpcore.ConnectTimeout):
        await GuardedBackend(EgressGuard([], slow), FakeInner()).connect_tcp("slow.test", 80,
                                                                              timeout=0.01)


async def test_falls_back_to_next_ip_and_reraises_last_error() -> None:
    inner = FakeInner(fail={"8.8.8.8"})
    backend = GuardedBackend(EgressGuard([], scripted_resolver(["8.8.8.8", "8.8.4.4"])), inner)
    await backend.connect_tcp("dual.test", 80)
    assert inner.connected == ["8.8.4.4"]
    inner.fail.add("8.8.4.4")
    backend = GuardedBackend(EgressGuard([], scripted_resolver(["8.8.8.8", "8.8.4.4"])), inner)
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("dual.test", 80)


async def test_unix_socket_refused_and_sleep_delegates() -> None:
    inner = FakeInner()
    backend = GuardedBackend(EgressGuard([]), inner)
    with pytest.raises(EgressBlocked):
        await backend.connect_unix_socket("/var/run/docker.sock")
    await backend.sleep(0)
    assert inner.connected == ["sleep 0"]


async def test_system_resolve_returns_unique_ips() -> None:
    assert await system_resolve("127.0.0.1", 80) == ["127.0.0.1"]


@pytest.mark.parametrize("url", ["http://127.0.0.1:9/v1", "http://[::1]:9/v1"])
async def test_provider_refuses_loopback_for_real(url: str) -> None:
    provider = OpenAICompatProvider(url, None, 1, 1, EgressGuard([]))
    with pytest.raises(ProviderError, match="egress blocked"):
        await provider.complete(PAYLOAD)
    with pytest.raises(ProviderError, match="egress blocked"):
        await provider.open_stream(PAYLOAD)
    await provider.aclose()


async def test_provider_refuses_rebinding_hostname_for_real() -> None:
    guard = EgressGuard([], scripted_resolver(["169.254.169.254"]))
    provider = OpenAICompatProvider("http://metadata.attacker.test/v1", None, 1, 1, guard)
    with pytest.raises(ProviderError, match="metadata"):
        await provider.complete(PAYLOAD)
    await provider.aclose()


async def test_allowlisted_loopback_connects_through_guard() -> None:
    body = b'{"ok": true}'

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        provider = OpenAICompatProvider(f"http://127.0.0.1:{port}/v1", None, 2, 2,
                                        EgressGuard(["127.0.0.1/32"]))
        assert await provider.complete(PAYLOAD) == {"ok": True}
        await provider.aclose()


@pytest.mark.parametrize("stream", [False, True])
async def test_redirect_to_private_ip_is_not_followed(
    upstream: respx.MockRouter, stream: bool
) -> None:
    metadata = respx.get("http://169.254.169.254/latest/meta-data")
    upstream.post("/chat/completions").respond(
        302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
    provider = OpenAICompatProvider(UPSTREAM, None, 1, 1, EgressGuard([]))
    with pytest.raises(ProviderError, match="redirect refused"):
        if stream:
            await provider.open_stream(PAYLOAD)
        else:
            await provider.complete(PAYLOAD)
    assert not metadata.called
