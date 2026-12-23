"""Builds storage and shared state for the configured backend (ADR-0018).

sqlite: one replica. Traces in a local file; budgets, sequence numbers and replay
occurrence counters in memory (budgets rebuilt from traces at start).
postgres: any number of replicas. Traces and all shared state in one database.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from agentgate.backends import Budgets, Occurrences, Sequencer
from agentgate.budgets import BudgetLedger
from agentgate.config import Config
from agentgate.replay import Occurrences as MemoryOccurrences
from agentgate.trace.sequencer import RunSequencer
from agentgate.trace.store import SqlTraceStore, TraceStore


class MissingDsn(Exception):
    """trace.backend is postgres but the DSN environment variable is empty."""


@dataclass
class Backend:
    store: SqlTraceStore
    budgets: Budgets
    sequencer: Sequencer
    occurrences: Occurrences
    ping: Callable[[], Awaitable[None]]  # readiness: raises when state is unreachable
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    async def close(self) -> None:
        for close in reversed(self.closers):
            await close()


async def build_backend(cfg: Config) -> Backend:
    if cfg.trace.backend == "postgres":
        return await _postgres(cfg)
    store = await asyncio.to_thread(TraceStore, cfg.trace.db_path)
    budgets = BudgetLedger(cfg.gateway_keys)
    if budgets.longest_window:
        since = datetime.now(UTC) - timedelta(seconds=budgets.longest_window)
        budgets.load(await asyncio.to_thread(store.usage_since, since))

    async def ping() -> None:
        await asyncio.to_thread(store.ping)

    async def close() -> None:
        store.close()

    return Backend(store, budgets, RunSequencer(store), MemoryOccurrences(), ping, [close])


async def _postgres(cfg: Config) -> Backend:
    # Imported here so single-node installs never load the driver.
    from agentgate.shared_state import PgBudgets, PgOccurrences, PgSequencer, SharedState
    from agentgate.trace.pg_store import PostgresTraceStore

    dsn = os.environ.get(cfg.trace.dsn_env, "")
    if not dsn:
        raise MissingDsn(f"trace.backend is postgres: set {cfg.trace.dsn_env} to a "
                         "postgresql:// connection string")
    store = await asyncio.to_thread(PostgresTraceStore, dsn, cfg.trace.pool_size)
    shared = SharedState(dsn, cfg.trace.pool_size)
    try:
        await shared.open()
    except BaseException:
        store.close()
        raise
    budgets = PgBudgets(shared, cfg.gateway_keys)
    await budgets.start()

    async def close_store() -> None:
        await asyncio.to_thread(store.close)

    return Backend(store, budgets, PgSequencer(shared), PgOccurrences(shared), shared.ping,
                   [close_store, shared.close, budgets.stop])
