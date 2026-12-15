"""Report an index rebuild that another process runs (e.g. tools/batch_index.py).

The server's own reindex lock and activity tracker cover only work inside the
server process. A CLI indexer holds the cross-process index write lock
(``search/index_write_lock.py``) and keeps an owner record next to it; this
module turns that record into a ``server_activity`` entry, so ``search_code``
can return the busy reply and ``get_index_status`` can show the rebuild
(ADR-0008 amendment 2026-12-10).
"""

from __future__ import annotations

import os
import threading
from typing import Any

from mcp_server.storage_manager import get_project_storage_dir
from search.index_write_lock import read_index_writer
from utils.activity import _path_key, get_activity


#: Projects an external writer was seen on and not yet reported finished.
_seen: set[str] = set()
_seen_lock = threading.Lock()


def take_finished_write(project: str) -> bool:
    """True once after an external write seen on *project* has ended.

    Call it only when ``external_writer_activity(project)`` just returned None:
    the caller then drops its cached searcher, which still maps the old (or a
    half-written) index.
    """
    with _seen_lock:
        key = _path_key(project)
        if key in _seen:
            _seen.discard(key)
            return True
        return False


def mark_external_write(project: str) -> None:
    """Mark *project* again for ``take_finished_write`` (the reload was deferred)."""
    with _seen_lock:
        _seen.add(_path_key(project))


def external_writer_activity(project: str) -> dict[str, Any] | None:
    """Activity entry for another process writing *project*'s index, or None.

    None when the write lock is free or held by this process. Blocking (a
    filesystem probe): call it through ``asyncio.to_thread`` from async code.
    A returned entry also marks the project for ``take_finished_write``.
    """
    record = read_index_writer(get_project_storage_dir(project) / "index")
    if record is None:
        return None
    pid = record.get("pid")
    if pid == os.getpid():
        return None
    if pid is None and any(
        op.get("kind") not in ("model_load", "find_connections")
        for op in get_activity().snapshot(project)
    ):
        # No owner record yet, and this process runs an index operation on
        # the project: the holder is most likely this process.
        return None
    entry: dict[str, Any] = {
        "kind": "index",
        "project": project,
        "external": True,
        "pid": pid,
        "command": record.get("command") or None,
        "elapsed_seconds": record.get("elapsed_seconds"),
    }
    progress = record.get("progress")
    if isinstance(progress, dict):
        entry.update(progress)
    with _seen_lock:
        _seen.add(_path_key(project))
    return {k: v for k, v in entry.items() if v is not None}
