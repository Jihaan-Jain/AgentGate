"""Trace storage: one SQL layer, two backends (ADR-0002, ADR-0018).

`SqlTraceStore` holds every query, written in portable SQL with `?` placeholders.
`TraceStore` runs it on SQLite (WAL, single node, the default); `PostgresTraceStore`
(trace/pg_store.py) runs it on Postgres for many replicas. Writes happen only from the
recorder's writer task; reads come from request handlers and the admin API.
"""

import json
import sqlite3
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from agentgate.trace import migrations
from agentgate.trace.migrations import SchemaError
from agentgate.trace.models import UNBILLED_STATUSES, Step

__all__ = ["RunFilter", "SchemaError", "SqlTraceStore", "TraceStore"]

SCHEMA_VERSION = max(migrations.SQLITE)

_STEP_COLUMNS = (
    "id", "run_id", "seq", "gateway_key_id", "started_at", "ended_at", "provider",
    "model_requested", "model_alias", "model_used", "route_rule", "request_json", "request_hash",
    "response_json", "stream", "status", "http_status", "error", "prompt_tokens",
    "completion_tokens", "token_source", "cost_usd", "ttft_ms", "latency_ms",
)
_INSERT_STEP = (
    f"INSERT INTO steps ({', '.join(_STEP_COLUMNS)}) "  # noqa: S608  constant columns
    f"VALUES ({', '.join('?' * len(_STEP_COLUMNS))})"
)
_UPSERT_RUN = (
    "INSERT INTO runs (gateway_key_id, id, session_id, started_at, ended_at, "
    "replay_of_run_id, replay_mode) VALUES (?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT (gateway_key_id, id) DO UPDATE SET "
    "started_at = CASE WHEN excluded.started_at < runs.started_at "
    "THEN excluded.started_at ELSE runs.started_at END, "
    "ended_at = CASE WHEN runs.ended_at IS NULL OR excluded.ended_at > runs.ended_at "
    "THEN excluded.ended_at ELSE runs.ended_at END, "
    "replay_of_run_id = coalesce(runs.replay_of_run_id, excluded.replay_of_run_id), "
    "replay_mode = coalesce(runs.replay_mode, excluded.replay_mode)"
)

# One row per run. A run is "ok" only if every step is ok, otherwise "error".
_RUNS = """
SELECT r.gateway_key_id, r.id, r.session_id, r.started_at, r.ended_at,
       r.replay_of_run_id, r.replay_mode, count(*) AS step_count,
       sum(s.prompt_tokens + s.completion_tokens) AS total_tokens,
       sum(s.cost_usd) AS total_cost_usd,
       CASE WHEN sum(CASE WHEN s.status <> 'ok' THEN 1 ELSE 0 END) = 0
            THEN 'ok' ELSE 'error' END AS status
FROM runs r JOIN steps s ON s.gateway_key_id = r.gateway_key_id AND s.run_id = r.id
GROUP BY r.gateway_key_id, r.id
"""


@dataclass(frozen=True)
class RunFilter:
    run_id: str | None = None
    status: str | None = None
    key_id: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    # cursor: (started_at, gateway_key_id, id) of the last row seen
    after: tuple[str, str, str] | None = None


def _iso(value: Any) -> Any:
    return value.isoformat(timespec="milliseconds") if hasattr(value, "isoformat") else value


class Tx(Protocol):
    """The two calls the write path needs, inside one transaction."""

    def execute(self, sql: str, args: Sequence[Any] = ...) -> Any: ...
    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> Any: ...


