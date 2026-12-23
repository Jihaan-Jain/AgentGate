"""Multi-replica behaviour on Postgres (ADR-0018): shared budgets, rate limits and sequence
numbers across replicas, migrations, failing closed when the database is unreachable.

Two apps on one database stand in for two replicas. Skipped without AGENTGATE_TEST_PG_DSN.
"""

import asyncio
import os
import threading
from collections import Counter
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from agentgate.auth import hash_key
from agentgate.budgets import Denied
from agentgate.config import Config
from agentgate.shared_state import PgBudgets, PgReservation, PgSequencer, SharedState
from agentgate.trace import migrations
from agentgate.trace.migrations import SchemaError
from agentgate.trace.pg_store import PostgresTraceStore
from tests.conftest import (
    GATEWAY_KEY,
    Gateway,
    make_config,
    open_gateway,
    pg_schema_dsn,
    requires_pg,
)

pytestmark = requires_pg

CHAT = {"model": "mock", "messages": [{"role": "user", "content": "hi"}]}


def pg_config(tmp_path: Path, **overrides: Any) -> Config:
    os.environ["AGENTGATE_DATABASE_URL"] = pg_schema_dsn(tmp_path)
    return make_config(tmp_path, trace={"backend": "postgres"}, **overrides)


def budget_keys(**budget: Any) -> list[dict[str, Any]]:
    return [{"id": "test-agent", "key_sha256": hash_key(GATEWAY_KEY), "budget": budget}]


async def fire(gateways: list[Gateway], n: int, run: str = "r1") -> list[int]:
    """`n` concurrent requests spread round-robin over the replicas."""
    async def one(i: int) -> int:
        resp = await gateways[i % len(gateways)].client.post(
            "/v1/chat/completions", json=CHAT, headers={"X-AgentGate-Run": run})
        return resp.status_code
    return list(await asyncio.gather(*(one(i) for i in range(n))))


async def test_rate_limit_is_shared_exactly_across_replicas(tmp_path: Path) -> None:
    config = pg_config(tmp_path, gateway_keys=budget_keys(rpm=10))
    async with open_gateway(config) as a, open_gateway(config) as b:
        codes = await fire([a, b], 30)
    assert Counter(codes) == {200: 10, 429: 20}  # in memory, each replica would allow 10


async def test_token_budget_is_never_overspent_by_racing_replicas(tmp_path: Path) -> None:
    # Two replicas' state, 60 racing reservations of 101 tokens: 1_000 fit exactly 9.
    config = pg_config(tmp_path, gateway_keys=budget_keys(max_tokens=1_000, max_cost_usd=5.0))
    PostgresTraceStore(os.environ["AGENTGATE_DATABASE_URL"]).close()  # run migrations
    replicas = [SharedState(os.environ["AGENTGATE_DATABASE_URL"], pool_size=8)
                for _ in range(2)]
    for shared in replicas:
        await shared.open()
    ledgers = [PgBudgets(shared, config.gateway_keys) for shared in replicas]
    try:
        verdicts = await asyncio.gather(*(ledgers[i % 2].admit("test-agent", 101, 0.01)
                                          for i in range(60)))
        cost_denied = await ledgers[0].admit("test-agent", 0, 10.0)
    finally:
        for shared in replicas:
            await shared.close()
    granted = [v for v in verdicts if isinstance(v, PgReservation)]
    denied = [v for v in verdicts if isinstance(v, Denied)]
    assert len(granted) == 9 and len(denied) == 51
    assert "Token budget exceeded" in denied[0].message and denied[0].retry_after >= 1
    assert isinstance(cost_denied, Denied) and "Cost budget" in cost_denied.message


async def test_seq_is_unique_and_gapless_across_replicas(tmp_path: Path) -> None:
    config = pg_config(tmp_path)
    async with open_gateway(config) as a, open_gateway(config) as b:
        codes = await fire([a, b], 24)
        await b.state.recorder.flush()
        steps = await a.steps()
        failed = a.state.recorder.failed + b.state.recorder.failed
    assert codes == [200] * 24 and failed == 0
    assert sorted(s["seq"] for s in steps) == list(range(24))


async def test_strict_replay_occurrences_are_shared(tmp_path: Path) -> None:
    config = pg_config(tmp_path)
    async with open_gateway(config) as a, open_gateway(config) as b:
        for _ in range(2):  # the same request twice in the source run
            await a.client.post("/v1/chat/completions", json=CHAT,
                                headers={"X-AgentGate-Run": "src"})
        await a.state.recorder.flush()
        replay = {"X-AgentGate-Run": "rp", "X-AgentGate-Replay": "src"}
        first = await a.client.post("/v1/chat/completions", json=CHAT, headers=replay)
        second = await b.client.post("/v1/chat/completions", json=CHAT, headers=replay)
        third = await a.client.post("/v1/chat/completions", json=CHAT, headers=replay)
    assert (first.status_code, second.status_code, third.status_code) == (200, 200, 409)
    assert third.json()["error"]["occurrence"] == 2


