"""FastAPI app factory: wires config, routers and the recorder lifecycle."""

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST

from agentgate.api.openai import router as openai_router
from agentgate.api.replay import router as replay_router
from agentgate.api.traces import router as traces_router
from agentgate.auth import hash_key
from agentgate.config import Config, load_config
from agentgate.logs import configure_logging, log_event
from agentgate.metrics import Metrics
from agentgate.providers import build_providers
from agentgate.redaction.engine import Redactor
from agentgate.state import GatewayState
from agentgate.trace.recorder import Recorder
from agentgate.trace.store import SqlTraceStore
from agentgate.ui import mount_ui
from agentgate.wiring import build_backend

DEFAULT_CONFIG = "config/agentgate.yaml"
_READY_TIMEOUT = 2.0
_RETENTION_INTERVAL = 3600.0
DEMO_KEY_SHA256 = hash_key("ag-demo-key-change-me")
DEMO_ADMIN_SHA256 = hash_key("ag-admin-demo-change-me")


def warn_on_demo_key(config: Config) -> None:
    for key in config.gateway_keys:
        if key.key_sha256 == DEMO_KEY_SHA256:
            log_event(
                "SECURITY WARNING: the public demo gateway key is configured. Anyone who has "
                "read the docs can call this gateway. Replace it before exposing AgentGate.",
                logging.WARNING, key_id=key.id,
            )
    if config.admin.key_sha256 == DEMO_ADMIN_SHA256:
        log_event(
            "SECURITY WARNING: the public demo admin key is configured. Anyone who can reach "
            "/admin can read every trace. Replace it before exposing AgentGate.",
            logging.WARNING,
        )


def create_app(config: Config | None = None) -> FastAPI:
    cfg = config or load_config(os.environ.get("AGENTGATE_CONFIG", DEFAULT_CONFIG))
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        warn_on_demo_key(cfg)
        backend = await build_backend(cfg)
        providers = build_providers(cfg)
        recorder = Recorder(backend.store, cfg.trace.queue_size)
        await recorder.start()
        redactor = Redactor.from_names(cfg.redaction.detectors) if cfg.redaction.enabled else None
        scanner = (Redactor.from_names(cfg.response_scan.detectors)
                   if cfg.response_scan.mode != "off" else None)
        state = GatewayState(cfg, providers, backend.store, recorder, redactor, backend.budgets,
                             backend.sequencer, backend.occurrences, response_scanner=scanner,
                             metrics=Metrics() if cfg.server.metrics else None)
        app.state.gateway, app.state.backend = state, backend
        stop_retention = asyncio.Event()
        retention = (asyncio.create_task(_retention(backend.store, cfg.trace.retention_days,
                                                    stop_retention),
                                         name="trace-retention")
                     if cfg.trace.retention_days else None)
        log_event("gateway.started", providers=sorted(providers), backend=cfg.trace.backend)
        try:
            yield
        finally:
            state.draining = True
            if retention is not None:  # let a running purge finish: its thread can't be cancelled
                stop_retention.set()
                await retention
            await recorder.stop()  # every queued step reaches the store before it closes
            for provider in providers.values():
                await provider.aclose()
            await backend.close()
            log_event("gateway.stopped")

    app = FastAPI(title="AgentGate", lifespan=lifespan)
    app.include_router(openai_router)
    app.include_router(traces_router)
    app.include_router(replay_router)
    mount_ui(app, cfg.admin.allow_clients)

    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, Any]:
        """Liveness: the process serves HTTP. Never touches the database."""
        recorder: Recorder = request.app.state.gateway.recorder
        return {"status": "ok", "trace_dropped": recorder.dropped,
                "trace_failed": recorder.failed}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: storage and shared state answer, and the process isn't draining."""
        state: GatewayState = request.app.state.gateway
        if state.draining:
            return JSONResponse({"status": "draining"}, status_code=503)
        try:
            await asyncio.wait_for(request.app.state.backend.ping(), _READY_TIMEOUT)
        except Exception as exc:  # any failure means: send traffic elsewhere
            log_event("readyz.failed", logging.WARNING, error_type=type(exc).__name__)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ready", "backend": state.config.trace.backend})

    if cfg.server.metrics:
        @app.get("/metrics")
        async def metrics(request: Request) -> Response:
            state: GatewayState = request.app.state.gateway
            assert state.metrics is not None  # noqa: S101  set whenever this route exists
            body = state.metrics.render(state.recorder.queue_depth, state.recorder.dropped,
                                        state.recorder.failed)
            return Response(body, media_type=CONTENT_TYPE_LATEST)

    return app


async def _retention(store: SqlTraceStore, days: int, stop: asyncio.Event) -> None:
    """Delete traces older than `days`, hourly. Safe on every replica: deletes are idempotent."""
    while not stop.is_set():
        cutoff = datetime.now(UTC) - timedelta(days=days)
        try:
            removed = await asyncio.to_thread(store.purge_before, cutoff)
            if removed:
                log_event("trace.retention", removed=removed, days=days)
        except Exception as exc:  # keep running; the next pass retries
            log_event("trace.retention_failed", logging.ERROR, error_type=type(exc).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), _RETENTION_INTERVAL)
