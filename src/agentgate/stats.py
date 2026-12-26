"""Dashboard numbers: totals, a time series, per-model and per-key breakdowns.

Built from `SqlTraceStore.aggregate`, which groups in SQL; nothing here touches step rows.
Latency percentiles come from a fixed histogram, so they are upper bounds of a bucket.
"""

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel

from agentgate.trace.store import SqlTraceStore

Range = Literal["24h", "7d", "30d"]
Outcome = Literal["ok", "blocked", "error"]

# Refused by the gateway on purpose: limits, policy, safety checks.
BLOCKED = frozenset({"policy_denied", "budget_exceeded", "rate_limited", "injection_blocked",
                     "replay_miss"})
LATENCY_EDGES_MS = (50, 100, 250, 500, 1_000, 2_500, 5_000, 10_000, 30_000, 60_000, 120_000)
_RANGES: dict[str, tuple[timedelta, int, timedelta]] = {  # span, bucket chars, bucket step
    "24h": (timedelta(hours=24), 13, timedelta(hours=1)),
    "7d": (timedelta(days=7), 13, timedelta(hours=1)),
    "30d": (timedelta(days=30), 10, timedelta(days=1)),
}


def outcome(status: str) -> Outcome:
    return "ok" if status == "ok" else "blocked" if status in BLOCKED else "error"


class Totals(BaseModel):
    requests: int = 0
    ok: int = 0
    blocked: int = 0
    errors: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    p50_ms: int | None = None
    p95_ms: int | None = None
    redactions: int = 0
    output_secrets: int = 0
    injection_flags: int = 0


class Bucket(BaseModel):
    start: str  # ISO prefix: "2026-12-23T07" (hour) or "2026-12-23" (day)
    ok: int = 0
    blocked: int = 0
    errors: int = 0
    cost_usd: float = 0.0


class Breakdown(BaseModel):
    name: str
    requests: int = 0
    errors: int = 0
    blocked: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    p95_ms: int | None = None


class Stats(BaseModel):
    range: Range
    since: str
    bucket: Literal["hour", "day"]
    totals: Totals
    series: list[Bucket]
    by_model: list[Breakdown]
    by_key: list[Breakdown]
    redactions: dict[str, int]  # entity type -> count, request direction
    injection_rules: dict[str, int]


def percentile(counts: Iterable[int], q: float) -> int | None:
    """Upper edge (ms) of the histogram bucket holding quantile q; None without data."""
    counts = list(counts)
    total = sum(counts)
    if not total:
        return None
    seen = 0
    for i, n in enumerate(counts):
        seen += n
        if seen >= q * total:
            return LATENCY_EDGES_MS[i] if i < len(LATENCY_EDGES_MS) else LATENCY_EDGES_MS[-1]
    return LATENCY_EDGES_MS[-1]  # pragma: no cover  the loop always reaches total


def _buckets(since: datetime, now: datetime, chars: int, step: timedelta) -> list[str]:
    """Every bucket in the range, so quiet hours show as zero instead of disappearing."""
    start = since.replace(minute=0, second=0, microsecond=0)
    if chars == 10:
        start = start.replace(hour=0)
    out, at = [], start
    while at <= now:
        out.append(at.isoformat()[:chars])
        at += step
    return out


def build(store: SqlTraceStore, range_: Range, key_id: str | None,
          now: datetime | None = None) -> Stats:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    span, chars, step = _RANGES[range_]
    since = now - span
    raw = store.aggregate(since, key_id, chars, LATENCY_EDGES_MS)

    totals = Totals()
    models: dict[str, Breakdown] = {}
    keys: dict[str, Breakdown] = {}
    for row in raw["by_group"]:
        n, tokens, cost = int(row["n"]), int(row["tokens"] or 0), float(row["cost"] or 0)
        kind = outcome(row["status"])
        for target in (totals, models.setdefault(row["model"], Breakdown(name=row["model"])),
                       keys.setdefault(row["key_id"], Breakdown(name=row["key_id"]))):
            target.requests += n
            target.tokens += tokens
            target.cost_usd += cost
            if kind == "error":
                target.errors += n
            elif kind == "blocked":
                target.blocked += n
        if kind == "ok":
            totals.ok += n

    series = {b: Bucket(start=b) for b in _buckets(since, now, chars, step)}
    for row in raw["series"]:
        bucket = series.setdefault(row["bucket"], Bucket(start=row["bucket"]))
        kind = outcome(row["status"])
        if kind == "ok":
            bucket.ok += int(row["n"])
        elif kind == "blocked":
            bucket.blocked += int(row["n"])
        else:
            bucket.errors += int(row["n"])
        bucket.cost_usd += float(row["cost"] or 0)

    hist: dict[str, list[int]] = defaultdict(lambda: [0] * (len(LATENCY_EDGES_MS) + 1))
    for row in raw["latency"]:
        hist[row["model"]][int(row["slot"])] += int(row["n"])
    overall = [sum(col) for col in zip(*hist.values(), strict=True)] if hist else []
    totals.p50_ms, totals.p95_ms = percentile(overall, 0.5), percentile(overall, 0.95)
    for name, counts in hist.items():
        if name in models:
            models[name].p95_ms = percentile(counts, 0.95)

    redactions: dict[str, int] = {}
    for row in raw["redactions"]:
        if row["direction"] == "request":
            redactions[row["entity_type"]] = int(row["n"])
            totals.redactions += int(row["n"])
        else:
            totals.output_secrets += int(row["n"])
    rules = {row["rule"]: int(row["n"]) for row in raw["injections"]}
    totals.injection_flags = sum(rules.values())

    def by_cost(items: dict[str, Breakdown]) -> list[Breakdown]:
        return sorted(items.values(), key=lambda b: (-b.cost_usd, -b.requests, b.name))

    return Stats(range=range_, since=since.isoformat(timespec="seconds"),
                 bucket="day" if chars == 10 else "hour", totals=totals,
                 series=[series[k] for k in sorted(series)], by_model=by_cost(models),
                 by_key=by_cost(keys), redactions=dict(sorted(redactions.items())),
                 injection_rules=dict(sorted(rules.items())))

