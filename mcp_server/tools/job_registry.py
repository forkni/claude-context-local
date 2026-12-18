"""In-memory background-job registry for long-running MCP tool calls.

Implements the paper's mitigation (arXiv:2606.30317v1 §V-C, "Synchronous
Long-Running Operations" anti-pattern): instead of blocking a tool call for
the full duration of an expensive operation (e.g. indexing a large repo),
the handler launches the work as a background asyncio task, returns a
``job_id`` immediately, and the caller polls a status tool
(``get_index_status``) until the job reaches a terminal state.

``JobRegistry.start`` owns the body every background tool job shares: the
server-activity entry, the done/error/cancelled marking, the bounded wait and
single flight for equal keys.

Process-local and in-memory by design — jobs do not survive a server
restart and are not shared across worker processes. That is an acceptable
trade-off for this server (a single long-lived stdio/HTTP process).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import Any, Literal

from utils.activity import OperationKind, get_activity


logger = logging.getLogger(__name__)


JobStatus = Literal["running", "done", "error"]

#: Finished jobs kept for get_index_status(job_id=...) polls; older ones are dropped.
MAX_FINISHED_JOBS = 50


@dataclass
class Job:
    """One tracked background operation."""

    job_id: str
    kind: str
    target: str
    status: JobStatus = "running"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None

    def to_status_dict(self) -> dict[str, Any]:
        """Render this job as a JSON-safe dict for a tool response."""
        d: dict[str, Any] = {
            "job_id": self.job_id,
            "kind": self.kind,
            "target": self.target,
            "status": self.status,
        }
        end = self.finished_at if self.finished_at is not None else time.time()
        d["elapsed_seconds"] = round(end - self.started_at, 2)
        if self.status == "done" and self.result is not None:
            d["result"] = self.result
        elif self.status == "error" and self.error is not None:
            d["error"] = self.error
        elif self.status == "running":
            progress = _progress_for(self.job_id)
            if progress:
                d["progress"] = progress
        return d


def _progress_for(job_id: str) -> dict[str, Any] | None:
    """The server-activity entry of a running job: phase, done/total, ETA."""
    for op in get_activity().snapshot():
        if op.get("job_id") == job_id:
            return {
                k: v for k, v in op.items() if k not in ("kind", "project", "job_id")
            }
    return None


def env_seconds(name: str, default: float, *, allow_zero: bool) -> float:
    """Seconds from env var *name*, or *default* when unset or invalid."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning(f"[BUSY] ignoring invalid {name}={raw!r}")
        return default
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        logger.warning(f"[BUSY] ignoring invalid {name}={raw!r}")
        return default
    return value


@dataclass(frozen=True)
class JobSpec:
    """What a background job is and how its outcome is recorded."""

    kind: str
    target: str
    activity_kind: OperationKind
    activity_project: str | None = None
    #: Jobs of one kind with an equal key share a run; None = never shared.
    key: Hashable | None = None
    #: Builds the stored job result from the work's value (default: the value).
    result: Callable[[Any], Any] | None = None
    #: Error text when a returned value means failure, else None.
    error: Callable[[Any], str | None] | None = None


@dataclass
class JobRun:
    """One background job in flight: its job id and its task."""

    job_id: str | None = None
    task: asyncio.Task | None = None
    #: Set once ``task`` exists or the start failed, for identical calls that
    #: arrive while the job is being registered.
    started: asyncio.Event = field(default_factory=asyncio.Event)

    async def wait(
        self, timeout: float | None = None
    ) -> tuple[Any, BaseException | None]:
        """``(value, error)`` of the work. A TimeoutError leaves it running."""
        if self.task is None:
            raise RuntimeError("The background job was not started")
        # shield: a timeout or a client cancel here must not stop the work.
        return await asyncio.wait_for(asyncio.shield(self.task), timeout)


