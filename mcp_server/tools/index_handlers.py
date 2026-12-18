"""Indexing tool handlers for MCP server.

Handlers for creating, updating, and clearing code indices.
"""

import json
import logging
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from embeddings.chunk_cache import CACHE_FILE_NAME
from mcp_server.config_schema import arg
from mcp_server.model_pool_manager import get_embedder
from mcp_server.search_factory import (
    build_incremental_indexer,
    get_index_manager,
    get_searcher,
)
from mcp_server.services import get_config, get_state
from mcp_server.storage_manager import (
    FILTER_SEMANTICS_VERSION,
    check_filter_semantics_migration,
    get_canonical_project_info,
    get_project_storage_dir,
    get_storage_dir,
    set_current_project,
    stamp_filter_semantics_version,
    update_project_filters,
)
from mcp_server.tools import responses
from mcp_server.tools.decorators import error_handler, with_mutation_lock
from mcp_server.utils.config_helpers import temporary_ram_fallback_off
from search.filters import (
    compute_drive_agnostic_hash,
    compute_legacy_hash,
    is_dependency_pattern,
    parse_dir_pattern,
)
from search.index_write_lock import is_lock_violation
from utils.activity import get_activity


logger = logging.getLogger(__name__)

#: Reason given for a delete that failed because another process holds the file.
LOCKED_REASON = "locked by another process"


def _delete_failure_reason(exc: OSError) -> str:
    """Name why a delete failed, in words a user can act on.

    Only Windows errors 32/33 (see ``is_lock_violation``) are a lock. Any
    other ``PermissionError`` (error 5, a read-only file, an ACL) is "access
    denied": calling it a lock points at the wrong fix. Other errors keep the
    OS text without the ``[WinError n]`` prefix that ``str(exc)`` adds.
    """
    if is_lock_violation(exc):
        return LOCKED_REASON
    if isinstance(exc, PermissionError):
        return "access denied"
    return exc.strerror or str(exc)


# ----------------------------------------------------------------------------
# Index Directory Helper Functions
# ----------------------------------------------------------------------------


def _check_file_accessibility(
    file_paths: list[Path], sample_size: int = 50
) -> list[Path]:
    """Quick check for file accessibility. Returns list of inaccessible files.

    Args:
        file_paths: List of file paths to check
        sample_size: Number of files to sample (default: 50)

    Returns:
        List of inaccessible file paths
    """
    import random

    if not file_paths:
        return []

    sample = random.sample(file_paths, min(sample_size, len(file_paths)))
    inaccessible = []

    for fp in sample:
        try:
            with open(fp, encoding="utf-8") as f:
                f.read(1)  # Just read 1 byte to check access
        except (OSError, PermissionError):
            inaccessible.append(fp)
        except UnicodeDecodeError:
            # Skip other exceptions (encoding errors, etc.)
            pass

    return inaccessible


def _run_accessibility_precheck(directory_path: Path) -> None:
    """Sample project files and warn if any are locked/inaccessible.

    Synchronous by design — walks the directory tree and opens up to 50
    files, so the caller offloads this via asyncio.to_thread rather than
    running it inline on the event loop.

    Args:
        directory_path: Resolved project root to scan.
    """
    try:
        # Quick file accessibility check on a sample of files
        from chunking.language_registry import extension_key
        from chunking.tree_sitter import TreeSitterChunker

        ext_set = set(TreeSitterChunker.get_supported_extensions())
        sample_files = []

        # Single lazy pass over the directory tree; break early at 50 files.
        # Avoids up to 19 separate rglob walks (one per extension) and eliminates
        # the materialize-before-slice anti-pattern that defeats rglob laziness.
        for p in directory_path.rglob("*"):
            if p.is_file() and extension_key(str(p)) in ext_set:
                sample_files.append(p)
                if len(sample_files) >= 50:
                    break

        if sample_files:
            inaccessible = _check_file_accessibility(sample_files, sample_size=50)
            if inaccessible:
                logger.warning(
                    f"[ACCESSIBILITY] {len(inaccessible)}/{len(sample_files)} sampled files "
                    f"are currently locked or inaccessible. Indexing will skip these files.\n"
                    f"  Example: {inaccessible[0]}\n"
                    f"  Tip: Close other programs (TouchDesigner, IDEs) that may have files open."
                )
    except Exception as e:  # noqa: BLE001 - resilience: optional accessibility check, indexing proceeds regardless
        # Don't fail indexing if accessibility check fails
        logger.debug(f"[ACCESSIBILITY] Check failed (non-critical): {e}")


def _run_indexing(
    incremental_indexer,
    directory_path: str,
    incremental: bool,
) -> dict:
    """Run the indexing process and return results.

    Args:
        incremental_indexer: IncrementalIndexer from
            ``search_factory.build_incremental_indexer``
        directory_path: Path to index
        incremental: Whether to do incremental indexing

    Returns:
        dict: Indexing results with files/chunks counts and timing
    """
    start_time = datetime.now()

    if incremental:
        result = incremental_indexer.incremental_index(directory_path)
    else:
        result = incremental_indexer.incremental_index(directory_path, force_full=True)

    elapsed = (datetime.now() - start_time).total_seconds()

    return {
        "files_added": result.files_added,
        "files_modified": result.files_modified,
        "files_removed": result.files_removed,
        "chunks_added": result.chunks_added,
        "time_taken": round(elapsed, 2),
        # Propagated so _build_index_response can turn a caught indexing
        # exception (e.g. PermissionError during CodeIndexManager.clear_index())
        # into a hard failure instead of reporting success with zeroed counts.
        # Named indexing_succeeded/indexing_error (not success/error) — this is
        # an internal transport dict, not a client-facing response envelope;
        # "success"/"error" keys are reserved for mcp_server.tools.responses
        # (see test_response_envelope_ownership.py's stray-literal gate).
        "indexing_succeeded": result.success,
        "indexing_error": result.error,
        "call_edges_injected": result.call_edges_injected,
        "call_edge_resolvers": result.call_edge_resolvers,
        # Pass-1 auto-tuning probe summary (ADR-0014); None unless _full_index
        # ran with an active project storage dir. getattr-guarded so a mocked
        # result object without the field cannot break the transport dict.
        "probe_summary": getattr(result, "probe_summary", None),
    }


