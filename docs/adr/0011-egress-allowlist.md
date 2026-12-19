# ADR-0011: SSRF guard with a CIDR allowlist and pinned connections

- **Status:** Accepted (amends THREAT_MODEL T6)
- **Date:** 2026-12-19

## Context
THREAT_MODEL T6 planned a per-provider `allow_private: true` flag and checks at config load.
Checking only at load is defeated by DNS rebinding (a host that resolves to a public IP at
check time and a private one at connect time), and a boolean is too coarse.

## Options rejected
- **Per-provider boolean:** Unlocks the whole private space, including metadata.
- **Hostname allowlist:** The hostname can be re-pointed. It's the IP that matters.
- **Resolve once, then let httpx connect by hostname:** Leaves a re-resolution window.

## Decision
- `network.allow_private` is a list of IPs or CIDRs. Loopback, private, link-local, reserved,
  multicast and unspecified addresses are blocked unless listed. Cloud-metadata IPs need an
  exact /32 or /128 entry, so a broad range never unlocks them.
- A custom httpcore network backend resolves the host, checks **every** resolved IP and
  connects to the checked IP. TLS still verifies against the hostname.
- IP-literal and `localhost` base URLs are checked at startup, with a line-numbered error.
- Redirects are never followed. A 3xx from upstream → 502.
- The shipped config allowlists `127.0.0.1/32` and `::1/128` for local Ollama.

## Consequences
- The rebinding window is closed, because the check and the connect use the same IP.
- Relies on replacing httpx's private `_pool` attribute (httpx has no public hook). A test
  makes a real loopback connection through the guard to catch breakage on upgrades.
- Docker deployments must allowlist the compose network range (Phase 5).
