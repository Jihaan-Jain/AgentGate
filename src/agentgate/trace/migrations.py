"""Numbered schema migrations for both trace backends (ADR-0018).

Version 2 is the first supported schema (runs scoped by key, ADR-0013); databases from
before it are refused. Each migration runs once, in order, and records its version.
Postgres-only migrations hold the shared state that lets many replicas run at once.
"""

from collections.abc import Callable


class SchemaError(Exception):
    """The database was created by an incompatible AgentGate version."""


_BASE = """
CREATE TABLE IF NOT EXISTS sessions (
    gateway_key_id TEXT NOT NULL, id TEXT NOT NULL, label TEXT,
    created_at TEXT NOT NULL, metadata_json TEXT, PRIMARY KEY (gateway_key_id, id));
CREATE TABLE IF NOT EXISTS runs (
    gateway_key_id TEXT NOT NULL, id TEXT NOT NULL, session_id TEXT NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT, status TEXT,
    replay_of_run_id TEXT, replay_mode TEXT, PRIMARY KEY (gateway_key_id, id));
CREATE TABLE IF NOT EXISTS steps (
    id TEXT PRIMARY KEY, gateway_key_id TEXT NOT NULL, run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT, provider TEXT NOT NULL,
    model_requested TEXT NOT NULL, model_alias TEXT, model_used TEXT, route_rule TEXT,
    request_json TEXT NOT NULL, request_hash TEXT, response_json TEXT,
    stream INTEGER NOT NULL, status TEXT NOT NULL, http_status INTEGER, error TEXT,
    prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
    token_source TEXT NOT NULL, cost_usd {real} NOT NULL, ttft_ms INTEGER, latency_ms INTEGER,
    UNIQUE (gateway_key_id, run_id, seq));
CREATE TABLE IF NOT EXISTS redaction_events (
    id {serial}, step_id TEXT NOT NULL REFERENCES steps(id),
    direction TEXT NOT NULL, path TEXT NOT NULL, entity_type TEXT NOT NULL,
    count INTEGER NOT NULL, spans_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_steps_hash ON steps(gateway_key_id, run_id, request_hash);
CREATE INDEX IF NOT EXISTS ix_steps_key_time ON steps(gateway_key_id, started_at);
CREATE INDEX IF NOT EXISTS ix_steps_time ON steps(started_at);
CREATE INDEX IF NOT EXISTS ix_runs_session ON runs(gateway_key_id, session_id);
CREATE INDEX IF NOT EXISTS ix_redactions_step ON redaction_events(step_id);
"""

_INJECTION = """
CREATE TABLE IF NOT EXISTS injection_findings (
    id {serial}, step_id TEXT NOT NULL REFERENCES steps(id),
    path TEXT NOT NULL, rule TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_injection_step ON injection_findings(step_id);
"""