def _build_index_response(
    results: list[dict],
    directory_path: str,
    incremental: bool,
    include_dirs: list[str] | None = None,
    exclude_dirs: list[str] | None = None,
    include_exclusive: bool = False,
) -> dict:
    """Build the final index response.

    Args:
        results: List with one indexing result dict
        directory_path: The indexed directory
        incremental: Whether incremental mode was used
        include_dirs: Effective include-dirs filter actually used for this run
            (after resolving stored project filters) — surfaced so a caller
            can tell at a glance whether a corpus-size surprise traces back to
            an unexpected filter instead of having to re-derive it.
        exclude_dirs: Effective exclude-dirs filter actually used for this run
        include_exclusive: Effective include_exclusive setting actually used
            for this run — surfaced only when True (narrowing-only mode),
            since False is the default and adds no information.

    Returns:
        dict: Complete response with success status and statistics. An
        indexing pass that raised internally (``r["indexing_succeeded"] is
        False``) or a full reindex that silently added zero chunks is
        reported as a hard failure rather than the caught/zeroed result being
        papered over as success — both are exactly the "half-purged index,
        reported OK" failure mode this guards against.
    """
    r = results[0]

    if not r.get("indexing_succeeded", True):
        return responses.error(
            r.get("indexing_error") or "Indexing failed (see server logs for detail)",
            project=str(directory_path),
            mode="incremental" if incremental else "full",
        )

    if not incremental and r["chunks_added"] == 0:
        return responses.error(
            "Full reindex added 0 chunks. This is never a legitimate outcome "
            "for a non-empty project — the index may be left in a partially "
            "cleared state (a common cause is another process, e.g. a running "
            "MCP server, holding metadata.db open during clear_index()).",
            project=str(directory_path),
            mode="full",
        )

    response = responses.ok(
        success=True,
        project=str(directory_path),
        files_added=r["files_added"],
        chunks_added=r["chunks_added"],
        time_taken=r["time_taken"],
        mode="incremental" if incremental else "full",
        # Only include modified/removed counts when non-zero (token optimization)
        files_modified=r["files_modified"] if r["files_modified"] > 0 else None,
        files_removed=r["files_removed"] if r["files_removed"] > 0 else None,
        # Surfaces the resolved filters (explicit arg or recovered stored
        # project filter) so an unexpectedly large/small corpus is visible in
        # the response itself, not just inferred from the chunk count.
        include_dirs=include_dirs if include_dirs else None,
        exclude_dirs=exclude_dirs if exclude_dirs else None,
        include_exclusive=include_exclusive if include_exclusive else None,
        # Visible, not fatal: resolvers are optional (pyan/libcst require the
        # [callgraph] extra), so call_edges_injected == 0 is a legitimate
        # outcome for some installs and projects with no cross-module calls.
        # Surfacing it here is what turns a silent zero into an inspectable
        # one, the same guard `50ffead` applied one level up to chunk counts.
        call_edges_injected=r.get("call_edges_injected", 0),
        call_edge_resolvers=list(r["call_edge_resolvers"])
        if r.get("call_edge_resolvers")
        else None,
        # Auto-tuning probe (ADR-0014): override keys + reasons the full
        # reindex just wrote to search_overrides.json. None (omitted) on
        # incremental runs and when the probe is disabled.
        probe_summary=r.get("probe_summary") or None,
    )
    return response


def _block_next_borrow(index_dir: Path) -> None:
    """Leave the marker that stops the next full index pass from borrowing vectors.

    An index clear deletes the project's chunk-embedding cache so suspect
    vectors are computed again. Without this marker the next pass would copy
    them straight back from a cache lender, the cache of another checkout of
    the same git repository (ADR-0094). ``ChunkEmbeddingCache.save`` removes
    the marker after that pass. Best-effort: a failure is logged, and the
    clear itself still counts.
    """
    from embeddings.chunk_cache import BORROW_BLOCK_NAME

    if not index_dir.is_dir():
        return
    try:
        (index_dir / BORROW_BLOCK_NAME).write_text(
            "An index clear ran here. The next full index computes every "
            "embedding vector instead of copying it from another checkout.\n",
            encoding="utf-8",
        )
    except OSError as exc:
        logger.warning(f"Could not write {BORROW_BLOCK_NAME} in {index_dir}: {exc}")


def _unlink_index_file(path: Path) -> None:
    """Delete one index file; wait for a borrower that reads the chunk cache.

    Another checkout's index run can have ``chunk_embeddings.bin`` open for
    about 0.3 s (ADR-0094). Every other file is deleted at once.

    Raises:
        OSError: the file could not be deleted.
    """
    if path.name == CACHE_FILE_NAME:
        from embeddings.chunk_cache import unlink_when_free

        unlink_when_free(path)
    else:
        path.unlink()