class SqlTraceStore(ABC):
    """Every query lives here, so both backends behave the same by construction."""

    @abstractmethod
    def _read(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]: ...

    @abstractmethod
    def _transaction(self, work: Callable[[Tx], None]) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    def ping(self) -> None:
        self._read("SELECT 1 AS ok")

    # --- writes -----------------------------------------------------------------------
    def write_steps(self, steps: list[Step]) -> None:
        """One transaction and one statement per table for the whole batch. Session and run
        rows are merged per batch and written in sorted order, so concurrent writers on
        other replicas always lock them in the same order and cannot deadlock."""
        sessions: dict[tuple[str, str], str] = {}
        runs: dict[tuple[str, str], list[Any]] = {}
        for step in steps:
            key, started, ended = step.gateway_key_id, _iso(step.started_at), _iso(step.ended_at)
            sessions[(key, step.session_id)] = min(
                started, sessions.get((key, step.session_id), started))
            run = runs.setdefault((key, step.run_id), [
                key, step.run_id, step.session_id, started, ended, step.replay_of_run_id,
                step.replay_mode])
            run[3] = min(run[3], started)
            run[4] = max(run[4] or "", ended or "") or None
        rows = []
        for step in steps:
            data = step.model_dump()
            data["stream"] = int(step.stream)
            rows.append(tuple(_iso(data[c]) for c in _STEP_COLUMNS))
        events = [(s.id, direction, e.path, e.entity_type, e.count, json.dumps(e.spans))
                  for s in steps
                  for direction, found in (("request", s.redactions),
                                           ("response", s.response_redactions))
                  for e in found]
        findings = [(s.id, f.path, f.rule) for s in steps for f in s.injection_findings]

        def work(tx: Tx) -> None:
            tx.executemany("INSERT INTO sessions (gateway_key_id, id, created_at) VALUES (?, ?, ?) "
                           "ON CONFLICT DO NOTHING",
                           [(*k, created) for k, created in sorted(sessions.items())])
            tx.executemany(_UPSERT_RUN, [runs[k] for k in sorted(runs)])
            tx.executemany(_INSERT_STEP, rows)
            if events:
                tx.executemany("INSERT INTO redaction_events (step_id, direction, path, "
                               "entity_type, count, spans_json) VALUES (?, ?, ?, ?, ?, ?)",
                               events)
            if findings:
                tx.executemany("INSERT INTO injection_findings (step_id, path, rule) "
                               "VALUES (?, ?, ?)", findings)
        self._transaction(work)

    def purge_before(self, cutoff: datetime) -> int:
        """Delete steps started before `cutoff` and everything only they referenced."""
        stamp = _iso(cutoff.astimezone(UTC))
        old = "SELECT id FROM steps WHERE started_at < ?"
        (row,) = self._read("SELECT count(*) AS n FROM steps WHERE started_at < ?", (stamp,))

        def work(tx: Tx) -> None:
            tx.execute(f"DELETE FROM redaction_events WHERE step_id IN ({old})",  # noqa: S608
                       (stamp,))
            tx.execute(f"DELETE FROM injection_findings WHERE step_id IN ({old})",  # noqa: S608
                       (stamp,))
            tx.execute("DELETE FROM steps WHERE started_at < ?", (stamp,))
            tx.execute("DELETE FROM runs WHERE NOT EXISTS (SELECT 1 FROM steps s WHERE "
                       "s.gateway_key_id = runs.gateway_key_id AND s.run_id = runs.id)")
            tx.execute("DELETE FROM sessions WHERE NOT EXISTS (SELECT 1 FROM runs r WHERE "
                       "r.gateway_key_id = sessions.gateway_key_id "
                       "AND r.session_id = sessions.id)")
            self._purge_extra(tx, stamp)
        self._transaction(work)
        return int(row["n"])

    def _purge_extra(self, tx: Tx, stamp: str) -> None:  # noqa: B027  optional hook
        """Backend-specific state to expire with old traces (none for SQLite)."""

    # --- reads ------------------------------------------------------------------------
    def fetch_steps(
        self, run_id: str | None = None, key_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Steps of one run (seq order), or all steps; `key_id` scopes the run (ADR-0013)."""
        if run_id is None:
            return self._read("SELECT * FROM steps ORDER BY started_at, seq")
        if key_id is None:
            return self._read("SELECT * FROM steps WHERE run_id = ? ORDER BY seq", (run_id,))
        return self._read(
            "SELECT * FROM steps WHERE gateway_key_id = ? AND run_id = ? ORDER BY seq",
            (key_id, run_id))

    def fetch_steps_by_hash(
        self, key_id: str, run_id: str, request_hash: str
    ) -> list[dict[str, Any]]:
        return self._read("SELECT * FROM steps WHERE gateway_key_id = ? AND run_id = ? "
                          "AND request_hash = ? ORDER BY seq", (key_id, run_id, request_hash))

    def run_exists(self, key_id: str, run_id: str) -> bool:
        return bool(self._read("SELECT 1 AS ok FROM runs WHERE gateway_key_id = ? AND id = ?",
                               (key_id, run_id)))

    def fetch_redactions(self, step_id: str) -> list[dict[str, Any]]:
        return self._read("SELECT * FROM redaction_events WHERE step_id = ? ORDER BY id",
                          (step_id,))

    def list_runs(self, flt: RunFilter, limit: int) -> list[dict[str, Any]]:
        """Run summaries, newest first, keyset-paginated on (started_at, key, id)."""
        where, args = ["1 = 1"], list[Any]()
        for column, value in (("id", flt.run_id), ("status", flt.status),
                              ("gateway_key_id", flt.key_id)):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(value)
        if flt.since is not None:
            where.append("started_at >= ?")
            args.append(_iso(flt.since.astimezone(UTC)))
        if flt.until is not None:
            where.append("started_at < ?")
            args.append(_iso(flt.until.astimezone(UTC)))
        if flt.after is not None:
            where.append("(started_at, gateway_key_id, id) < (?, ?, ?)")
            args.extend(flt.after)
        sql = (  # only constant fragments and "?" placeholders are interpolated
            f"SELECT * FROM ({_RUNS}) AS summary WHERE {' AND '.join(where)} "  # noqa: S608
            "ORDER BY started_at DESC, gateway_key_id DESC, id DESC LIMIT ?"
        )
        return self._read(sql, (*args, limit))

    def redaction_counts(
        self, key_id: str, run_id: str, direction: str = "request"
    ) -> dict[str, dict[str, int]]:
        """{step_id: {entity_type: count}} for every step of a run, for one direction."""
        rows = self._read(
            "SELECT e.step_id, e.entity_type, sum(e.count) AS n FROM redaction_events e "
            "JOIN steps s ON s.id = e.step_id WHERE s.gateway_key_id = ? AND s.run_id = ? "
            "AND e.direction = ? GROUP BY e.step_id, e.entity_type ORDER BY e.entity_type",
            (key_id, run_id, direction))
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            out.setdefault(r["step_id"], {})[r["entity_type"]] = int(r["n"])
        return out

    def injection_rules(self, key_id: str, run_id: str) -> dict[str, list[str]]:
        """{step_id: sorted distinct rules} for every flagged step of a run."""
        rows = self._read(
            "SELECT DISTINCT f.step_id, f.rule FROM injection_findings f JOIN steps s "
            "ON s.id = f.step_id WHERE s.gateway_key_id = ? AND s.run_id = ? "
            "ORDER BY f.rule", (key_id, run_id))
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r["step_id"], []).append(r["rule"])
        return out

    def aggregate(
        self, since: datetime, key_id: str | None, bucket_chars: int, latency_edges: Sequence[int]
    ) -> dict[str, list[dict[str, Any]]]:
        """Grouped counts for the dashboard; all work happens in SQL, on either backend.

        Time buckets are prefixes of the ISO `started_at` (13 chars = hour, 10 = day).
        Latency is counted into `latency_edges` buckets (upper bounds in ms), so
        percentiles never need individual rows.
        """
        where, args = "s.started_at >= ?", [_iso(since.astimezone(UTC))]
        if key_id is not None:
            where += " AND s.gateway_key_id = ?"
            args.append(key_id)
        model = "coalesce(s.model_alias, s.model_requested)"
        cases = " ".join(f"WHEN s.latency_ms <= {int(e)} THEN {i}"
                         for i, e in enumerate(latency_edges))
        queries = {  # constant fragments and "?" placeholders only
            "by_group": (
                f"SELECT s.gateway_key_id AS key_id, {model} AS model, s.status, "  # noqa: S608
                "count(*) AS n, sum(s.prompt_tokens + s.completion_tokens) AS tokens, "
                f"sum(s.cost_usd) AS cost FROM steps s WHERE {where} "
                f"GROUP BY s.gateway_key_id, {model}, s.status"),
            "series": (
                f"SELECT substr(s.started_at, 1, {int(bucket_chars)}) AS bucket, s.status, "  # noqa: S608
                f"count(*) AS n, sum(s.cost_usd) AS cost FROM steps s WHERE {where} "
                f"GROUP BY substr(s.started_at, 1, {int(bucket_chars)}), s.status"),
            "latency": (
                f"SELECT {model} AS model, CASE {cases} ELSE {len(latency_edges)} END AS slot, "  # noqa: S608
                f"count(*) AS n FROM steps s WHERE {where} AND s.latency_ms IS NOT NULL "
                f"GROUP BY {model}, CASE {cases} ELSE {len(latency_edges)} END"),
            "redactions": (
                "SELECT e.direction, e.entity_type, sum(e.count) AS n FROM redaction_events e "  # noqa: S608
                f"JOIN steps s ON s.id = e.step_id WHERE {where} "
                "GROUP BY e.direction, e.entity_type"),
            "injections": (
                "SELECT f.rule, count(*) AS n FROM injection_findings f "  # noqa: S608
                f"JOIN steps s ON s.id = f.step_id WHERE {where} GROUP BY f.rule"),
        }
        return {name: self._read(sql, args) for name, sql in queries.items()}

    def next_seq(self, key_id: str, run_id: str) -> int:
        (row,) = self._read(
            "SELECT coalesce(max(seq) + 1, 0) AS n FROM steps "
            "WHERE gateway_key_id = ? AND run_id = ?", (key_id, run_id))
        return int(row["n"])

    def usage_since(self, since: datetime) -> list[tuple[str, float, int, float]]:
        """Billed usage per step since `since`, oldest first, for rebuilding budgets."""
        marks = ", ".join("?" * len(UNBILLED_STATUSES))
        sql = (  # only "?" placeholders are interpolated
            "SELECT gateway_key_id, started_at, prompt_tokens + completion_tokens AS tokens, "  # noqa: S608
            f"cost_usd FROM steps WHERE started_at >= ? AND status NOT IN ({marks}) "
            "ORDER BY started_at"
        )
        rows = self._read(sql, (_iso(since.astimezone(UTC)), *UNBILLED_STATUSES))
        return [(r["gateway_key_id"], datetime.fromisoformat(r["started_at"]).timestamp(),
                 int(r["tokens"]), float(r["cost_usd"])) for r in rows]


class TraceStore(SqlTraceStore):
    """SQLite in WAL mode: one file, one writer, many readers. The single-node default."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        # The writer connection is used from worker threads (trace writer, retention):
        # one transaction at a time, and never after close.
        self._lock = threading.Lock()
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        (version,) = self._conn.execute("PRAGMA user_version").fetchone()
        (tables,) = self._conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()
        try:
            versions = migrations.plan(version, bool(tables), migrations.SQLITE, str(self._path))
        except SchemaError:
            self._conn.close()
            raise
        for v in versions:
            self._conn.executescript(migrations.SQLITE[v])
            self._conn.execute(f"PRAGMA user_version = {v}")

    def _read(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        conn = sqlite3.connect(self._path)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, tuple(args)).fetchall()]
        finally:
            conn.close()

    def _transaction(self, work: Callable[[Tx], None]) -> None:
        with self._lock, self._conn:
            work(self._conn)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
