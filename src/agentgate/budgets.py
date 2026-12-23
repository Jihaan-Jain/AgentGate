"""Per-key token/cost budgets over a sliding window, and requests-per-minute (ADR-0008).

This is the single-node ledger, kept in memory; shared_state.PgBudgets is the multi-replica
one (ADR-0018). Both satisfy backends.Budgets.

`reserve` is synchronous (no await), so concurrent requests on one event loop can't both
pass the check. Each reservation holds the estimate until `settle` replaces it with
actual usage. Overruns are recorded and block the next request.
"""

import math
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from agentgate.config import BudgetConfig, GatewayKey

_MINUTE = 60.0


@dataclass
class Reservation:
    ts: float
    tokens: int
    cost: float


@dataclass(frozen=True)
class Denied:
    status: Literal["budget_exceeded", "rate_limited"]
    code: str
    message: str
    retry_after: int


class BudgetLedger:
    def __init__(self, keys: Iterable[GatewayKey], clock: Callable[[], float] = time.time):
        self._limits: dict[str, BudgetConfig] = {k.id: k.budget for k in keys if k.budget}
        self._clock = clock
        self._usage: dict[str, deque[Reservation]] = defaultdict(deque)
        self._requests: dict[str, deque[float]] = defaultdict(deque)

    @property
    def longest_window(self) -> int:
        return max((b.window_seconds for b in self._limits.values()), default=0)

    def load(self, rows: Iterable[tuple[str, float, int, float]]) -> None:
        """Seed from recorded steps (key_id, ts, tokens, cost), oldest first."""
        for key_id, ts, tokens, cost in rows:
            if key_id in self._limits:
                self._usage[key_id].append(Reservation(ts, tokens, cost))

    def reserve(self, key_id: str, tokens: int, cost: float) -> Reservation | Denied | None:
        """None means the key has no budget; nothing to settle."""
        limit = self._limits.get(key_id)
        if limit is None:
            return None
        now = self._clock()
        requests = self._requests[key_id]
        if limit.rpm is not None:
            _prune_ts(requests, now - _MINUTE)
            if len(requests) >= limit.rpm:
                return Denied("rate_limited", "rate_limit_exceeded",
                              f"Rate limit of {limit.rpm} requests/minute exceeded.",
                              retry_seconds(requests[0] + _MINUTE - now))
        usage = self._usage[key_id]
        while usage and usage[0].ts <= now - limit.window_seconds:
            usage.popleft()
        retry = retry_seconds(usage[0].ts + limit.window_seconds - now) if usage else 1
        used_tokens, used_cost = sum(r.tokens for r in usage), sum(r.cost for r in usage)
        if limit.max_tokens is not None and used_tokens + tokens > limit.max_tokens:
            return Denied("budget_exceeded", "budget_exceeded",
                          f"Token budget exceeded: {used_tokens} used + {tokens} estimated "
                          f"> {limit.max_tokens} per {limit.window_seconds}s.", retry)
        if limit.max_cost_usd is not None and used_cost + cost > limit.max_cost_usd:
            return Denied("budget_exceeded", "budget_exceeded",
                          f"Cost budget exceeded: ${used_cost:.6f} used + ${cost:.6f} estimated "
                          f"> ${limit.max_cost_usd} per {limit.window_seconds}s.", retry)
        reservation = Reservation(now, tokens, cost)
        usage.append(reservation)
        if limit.rpm is not None:
            requests.append(now)
        return reservation

    async def admit(self, key_id: str, tokens: int, cost: float) -> Reservation | Denied | None:
        return self.reserve(key_id, tokens, cost)

    def completion_estimate(self, key_id: str) -> int:
        limit = self._limits.get(key_id)
        return limit.default_completion_tokens if limit else 0

    @staticmethod
    def settle(reservation: object, tokens: int, cost: float) -> None:
        if isinstance(reservation, Reservation):
            reservation.tokens, reservation.cost = tokens, cost


def _prune_ts(items: deque[float], cutoff: float) -> None:
    while items and items[0] <= cutoff:
        items.popleft()


def retry_seconds(seconds: float) -> int:
    return max(1, math.ceil(seconds))