def _purge_index_dir(
    index_dir: Path, *, keep_chunk_cache: bool
) -> tuple[list[str], dict[str, str]]:
    """Delete every file that makes up one model's index; return what was deleted.

    Single source of truth for "what files make up an index" — this repo
    previously had four independently-drifted deletion lists, one of which
    named a file (``chunks_metadata.db``) that never existed while silently
    orphaning the ``metadata.db`` WAL/SHM sidecars (routinely full-size, not
    a crash-only edge case) and a legacy ``metadata_symbol_cache.json``.

    ``index_dir`` is a model's ``index/`` directory; the call-graph files
    (and any legacy ``*_communities.json`` left by a pre-removal index)
    live one level up, in its parent.

    Args:
        index_dir: The model's ``index/`` directory to purge.
        keep_chunk_cache: When True, leave ``chunk_embeddings.bin`` in place
            (the mechanical pre-clear for a force-full reindex, where
            deleting it would destroy the persistent chunk-embedding cache).
            When False, delete it too (an explicit "clear index" is the
            escape hatch for suspect vectors, so it must not re-serve them).

    Returns:
        ``(deleted, failed)``: names of the files/directories actually
        deleted, and a map from each name that raised ``OSError`` and is still
        on disk to the reason (``_delete_failure_reason``: ``LOCKED_REASON``
        only for a real lock) (names are relative to ``index_dir``, except
        call-graph/legacy-community files which are bare filenames from the
        parent directory). A non-empty ``failed``
        means the purge left a half-cleared index — callers that need this to
        be a hard failure (as opposed to the previous behaviour of only
        logging a warning) must check it explicitly.

    Raises:
        ValueError: if ``index_dir`` resolves outside the storage root. This
            guard previously lived only on the now-deleted
            ``_clear_index_files_before_create`` — a helper that had zero
            production callers (its sole call site was removed as collateral
            damage in an unrelated multi-model-routing refactor) and so never
            actually protected this, the real destructive path (it
            ``shutil.rmtree``s ``bm25/`` and unlinks a parent-directory glob).
    """
    import glob
    import shutil

    storage_root = get_storage_dir().resolve()
    if not index_dir.resolve().is_relative_to(storage_root):
        raise ValueError(
            f"_purge_index_dir refused: {index_dir} is outside storage root {storage_root}"
        )

    deleted: list[str] = []
    failed: dict[str, str] = {}

    bm25_dir = index_dir / "bm25"
    if bm25_dir.exists():
        try:
            shutil.rmtree(bm25_dir)
            deleted.append("bm25/")
        except OSError as e:
            logger.warning(f"Could not delete {bm25_dir}: {e}")
            failed["bm25/"] = _delete_failure_reason(e)

    filenames = [
        "code.index",
        "chunk_ids.pkl",
        "code_vectors.mmap",
        "metadata.db",
        "metadata.db-wal",
        "metadata.db-shm",
        "metadata_symbol_cache.json",  # legacy orphan; writer removed in dff893d7
        "stats.json",
    ]
    if not keep_chunk_cache:
        filenames.append(CACHE_FILE_NAME)

    for fname in filenames:
        fp = index_dir / fname
        if fp.exists():
            try:
                _unlink_index_file(fp)
                deleted.append(fname)
            except OSError as e:
                logger.warning(f"Could not delete {fp}: {e}")
                failed[fname] = _delete_failure_reason(e)

    for pattern in ("*_call_graph.json", "*_communities.json"):
        for graph_file in glob.glob(str(index_dir.parent / pattern)):
            try:
                Path(graph_file).unlink()
                deleted.append(Path(graph_file).name)
            except OSError as e:
                logger.warning(f"Could not delete {graph_file}: {e}")
                failed[Path(graph_file).name] = _delete_failure_reason(e)

    return deleted, failed


def _release_gpu_memory() -> None:
    """Release GPU memory. Thin alias for :func:`search.gpu_monitor.release_gpu_memory`."""
    from search.gpu_monitor import release_gpu_memory

    release_gpu_memory(synchronize=True)


def _iter_project_model_dirs(project_path: Path) -> Iterator[Path]:
    """Yield each model-dir matching *project_path*'s dual-hash patterns, deduped.

    Checks both the drive-agnostic hash (current) and the legacy hash for
    backward compatibility.  Deduplication ensures each directory is yielded
    at most once even when both hash patterns resolve to the same dir.
    """
    project_name = project_path.name
    new_hash = compute_drive_agnostic_hash(str(project_path))
    legacy_hash = compute_legacy_hash(str(project_path))
    projects_dir = get_storage_dir() / "projects"
    seen: set[Path] = set()
    for pattern in [f"{project_name}_{new_hash}_*", f"{project_name}_{legacy_hash}_*"]:
        for model_dir in projects_dir.glob(pattern):
            if model_dir not in seen:
                seen.add(model_dir)
                yield model_dir


# ----------------------------------------------------------------------------
# Main Index Handlers
# ----------------------------------------------------------------------------


