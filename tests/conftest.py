"""Shared fixtures."""

import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import respx
from fastapi import FastAPI
from psycopg import sql
from psycopg.conninfo import make_conninfo

from agentgate.app import create_app
from agentgate.auth import hash_key
from agentgate.config import Config
from agentgate.state import GatewayState

GATEWAY_KEY = "ag-test-key-0123456789"
ADMIN_KEY = "ag-admin-test-0123456789"
UPSTREAM = "http://upstream.test/v1"


PG_DSN = os.environ.get("AGENTGATE_TEST_PG_DSN", "")
ON_POSTGRES = os.environ.get("AGENTGATE_TEST_BACKEND") == "postgres"
if ON_POSTGRES and not PG_DSN:  # pragma: no cover
    raise RuntimeError("AGENTGATE_TEST_BACKEND=postgres needs AGENTGATE_TEST_PG_DSN")
requires_pg = pytest.mark.skipif(not PG_DSN, reason="set AGENTGATE_TEST_PG_DSN to run")


# tmp_path names repeat between pytest sessions (pytest-0, pytest-1, ...), so a per-session
# salt keeps one session from inheriting another's rows when the database is reused.
_SESSION = uuid.uuid4().hex
_SCHEMAS: set[str] = set()


def pg_schema_dsn(tmp_path: Path) -> str:
    """A DSN whose tables live in a schema private to this test (same path, same schema)."""
    schema = "t_" + hashlib.sha256(f"{_SESSION}:{tmp_path}".encode()).hexdigest()[:20]
    with psycopg.connect(PG_DSN, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
    _SCHEMAS.add(schema)
    return make_conninfo(PG_DSN, options=f"-c search_path={schema}")


@pytest.fixture(scope="session", autouse=True)
def _drop_test_schemas() -> Iterator[None]:
    yield
    if not _SCHEMAS:
        return
    with psycopg.connect(PG_DSN, autocommit=True) as conn:
        conn.execute("SET lock_timeout = '5s'")
        for schema in sorted(_SCHEMAS):
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                sql.Identifier(schema)))


def make_config(tmp_path: Path, **overrides: Any) -> Config:
    """Test config; top-level sections in `overrides` replace the defaults.

    With AGENTGATE_TEST_BACKEND=postgres every gateway test runs on Postgres instead.
    """
    data = _config_data(tmp_path, overrides)
    if ON_POSTGRES and data["trace"].get("backend", "sqlite") == "sqlite":
        os.environ["AGENTGATE_DATABASE_URL"] = pg_schema_dsn(tmp_path)
        data["trace"] = {**data["trace"], "backend": "postgres"}
    return Config.model_validate(data)


def _config_data(tmp_path: Path, overrides: dict[str, Any]) -> dict[str, Any]:
    return ({
        "gateway_keys": [{"id": "test-agent", "key_sha256": hash_key(GATEWAY_KEY)}],
        "providers": {
            "mock": {"type": "mock"},
            "up": {"type": "openai_compat", "base_url": UPSTREAM,
                   "connect_timeout": 1, "read_timeout": 1},
            "off": {"type": "openai_compat", "base_url": UPSTREAM, "enabled": False},
        },
        "models": {
            "mock": {"provider": "mock", "model": "mock-1"},
            "strong": {"provider": "up", "model": "gpt-x",
                       "usd_per_1k_in": 1.0, "usd_per_1k_out": 2.0},
            "disabled": {"provider": "off", "model": "gpt-y"},
        },
        "admin": {"key_sha256": hash_key(ADMIN_KEY)},
        "trace": {"db_path": str(tmp_path / "trace.db")},
    } | overrides)


@dataclass
class Gateway:
    client: httpx.AsyncClient
    app: FastAPI

    @property
    def state(self) -> GatewayState:
        state: GatewayState = self.app.state.gateway
        return state

    async def steps(self) -> list[dict[str, Any]]:
        await self.state.recorder.flush()
        return self.state.store.fetch_steps()


@asynccontextmanager
async def open_gateway(config: Config) -> AsyncIterator[Gateway]:
    app = create_app(config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gw",
            headers={"Authorization": f"Bearer {GATEWAY_KEY}"},
        ) as client:
            yield Gateway(client, app)


@pytest.fixture
async def gateway(tmp_path: Path) -> AsyncIterator[Gateway]:
    async with open_gateway(make_config(tmp_path)) as gw:
        yield gw


@pytest.fixture
def upstream() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=UPSTREAM, assert_all_called=False) as router:
        yield router


def sse(*events: Any, done: bool = True) -> bytes:
    body = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
    return body + (b"data: [DONE]\n\n" if done else b"")


def chunk(content: str | None = None, finish: str | None = None, **extra: Any) -> dict[str, Any]:
    delta = {} if content is None else {"content": content}
    return {"id": "c1", "model": "gpt-x-0613",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}


def chat(stream: bool = False, model: str = "strong", text: str = "hello") -> dict[str, Any]:
    return {"model": model, "stream": stream, "messages": [{"role": "user", "content": text}]}
