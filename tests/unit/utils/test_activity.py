"""Tests for utils.activity (server activity tracker)."""

import asyncio
import threading

import pytest

from utils.activity import ActivityTracker
from utils.progress import estimate_remaining


@pytest.fixture
def tracker() -> ActivityTracker:
    return ActivityTracker()


def test_idle_snapshot_is_empty(tracker):
    assert tracker.snapshot() == []


def test_hooks_without_operation_are_noops(tracker):
    tracker.set_phase("chunking", total=10)
    tracker.advance(3)
    assert tracker.snapshot() == []


def test_operation_records_phase_and_counts(tracker):
    with tracker.operation("index", project="D:/proj", job_id="index_directory-1"):
        tracker.set_phase("chunking", total=10)
        tracker.advance()
        tracker.advance(2)
        (op,) = tracker.snapshot()
        assert op["kind"] == "index"
        assert op["project"] == "D:/proj"
        assert op["job_id"] == "index_directory-1"
        assert op["phase"] == "chunking"
        assert (op["done"], op["total"]) == (3, 10)
        assert op["elapsed_seconds"] >= 0
    assert tracker.snapshot() == []


def test_set_phase_resets_counts(tracker):
    with tracker.operation("index", project="p"):
        tracker.set_phase("chunking", total=10)
        tracker.advance(10)
        tracker.set_phase("saving index")
        (op,) = tracker.snapshot()
        assert op["phase"] == "saving index"
        assert "done" not in op and "total" not in op


def test_nested_operation_gets_its_own_updates(tracker):
    with tracker.operation("index", project="p"):
        tracker.set_phase("chunking", total=5)
        with tracker.operation("model_load"):
            tracker.set_phase("loading model")
        tracker.advance()
        (op,) = tracker.snapshot()
        assert op["phase"] == "chunking"
        assert op["done"] == 1


def test_to_thread_worker_updates_callers_operation(tracker):
    async def main():
        with tracker.operation("auto_reindex", project="p"):
            await asyncio.to_thread(tracker.set_phase, "embedding", 4)
            await asyncio.to_thread(tracker.advance, 2)
            return tracker.snapshot()

    (op,) = asyncio.run(main())
    assert (op["phase"], op["done"], op["total"]) == ("embedding", 2, 4)


def test_concurrent_operations_do_not_mix(tracker):
    """Two threads, two projects: each thread's hooks hit only its own operation."""
    barrier = threading.Barrier(2)
    seen: dict[str, int] = {}

    def run(project: str, n: int) -> None:
        with tracker.operation("index", project=project):
            tracker.set_phase("chunking", total=100)
            barrier.wait()  # both operations open before any advance
            for _ in range(n):
                tracker.advance()
            barrier.wait()  # both done advancing before either reads
            (op,) = tracker.snapshot(project)
            seen[project] = op["done"]
            barrier.wait()  # both read before either closes its operation

    threads = [
        threading.Thread(target=run, args=("/A", 7)),
        threading.Thread(target=run, args=("/B", 11)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen == {"/A": 7, "/B": 11}
    assert tracker.snapshot() == []


def test_snapshot_project_filter_keeps_projectless_ops(tracker):
    with (
        tracker.operation("index", project="/x/proj"),
        tracker.operation("model_load"),
    ):
        # Paths are compared normalized (a trailing separator does not matter).
        kinds = {op["kind"] for op in tracker.snapshot("/x/proj/")}
        assert kinds == {"index", "model_load"}
        assert {op["kind"] for op in tracker.snapshot("/x/other")} == {"model_load"}


def test_operation_removed_on_exception(tracker):
    with pytest.raises(RuntimeError), tracker.operation("index", project="p"):
        raise RuntimeError("boom")
    assert tracker.snapshot() == []


def test_phase_spinner_sets_phase(tracker, monkeypatch):
    from utils import console

    monkeypatch.setattr(console, "get_activity", lambda: tracker)
    with (
        tracker.operation("index", project="p"),
        console.phase_spinner("Building graph..."),
    ):
        (op,) = tracker.snapshot()
    assert op["phase"] == "building graph"


def test_model_load_records_projectless_operation(tracker):
    with tracker.model_load("org/model"):
        (op,) = tracker.snapshot("any-project")
    assert op["kind"] == "model_load"
    assert op["phase"] == "loading model org/model"
    assert "project" not in op


@pytest.mark.parametrize(
    ("done", "total", "elapsed", "expected"),
    [
        (5, 10, 5.0, 5.0),
        (0, 10, 5.0, None),
        (10, 10, 5.0, None),
        (5, 10, 0.0, None),
    ],
    ids=["half-done", "nothing-done", "all-done", "no-time-elapsed"],
)
def test_estimate_remaining(done, total, elapsed, expected):
    assert estimate_remaining(done, total, elapsed) == expected