@error_handler("Clear index")
@with_mutation_lock
async def handle_clear_index(arguments: dict[str, Any]) -> dict:
    """Clear the entire search index for ALL models."""
    from mcp_server.server import close_project_resources
    from merkle.snapshot_manager import SnapshotManager

    state = get_state()
    current_project = state.current_project
    if current_project is None:
        return responses.error("No active project to clear")

    # Close all open DB/index handles BEFORE deleting files. Without this,
    # SQLite and FAISS file handles are still open when unlink() runs, which
    # raises PermissionError on Windows and leaves a partially-deleted index
    # on any OS (#10). Mirrors the correct order used by handle_delete_project.
    # close_project_resources() calls _cleanup_previous_resources() which
    # blocks (gc.collect, torch.cuda ops, time.sleep(0.3)) — offload.
    import asyncio

    # Exclusive write lock on the per-project reader-writer lock: drains
    # in-flight searches (readers in Blocks B-D of SearchOrchestrator) before
    # tearing down the searcher/embedder they use and unlinking index files
    # they read, and blocks new searches until deletion completes — same
    # protection handle_index_directory takes around its index rewrite. The
    # mutation lock (decorator) alone doesn't cover this: searches never
    # acquire it. Lock order is mutation lock → rwlock.write; nothing acquires
    # them in reverse, so no deadlock. Trade-off: the global mutation lock is
    # held across the drain wait (bounded by one in-flight search) — accepted
    # for this rare admin operation; do NOT invert the order to shorten it,
    # as holding the rwlock while waiting for the mutation lock can deadlock
    # against another mutation doing the opposite.
    async with state.get_reindex_rwlock(current_project).write():
        # clear_current=False: keep state.current_project alive after closing handles.
        # clear_index only removes index files — the project dir still exists and
        # must remain the active project so get_index_status can report empty counts.
        await asyncio.to_thread(
            close_project_resources, current_project, clear_current=False
        )

        project_path = Path(current_project).resolve()

        # File deletion and snapshot removal can block on I/O — offload to thread pool.
        def _delete_index_files() -> tuple[list[str], int, dict[str, dict[str, str]]]:
            """Delete index files + Merkle snapshots.

            Returns (cleared_dirs, snapshots_cleared, failed_by_dir) — a
            model dir is still listed in cleared_dirs even if some of its
            files failed to delete (the operation was attempted for every
            dir), but failed_by_dir surfaces exactly what was left behind so
            the response can report it as a partial failure instead of
            unconditional success.
            """
            _cleared: list[str] = []
            _failed_by_dir: dict[str, dict[str, str]] = {}

            for _model_dir in _iter_project_model_dirs(project_path):
                _idx_dir = _model_dir / "index"
                _deleted, _failed = _purge_index_dir(_idx_dir, keep_chunk_cache=False)
                logger.info(f"Deleted from {_idx_dir}: {_deleted}")
                _block_next_borrow(_idx_dir)
                if _failed:
                    logger.warning(f"Failed to delete from {_idx_dir}: {_failed}")
                    _failed_by_dir[_model_dir.name] = _failed
                _cleared.append(_model_dir.name)

            _snaps = 0
            try:
                _snap_mgr = SnapshotManager()
                _snaps = _snap_mgr.delete_all_snapshots(str(project_path))
                logger.info(f"Cleared {_snaps} Merkle snapshot(s) for {project_path}")
            except Exception as _e:  # noqa: BLE001 - resilience: optional snapshot cleanup, index deletion still succeeds
                logger.warning(f"Failed to clear Merkle snapshots: {_e}")

            return _cleared, _snaps, _failed_by_dir

        cleared_dirs, snapshots_cleared, failed_by_dir = await asyncio.to_thread(
            _delete_index_files
        )

        # Cleanup in-memory state (fast lock-guarded assignment, stays on event loop)
        state.reset_search_components()

    logger.info(f"Cleared indices for {len(cleared_dirs)} models: {cleared_dirs}")

    if failed_by_dir:
        all_locked = all(
            reason == LOCKED_REASON
            for failed in failed_by_dir.values()
            for reason in failed.values()
        )
        cause = (
            "locked by another process — a running MCP server or open file handle"
            if all_locked
            else "see the reason per file"
        )
        return responses.error(
            f"Clear index left files behind ({cause}): {failed_by_dir}",
            cleared_models=cleared_dirs,
        )

    result = responses.ok(
        success=True,
        cleared_models=cleared_dirs,
        # Only include snapshot count when non-zero (token optimization)
        snapshots_cleared=snapshots_cleared if snapshots_cleared > 0 else None,
    )
    return result


