"""FastAPI app factory: wires config, routers and the recorder lifecycle."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request

from agentgate.api.openai import router as openai_router
from agentgate.config import Config, load_config
from agentgate.logs import configure_logging, log_event
from agentgate.providers import build_providers
from agentgate.state import GatewayState
from agentgate.trace.recorder import Recorder
from agentgate.trace.store import TraceStore

DEFAULT_CONFIG = "config/agentgate.yaml"


def create_app(config: Config | None = None) -> FastAPI:
    cfg = config or load_config(os.environ.get("AGENTGATE_CONFIG", DEFAULT_CONFIG))
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        providers = build_providers(cfg)
        store = TraceStore(cfg.trace.db_path)
        recorder = Recorder(store, cfg.trace.queue_size)
        await recorder.start()
        app.state.gateway = GatewayState(cfg, providers, store, recorder)
        log_event("gateway.started", providers=sorted(providers))
        try:
            yield
        finally:
            await recorder.stop()
            for provider in providers.values():
                await provider.aclose()
            store.close()

    app = FastAPI(title="AgentGate", lifespan=lifespan)
    app.include_router(openai_router)

    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, Any]:
        recorder: Recorder = request.app.state.gateway.recorder
        return {"status": "ok", "trace_dropped": recorder.dropped,
                "trace_failed": recorder.failed}

    return app
