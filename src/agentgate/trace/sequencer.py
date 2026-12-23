"""Assigns each step its position in a run at request start. Runs are scoped by key."""

from collections import OrderedDict

from agentgate.trace.store import SqlTraceStore


class RunSequencer:
    def __init__(self, store: SqlTraceStore, capacity: int = 10_000) -> None:
        self._store = store
        self._next: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._capacity = capacity

    async def next(self, key_id: str, run_id: str) -> int:
        run = (key_id, run_id)
        seq = self._next.pop(run, None)
        if seq is None:
            seq = self._store.next_seq(key_id, run_id)  # seen before a restart or eviction
        self._next[run] = seq + 1
        if len(self._next) > self._capacity:
            self._next.popitem(last=False)
        return seq
