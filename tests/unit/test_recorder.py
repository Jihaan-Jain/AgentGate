from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentgate.trace.models import Step
from agentgate.trace.recorder import Recorder
from agentgate.trace.store import TraceStore


def make_step(step_id: str, run_id: str = "r1", seq: int = 0) -> Step:
    now = datetime.now(UTC)
    return Step(id=step_id, session_id="s1", run_id=run_id, seq=seq, gateway_key_id="k",
                provider="mock", model_requested="mock", started_at=now, ended_at=now,
                request_json="{}", stream=False, status="ok")


async def test_writes_steps_with_sequence(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "sub" / "t.db")
    recorder = Recorder(store)
    await recorder.start()
    for i in range(3):
        recorder.record(make_step(f"s{i}", seq=i))
    recorder.record(make_step("other", run_id="r2"))
    await recorder.stop()
    rows = store.fetch_steps("r1")
    assert [r["seq"] for r in rows] == [0, 1, 2]
    assert len(store.fetch_steps()) == 4
    store.close()


async def test_wal_mode(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "t.db")
    (mode,) = store._conn.execute("PRAGMA journal_mode").fetchone()
    assert mode == "wal"
    store.close()


async def test_write_failure_is_counted_and_writer_survives(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "t.db")
    recorder = Recorder(store)
    await recorder.start()
    recorder.record(make_step("dup"))
    recorder.record(make_step("dup"))  # same batch -> PK violation, batch rolled back
    await recorder.flush()
    assert recorder.failed == 2
    recorder.record(make_step("after", seq=1))
    await recorder.stop()
    assert [r["id"] for r in store.fetch_steps()] == ["after"]


async def test_full_queue_drops_without_blocking(tmp_path: Path) -> None:
    recorder = Recorder(TraceStore(tmp_path / "t.db"), max_queue=1)
    recorder.record(make_step("a"))
    recorder.record(make_step("b"))
    assert recorder.dropped == 1


@pytest.mark.parametrize("run_id", [None, "r1"])
async def test_fetch_empty(tmp_path: Path, run_id: str | None) -> None:
    assert TraceStore(tmp_path / "t.db").fetch_steps(run_id) == []
