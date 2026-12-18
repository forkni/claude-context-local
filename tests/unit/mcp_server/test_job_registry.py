"""Unit tests for the background-job registry (P2-A: async index job + poll).

Covers the JobRegistry lifecycle in isolation (running -> done, running ->
error, unknown job_id) — the index_directory(wait=False) wiring is exercised
separately in test_index_handlers.py / test_tool_handlers.py.
"""

import asyncio

import pytest

from mcp_server.tools.job_registry import JobRegistry, JobSpec, get_job_registry
from utils.activity import get_activity


class TestJobLifecycle:
    async def test_create_returns_running_job(self):
        registry = JobRegistry()
        job = await registry.create(kind="index_directory", target="/some/project")

        assert job.status == "running"
        assert job.kind == "index_directory"
        assert job.target == "/some/project"
        assert job.job_id  # non-empty

    async def test_mark_done_transitions_status_and_stores_result(self):
        registry = JobRegistry()
        job = await registry.create(kind="index_directory", target="/proj")

        await registry.mark_done(job.job_id, {"success": True, "files_added": 3})

        fetched = await registry.get(job.job_id)
        assert fetched is not None
        assert fetched.status == "done"
        assert fetched.result == {"success": True, "files_added": 3}
        assert fetched.finished_at is not None

    async def test_mark_error_transitions_status_and_stores_message(self):
        registry = JobRegistry()
        job = await registry.create(kind="index_directory", target="/proj")

        await registry.mark_error(job.job_id, "boom")

        fetched = await registry.get(job.job_id)
        assert fetched is not None
        assert fetched.status == "error"
        assert fetched.error == "boom"

    async def test_get_unknown_job_id_returns_none(self):
        registry = JobRegistry()
        assert await registry.get("does-not-exist") is None

    async def test_latest_for_target_picks_most_recent(self):
        registry = JobRegistry()
        older = await registry.create(kind="index_directory", target="/proj")
        await registry.mark_done(older.job_id, {})
        newer = await registry.create(kind="index_directory", target="/proj")

        latest = await registry.latest_for_target("/proj")
        assert latest is not None
        assert latest.job_id == newer.job_id

    async def test_finished_jobs_are_capped_running_jobs_kept(self, monkeypatch):
        from mcp_server.tools import job_registry

        monkeypatch.setattr(job_registry, "MAX_FINISHED_JOBS", 2)
        registry = JobRegistry()
        running = await registry.create(kind="auto_reindex", target="/p")
        done_ids = []
        for _ in range(4):
            job = await registry.create(kind="auto_reindex", target="/p")
            await registry.mark_done(job.job_id, {})
            done_ids.append(job.job_id)
        await registry.create(kind="auto_reindex", target="/p")  # triggers the trim

        assert await registry.get(running.job_id) is not None
        assert await registry.get(done_ids[0]) is None
        assert await registry.get(done_ids[1]) is None
        assert await registry.get(done_ids[2]) is not None
        assert await registry.get(done_ids[3]) is not None

    async def test_latest_for_target_no_jobs_returns_none(self):
        registry = JobRegistry()
        assert await registry.latest_for_target("/never-indexed") is None


class TestJobToStatusDict:
    async def test_running_job_has_no_result_or_error_key(self):
        registry = JobRegistry()
        job = await registry.create(kind="index_directory", target="/proj")

        d = job.to_status_dict()

        assert d["status"] == "running"
        assert d["job_id"] == job.job_id
        assert "result" not in d
        assert "error" not in d
        assert "elapsed_seconds" in d

    async def test_done_job_includes_result(self):
        registry = JobRegistry()
        job = await registry.create(kind="index_directory", target="/proj")
        await registry.mark_done(job.job_id, {"chunks_added": 10})

        d = (await registry.get(job.job_id)).to_status_dict()

        assert d["status"] == "done"
        assert d["result"] == {"chunks_added": 10}

    async def test_error_job_includes_error(self):
        registry = JobRegistry()
        job = await registry.create(kind="index_directory", target="/proj")
        await registry.mark_error(job.job_id, "disk full")

        d = (await registry.get(job.job_id)).to_status_dict()

        assert d["status"] == "error"
        assert d["error"] == "disk full"

    async def test_running_job_includes_progress_from_activity(self):
        from utils.activity import get_activity

        registry = JobRegistry()
        job = await registry.create(kind="index_directory", target="/proj")
        with get_activity().operation("index", project="/proj", job_id=job.job_id):
            get_activity().set_phase("chunking", total=8)
            get_activity().advance(2)
            d = job.to_status_dict()

        assert d["progress"]["phase"] == "chunking"
        assert (d["progress"]["done"], d["progress"]["total"]) == (2, 8)
        assert "job_id" not in d["progress"]
        # After the operation ends, a still-running job shows no stale progress.
        assert "progress" not in job.to_status_dict()


class TestTrackBackgroundTask:
    async def test_task_reference_is_dropped_after_completion(self):
        registry = JobRegistry()

        async def _noop():
            return None

        task = asyncio.create_task(_noop())
        registry.track_background_task(task)
        assert task in registry._background_tasks

        await task
        # add_done_callback runs on the next loop iteration; yield once.
        await asyncio.sleep(0)

        assert task not in registry._background_tasks