@error_handler("Delete project")
@with_mutation_lock
async def handle_delete_project(arguments: dict[str, Any]) -> dict:
    """Delete an indexed project completely (indices + Merkle snapshots).

    This tool properly closes database connections before deletion to prevent
    file lock errors (PermissionError on Windows). Use this instead of manual
    deletion when the MCP server is running.

    Args:
        arguments: Dict with:
            - project_path (str, required): Absolute path to project directory
            - force (bool, optional): Force delete even if current project (default: False)

    Returns:
        dict with:
            - success (bool): True if fully deleted
            - deleted_directories (list): Project directories that were deleted
            - deleted_snapshots (int): Number of Merkle snapshots deleted
            - errors (list or None): Any deletion errors that occurred
            - hint (str, optional): Suggestion if deletion blocked
    """
    import shutil

    from mcp_server.server import close_project_resources
    from merkle.snapshot_manager import SnapshotManager

    # Extract arguments
    project_path = arguments.get("project_path")
    force = arg(arguments, "delete_project.force")

    if not project_path:
        return responses.error("project_path is required")

    # 1. Validate project exists
    project_path_resolved = Path(project_path).resolve()
    if not project_path_resolved.exists():
        return responses.error(f"Project path does not exist: {project_path}")

    # 2. Check if this is the current project
    state = get_state()
    is_current = state.current_project == str(project_path_resolved)

    if is_current and not force:
        return responses.error(
            "Cannot delete current project without force=True",
            hint="Set force=True or switch to another project first",
            is_current_project=True,
        )

    # 3. Close all resources for this project
    # close_project_resources() blocks (gc.collect, torch.cuda ops, time.sleep(0.3))
    # — offload, mirroring handle_clear_index.
    import asyncio

    # Exclusive write lock keyed by the project being deleted (may differ from
    # current_project): drains in-flight searches reading this project's index
    # before the searcher teardown and rmtree below, and blocks new searches
    # until deletion completes — same protection handle_index_directory takes.
    # The mutation lock (decorator) alone doesn't cover this: searches never
    # acquire it. Lock order is mutation lock → rwlock.write; nothing acquires
    # them in reverse, so no deadlock. Same mutation-lock hold-time trade-off
    # as handle_clear_index: held across the drain wait, accepted for this
    # rare admin operation.
    async with state.get_reindex_rwlock(str(project_path_resolved)).write():
        logger.info(f"Closing resources for project: {project_path}")
        await asyncio.to_thread(close_project_resources, str(project_path_resolved))

        # 4. Find and delete all model directories for this project
        projects_dir = get_storage_dir() / "projects"

        deleted_dirs = []
        errors = []
        reasons: set[str] = set()
        # A non-OSError failure has no reason of its own; the hint then points
        # at the per-directory errors instead.
        saw_unexpected_error = False

        logger.info(f"Searching for project directories: {project_path_resolved}")

        for model_dir in _iter_project_model_dirs(project_path_resolved):
            logger.info(f"Deleting project directory: {model_dir}")
            try:
                shutil.rmtree(model_dir)
                deleted_dirs.append(model_dir.name)
                logger.info(f"Successfully deleted: {model_dir}")
            except OSError as e:
                # Every failure is queued for retry below, including access
                # denied: a delete-pending directory can surface as WinError 5
                # and a later retry then succeeds.
                reason = _delete_failure_reason(e)
                reasons.add(reason)
                errors.append(f"{model_dir.name}: {reason}")
                logger.error(f"Could not delete {model_dir}: {e}")
            except Exception as e:  # noqa: BLE001 - cleanup: per-directory delete, must not block remaining directories
                error_msg = f"{model_dir.name}: {e}"
                errors.append(error_msg)
                saw_unexpected_error = True
                logger.error(f"Unexpected error deleting {model_dir}: {e}")

        # 5. Delete Merkle snapshots for this project
        logger.info(f"Deleting Merkle snapshots for: {project_path_resolved}")
        snapshot_manager = SnapshotManager()
        try:
            deleted_snapshots = snapshot_manager.delete_all_snapshots(
                str(project_path_resolved)
            )
            logger.info(f"Deleted {deleted_snapshots} Merkle snapshot(s)")
        except Exception as e:  # noqa: BLE001 - cleanup: best-effort snapshot delete, must not block remaining steps
            deleted_snapshots = 0
            logger.warning(f"Failed to delete Merkle snapshots: {e}")

    # Deletion finished (possibly partially — failures are queued below for
    # retry at next startup, which starts with a fresh rwlock dict anyway) —
    # drop the rwlock entry so _reindex_rwlocks doesn't grow unboundedly
    # across many index/delete cycles. Waiters keep their own reference; a
    # later reuse of the path creates a fresh lock.
    state.discard_reindex_rwlock(str(project_path_resolved))

    # 6. If deletion failed, add to cleanup queue for retry on next startup
    if errors:
        from mcp_server.cleanup_queue import CleanupQueue

        queue = CleanupQueue()
        for error_msg in errors:
            # Extract directory name from error message
            dir_name = error_msg.split(":")[0].strip()
            full_path = str(projects_dir / dir_name)
            queue.add(full_path, error_msg)
            logger.info(f"Added to cleanup queue: {full_path}")

    # 7. Build response
    success = len(errors) == 0
    result = responses.ok(
        success=success,
        deleted_directories=deleted_dirs,
        # Only include snapshot count when non-zero (token optimization)
        deleted_snapshots=deleted_snapshots if deleted_snapshots > 0 else None,
    )

    if errors:
        result["errors"] = errors
        # pyrefly: ignore [bad-typed-dict-key]
        result["queued_for_retry"] = len(errors)
        why = ", ".join(
            sorted(reasons) + (["see errors"] if saw_unexpected_error else [])
        )
        # pyrefly: ignore [bad-typed-dict-key]
        result["hint"] = (
            f"Some directories couldn't be deleted ({why}). "
            "They'll be retried on next server startup."
        )

    if success:
        logger.info(
            f"Project deletion complete: {len(deleted_dirs)} directories, {deleted_snapshots} snapshots"
        )
    else:
        logger.warning(
            f"Project deletion partial: {len(deleted_dirs)} deleted, {len(errors)} failed"
        )

    return result