# Shared state for many replicas (Postgres only). Times come from the database clock, so
# replicas with skewed clocks still agree on windows.
_PG_SHARED_STATE = """
-- Budgets as time buckets, so admission cost is constant however busy a key is: usage in
-- buckets of window/60 (at least 1 s), requests in 1 s buckets. A bucket that overlaps the
-- window counts whole, which makes the window up to one bucket (~1.7%) longer: conservative,
-- never an overspend.
CREATE TABLE IF NOT EXISTS budget_usage (
    key_id TEXT NOT NULL, bucket TIMESTAMPTZ NOT NULL,
    tokens BIGINT NOT NULL, cost DOUBLE PRECISION NOT NULL, PRIMARY KEY (key_id, bucket));
CREATE TABLE IF NOT EXISTS budget_requests (
    key_id TEXT NOT NULL, bucket TIMESTAMPTZ NOT NULL, n BIGINT NOT NULL,
    PRIMARY KEY (key_id, bucket));
CREATE TABLE IF NOT EXISTS run_counters (
    key_id TEXT NOT NULL, run_id TEXT NOT NULL, next BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (key_id, run_id));
CREATE TABLE IF NOT EXISTS replay_occurrences (
    key_id TEXT NOT NULL, run_id TEXT NOT NULL, request_hash TEXT NOT NULL, n BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (key_id, run_id, request_hash));

-- One round trip per admission. A per-key advisory lock serialises concurrent reservations
-- from every replica, so a budget can never be overspent by racing requests. Returns the
-- usage bucket the estimate went into; settling adjusts that bucket by (actual - estimate).
CREATE OR REPLACE FUNCTION agentgate_reserve(
    p_key TEXT, p_window_s DOUBLE PRECISION, p_max_tokens BIGINT,
    p_max_cost DOUBLE PRECISION, p_rpm INTEGER, p_tokens BIGINT, p_cost DOUBLE PRECISION)
RETURNS TABLE (outcome TEXT, used_tokens BIGINT, used_cost DOUBLE PRECISION,
               retry_after DOUBLE PRECISION, bucket TIMESTAMPTZ)
LANGUAGE plpgsql AS $$
DECLARE
    v_now TIMESTAMPTZ := clock_timestamp();
    v_width DOUBLE PRECISION := greatest(1, floor(p_window_s / 60));
    v_span INTERVAL := make_interval(secs => p_window_s + v_width);
    v_second TIMESTAMPTZ := date_trunc('second', v_now);
    v_count BIGINT;
    v_oldest TIMESTAMPTZ;
BEGIN
    -- Commit without waiting for the WAL flush: the lock is held until commit, so a flush
    -- per admission would cap each key at 1/fsync-latency. A database crash can lose the
    -- last few hundred ms of reservations (ADR-0018); nothing else is relaxed.
    PERFORM set_config('synchronous_commit', 'off', true);
    PERFORM pg_advisory_xact_lock(hashtextextended(p_key, 7213));
    bucket := to_timestamp(floor(extract(epoch FROM v_now) / v_width) * v_width);
    IF p_rpm IS NOT NULL THEN
        DELETE FROM budget_requests r WHERE r.key_id = p_key
            AND r.bucket <= v_now - interval '61 seconds';
        SELECT coalesce(sum(r.n), 0), min(r.bucket) INTO v_count, v_oldest
            FROM budget_requests r WHERE r.key_id = p_key;
        IF v_count >= p_rpm THEN
            outcome := 'rate_limited'; used_tokens := 0; used_cost := 0;
            retry_after := extract(epoch FROM (v_oldest + interval '61 seconds' - v_now));
            RETURN NEXT; RETURN;
        END IF;
    END IF;
    DELETE FROM budget_usage u WHERE u.key_id = p_key AND u.bucket <= v_now - v_span;
    SELECT coalesce(sum(u.tokens), 0), coalesce(sum(u.cost), 0), min(u.bucket)
        INTO used_tokens, used_cost, v_oldest FROM budget_usage u WHERE u.key_id = p_key;
    retry_after := CASE WHEN v_oldest IS NULL THEN 1
        ELSE extract(epoch FROM (v_oldest + v_span - v_now)) END;
    IF p_max_tokens IS NOT NULL AND used_tokens + p_tokens > p_max_tokens THEN
        outcome := 'tokens'; RETURN NEXT; RETURN;
    END IF;
    IF p_max_cost IS NOT NULL AND used_cost + p_cost > p_max_cost THEN
        outcome := 'cost'; RETURN NEXT; RETURN;
    END IF;
    INSERT INTO budget_usage AS u (key_id, bucket, tokens, cost)
        VALUES (p_key, bucket, p_tokens, p_cost)
        ON CONFLICT ON CONSTRAINT budget_usage_pkey DO UPDATE
        SET tokens = u.tokens + excluded.tokens, cost = u.cost + excluded.cost;
    IF p_rpm IS NOT NULL THEN
        INSERT INTO budget_requests AS r (key_id, bucket, n) VALUES (p_key, v_second, 1)
            ON CONFLICT ON CONSTRAINT budget_requests_pkey DO UPDATE SET n = r.n + 1;
    END IF;
    outcome := 'ok'; RETURN NEXT;
END $$;
"""

SQLITE: dict[int, str] = {
    2: _BASE.format(real="REAL", serial="INTEGER PRIMARY KEY"),
    3: _INJECTION.format(serial="INTEGER PRIMARY KEY"),
}
POSTGRES: dict[int, str] = {
    2: _BASE.format(real="DOUBLE PRECISION", serial="BIGINT GENERATED ALWAYS AS IDENTITY "
                                                     "PRIMARY KEY"),
    3: _INJECTION.format(serial="BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"),
    4: _PG_SHARED_STATE,
}
FIRST_SUPPORTED = 2


def plan(current: int, has_tables: bool, migrations: dict[int, str], where: str) -> list[int]:
    """Versions to apply, in order. Raises SchemaError for databases we must not touch."""
    latest = max(migrations)
    if not has_tables:
        return sorted(migrations)
    if current > latest:
        raise SchemaError(f"{where} uses trace schema v{current}, newer than this AgentGate "
                          f"(v{latest}). Upgrade AgentGate or restore a backup.")
    if current < FIRST_SUPPORTED:
        raise SchemaError(f"{where} uses trace schema v{current}, which predates "
                          f"v{FIRST_SUPPORTED} and cannot be migrated. Move the file aside.")
    return [v for v in sorted(migrations) if v > current]


def apply_all(versions: list[int], migrations: dict[int, str],
              run: Callable[[int, str], None]) -> None:
    for version in versions:
        run(version, migrations[version])
