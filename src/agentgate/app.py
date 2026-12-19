"""FastAPI app factory: wires config, routers and the recorder lifecycle."""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request

from agentgate.api.openai import router as openai_router
from agentgate.auth import hash_key
from agentgate.budgets import BudgetLedger
from agentgate.config import Config, load_config
from agentgate.logs import configure_logging, log_event
from agentgate.providers import build_providers
from agentgate.redaction.engine import Redactor
from agentgate.state import GatewayState
from agentgate.trace.recorder import Recorder
from agentgate.trace.sequencer import RunSequencer
from agentgate.trace.store import TraceStore

DEFAULT_CONFIG = "config/agentgate.yaml"
DEMO_KEY_SHA256 = hash_key("ag-demo-key-change-me")


def warn_on_demo_key(config: Config) -> None:
    for key in config.gateway_keys:
        if key.key_sha256 == DEMO_KEY_SHA256:
            log_event(
                "SECURITY WARNING: the public demo gateway key is configured. Anyone who has "
                "read the docs can call this gateway. Replace it before exposing AgentGate.",
                logging.WARNING, key_id=key.id,
            )


def create_app(config: Config | None = None) -> FastAPI:
    cfg = config or load_config(os.environ.get("AGENTGATE_CONFIG", DEFAULT_CONFIG))
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        warn_on_demo_key(cfg)
        providers = build_providers(cfg)
        store = TraceStore(cfg.trace.db_path)
        budgets = BudgetLedger(cfg.gateway_keys)
        if budgets.longest_window:
            since = datetime.now(UTC) - timedelta(seconds=budgets.longest_window)
            budgets.load(store.usage_since(since))
        recorder = Recorder(store, cfg.trace.queue_size)
        await recorder.start()
        redactor = Redactor.from_names(cfg.redaction.detectors) if cfg.redaction.enabled else None
        app.state.gateway = GatewayState(cfg, providers, store, recorder, redactor, budgets,
                                         RunSequencer(store))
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
