"""Auto-reindex before a search: the staleness check, the reindex and its job.

``is_stale`` is the lock-free Merkle check. ``reindex_now`` is the blocking
reindex. ``start`` runs it as the project's one ``auto_reindex`` background job
(D5, ADR-0008 amendment 2026-12-10); ``running`` names that job.
"""

import asyncio
import logging
from functools import partial
from typing import Final

from mcp_server.model_pool_manager import get_embedder
from mcp_server.search_factory import (
    build_hybrid_searcher,
    build_incremental_indexer,
    get_index_manager,
)
from mcp_server.services import get_config, get_state
from mcp_server.storage_manager import get_project_storage_dir
from mcp_server.tools.job_registry import JobRun, JobSpec, get_job_registry
from mcp_server.utils.config_helpers import temporary_ram_fallback_off
from search.exceptions import DimensionMismatchError
from utils.activity import get_activity


logger = logging.getLogger(__name__)

#: Job kind and activity kind of the background reindex.
KIND: Final = "auto_reindex"


def is_stale(project_path: str, max_age_minutes: float) -> bool:
    """Lock-free staleness pre-check: a Merkle root-hash diff, content only.

    Needs no embedder or HybridSearcher — safe to call before acquiring the
    project's reindex write lock (``search_orchestrator._execute``) so a
    steady stream of fresh-index searches never contends for that lock.

    Content-only, like ``compute_index_freshness`` (ADR-0058): the index is
    stale exactly when the working tree differs from the snapshot. Snapshot
    age is not consulted. An age gate added no staleness signal (the Merkle
    root covers every tracked file: content hash for code, size+mtime for
    the rest) and sent every first search after ``max_age_minutes`` idle
    minutes down the full auto-reindex path to find no change: 1-8 s per
    call in the 2026-12-10 server-log study.

    Args:
        project_path: Path to the project
        max_age_minutes: Ignored; kept so the ``search_code`` argument and the
            ``max_index_age_minutes`` setting stay accepted.

    Returns:
        True if the index needs reindexing (or no snapshot exists), False if
        it matches the working tree.
    """
    from mcp_server.index_freshness import build_change_detector

    del max_age_minutes  # content-only verdict; see docstring
    change_detector, snapshot_mgr = build_change_detector(project_path)

    if snapshot_mgr.has_snapshot(project_path) and not change_detector.quick_check(
        project_path
    ):
        logger.debug(
            f"[AUTO_REINDEX] Index for {project_path} matches the tree, skipping reindex"
        )
        return False

    return True


