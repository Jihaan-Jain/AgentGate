"""Async queue and single writer task.

`record` is synchronous and non-blocking, so it is safe to call from `finally` blocks,
including during cancellation. A slow or failing DB never delays a response.
"""

import asyncio
import contextlib
import logging

from agentgate.logs import log_event
from agentgate.trace.models import Step
from agentgate.trace.store import SqlTraceStore

_BATCH = 100


class Recorder:
    def __init__(self, store: SqlTraceStore, max_queue: int = 10_000) -> None:
        self._store = store
        self._queue: asyncio.Queue[Step] = asyncio.Queue(maxsize=max_queue)
        self._task: asyncio.Task[None] | None = None
        self.dropped = 0
        self.failed = 0

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="trace-writer")

    def record(self, step: Step) -> None:
        try:
            self._queue.put_nowait(step)
        except asyncio.QueueFull:
            self.dropped += 1
            log_event("trace.dropped", logging.WARNING, step_id=step.id)

    async def flush(self) -> None:
        await self._queue.join()

    async def stop(self) -> None:
        await self.flush()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            batch = [await self._queue.get()]
            while len(batch) < _BATCH:
                try:
                    batch.append(self._queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            try:
                await asyncio.to_thread(self._store.write_steps, batch)
            except Exception as exc:  # keep the writer alive whatever the DB does
                self.failed += len(batch)
                log_event("trace.write_failed", logging.ERROR, count=len(batch),
                          error_type=type(exc).__name__)
            finally:
                for _ in batch:
                    self._queue.task_done()
