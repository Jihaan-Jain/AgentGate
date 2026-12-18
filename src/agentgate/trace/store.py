"""SQLite (WAL) access: schema, writes, queries (ADR-0002).

Writes happen only from the recorder's single writer task.
"""

import sqlite3
from pathlib import Path
from typing import Any

from agentgate.trace.models import Step

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, gateway_key_id TEXT NOT NULL, label TEXT,
    created_at TEXT NOT NULL, metadata_json TEXT);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
    started_at TEXT NOT NULL, ended_at TEXT, status TEXT,
    replay_of_run_id TEXT REFERENCES runs(id), replay_mode TEXT);
CREATE TABLE IF NOT EXISTS steps (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT, provider TEXT NOT NULL,
    model_requested TEXT NOT NULL, model_used TEXT, route_rule TEXT,
    request_json TEXT NOT NULL, request_hash TEXT, response_json TEXT,
    stream INTEGER NOT NULL, status TEXT NOT NULL, http_status INTEGER, error TEXT,
    prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
    token_source TEXT NOT NULL, cost_usd REAL NOT NULL, ttft_ms INTEGER, latency_ms INTEGER,
    UNIQUE (run_id, seq));
CREATE INDEX IF NOT EXISTS ix_steps_hash ON steps(request_hash);
CREATE INDEX IF NOT EXISTS ix_runs_session ON runs(session_id);
"""

_STEP_COLUMNS = (
    "id", "run_id", "started_at", "ended_at", "provider", "model_requested", "model_used",
    "route_rule", "request_json", "request_hash", "response_json", "stream", "status",
    "http_status", "error", "prompt_tokens", "completion_tokens", "token_source", "cost_usd",
    "ttft_ms", "latency_ms",
)
_INSERT_STEP = (
    f"INSERT INTO steps ({', '.join(_STEP_COLUMNS)}, seq) "  # noqa: S608  constant columns
    f"VALUES ({', '.join('?' * (len(_STEP_COLUMNS) + 1))})"
)


def _iso(value: Any) -> Any:
    return value.isoformat(timespec="milliseconds") if hasattr(value, "isoformat") else value


class TraceStore:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)

    def write_steps(self, steps: list[Step]) -> None:
        with self._conn:  # one transaction per batch
            for step in steps:
                self._write_step(step)

    def _write_step(self, step: Step) -> None:
        started, ended = _iso(step.started_at), _iso(step.ended_at)
        self._conn.execute(
            "INSERT OR IGNORE INTO sessions (id, gateway_key_id, created_at) VALUES (?, ?, ?)",
            (step.session_id, step.gateway_key_id, started),
        )
        self._conn.execute(
            "INSERT INTO runs (id, session_id, started_at, ended_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "started_at = min(started_at, excluded.started_at), "
            "ended_at = max(coalesce(ended_at, ''), excluded.ended_at)",
            (step.run_id, step.session_id, started, ended),
        )
        (seq,) = self._conn.execute(
            "SELECT coalesce(max(seq) + 1, 0) FROM steps WHERE run_id = ?", (step.run_id,)
        ).fetchone()
        row = step.model_dump()
        self._conn.execute(_INSERT_STEP, (*(_iso(row[c]) for c in _STEP_COLUMNS), seq))

    def fetch_steps(self, run_id: str | None = None) -> list[dict[str, Any]]:
        conn = sqlite3.connect(self._path)
        try:
            conn.row_factory = sqlite3.Row
            sql, args = "SELECT * FROM steps", tuple[str, ...]()
            if run_id is not None:
                sql, args = sql + " WHERE run_id = ?", (run_id,)
            rows = conn.execute(sql + " ORDER BY started_at, seq", args).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self._conn.close()