def reindex_now(project_path: str, max_age_minutes: float) -> tuple[bool, None]:
    """Build full reindex machinery and reindex. Assumes staleness already confirmed.

    Callers reach this only after ``is_stale`` returned True (see
    ``search_orchestrator._execute``), and only while holding the project's
    reindex write lock — so this always proceeds straight to the heavy path.
    ``IncrementalIndexer.auto_reindex_if_needed`` detects changes again under
    the index write lock (inside ``incremental_index``), so a racing writer that
    already reindexed while this call waited for the lock makes this a fast
    no-op rather than a double reindex.

    Args:
        project_path: Path to the project
        max_age_minutes: Forwarded; ignored since staleness is content-only

    Returns:
        Tuple of (reindexed: bool, None)
        - reindexed: True if reindex was performed
    """
    # Load filters from project_info.json to ensure consistent filtering
    import json

    project_storage = get_project_storage_dir(project_path)
    project_info_file = project_storage / "project_info.json"

    include_dirs = None
    exclude_dirs = None
    include_exclusive = False
    project_info = None
    if project_info_file.exists():
        try:
            with open(project_info_file) as f:
                project_info = json.load(f)

            # Resolve effective filters (default + user-defined)
            from search.filters import get_effective_filters

            include_dirs, exclude_dirs, include_exclusive = get_effective_filters(
                project_info
            )
            if include_dirs or exclude_dirs:
                logger.info(
                    f"[AUTO_REINDEX] Loaded filters: include={include_dirs}, "
                    f"exclude={exclude_dirs}, include_exclusive={include_exclusive}"
                )
        except Exception as e:  # noqa: BLE001 - parse-recovery: project_info.json read, fall back to no filters
            logger.warning(f"[AUTO_REINDEX] Failed to load filters: {e}")

    logger.debug(
        "[AUTO_REINDEX] Index is stale or missing, proceeding with full reindex check"
    )

    # Validate dimension compatibility BEFORE creating searcher
    from search.dimension_validator import validate_embedder_index_compatibility

    embedder = get_embedder()

    try:
        validate_embedder_index_compatibility(
            embedder, project_storage, raise_on_mismatch=True
        )
    except DimensionMismatchError as e:
        logger.error(
            f"Dimension mismatch detected for index '{project_storage.name}': {e}. "
            f"Existing index will be discarded and rebuilt."
        )
        # Continue - the incremental_indexer will handle reindex

    config = get_config()
    if config.search_mode.enable_hybrid:
        state = get_state()
        # Reuse the already-cached searcher instead of unconditionally
        # building a second HybridSearcher. build_hybrid_searcher() maps
        # code_vectors.mmap again in this same process; if state.searcher
        # was already warm (the common case -- a stale-but-not-missing
        # index) that second mapping was never closed (it was only bound
        # back into state.searcher when it started out None, see below),
        # and its live handle blocked the reindex's own clear()/save() from
        # unlinking/rewriting the shared file (PermissionError [WinError 32]
        # on Windows, invisible on POSIX). ADR-0025's stable index object
        # identity is what makes reusing the cached searcher here safe --
        # clear/resync mutate it in place, so later queries see the update
        # instead of a discarded duplicate doing the work for nothing.
        if (
            state.searcher is not None
            and state.current_project == project_path
            and state.embedders.get("default") is embedder
        ):
            indexer = state.searcher
        else:
            indexer = build_hybrid_searcher(config, project_storage, embedder)
        # Track project/model key eagerly (used by downstream get_searcher() routing).
        # Searcher bind is deferred until after auto_reindex_if_needed so we never
        # cache a HybridSearcher whose embedder was just nulled by clear_embedders().
        if state.searcher is None or state.current_project != project_path:
            state.current_project = project_path
    else:
        indexer = get_index_manager(project_path)
    incremental_indexer = build_incremental_indexer(
        project_path,
        indexer,
        embedder,
        config=config,
        include_dirs=include_dirs,
        exclude_dirs=exclude_dirs,
        include_exclusive=include_exclusive,
    )

    # Temporarily disable allow_ram_fallback during auto-reindex for performance
    with temporary_ram_fallback_off():
        reindex_result = incremental_indexer.auto_reindex_if_needed(
            project_path, max_age_minutes=max_age_minutes
        )

    # A removal-only reindex changes the index too (its chunks are gone).
    reindexed = (
        reindex_result.files_modified > 0
        or reindex_result.files_added > 0
        or reindex_result.files_removed > 0
    )

    # Bind the local indexer as the cached searcher only if its embedder is still alive.
    # clear_embedders() (called during needs_reindex paths) resets state.searcher=None AND
    # replaces the pool entry with a fresh CodeEmbedder. The identity check (is embedder)
    # confirms the pool still holds the same object we built indexer with — if clear_embedders
    # ran, a new object will be in the pool and we skip the bind, letting get_searcher()
    # construct a fresh HybridSearcher from the new embedder.
    if (
        config.search_mode.enable_hybrid
        and get_state().searcher is None
        and get_state().embedders.get("default") is embedder
    ):
        get_state().searcher = indexer

    return reindexed, None


def _spec(project: str) -> JobSpec:
    """At most one ``auto_reindex`` job per project."""
    return JobSpec(
        kind=KIND,
        target=project,
        activity_kind=KIND,
        activity_project=project,
        key=project,
        result=lambda reindexed: {"project": project, "reindexed": reindexed},
    )


async def _work(project: str, max_age_minutes: float) -> bool:
    """Reindex *project* if it changed. Returns whether the index changed."""
    # Exclusive write lock: drains readers already in _search (run under the
    # read lock in run()) before reindexing runs, and blocks new readers until
    # the index-file rewrite completes. reindex_now is blocking (can run a full
    # incremental reindex + HybridSearcher construction), so offload to a
    # thread. incremental_index re-detects changes under this lock, so a racing
    # writer's reindex makes it a no-op.
    async with get_state().get_reindex_rwlock(project).write():
        get_activity().set_phase("checking for changes")
        reindexed, _ = await asyncio.to_thread(reindex_now, project, max_age_minutes)
        # Reset inside the write lock so no reader can ever grab the stale
        # searcher between reindex and reset.
        if reindexed:
            get_state().reset_searcher()
    return bool(reindexed)


def running(project: str) -> JobRun | None:
    """The auto-reindex job in flight for *project*, or None."""
    return get_job_registry().running(KIND, project)


async def start(project: str, max_age_minutes: float) -> JobRun:
    """Start the auto-reindex job for *project*, or join the one in flight.

    Registers the run before its first await, so two stale searches can never
    start two jobs for one project. ``JobRun.wait`` returns
    ``(reindexed, error)``.
    """
    return await get_job_registry().start(
        _spec(project), partial(_work, project, max_age_minutes)
    )