class TestGetJobRegistrySingleton:
    def test_returns_same_instance(self):
        assert get_job_registry() is get_job_registry()


def _spec(**overrides) -> JobSpec:
    fields = {
        "kind": "auto_reindex",
        "target": "/p",
        "activity_kind": "auto_reindex",
        "activity_project": "/p",
    }
    return JobSpec(**{**fields, **overrides})


class TestStart:
    async def test_stores_the_built_result_and_returns_the_value(self):
        registry = JobRegistry()

        async def work():
            return True

        run = await registry.start(_spec(result=lambda v: {"reindexed": v}), work)

        assert await run.wait() == (True, None)
        job = await registry.get(run.job_id)
        assert (job.status, job.result) == ("done", {"reindexed": True})

    async def test_exception_is_returned_and_marked(self):
        registry = JobRegistry()

        async def work():
            raise RuntimeError("disk full")

        run = await registry.start(_spec(), work)
        value, err = await run.wait()

        assert value is None
        assert str(err) == "disk full"
        job = await registry.get(run.job_id)
        assert (job.status, job.error) == ("error", "disk full")

    async def test_value_that_means_failure_marks_the_job(self):
        registry = JobRegistry()

        async def work():
            return {"error": "nope"}

        run = await registry.start(_spec(error=lambda v: v.get("error")), work)

        assert await run.wait() == ({"error": "nope"}, None)
        job = await registry.get(run.job_id)
        assert (job.status, job.error) == ("error", "nope")

    async def test_result_transform_is_skipped_when_the_value_means_failure(self):
        registry = JobRegistry()

        def build_result(value):
            return {"reindexed": value["ok"]}  # needs a success-only field

        async def work():
            return {"error": "nope"}

        run = await registry.start(
            _spec(error=lambda v: v.get("error"), result=build_result), work
        )

        assert await run.wait() == ({"error": "nope"}, None)
        job = await registry.get(run.job_id)
        assert (job.status, job.error) == ("error", "nope")

    async def test_equal_keys_share_one_run_until_it_ends(self):
        registry = JobRegistry()
        release = asyncio.Event()
        calls = []

        async def work():
            calls.append(1)
            await release.wait()

        first, second = await asyncio.gather(
            registry.start(_spec(key="p"), work),
            registry.start(_spec(key="p"), work),
        )
        assert first is second
        assert registry.running("auto_reindex", "p") is first

        release.set()
        await first.wait()

        assert registry.running("auto_reindex", "p") is None
        assert calls == [1]

    async def test_no_key_never_shares(self):
        registry = JobRegistry()

        async def work():
            return None

        first = await registry.start(_spec(), work)
        second = await registry.start(_spec(), work)

        assert first.job_id != second.job_id
        await first.wait()
        await second.wait()

    async def test_wait_timeout_leaves_the_work_running(self):
        registry = JobRegistry()
        release = asyncio.Event()

        async def work():
            await release.wait()
            return 7

        run = await registry.start(_spec(), work)
        with pytest.raises(TimeoutError):
            await run.wait(0)

        release.set()
        assert await run.wait() == (7, None)

    async def test_cancel_before_the_first_step_marks_the_job_and_never_runs_it(self):
        registry = JobRegistry()
        calls = []

        async def work():
            calls.append(1)

        run = await registry.start(_spec(), work)
        run.task.cancel()  # the task has not taken its first step yet
        with pytest.raises(asyncio.CancelledError):
            await run.task

        job = await registry.get(run.job_id)
        assert (job.status, job.error) == ("error", "cancelled")
        assert job.finished_at is not None
        assert calls == []

    async def test_cancel_before_the_first_step_frees_the_key(self):
        registry = JobRegistry()
        calls = []

        async def work():
            calls.append(1)
            return "ran"

        first = await registry.start(_spec(key="p"), work)
        first.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first.task

        assert registry.running("auto_reindex", "p") is None
        second = await registry.start(_spec(key="p"), work)
        assert second is not first
        assert await second.wait() == ("ran", None)
        assert calls == [1]

    async def test_cancel_during_the_work_marks_the_job_and_frees_the_key(self):
        registry = JobRegistry()
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.Event().wait()

        run = await registry.start(_spec(key="p"), work)
        await started.wait()
        run.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run.task

        job = await registry.get(run.job_id)
        assert (job.status, job.error) == ("error", "cancelled")
        assert registry.running("auto_reindex", "p") is None

    async def test_cancel_while_the_result_waits_for_the_lock_marks_the_job(self):
        registry = JobRegistry()
        finished = asyncio.Event()

        async def work():
            finished.set()
            return "late"

        run = await registry.start(_spec(key="p"), work)
        async with registry._lock:
            # The work is done; recording its result is now parked on the lock.
            await finished.wait()
            run.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run.task

        job = await registry.get(run.job_id)
        assert (job.status, job.error) == ("error", "cancelled")
        assert registry.running("auto_reindex", "p") is None

    async def test_work_runs_as_an_activity_that_names_the_job(self):
        registry = JobRegistry()
        seen = []

        async def work():
            seen.extend(get_activity().snapshot("/p"))

        run = await registry.start(_spec(), work)
        await run.wait()

        assert [(op["kind"], op["job_id"]) for op in seen] == [
            ("auto_reindex", run.job_id)
        ]
