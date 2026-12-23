"""Postgres trace backend for multi-replica deployments (ADR-0018).

Same queries as SQLite (`SqlTraceStore`); only placeholders and connection handling differ.
Migrations run under an advisory lock, so replicas starting together migrate exactly once.
"""

from collections.abc import Callable, Sequence
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from agentgate.trace import migrations
from agentgate.trace.store import SqlTraceStore, Tx

_MIGRATION_LOCK = 72_120_001  # arbitrary, constant across versions


def pg_sql(sql: str) -> str:
    """Portable `?` placeholders to psycopg's `%s` (the SQL here has no literal % or ?)."""
    return sql.replace("%", "%%").replace("?", "%s")


class _PgTx:
    def __init__(self, cursor: psycopg.Cursor[Any]) -> None:
        self._cursor = cursor

    def execute(self, sql: str, args: Sequence[Any] = ()) -> Any:
        return self._cursor.execute(pg_sql(sql), tuple(args))

    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> Any:
        return self._cursor.executemany(pg_sql(sql), rows)


class PostgresTraceStore(SqlTraceStore):
    def __init__(self, dsn: str, pool_size: int = 10, connect_timeout: float = 5.0) -> None:
        self._pool = ConnectionPool(
            dsn, min_size=1, max_size=pool_size, timeout=connect_timeout, open=False,
            kwargs={"autocommit": True},
            name="agentgate-trace",
        )
        self._pool.open(wait=True, timeout=connect_timeout)
        try:
            self._migrate()
        except BaseException:
            self._pool.close()
            raise

    def _migrate(self) -> None:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
            conn.execute("CREATE TABLE IF NOT EXISTS agentgate_schema "
                         "(version INTEGER NOT NULL, applied_at TIMESTAMPTZ NOT NULL)")
            row = conn.execute("SELECT coalesce(max(version), 0), "
                               "to_regclass('steps') IS NOT NULL FROM agentgate_schema"
                               ).fetchone()
            current, has_steps = (int(row[0]), bool(row[1])) if row else (0, False)
            versions = migrations.plan(current, has_steps, migrations.POSTGRES,
                                       "the Postgres trace database")
            for version in versions:
                conn.execute(migrations.POSTGRES[version])  # no params: multi-statement ok
                conn.execute("INSERT INTO agentgate_schema (version, applied_at) "
                             "VALUES (%s, now())", (version,))

    def _read(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(pg_sql(sql), tuple(args)).fetchall()

    def _transaction(self, work: Callable[[Tx], None]) -> None:
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cursor:
            work(_PgTx(cursor))

    def _purge_extra(self, tx: Tx, stamp: str) -> None:
        tx.execute("DELETE FROM run_counters WHERE updated_at < ?::timestamptz", (stamp,))
        tx.execute("DELETE FROM replay_occurrences WHERE updated_at < ?::timestamptz", (stamp,))

    def close(self) -> None:
        self._pool.close()