@error_handler("Index")
async def handle_index_directory(arguments: dict[str, Any]) -> dict:
    """Index a directory for code search.

    By default (``wait=True``) this blocks until indexing completes, exactly
    as before. Pass ``wait=False`` to launch indexing as a background job and
    get a ``job_id`` back immediately (§V-C: don't block a tool call for the
    full duration of a long-running operation) — poll progress with
    ``get_index_status(job_id=...)``.
    """
    wait = arg(arguments, "index_directory.wait")
    if wait:
        project = str(Path(arguments["directory_path"]).resolve())
        with get_activity().operation("index", project=project):
            return await _run_index_directory(arguments)
    return await _start_index_directory_job(arguments)


# index_directory is the one mutator that cannot be decorated with
# @with_mutation_lock directly: under wait=False, handle_index_directory
# hands the real work to asyncio.create_task and returns immediately, so a
# decorator on the handler would only cover the fast job-creation call, not
# the actual indexing. Instead _run_index_directory takes
# get_mutation_lock() explicitly around its state-mutating prologue (see its
# docstring) and releases it before the reindex rwlock body runs. Stamp the
# handler so ToolSpec.mutation_lock can still derive "internal" for this row
# instead of falling back to a hand-typed exception.
handle_index_directory.__mcp_guards__ = frozenset({"mutation_lock:internal"})


async def _start_index_directory_job(arguments: dict[str, Any]) -> dict:
    """Launch ``_run_index_directory`` as a tracked background task.

    Returns immediately with a ``job_id``; the background task reports its
    outcome into the job registry rather than back through this call, so
    errors raised inside the indexing pipeline are captured on the Job
    (status="error") instead of propagating to a caller who already
    disconnected from this request.
    """
    import asyncio

    from mcp_server.tools.job_registry import get_job_registry

    directory_path = str(Path(arguments["directory_path"]).resolve())
    registry = get_job_registry()
    job = await registry.create(kind="index_directory", target=directory_path)

    async def _background() -> None:
        try:
            with get_activity().operation(
                "index", project=directory_path, job_id=job.job_id
            ):
                result = await _run_index_directory(arguments)
        except asyncio.CancelledError:
            await asyncio.shield(registry.mark_error(job.job_id, "cancelled"))
            raise
        except Exception as e:  # noqa: BLE001 - background job boundary: capture into registry, nothing left to propagate to
            logger.error(f"[INDEX_JOB] {job.job_id} failed: {e}", exc_info=True)
            await registry.mark_error(job.job_id, str(e))
            return
        if "error" in result:
            await registry.mark_error(job.job_id, str(result["error"]))
        else:
            await registry.mark_done(job.job_id, result)

    task = asyncio.create_task(_background())
    registry.track_background_task(task)

    return responses.ok(
        success=True,
        job_id=job.job_id,
        status="running",
        project=directory_path,
        system_message=(
            f"Indexing started in the background (job_id={job.job_id}). "
            "Poll get_index_status(job_id=...) until status is 'done' or "
            "'error' before relying on search results reflecting this run."
        ),
    )


def _includes_touch_dependency_tree(
    include_dirs: list[str] | None, root_path: Path
) -> bool:
    """Whether any include pattern re-admits a slice of a dependency tree.

    Used to scope the FILTER_SEMANTICS_VERSION 3 forced-reindex to the only
    group it actually affects (search/filters.py PathFilter._classify):
    projects with no include_dirs, or with only narrowing (non-dependency)
    patterns, are byte-identical under the old and new semantics, so forcing
    a full reindex for them would be pure churn.
    """
    if not include_dirs:
        return False
    for raw in include_dirs:
        parsed = parse_dir_pattern(raw, root_path)
        if parsed is not None and is_dependency_pattern(parsed):
            return True
    return False


def _is_filter_semantics_stale(
    stored_filter_semantics_version: int | None,
    include_exclusive: bool,
    include_dirs: list[str] | None,
    root_path: Path,
) -> bool:
    """Whether a stored project's filters need one forced full reindex to
    pick up the FILTER_SEMANTICS_VERSION 3 (additive dependency-tree
    includes) migration.

    ``stored_filter_semantics_version`` reads back as ``None`` both for a
    project stored before this field ever existed and for a project that
    doesn't exist yet — treat it as version 0 rather than excluding it. The
    caller must independently gate on the project actually existing
    (``project_info_file.exists()``): a genuinely new project has no prior
    index to migrate, so a stale-looking None here must not, by itself,
    force anything.

    Previously this required ``stored_filter_semantics_version is not None``,
    which meant a legacy project (created before the field existed) could
    never trip the forced-reindex path meant to migrate it — it would
    instead just keep re-warning via ``check_filter_semantics_migration`` on
    every incremental run, forever, with the warning never clearing.
    """
    effective_stored = (
        stored_filter_semantics_version
        if stored_filter_semantics_version is not None
        else 0
    )
    return (
        effective_stored < FILTER_SEMANTICS_VERSION
        and not include_exclusive
        and _includes_touch_dependency_tree(include_dirs, root_path)
    )


