"""Application state management for MCP server.

Centralizes all global state into a single ApplicationState class for:
- Better testability (easy to reset state between tests)
- Clearer dependencies (state is explicit, not implicit globals)
- Improved maintainability (all state in one place)

Usage:
    from mcp_server.state import get_state, reset_state

    # Access state
    state = get_state()
    state.current_project = "/path/to/project"

    # Reset for testing
    reset_state()
"""

import asyncio
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class _AsyncRWLock:
    """Writer-preference async reader-writer lock, event-loop only.

    Readers are concurrent in-flight searches — ``SearchOrchestrator.run()``
    holds this across ``_search`` (Blocks B-D) *and* ``_assemble`` (Blocks
    E-I), per the ADR-0008 amendment; the writer is the project's reindex
    workflow (auto-reindex via ``_maybe_reindex``, or a manual
    ``index_directory`` call — both rewrite index files and must not overlap
    a search reading them).
    Writer preference: once a writer is waiting, new readers queue behind
    it, so a steady stream of searches can't starve out a pending reindex.

    Must only be constructed and used on the event loop — ``asyncio.Condition``
    is not thread-safe. Acquire instances via
    ``ApplicationState.get_reindex_rwlock()``, never construct directly.
    """

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._writers_waiting = 0

    @property
    def writer_active(self) -> bool:
        """True while a writer holds the lock or waits for it."""
        return self._writer or self._writers_waiting > 0

    @asynccontextmanager
    async def read(self, timeout: float | None = None):
        """Acquire the shared read lock. Multiple readers may hold this concurrently.

        With *timeout*, raise ``TimeoutError`` if the lock is not acquired in
        that many seconds (busy reply, ADR-0008 amendment 2026-12-10). The
        timeout covers only the acquire: nothing is counted before it succeeds.
        ``None`` waits without limit.
        """
        async with asyncio.timeout(timeout):
            async with self._cond:
                while self._writer or self._writers_waiting:
                    await self._cond.wait()
                self._readers += 1
        try:
            yield
        finally:
            async with self._cond:
                self._readers -= 1
                if not self._readers:
                    self._cond.notify_all()

    @asynccontextmanager
    async def write(self, timeout: float | None = None):
        """Acquire the exclusive write lock. Waits for in-flight readers to drain.

        *timeout* works as in ``read()``.
        """
        async with asyncio.timeout(timeout):
            async with self._cond:
                self._writers_waiting += 1
                try:
                    while self._writer or self._readers:
                        await self._cond.wait()
                finally:
                    # Always decrement, even if this waiter is cancelled or times
                    # out — otherwise it leaks a permanent reader-starving count.
                    self._writers_waiting -= 1
                    if not self._writer:
                        # Readers queued behind this waiter can go now.
                        self._cond.notify_all()
                self._writer = True
        try:
            yield
        finally:
            async with self._cond:
                self._writer = False
                self._cond.notify_all()


