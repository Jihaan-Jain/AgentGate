"""Assigns each step its position in a run at request start."""

from collections import OrderedDict

from agentgate.trace.store import TraceStore


class RunSequencer:
    def __init__(self, store: TraceStore, capacity: int = 10_000) -> None:
        self._store = store
        self._next: OrderedDict[str, int] = OrderedDict()
        self._capacity = capacity

    def next(self, run_id: str) -> int:
        seq = self._next.pop(run_id, None)
        if seq is None:
            seq = self._store.next_seq(run_id)  # run seen before a restart or eviction
        self._next[run_id] = seq + 1
        if len(self._next) > self._capacity:
            self._next.popitem(last=False)
        return seq
