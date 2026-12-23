"""Static trace UI at /ui, plus the client allowlist and security headers for /ui and /admin.

Trace content is untrusted (THREAT_MODEL T7): the UI renders it with textContent only, and the
CSP forbids inline scripts and styles, so stored markup can neither run nor restyle the page.
"""

import ipaddress
import json
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentgate.logs import log_event

STATIC = Path(__file__).parent / "static"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}
_GUARDED = ("/ui", "/admin")


def _guarded(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _GUARDED)


class AdminGuard:
    """Pure ASGI middleware: leaves /v1 streaming untouched, unlike BaseHTTPMiddleware."""

    def __init__(self, app: ASGIApp, allow_clients: list[str]) -> None:
        self.app = app
        self.networks = [ipaddress.ip_network(c, strict=False) for c in allow_clients]

    def _allowed(self, scope: Scope) -> bool:
        client = scope.get("client")
        try:
            ip = ipaddress.ip_address(client[0]) if client else None
        except ValueError:
            return False
        return ip is not None and any(ip in net for net in self.networks)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _guarded(scope["path"]):
            await self.app(scope, receive, send)
            return

        async def secure_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        if not self._allowed(scope):
            # The address an operator must add to admin.allow_clients (e.g. a Docker bridge).
            client = scope.get("client")
            log_event("admin.client_denied", logging.WARNING, path=scope["path"],
                      client=client[0] if client else None)
            body = json.dumps({"detail": "Client address not in admin.allow_clients."}).encode()
            await secure_send({"type": "http.response.start", "status": 403,
                               "headers": [(b"content-type", b"application/json")]})
            await secure_send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, secure_send)


def mount_ui(app: FastAPI, allow_clients: list[str]) -> None:
    app.mount("/ui", StaticFiles(directory=STATIC, html=True), name="ui")
    app.add_middleware(AdminGuard, allow_clients=allow_clients)