async def _run_index_directory(arguments: dict[str, Any]) -> dict:
    """Do the actual indexing work (the body formerly inline in the handler).

    Split out of ``handle_index_directory`` so it can be run either inline
    (``wait=True``, default) or as a background task (``wait=False``) without
    duplicating logic.
    """
    directory_path = arguments["directory_path"]
    incremental = arg(arguments, "index_directory.incremental")
    include_dirs = arguments.get("include_dirs")
    exclude_dirs = arguments.get("exclude_dirs")
    include_exclusive = arguments.get("include_exclusive")

    # Guarantee mcp_server.server's logging setup (_configure_logging(), which
    # raises the root logger from Python's default WARNING to DEBUG and
    # attaches the rotating file handler) has already run before this
    # function logs anything. In a batch_index.py process, mcp_server.server
    # is otherwise only imported later -- inside get_searcher(), deferred
    # inside search_factory.py -- so every INFO record emitted before that
    # point (this function's own [INDEX] line below, and
    # MultiLanguageChunker.__init__'s one-time call-graph message) is
    # silently dropped: logger.isEnabledFor(INFO) is False at the source
    # while root.level is still WARNING, so the record never reaches a
    # handler at all. Deferred (function-local) import, matching
    # handle_clear_index's existing `from mcp_server.server import
    # close_project_resources` -- evaluated at call time, long after the
    # module import graph has settled, so it carries none of the
    # module-level circular-import risk documented in
    # test_mcp_server.py::TestMCPServerImport.
    import mcp_server.server  # noqa: F401 - imported for its logging-setup side effect

    logger.info(f"[INDEX] directory={directory_path}, incremental={incremental}")

    # Step 1: Cleanup previous resources BEFORE starting indexing
    # _cleanup_previous_resources() blocks (gc.collect, torch.cuda ops) — offload,
    # mirroring the pattern used at status_handlers.py and server.py.
    logger.info("[INDEX] Releasing previous resources before indexing...")
    import asyncio

    from mcp_server.resource_manager import (
        _cleanup_previous_resources,
        bind_active_project_overrides,
    )

    async with get_state().get_mutation_lock():
        await asyncio.to_thread(_cleanup_previous_resources)

        directory_path = Path(directory_path).resolve()
        if not directory_path.exists():
            return responses.error(f"Directory does not exist: {directory_path}")

        # Step 2: Optional pre-index accessibility check (sample files for locks).
        # Walks the directory tree and opens files — offload off the event loop.
        await asyncio.to_thread(_run_accessibility_precheck, directory_path)

        # Check if project already exists and handle filter immutability.
        # Use get_canonical_project_info() so filter reads work regardless of which
        # model the current config default points to (prevents H1: null-overwrite when
        # the config model's dir has no project_info.json but another model's dir does).
        project_info_file = get_canonical_project_info(str(directory_path)) or (
            get_project_storage_dir(str(directory_path)) / "project_info.json"
        )

        # Load stored filters if project exists — file read blocks, offload.
        stored_include = None
        stored_exclude = None
        stored_include_exclusive = False
        stored_filter_semantics_version = None
        if project_info_file.exists():

            def _read_project_info() -> dict[str, Any]:
                with open(project_info_file) as f:
                    return json.load(f)

            project_info = await asyncio.to_thread(_read_project_info)
            stored_include = project_info.get("user_included_dirs")
            stored_exclude = project_info.get("user_excluded_dirs")
            stored_include_exclusive = bool(
                project_info.get("include_exclusive", False)
            )
            stored_filter_semantics_version = project_info.get(
                "filter_semantics_version"
            )
            check_filter_semantics_migration(project_info)

        # Determine effective filters
        # If user didn't provide filters, use stored filters (auto-reindex case)
        effective_include = include_dirs if include_dirs is not None else stored_include
        effective_exclude = exclude_dirs if exclude_dirs is not None else stored_exclude
        effective_include_exclusive = (
            include_exclusive
            if include_exclusive is not None
            else stored_include_exclusive
        )

        # FILTER_SEMANTICS_VERSION 3 made dependency-tree include patterns
        # additive instead of narrowing. A stored index built under an older
        # version, with such patterns and not opted into include_exclusive, was
        # indexed under the old (narrowing) semantics — force one full reindex
        # so it picks up the newly re-admitted source tree, rather than silently
        # staying stale until some unrelated filter edit triggers it. Scoped to
        # only the affected group (see _includes_touch_dependency_tree) so every
        # other stored project — the overwhelming majority — isn't forced
        # through a needless full reindex just for a version bump that changes
        # nothing for them.
        # Harmless for a truly new project even though _is_filter_semantics_stale
        # treats a missing version as 0 (see its docstring): filters_changed
        # below is independently gated on project_info_file.exists(), so this
        # can't force a reindex before any project_info.json exists to
        # compare against.
        semantics_stale = _is_filter_semantics_stale(
            stored_filter_semantics_version,
            effective_include_exclusive,
            effective_include,
            directory_path,
        )

        # Check for filter change
        filters_changed = project_info_file.exists() and (
            effective_include != stored_include
            or effective_exclude != stored_exclude
            or effective_include_exclusive != stored_include_exclusive
            or semantics_stale
        )

        # Force full reindex if filters changed during incremental
        if filters_changed and incremental:
            reason = (
                "filter_semantics_version stale (dependency-tree include patterns "
                "now additive)"
                if semantics_stale
                and effective_include == stored_include
                and effective_exclude == stored_exclude
                and effective_include_exclusive == stored_include_exclusive
                else "filters changed"
            )
            logger.warning(
                f"[FILTER_CHANGE] {reason}, forcing full reindex\n"
                f"  Old: include={stored_include}, exclude={stored_exclude}, "
                f"include_exclusive={stored_include_exclusive}\n"
                f"  New: include={effective_include}, exclude={effective_exclude}, "
                f"include_exclusive={effective_include_exclusive}"
            )
            incremental = False  # Force full reindex

        # Use effective filters for indexing
        include_dirs = effective_include
        exclude_dirs = effective_exclude
        include_exclusive = effective_include_exclusive

        # Save/update filters in project_info.json
        if not project_info_file.exists() or filters_changed:
            # First time or filters changed - create/update project storage with new filters
            project_dir = get_project_storage_dir(
                str(directory_path),
                include_dirs=include_dirs,
                exclude_dirs=exclude_dirs,
                include_exclusive=include_exclusive,
            )

            # stamp_semantics_version=False: this fires at the *request* to
            # reindex, before _run_indexing below has actually run. Stamping
            # here would let a failed run — or a request that stays
            # incremental — permanently suppress
            # check_filter_semantics_migration's warning for an index that
            # was never rebuilt under the new semantics. The real stamp
            # happens after a successful full reindex, near
            # stamp_filter_semantics_version below.
            update_project_filters(
                str(directory_path),
                include_dirs,
                exclude_dirs,
                include_exclusive=include_exclusive,
                stamp_semantics_version=False,
            )

        # Set as current project (using setter for proper cross-module sync)
        set_current_project(str(directory_path))

        # Point the config layer at this project's storage dir so its
        # search_overrides.json (ADR-0014) applies to this run — index_directory
        # without a prior switch_project must still pick up the right file — then
        # drop config-derived caches built against the previous project's overrides.
        # Non-swallowing: a bind failure here must surface via @error_handler
        # rather than indexing proceeding against the previous project's overrides.
        bind_active_project_overrides(str(directory_path))

    # Temporarily disable allow_ram_fallback during indexing for performance
    with temporary_ram_fallback_off() as original_value:
        if original_value:
            logger.info(
                "[INDEX] RAM fallback auto-disabled for this indexing operation"
            )

        # Exclusive write lock on the per-project reader-writer lock: prevents
        # two concurrent index_directory calls (or a concurrent search_code
        # auto-reindex) from reindexing the same project simultaneously, and
        # blocks until any in-flight searches (readers) currently reading the
        # index have drained.
        async with get_state().get_reindex_rwlock(str(directory_path)).write():
            logger.info(f"Indexing for: {directory_path}")

            # Get or create project storage
            project_dir = get_project_storage_dir(str(directory_path))
            index_dir = project_dir / "index"
            index_dir.mkdir(exist_ok=True)

            # Load config for hybrid mode and chunker settings
            config = get_config()

            # Capture loop-local values before entering the thread.
            _dir = str(directory_path)
            _enable_hybrid = config.search_mode.enable_hybrid
            _incremental = incremental
            _include = include_dirs
            _exclude = exclude_dirs
            _include_exclusive = include_exclusive
            _config = config

            # get_embedder() and get_searcher() can trigger multi-second model/
            # index loads on first use — offload together with the indexing work
            # so the event loop is never blocked during component initialisation.
            import asyncio

            def _setup_and_run():
                _embedder = get_embedder()
                # load_existing=_incremental (#reindex-log-audit-2026-07-30):
                # for a force-full reindex (_incremental=False) this searcher
                # is about to be released and rebuilt by the resource
                # refresher's refresh_before_full_index() before any search
                # happens, so loading the stale on-disk BM25 index here only
                # costs time and logs spurious mismatch warnings.
                _searcher = get_searcher(_dir, load_existing=_incremental)
                _indexer = _searcher if _enable_hybrid else get_index_manager(_dir)
                _incremental_indexer = build_incremental_indexer(
                    _dir,
                    _indexer,
                    _embedder,
                    config=_config,
                    include_dirs=_include,
                    exclude_dirs=_exclude,
                    include_exclusive=_include_exclusive,
                )
                return _run_indexing(_incremental_indexer, _dir, _incremental)

            result = await asyncio.to_thread(_setup_and_run)

            # Stamp filter_semantics_version only now that a full reindex has
            # actually succeeded — not at the :912 request-time gate above,
            # and never for an incremental run (which may not have touched
            # every file affected by a semantics change). See
            # stamp_filter_semantics_version's docstring for why this must
            # come after, not before, _run_indexing.
            if not incremental and result.get("indexing_succeeded"):
                await asyncio.to_thread(
                    stamp_filter_semantics_version, str(directory_path)
                )

            # Auto-tuning probe pass 2 (ADR-0014): append report-only
            # observations derived from the just-persisted stats.json.
            # Gated on pass 1 having run (probe_summary set) so it fires
            # exactly when this run was a probed full reindex — including an
            # incremental call that fell back to full internally — and never
            # on a plain incremental pass or when the probe is disabled.
            if result.get("probe_summary") and result.get("indexing_succeeded"):

                def _post_build_probe() -> dict[str, Any] | None:
                    try:
                        from search.index_probe import probe_post_build

                        stats_path = index_dir / "stats.json"
                        stats = (
                            json.loads(stats_path.read_text())
                            if stats_path.exists()
                            else {}
                        )
                        return probe_post_build(project_dir, stats)
                    except Exception as e:  # noqa: BLE001 - probe isolation: tuning must never break indexing
                        logger.warning(f"[INDEX_PROBE] Pass 2 failed: {e}")
                        return None

                pass2_summary = await asyncio.to_thread(_post_build_probe)
                from search.index_probe import merged_probe_summary

                result["probe_summary"] = merged_probe_summary(
                    result["probe_summary"], pass2_summary
                )

            # Build response (using helper)
            return _build_index_response(
                [result],
                str(directory_path),
                incremental=incremental,
                include_dirs=include_dirs,
                exclude_dirs=exclude_dirs,
                include_exclusive=include_exclusive,
            )