@dataclass
class ApplicationState:
    """Centralized application state container.

    Replaces the following global variables from server.py:
    - _embedders: Dict of CodeEmbedder instances (keyed by "default")
    - _index_manager: CodeIndexManager instance
    - _searcher: HybridSearcher instance
    - _storage_dir: Base storage directory path
    - _current_project: Currently active project path
    - _model_preload_task_started: Whether preload has started

    """

    # Model management
    embedders: dict[str, Any] = field(default_factory=dict)
    model_preload_task_started: bool = False

    # Search components (lazy-initialized)
    index_manager: Any | None = None  # CodeIndexManager
    searcher: Any | None = None  # HybridSearcher

    # Storage and project
    storage_dir: Path | None = None
    current_project: str | None = None

    # Concurrency guards — intentionally NOT reset by reset() so that in-flight
    # threads always share the same stable lock instance across state resets.
    _lock: threading.RLock = field(default_factory=threading.RLock)
    # Per-project async reader-writer reindex locks.  Only touched on the event
    # loop; no extra threading lock needed.  reset() replaces this with a fresh
    # dict.  Readers = in-flight searches; writer = reindex (auto or manual).
    _reindex_rwlocks: dict[str, _AsyncRWLock] = field(default_factory=dict)
    # Global asyncio lock serializing state-mutating tool calls (switch_project,
    # configure_*, clear_index, delete_project) so one client's mutation cannot
    # interleave with another client's mutation.  Searches never acquire it —
    # mutation-vs-search protection is the per-project _reindex_rwlocks above.
    # Only touched on the event loop; lazily created (see get_mutation_lock())
    # for the same reason _reindex_rwlocks is lazy.
    _mutation_lock: asyncio.Lock | None = None

    def reset(self) -> None:
        """Reset all state to initial values.

        Useful for testing to ensure clean state between tests.
        Note: _lock is deliberately NOT reset — it must survive resets so that
        any in-flight threads keep a stable lock reference.
        """
        self.embedders = {}
        self.model_preload_task_started = False
        self.index_manager = None
        self.searcher = None
        self.storage_dir = None
        self.current_project = None
        # Per-project reindex rwlocks are project-scoped; reset with fresh dict.
        self._reindex_rwlocks = {}
        # Recreated lazily on next get_mutation_lock() call.
        self._mutation_lock = None

    def get_reindex_rwlock(self, project_path: str) -> _AsyncRWLock:
        """Return the per-project async reader-writer lock for reindex serialization.

        Creates a new _AsyncRWLock on first access for a given project path.
        Safe to call from any coroutine; must NOT be called from a thread
        (asyncio.Condition is event-loop-bound and only touched on the loop).
        """
        if project_path not in self._reindex_rwlocks:
            self._reindex_rwlocks[project_path] = _AsyncRWLock()
        return self._reindex_rwlocks[project_path]

    def discard_reindex_rwlock(self, project_path: str) -> None:
        """Drop the per-project reindex rwlock entry, if present.

        Called after `delete_project` finishes tearing a project down so
        `_reindex_rwlocks` doesn't grow unboundedly on a long-running server
        that indexes and deletes many distinct paths. Safe to call while
        other coroutines still wait on the old lock object: they hold their
        own reference and keep synchronizing against the same instance; a
        later operation on the same path just creates a fresh lock.
        """
        self._reindex_rwlocks.pop(project_path, None)

    def get_mutation_lock(self) -> asyncio.Lock:
        """Return the process-wide asyncio.Lock guarding state-mutating tools.

        Used to single-flight `switch_project`, `configure_*`,
        `switch_embedding_model`, `clear_index`, and `delete_project` so
        concurrent HTTP clients can't interleave two mutations over the same
        global state. Searches never take this lock — mutation-vs-search
        protection comes from `get_reindex_rwlock`. Created on first access
        for the same reason `get_reindex_rwlock` is lazy.
        """
        if self._mutation_lock is None:
            self._mutation_lock = asyncio.Lock()
        return self._mutation_lock

    def switch_project(self, path: str) -> None:
        """Switch to a different project.

        Resets project-specific state (index_manager, searcher) but
        preserves model state (embedders).

        Args:
            path: Absolute path to the project directory
        """
        with self._lock:
            self.current_project = path
            # Reset project-specific components
            self.index_manager = None
            self.searcher = None

    def get_embedder(self) -> Any | None:
        """Get the active embedder.

        Returns:
            CodeEmbedder instance or None if not loaded
        """
        return self.embedders.get("default")

    def set_embedder(self, key: str, embedder: Any) -> None:
        """Store an embedder instance.

        Args:
            key: Key to associate with embedder (always "default")
            embedder: CodeEmbedder instance
        """
        self.embedders[key] = embedder

    @staticmethod
    def _shutdown_searcher(searcher: Any, logger: Any) -> None:
        """Release a dropped searcher's own handles before it's GC'd.

        A ``HybridSearcher.shutdown()`` closes its ``dense_index``
        (``CodeIndexManager``) metadata connection *and* its FAISS mmap
        mapping (ADR-0025's 2026-08-28 amendment). Nulling ``self.searcher``
        without this call used to leave that mmap mapping of
        ``code_vectors.mmap`` open indefinitely (until GC), which could block
        a later ``clear()``/``save()`` on the same file from a freshly-built
        searcher with ``PermissionError: [WinError 32]`` on Windows -- this
        repo's recurring mmap-handle failure class (see
        docs/adr/0025-clear-index-directory-in-place.md). Call outside any
        lock: shutdown can be slow (SQLite commit, GPU-backed reranker
        teardown) and must not block other threads reading state.
        """
        if searcher is not None and hasattr(searcher, "shutdown"):
            try:
                searcher.shutdown()
            except Exception as e:  # noqa: BLE001 - cleanup: isolated teardown step, must not block caller
                logger.warning(f"Error shutting down dropped searcher: {e}")

    @staticmethod
    def _close_index_manager(index_manager: Any, logger: Any) -> None:
        """Release a dropped index_manager's own handles before it's GC'd.

        Same rationale as ``_shutdown_searcher`` above, for the standalone
        ``CodeIndexManager`` used in non-hybrid mode (``state.index_manager``
        is a distinct instance from a ``HybridSearcher``'s ``dense_index``,
        so both need releasing independently).
        """
        if index_manager is not None and hasattr(index_manager, "close"):
            try:
                index_manager.close()
            except Exception as e:  # noqa: BLE001 - cleanup: isolated teardown step, must not block caller
                logger.warning(f"Error closing dropped index_manager: {e}")

    def clear_embedders(self) -> None:
        """Clear all cached embedder instances and release GPU memory."""
        import logging

        logger = logging.getLogger(__name__)

        # Atomically swap out the embedder dict and null the searcher under the
        # lock so construction paths see a consistent state.  Cleanup (which can
        # be slow — VRAM release) is performed outside the lock.
        with self._lock:
            old_embedders = self.embedders
            self.embedders = {}
            # Every searcher component stashes embedder refs that are now dead.
            # Force rebuild on next search request.
            old_searcher = self.searcher
            self.searcher = None

        # Release the dropped searcher's own handles before the embedders it
        # depended on go away (outside lock, see _shutdown_searcher).
        self._shutdown_searcher(old_searcher, logger)

        # Call cleanup on each embedder to release GPU memory (outside lock)
        for key, embedder in old_embedders.items():
            if hasattr(embedder, "cleanup"):
                try:
                    logger.info(f"[CLEANUP] Releasing embedder: {key}")
                    embedder.cleanup()
                except Exception as e:  # noqa: BLE001 - cleanup: per-embedder release, must not block remaining embedders
                    logger.warning(f"[CLEANUP] Failed to cleanup {key}: {e}")

    def reset_search_components(self) -> None:
        """Reset index_manager and searcher to force re-initialization.

        Use this when:
        - Clearing index files
        - After multi-model batch indexing
        - When search components need to be recreated
        """
        import logging

        logger = logging.getLogger(__name__)

        with self._lock:
            old_index_manager = self.index_manager
            old_searcher = self.searcher
            self.index_manager = None
            self.searcher = None

        self._shutdown_searcher(old_searcher, logger)
        self._close_index_manager(old_index_manager, logger)

    def reset_searcher(self) -> None:
        """Reset only the searcher (preserves index_manager).

        Use this when:
        - Search configuration changes (hybrid settings, weights, etc.)
        - Searcher needs refresh but index is still valid
        """
        import logging

        logger = logging.getLogger(__name__)

        with self._lock:
            old_searcher = self.searcher
            self.searcher = None

        self._shutdown_searcher(old_searcher, logger)

    def reset_for_model_switch(self) -> None:
        """Full reset including embedders for model switch.

        Use this when:
        - Switching embedding models
        - Need to reload all model-dependent components
        """
        import logging

        logger = logging.getLogger(__name__)

        # clear_embedders() acquires _lock internally to snapshot+null
        # embedders and shuts down+nulls the searcher.
        self.clear_embedders()
        # Null index_manager under lock as a separate step (searcher already
        # nulled by clear_embedders).
        with self._lock:
            old_index_manager = self.index_manager
            self.index_manager = None

        self._close_index_manager(old_index_manager, logger)

    def __repr__(self) -> str:
        return (
            f"ApplicationState("
            f"project={self.current_project!r}, "
            f"embedders={list(self.embedders.keys())})"
        )


