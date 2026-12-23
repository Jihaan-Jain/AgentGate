"""What the request path needs from state, independent of where it lives (ADR-0018).

Single node: in-memory budgets, sequencer and occurrence counters over SQLite.
Many replicas: the same interfaces backed by Postgres (shared_state.py).
"""

from typing import Any, Protocol

from agentgate.budgets import Denied


class StateUnavailable(Exception):
    """Shared state could not be reached. Callers fail closed (HTTP 503)."""


class Budgets(Protocol):
    async def admit(self, key_id: str, tokens: int, cost: float) -> Any:
        """A reservation, a `Denied`, or None when the key has no budget."""
        ...

    def settle(self, reservation: Any, tokens: int, cost: float) -> None:
        """Replace the estimate with actual usage. Must not block or raise."""
        ...

    def completion_estimate(self, key_id: str) -> int: ...


class Sequencer(Protocol):
    async def next(self, key_id: str, run_id: str) -> int: ...


class Occurrences(Protocol):
    async def take(self, key_id: str, run_id: str, digest: str) -> int: ...


__all__ = ["Budgets", "Denied", "Occurrences", "Sequencer", "StateUnavailable"]
