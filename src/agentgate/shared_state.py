"""Postgres-backed budgets, rate limits, run sequence numbers and replay occurrences, shared
by every replica (ADR-0018).

- Admission is one call to `agentgate_reserve`, which takes a per-key advisory lock: racing
  requests on different replicas cannot overspend a budget.
- Settling is asynchronous (a queue and a worker), so it never blocks a response or a
  `finally` block. A crash before settling leaves the estimate in place until the window
  ends: conservative, never an overspend.
- Any database failure on the request path raises `StateUnavailable`; the handler answers
  503 instead of serving without limits.
- Queries run on psycopg's native async pool: no threads, no lock contention with the
  event loop. Only on Windows' default (Proactor) loop, which psycopg's async mode cannot
  use, they fall back to the synchronous pool in a worker thread (development only).
"""

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg_pool import AsyncConnectionPool, ConnectionPool, PoolTimeout

from agentgate.backends import StateUnavailable
from agentgate.budgets import Denied, retry_seconds
from agentgate.config import BudgetConfig, GatewayKey
from agentgate.logs import log_event


@dataclass(frozen=True)
class PgReservation:
    key_id: str
    bucket: datetime  # usage bucket holding the estimate
    tokens: int
    cost: float


class SharedState:
    """One pool for the hot path; the components below borrow it."""

    def __init__(self, dsn: str, pool_size: int = 10, timeout: float = 2.0) -> None:
        self._dsn, self._size, self._timeout = dsn, pool_size, timeout
        self.pool: AsyncConnectionPool | ConnectionPool = self._threaded_pool()  # until open()

    def _threaded_pool(self) -> ConnectionPool:
        return ConnectionPool(self._dsn, min_size=1, max_size=self._size, timeout=self._timeout,
                              open=False, kwargs={"autocommit": True}, name="agentgate-state")

    async def open(self) -> None:
        wait = max(self._timeout, 5.0)
        if isinstance(asyncio.get_running_loop(), getattr(asyncio, "ProactorEventLoop", ())):
            await asyncio.to_thread(self.pool.open, True, wait)
            return
        self.pool = AsyncConnectionPool(self._dsn, min_size=1, max_size=self._size,
                                        timeout=self._timeout, open=False,
                                        kwargs={"autocommit": True}, name="agentgate-state")
        await self.pool.open(wait=True, timeout=wait)

    async def close(self) -> None:
        pool = self.pool
        if isinstance(pool, AsyncConnectionPool):
            await pool.close()
        else:
            await asyncio.to_thread(pool.close)

    async def _fetchone(self, sql: str, args: tuple[Any, ...]) -> tuple[Any, ...] | None:
        pool = self.pool
        if isinstance(pool, AsyncConnectionPool):
            async with pool.connection() as conn:
                return await (await conn.execute(sql, args)).fetchone()

        def blocking() -> tuple[Any, ...] | None:
            with pool.connection() as conn:
                return conn.execute(sql, args).fetchone()
        return await asyncio.to_thread(blocking)

    async def fetchone(self, sql: str, args: tuple[Any, ...]) -> tuple[Any, ...]:
        try:
            row = await self._fetchone(sql, args)
        except (psycopg.Error, PoolTimeout, OSError) as exc:
            log_event("state.unavailable", logging.ERROR, error_type=type(exc).__name__)
            raise StateUnavailable(type(exc).__name__) from exc
        if row is None:  # pragma: no cover  every query here returns exactly one row
            raise StateUnavailable("no row")
        return tuple(row)

    async def ping(self) -> None:
        await self.fetchone("SELECT 1", ())