async def test_database_outage_fails_closed_then_recovers(tmp_path: Path) -> None:
    config = pg_config(tmp_path, gateway_keys=budget_keys(rpm=1_000))
    async with open_gateway(config) as gw:
        assert (await gw.client.get("/readyz")).status_code == 200
        shared = gw.state.sequencer._state  # type: ignore[attr-defined]
        healthy_pool = shared.pool
        shared.pool = psycopg_pool_closed(healthy_pool)
        down = await gw.client.post("/v1/chat/completions", json=CHAT)
        ready = await gw.client.get("/readyz")
        shared.pool = healthy_pool
        up = await gw.client.post("/v1/chat/completions", json=CHAT)
    assert down.status_code == 503 and down.headers["retry-after"] == "1"
    assert down.json()["error"]["code"] == "state_unavailable"
    assert ready.status_code == 503 and up.status_code == 200


def psycopg_pool_closed(pool: Any) -> Any:
    """A closed pool with the same settings: every checkout fails like a lost database."""
    return ConnectionPool(pool.conninfo, open=False)


async def test_admission_outage_records_state_unavailable(tmp_path: Path) -> None:
    config = pg_config(tmp_path, gateway_keys=budget_keys(rpm=1_000))
    async with open_gateway(config) as gw:
        budgets = gw.state.budgets
        shared = budgets._state  # type: ignore[attr-defined]
        broken = psycopg_pool_closed(shared.pool)
        original, shared.pool = shared.pool, broken
        # sequencer uses the same SharedState; give it a working twin so only admission fails
        twin = SharedState(original.conninfo)
        twin.pool = original
        gw.state.sequencer = PgSequencer(twin)
        resp = await gw.client.post("/v1/chat/completions", json=CHAT)
        shared.pool = original
        steps = await gw.steps()
    assert resp.status_code == 503
    assert [s["status"] for s in steps] == ["state_unavailable"]


async def test_settle_replaces_estimate_with_actual_usage(tmp_path: Path) -> None:
    config = pg_config(tmp_path, gateway_keys=budget_keys(
        max_tokens=100_000, default_completion_tokens=5_000))
    async with open_gateway(config) as gw:
        await gw.client.post("/v1/chat/completions", json=CHAT)
        await gw.state.budgets.flush()  # type: ignore[attr-defined]
        steps = await gw.steps()
        dsn = os.environ["AGENTGATE_DATABASE_URL"]
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT sum(tokens) FROM budget_usage").fetchone()
    assert row is not None
    assert row[0] == steps[0]["prompt_tokens"] + steps[0]["completion_tokens"] < 5_000


async def test_failed_settle_keeps_the_estimate(tmp_path: Path) -> None:
    config = pg_config(tmp_path, gateway_keys=budget_keys(max_tokens=100_000))
    async with open_gateway(config) as gw:
        budgets: Any = gw.state.budgets
        reservation = await budgets.admit("test-agent", 10, 0.0)
        shared = budgets._state
        original, shared.pool = shared.pool, psycopg_pool_closed(shared.pool)
        budgets.settle(reservation, 1, 0.0)
        await budgets.flush()
        shared.pool = original
    assert budgets.settle_failed == 1


def test_concurrent_startup_migrates_once(tmp_path: Path) -> None:
    dsn = pg_schema_dsn(tmp_path)
    errors: list[BaseException] = []

    def start() -> None:
        try:
            PostgresTraceStore(dsn).close()
        except BaseException as exc:  # pragma: no cover  surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with psycopg.connect(dsn) as conn:
        versions = [r[0] for r in conn.execute("SELECT version FROM agentgate_schema "
                                               "ORDER BY version").fetchall()]
    assert versions == sorted(migrations.POSTGRES)


def test_newer_or_unversioned_schema_is_refused(tmp_path: Path) -> None:
    dsn = pg_schema_dsn(tmp_path)
    PostgresTraceStore(dsn).close()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("INSERT INTO agentgate_schema VALUES (99, now())")
    with pytest.raises(SchemaError, match="newer than this AgentGate"):
        PostgresTraceStore(dsn)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM agentgate_schema")
    with pytest.raises(SchemaError, match="predates v2"):
        PostgresTraceStore(dsn)


async def test_missing_dsn_is_a_clear_startup_error(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from agentgate.wiring import MissingDsn
    config = pg_config(tmp_path)
    monkeypatch.delenv("AGENTGATE_DATABASE_URL")
    with pytest.raises(MissingDsn, match="AGENTGATE_DATABASE_URL"):
        async with open_gateway(config):
            pass  # pragma: no cover