class JobRegistry:
    """Process-wide registry of background jobs, guarded by an asyncio.Lock."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = asyncio.Lock()
        self._counter = itertools.count(1)
        # Fire-and-forget asyncio.create_task() results must be held with a
        # strong reference or the event loop's task may be garbage-collected
        # before it finishes — a well-documented asyncio pitfall. Tracking
        # tasks here (and dropping them on completion) prevents that.
        self._background_tasks: set[asyncio.Task] = set()
        # (kind, key) -> run in flight. Event-loop only.
        self._runs: dict[tuple[str, Hashable], JobRun] = {}

    def _new_job_id(self, kind: str) -> str:
        return f"{kind}-{next(self._counter)}-{int(time.time())}"

    async def create(self, kind: str, target: str) -> Job:
        """Register a new running job for *target* (e.g. a project path).

        Keeps at most ``MAX_FINISHED_JOBS`` finished jobs (oldest dropped
        first): every stale search can start an ``auto_reindex`` job, so the
        registry would otherwise grow for the life of the server. Running
        jobs are never dropped.
        """
        job = Job(job_id=self._new_job_id(kind), kind=kind, target=target)
        async with self._lock:
            self._jobs[job.job_id] = job
            finished = [j.job_id for j in self._jobs.values() if j.status != "running"]
            for job_id in finished[: max(0, len(finished) - MAX_FINISHED_JOBS)]:
                del self._jobs[job_id]
        return job

    async def mark_done(self, job_id: str, result: dict[str, Any]) -> None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.status = "done"
            job.result = result
            job.finished_at = time.time()

    async def mark_error(self, job_id: str, error: str) -> None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.status = "error"
            job.error = error
            job.finished_at = time.time()

    async def get(self, job_id: str) -> Job | None:
        async with self._lock:
            return self._jobs.get(job_id)

    async def latest_for_target(self, target: str) -> Job | None:
        """Return the most recently created job for *target*, if any.

        Uses dict insertion order (guaranteed since Python 3.7) rather than
        ``started_at`` — jobs created in the same wall-clock second would
        otherwise tie and make this non-deterministic.
        """
        async with self._lock:
            candidates = [j for j in self._jobs.values() if j.target == target]
        return candidates[-1] if candidates else None

    def track_background_task(self, task: asyncio.Task) -> None:
        """Hold a strong reference to *task* until it completes.

        Without this, a bare ``asyncio.create_task(...)`` result that isn't
        awaited or stored anywhere can be garbage-collected mid-execution,
        silently cancelling the job. See the asyncio docs' note on
        "Important: Save a reference to the result of this function".
        """
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def start(self, spec: JobSpec, work: Callable[[], Awaitable[Any]]) -> JobRun:
        """Run *work* as a tracked background job, or join the run with its key.

        The returned run has its ``job_id`` and task. The work's exception is
        returned by ``JobRun.wait`` and recorded on the job, so a failure after
        the caller stopped waiting never surfaces as an unretrieved task
        exception.
        """
        slot = None if spec.key is None else (spec.kind, spec.key)
        shared = None if slot is None else self._runs.get(slot)
        if shared is not None:
            await shared.started.wait()
            if shared.task is None:
                raise RuntimeError(f"The {spec.kind} job could not be started")
            return shared
        # Check and register with no await in between, so identical calls that
        # arrive together start one run, not several.
        run = JobRun()
        if slot is not None:
            self._runs[slot] = run
        try:
            job = await self.create(spec.kind, spec.target)
            run.job_id = job.job_id
            run.task = asyncio.create_task(
                self._run_job(spec, slot, run, job.job_id, work)
            )
            self.track_background_task(run.task)
            run.task.add_done_callback(
                lambda task: self._on_task_done(slot, run, job.job_id, task)
            )
        except BaseException:
            self._release(slot, run)
            raise
        finally:
            run.started.set()
        return run

    def running(self, kind: str, key: Hashable) -> JobRun | None:
        """The run of *kind* in flight under *key*, or None."""
        return self._runs.get((kind, key))

    def _release(self, slot: tuple[str, Hashable] | None, run: JobRun) -> None:
        if slot is not None and self._runs.get(slot) is run:
            del self._runs[slot]

    def _on_task_done(
        self,
        slot: tuple[str, Hashable] | None,
        run: JobRun,
        job_id: str,
        task: asyncio.Task,
    ) -> None:
        """Close out a task cancelled before ``_run_job`` took its first step.

        asyncio throws the cancel into a task that has not started at the very
        top of its coroutine, so neither the "cancelled" marking nor the
        ``finally`` in ``_run_job`` runs: the job would read "running" for good
        and its key would stay taken. A task cancelled later has already been
        closed out there, so this finds nothing left to do. It runs on the
        event loop and has no await, so it cannot interleave with the
        lock-guarded sections.
        """
        if not task.cancelled():
            return
        self._release(slot, run)
        job = self._jobs.get(job_id)
        if job is not None and job.status == "running":
            job.status = "error"
            job.error = "cancelled"
            job.finished_at = time.time()

    async def _run_job(
        self,
        spec: JobSpec,
        slot: tuple[str, Hashable] | None,
        run: JobRun,
        job_id: str,
        work: Callable[[], Awaitable[Any]],
    ) -> tuple[Any, BaseException | None]:
        """Body of one background job (already registered as *job_id*)."""
        try:
            try:
                with get_activity().operation(
                    spec.activity_kind,
                    project=spec.activity_project,
                    job_id=job_id,
                ):
                    value = await work()
                failure = spec.error(value) if spec.error else None
                stored = (
                    spec.result(value) if spec.result and failure is None else value
                )
            except asyncio.CancelledError:
                # Never leave the job reading "running" forever.
                await asyncio.shield(self.mark_error(job_id, "cancelled"))
                raise
            except Exception as e:  # noqa: BLE001 - background job boundary: recorded on the job, re-raised by a caller still waiting
                logger.error(
                    f"[{spec.kind.upper()}] {job_id} failed: {e}", exc_info=True
                )
                await self.mark_error(job_id, str(e))
                return None, e
            if failure is not None:
                await self.mark_error(job_id, failure)
            else:
                await self.mark_done(job_id, stored)
            return value, None
        finally:
            self._release(slot, run)

    def cancel_pending(self) -> None:
        """Cancel every still-running tracked task.

        Test-only. A task started via ``track_background_task`` keeps
        executing on the event loop even after this registry is replaced --
        dropping the reference does not stop it. An orphaned task from one
        test can then resume mid-coroutine during a later, unrelated test
        and touch real resources (e.g. construct a real ``SnapshotManager``
        after that later test's mocks are what's active, not the originating
        test's), which is exactly the class of order-dependent leak Phase 10
        closes. Call before discarding the registry singleton.

        NOTE: an earlier version of this method additionally pumped the
        event loop (``loop.run_until_complete(asyncio.gather(*tasks, ...))``)
        to force the cancellation to land before returning. That made things
        dramatically worse (1/10 -> 8/10 failing runs, with an unrelated
        cascading ``NameError`` in a completely different test module) --
        driving pytest-asyncio's per-test loop from outside its own
        run/close cycle corrupts fixture teardown for other, unrelated
        fixtures elsewhere in the same test. Do not reintroduce that without
        first understanding why it cascades.
        """
        for task in self._background_tasks:
            task.cancel()


_registry: JobRegistry | None = None


def get_job_registry() -> JobRegistry:
    """Return the process-wide :class:`JobRegistry` singleton (lazy-created)."""
    global _registry
    if _registry is None:
        _registry = JobRegistry()
    return _registry


def reset_job_registry() -> None:
    """Reset the singleton. Test-only: ensures no cross-test job leakage.

    Cancels any still-running tracked tasks first -- see
    ``JobRegistry.cancel_pending`` for why dropping the reference alone is
    not enough.
    """
    global _registry
    if _registry is not None:
        _registry.cancel_pending()
    _registry = None
