"""What the server is doing right now, for tool replies (server activity).

A process-wide, thread-safe record of long operations -- a manual index run, an
auto-reindex, a model load -- with the current phase, its progress counts, the
elapsed time and an ETA. ``search_code`` puts a snapshot in its busy reply when
it cannot get the project's reindex lock in time, and ``get_index_status``
shows it, so the calling agent sees the state instead of guessing.

Lives in ``utils`` because the code that reports phases (``search/``,
``embeddings/``) must not import ``mcp_server``.

Usage::

    with get_activity().operation("index", project=path, job_id=job_id):
        ...  # anywhere below, in this context or an asyncio.to_thread worker:
        get_activity().set_phase("chunking", total=len(files))
        get_activity().advance()

``set_phase`` / ``advance`` find their operation through a ContextVar.
``asyncio.to_thread`` copies the context into the worker, so a hook in a worker
thread updates the operation its caller opened. With no open operation (CLI
indexing, unit tests) both are no-ops.
"""

from __future__ import annotations

import contextvars
import itertools
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from utils.progress import estimate_remaining


OperationKind = Literal["index", "auto_reindex", "model_load", "find_connections"]

#: Kinds that write a project's index: what a search waits on.
INDEX_WRITE_KINDS: frozenset[OperationKind] = frozenset({"index", "auto_reindex"})

_current_op: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "code_search_current_activity_op", default=None
)


@dataclass
class _Operation:
    op_id: int
    kind: OperationKind
    project: str | None
    job_id: str | None
    started_at: float
    phase: str | None = None
    phase_started_at: float = 0.0
    done: int = 0
    total: int | None = None

    def to_dict(self, now: float) -> dict[str, Any]:
        d: dict[str, Any] = {
            "kind": self.kind,
            "project": self.project,
            "job_id": self.job_id,
            "phase": self.phase,
            "elapsed_seconds": round(now - self.started_at, 1),
        }
        if self.total is not None:
            d["done"] = self.done
            d["total"] = self.total
            eta = estimate_remaining(self.done, self.total, now - self.phase_started_at)
            if eta is not None:
                d["eta_seconds"] = round(eta, 1)
        return {k: v for k, v in d.items() if v is not None}


class ActivityTracker:
    """Thread-safe registry of the long operations in progress."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ops: dict[int, _Operation] = {}
        self._ids = itertools.count(1)

    @contextmanager
    def operation(
        self,
        kind: OperationKind,
        project: str | None = None,
        job_id: str | None = None,
    ) -> Iterator[None]:
        """Record *kind* as in progress for the body of the ``with`` block."""
        now = time.monotonic()
        with self._lock:
            op = _Operation(
                op_id=next(self._ids),
                kind=kind,
                project=project,
                job_id=job_id,
                started_at=now,
                phase_started_at=now,
            )
            self._ops[op.op_id] = op
        token = _current_op.set(op.op_id)
        try:
            yield
        finally:
            _current_op.reset(token)
            with self._lock:
                self._ops.pop(op.op_id, None)

    @contextmanager
    def model_load(self, model_name: str) -> Iterator[None]:
        """Record a model load (embedder or reranker weights) for the ``with`` body."""
        with self.operation("model_load"):
            self.set_phase(f"loading model {model_name}")
            yield

    def set_phase(self, name: str, total: int | None = None) -> None:
        """Start phase *name* on the current operation; resets counts and phase clock."""
        op_id = _current_op.get()
        if op_id is None:
            return
        with self._lock:
            op = self._ops.get(op_id)
            if op is None:
                return
            op.phase = name
            op.phase_started_at = time.monotonic()
            op.done = 0
            op.total = total

    def advance(self, n: int = 1) -> None:
        """Count *n* more units done in the current operation's phase."""
        op_id = _current_op.get()
        if op_id is None:
            return
        with self._lock:
            op = self._ops.get(op_id)
            if op is not None:
                op.done += n

    def current_id(self) -> int | None:
        """Id of the operation the calling context runs in, or None."""
        return _current_op.get()

    def describe(self, op_id: int) -> dict[str, Any] | None:
        """Snapshot entry of operation *op_id*, or None once it has ended.

        Unlike set_phase/advance this takes an explicit id, so another thread
        (the cross-process owner-file heartbeat) can read the operation.
        """
        now = time.monotonic()
        with self._lock:
            op = self._ops.get(op_id)
            return op.to_dict(now) if op is not None else None

    def snapshot(self, project: str | None = None) -> list[dict[str, Any]]:
        """Operations in progress, oldest first.

        With *project*, only that project's operations plus the ones with no
        project (model loads, which hold up every project).
        """
        now = time.monotonic()
        with self._lock:
            ops = list(self._ops.values())
        key = _path_key(project) if project is not None else None
        return [
            op.to_dict(now)
            for op in ops
            if key is None or op.project is None or _path_key(op.project) == key
        ]


def _path_key(path: str) -> str:
    """Compare project paths the way Windows does (case, separators)."""
    return os.path.normcase(os.path.normpath(path))


_tracker = ActivityTracker()


def get_activity() -> ActivityTracker:
    """Return the process-wide tracker."""
    return _tracker