# Singleton instance
_app_state = ApplicationState()


def get_state() -> ApplicationState:
    """Get the application state singleton.

    Returns:
        The global ApplicationState instance
    """
    return _app_state


def reset_state() -> None:
    """Reset application state to initial values.

    Call this in test fixtures to ensure clean state between tests.
    Replaces the manual reset_global_state fixture in conftest.py.
    """
    _app_state.reset()


def invalidate_config_caches() -> None:
    """Invalidate all process-wide config caches.

    Call after anything that changes what :func:`search.config.get_search_config`
    should return: a config write (model switch) or an active-project change
    (per-project overrides, ADR-0014).  Clears two caches in order:

    1. ``search.config._config_manager`` (module-level singleton) — the real cache.
    2. :meth:`ApplicationState.reset_for_model_switch` (clears embedders,
       index_manager, searcher — all built against the old config values).
    """
    # Deferred import: state.py must stay import-light (it is imported by
    # every handler module) and search.config must not become a hard
    # module-level dependency.
    from search import config as config_module

    config_module._config_manager = None
    _app_state.reset_for_model_switch()


# Convenience functions for accessing ApplicationState
def get_current_project() -> str | None:
    """Get current project path (backward compatibility)."""
    return _app_state.current_project


def set_current_project_compat(path: str) -> None:
    """Set current project path (backward compatibility)."""
    _app_state.switch_project(path)