class PgBudgets:
    def __init__(self, state: SharedState, keys: list[GatewayKey]) -> None:
        self._state = state
        self._limits: dict[str, BudgetConfig] = {k.id: k.budget for k in keys if k.budget}
        self._pending: asyncio.Queue[tuple[PgReservation, int, float]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self.settle_failed = 0

    async def start(self) -> None:
        self._task = asyncio.create_task(self._settler(), name="budget-settler")

    async def stop(self) -> None:
        await self.flush()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def flush(self) -> None:
        await self._pending.join()

    async def admit(self, key_id: str, tokens: int, cost: float) -> PgReservation | Denied | None:
        limit = self._limits.get(key_id)
        if limit is None:
            return None
        outcome, used_tokens, used_cost, retry, bucket = await self._state.fetchone(
            "SELECT * FROM agentgate_reserve(%s, %s, %s, %s, %s, %s, %s)",
            (key_id, float(limit.window_seconds), limit.max_tokens, limit.max_cost_usd,
             limit.rpm, tokens, cost))
        retry_after = retry_seconds(float(retry))
        if outcome == "ok":
            return PgReservation(key_id, bucket, tokens, cost)
        if outcome == "rate_limited":
            return Denied("rate_limited", "rate_limit_exceeded",
                          f"Rate limit of {limit.rpm} requests/minute exceeded.", retry_after)
        if outcome == "tokens":
            return Denied("budget_exceeded", "budget_exceeded",
                          f"Token budget exceeded: {used_tokens} used + {tokens} estimated "
                          f"> {limit.max_tokens} per {limit.window_seconds}s.", retry_after)
        return Denied("budget_exceeded", "budget_exceeded",
                      f"Cost budget exceeded: ${float(used_cost):.6f} used + ${cost:.6f} "
                      f"estimated > ${limit.max_cost_usd} per {limit.window_seconds}s.",
                      retry_after)

    def settle(self, reservation: Any, tokens: int, cost: float) -> None:
        if isinstance(reservation, PgReservation):
            self._pending.put_nowait((reservation, tokens, cost))

    def completion_estimate(self, key_id: str) -> int:
        limit = self._limits.get(key_id)
        return limit.default_completion_tokens if limit else 0

    async def _settler(self) -> None:
        """Applies (actual - estimate) per usage bucket, one statement per batch."""
        while True:
            batch = [await self._pending.get()]
            while len(batch) < _SETTLE_BATCH:
                try:
                    batch.append(self._pending.get_nowait())
                except asyncio.QueueEmpty:
                    break
            deltas: dict[tuple[str, datetime], tuple[int, float]] = {}
            for reservation, tokens, cost in batch:
                at = (reservation.key_id, reservation.bucket)
                d_tokens, d_cost = deltas.get(at, (0, 0.0))
                deltas[at] = (d_tokens + tokens - reservation.tokens,
                              d_cost + cost - reservation.cost)
            ordered = sorted(deltas.items())  # same lock order on every replica: no deadlocks
            try:
                await self._state.fetchone(_SETTLE, (
                    [k for (k, _), _ in ordered], [b for (_, b), _ in ordered],
                    [t for _, (t, _) in ordered], [c for _, (_, c) in ordered]))
            except StateUnavailable:
                # The estimates stay reserved until the window ends: never an overspend.
                self.settle_failed += len(batch)
            finally:
                for _ in batch:
                    self._pending.task_done()


_SETTLE_BATCH = 500
# Buckets that already left the window match nothing. Rows are locked in key order first.
_SETTLE = """
WITH d AS (SELECT * FROM unnest(%s::text[], %s::timestamptz[], %s::bigint[], %s::float8[])
           AS d(key_id, bucket, d_tokens, d_cost)),
locked AS (SELECT b.key_id, b.bucket FROM budget_usage b JOIN d USING (key_id, bucket)
           ORDER BY b.key_id, b.bucket FOR UPDATE OF b),
u AS (UPDATE budget_usage b SET tokens = b.tokens + d.d_tokens, cost = b.cost + d.d_cost
      FROM d, locked l WHERE b.key_id = d.key_id AND b.bucket = d.bucket
      AND l.key_id = d.key_id AND l.bucket = d.bucket RETURNING 1)
SELECT count(*) FROM u
"""


class PgSequencer:
    def __init__(self, state: SharedState) -> None:
        self._state = state

    async def next(self, key_id: str, run_id: str) -> int:
        (seq,) = await self._state.fetchone(
            "INSERT INTO run_counters (key_id, run_id, next, updated_at) "
            "VALUES (%s, %s, 1, now()) ON CONFLICT (key_id, run_id) DO UPDATE "
            "SET next = run_counters.next + 1, updated_at = now() RETURNING next - 1",
            (key_id, run_id))
        return int(seq)


class PgOccurrences:
    def __init__(self, state: SharedState) -> None:
        self._state = state

    async def take(self, key_id: str, run_id: str, digest: str) -> int:
        (index,) = await self._state.fetchone(
            "INSERT INTO replay_occurrences (key_id, run_id, request_hash, n, updated_at) "
            "VALUES (%s, %s, %s, 1, now()) ON CONFLICT (key_id, run_id, request_hash) "
            "DO UPDATE SET n = replay_occurrences.n + 1, updated_at = now() RETURNING n - 1",
            (key_id, run_id, digest))
        return int(index)
