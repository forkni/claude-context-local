"""Incremental indexing using Merkle tree change detection."""

from __future__ import annotations

import contextlib
import gc
import logging
import os
import tempfile
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from chunking.repo_profiler import RepoProfile

    from .filters import PathFilter
    from .resource_refresh import ResourceRefresher

from chunking.multi_language_chunker import MultiLanguageChunker
from chunking.python_ast_chunker import CodeChunk
from embeddings.chunk_cache import PassKind
from embeddings.embedder import CodeEmbedder
from merkle.change_detector import ChangeDetector, FileChanges
from merkle.merkle_dag import MerkleDAG
from merkle.snapshot_manager import SnapshotManager
from utils.observability import traced_block
from utils.otel_attributes import (
    ATTR_INDEX_TYPE,
    ATTR_PROJECT_ID,
)
from utils.timing import timed

from .config import get_active_project_storage_dir, get_search_config
from .index_write_lock import (
    IndexFilesInUseError,
    IndexWriteLockHeldError,
    files_in_use_guard,
    index_write_lock,
)
from .index_write_stage import IncrementalIndexResult, IndexWriteStage
from .indexer import CodeIndexManager as Indexer
from .parallel_chunker import ParallelChunker
from .resource_refresh import NullResourceRefresher
from .summary_stage import SummaryStage


logger = logging.getLogger(__name__)

# Workstream B2: byte floor for the duplicate-content report — below this,
# the report is dominated by empty/near-empty __init__.py-style files that
# aren't worth flagging.
_DUP_CONTENT_MIN_BYTES = 512


class IncrementalIndexer:
    """Handles incremental indexing of code changes."""

    def __init__(
        self,
        indexer: Indexer | None = None,
        embedder: CodeEmbedder | None = None,
        chunker: MultiLanguageChunker | None = None,
        snapshot_manager: SnapshotManager | None = None,
        include_dirs: list | None = None,
        exclude_dirs: list | None = None,
        *,
        include_exclusive: bool = False,
        resource_refresher: ResourceRefresher | None = None,
    ):
        """Initialize incremental indexer.

        Args:
            indexer: Indexer instance
            embedder: Embedder instance
            chunker: Code chunker instance
            snapshot_manager: Snapshot manager instance
            include_dirs: Optional list of directories to include
            exclude_dirs: Optional list of directories to exclude
            include_exclusive: When True, every include_dirs pattern is treated
                as narrowing (whitelist-only), even ones that reach into a
                dependency tree (venv, site-packages, node_modules, ...) — the
                escape hatch back to the pre-additive behaviour. Forwarded to
                the chunker, the change detector, and every MerkleDAG built
                during a full or incremental pass.
            resource_refresher: MCP resource-lifecycle collaborator used by a
                full reindex (see search.resource_refresh.ResourceRefresher).
                Defaults to NullResourceRefresher() — callers inside the MCP
                process must pass McpResourceRefresher() explicitly to get
                the real release/verify/reacquire behaviour.
        """
        self.include_exclusive = include_exclusive
        self._resource_refresher: ResourceRefresher = (
            resource_refresher or NullResourceRefresher()
        )
        if indexer is None:
            # Create indexer with temporary storage directory for testing
            temp_dir = tempfile.mkdtemp(prefix="incremental_index_")
            self.indexer = Indexer(temp_dir)
        else:
            self.indexer = indexer
        self.embedder = embedder or CodeEmbedder()

        # Load configuration for chunker initialization
        config = get_search_config()

        # Initialize chunker with directory filters and entity tracking config
        self.chunker = chunker or MultiLanguageChunker(
            include_dirs=include_dirs,
            exclude_dirs=exclude_dirs,
            enable_entity_tracking=config.performance.enable_entity_tracking,
            include_exclusive=include_exclusive,
        )
        self.snapshot_manager = snapshot_manager or SnapshotManager()

        # Store directory filters for MerkleDAG creation
        self.include_dirs = include_dirs
        self.exclude_dirs = exclude_dirs

        # Cache supported extensions once — used by both full reindex and change
        # detection to skip content-hashing non-code assets (~95% I/O reduction
        # on asset-heavy projects). Must be stable across passes so the hash
        # scheme of a stored snapshot matches any DAG we rebuild from it.
        from chunking.tree_sitter import TreeSitterChunker

        self.supported_extensions: set[str] = set(
            TreeSitterChunker.get_supported_extensions()
        )

        # Create change detector with filters + extension-aware hashing
        self.change_detector = ChangeDetector(
            self.snapshot_manager,
            include_dirs,
            exclude_dirs,
            supported_extensions=self.supported_extensions,
            include_exclusive=include_exclusive,
        )

        # Load parallel chunking configuration
        self.enable_parallel_chunking = config.performance.enable_parallel_chunking
        self.max_chunking_workers = config.performance.max_chunking_workers

        # Initialize helper modules
        self._parallel_chunker = ParallelChunker(
            chunker=self.chunker,
            enable_parallel=self.enable_parallel_chunking,
            max_workers=self.max_chunking_workers,
        )
        self._summary_stage = SummaryStage()
        self._build_write_pipeline()
        self.repo_profile: RepoProfile | None = None  # Set during _full_index
        # Set from the active MerkleDAG's own path_filter in _full_index /
        # incremental_index, so per-file gates below reuse the SAME
        # precedence resolver (and hit-count diagnostics) the tree walk that
        # produced the file list already used — see _get_path_filter().
        self._path_filter = None

    def _build_write_pipeline(self) -> None:
        """(Re)build the resource-bound write pipeline.

        Call from __init__ and again immediately after the resource refresher
        runs in _full_index() so IndexWriteStage is always bound to the
        current self.embedder / self.indexer — never to released objects.
        """
        self._index_write_stage = IndexWriteStage(
            embedder=self.embedder,
            indexer=self.indexer,
            snapshot_manager=self.snapshot_manager,
            build_metadata_fn=self._build_snapshot_metadata,
            clear_gpu_fn=self._clear_gpu_cache,
        )

    def _chunk_files_parallel(
        self, project_path: str, file_paths: list[str]
    ) -> list[CodeChunk]:
        """Chunk files in parallel or sequentially based on configuration.

        Args:
            project_path: Root project path
            file_paths: List of relative file paths to chunk

        Returns:
            List of CodeChunk objects from all files
        """
        return self._parallel_chunker.chunk_files(project_path, file_paths)

    def detect_changes(self, project_path: str) -> tuple[FileChanges, MerkleDAG]:
        """Detect changes in project since last snapshot.

        Args:
            project_path: Path to project

        Returns:
            Tuple of (FileChanges, current MerkleDAG)
        """
        return self.change_detector.detect_changes_from_snapshot(project_path)

    def _get_path_filter(self, project_path: str):
        """Return the active PathFilter for this indexing run.

        Prefers the PathFilter already built (and hit-counted) by the
        MerkleDAG walk that produced the current file list — see the
        `self._path_filter = dag.path_filter` assignments in _full_index and
        incremental_index. Falls back to building one directly from
        self.include_dirs/self.exclude_dirs when no DAG-derived filter has
        been set yet (e.g. a direct/unit-test call to _is_supported_file).
        """
        if self._path_filter is None:
            from search.filters import PathFilter

            self._path_filter = PathFilter(
                self.include_dirs,
                self.exclude_dirs,
                project_path,
                include_exclusive=self.include_exclusive,
            )
        return self._path_filter

    def _is_supported_file(self, project_path: str, file_path: str) -> bool:
        """Check if file is supported for indexing.

        Args:
            project_path: Root project path
            file_path: Relative file path

        Returns:
            True if file is supported and passes the include/exclude/default
            precedence resolver (PathFilter) — including any include_dirs
            override of a default-ignored directory (e.g. "venv",
            "site-packages").
        """
        full_path = Path(project_path) / file_path

        # Check if file extension is supported
        if not self.chunker.is_supported(str(full_path)):
            return False

        return self._get_path_filter(project_path).should_index_file(file_path)

    def incremental_index(
        self,
        project_path: str,
        project_name: str | None = None,
        force_full: bool = False,
    ) -> IncrementalIndexResult:
        """Perform incremental indexing of a project.

        Wrapped in the project's inter-process index write lock
        (search/index_write_lock.py) whenever a real storage directory can
        be resolved (see ``_index_storage_dir``) -- a bare CodeIndexManager
        or HybridSearcher in production, but ``None`` for most unit-test
        doubles, which then run unlocked exactly as before this lock was
        added. If another process already holds the lock (e.g. a
        concurrent CLI force-full reindex racing this call's own
        auto-reindex), this returns a clean failure instead of racing it --
        see the 2026-09-25 twozero-dev incident, where that exact race let
        a concurrent clear commit mid-write and corrupt the index (ADR-0025
        amendment, docs/adr/0025-clear-index-directory-in-place.md).

        Args:
            project_path: Path to project
            project_name: Optional project name
            force_full: Force full reindex even if snapshot exists

        Returns:
            IncrementalIndexResult with statistics
        """
        start_time = time.time()
        project_path = str(Path(project_path).resolve())

        if project_name is None:
            project_name = Path(project_path).name

        storage_dir = self._index_storage_dir()
        if storage_dir is None:
            return self._incremental_index_body(
                project_path, project_name, force_full, start_time
            )

        try:
            with index_write_lock(storage_dir):
                return self._incremental_index_body(
                    project_path, project_name, force_full, start_time
                )
        except IndexWriteLockHeldError as e:
            logger.warning(f"[INDEX_LOCK] Skipping index for {project_name}: {e}")
            return self._zero_result(start_time, success=False, error=str(e))

    def _incremental_index_body(
        self,
        project_path: str,
        project_name: str,
        force_full: bool,
        start_time: float,
    ) -> IncrementalIndexResult:
        """The actual indexing work, run inside incremental_index's held lock.

        Split out of ``incremental_index`` so the lock acquisition wraps
        this whole method -- including the recovery path at the bottom --
        without an awkward nested try/except mixing ``IndexWriteLockHeldError``
        (a control-flow signal from the OUTER lock acquisition, which must
        propagate to the caller of ``incremental_index`` unchanged) with
        this method's own broad ``except Exception`` recovery net, which
        must never catch it.
        """
        try:
            # Check if we should do full index
            if force_full or not self.snapshot_manager.has_snapshot(project_path):
                logger.info(f"Performing full index for {project_name}")

                # Free VRAM before full reindex to speed up indexing and prevent memory pressure
                if force_full:
                    logger.info("Freeing VRAM before force_full reindex...")
                else:
                    logger.info("Freeing VRAM before initial indexing...")
                try:
                    self.embedder.cleanup()
                    logger.info("VRAM cleanup completed successfully")
                except Exception as e:  # noqa: BLE001 - resilience: VRAM cleanup best-effort, indexing continues
                    logger.warning(
                        f"VRAM cleanup failed (continuing with index): {e}",
                        exc_info=True,
                    )

                with traced_block(
                    "index.full",
                    **{ATTR_PROJECT_ID: project_name, ATTR_INDEX_TYPE: "full"},
                ):
                    return self._full_index(project_path, project_name, start_time)

            # Detect changes
            logger.info(f"Detecting changes in {project_name}")
            changes, current_dag = self.detect_changes(project_path)
            # Reuse the DAG's own PathFilter (already recovered from the
            # snapshot's include/exclude dirs if this call's own values were
            # None) so _is_supported_file/_add_new_chunks apply the exact
            # same precedence resolver the change-detection walk just used.
            self._path_filter = current_dag.path_filter

            if not changes.has_changes():
                logger.info(f"No changes detected in {project_name}")
                # Even with no changes, save current statistics
                all_files = list(current_dag.get_all_files())
                supported_files = self._get_supported_files(project_path, all_files)
                total_chunks = self._get_total_chunks()

                metadata = self._build_snapshot_metadata(
                    project_name=project_name,
                    all_files=all_files,
                    supported_files=supported_files,
                    total_chunks=total_chunks,
                    is_full=False,
                )
                self.snapshot_manager.save_snapshot(current_dag, metadata)

                return self._zero_result(start_time, success=True)

            # Log changes
            logger.info(
                f"Changes detected - Added: {len(changes.added)}, "
                f"Removed: {len(changes.removed)}, Modified: {len(changes.modified)}"
            )

            # Process changes
            chunks_removed = self._remove_old_chunks(changes, project_name)

            # Load cached repo profile for adaptive chunk sizing (set by previous full index)
            self._restore_repo_profile(project_path)

            chunks_added = self._add_new_chunks(changes, project_path, project_name)

            # Always-on (unlike resolver re-injection below), and also for a
            # pass that only removed files: callers in unchanged files lost
            # their edges into the removed chunks.
            self._index_write_stage.resolve_call_edges()

            # Join TD scripted_by/via=file edges onto the (re)indexed script
            # chunks. Always-on (unlike resolver re-injection below): the edge
            # is restored to its module phantom by remove_file_nodes and would
            # otherwise stay dead-ended until the next full reindex.
            self._index_write_stage.retarget_td_script_edges()

            # Validate index consistency after operations
            _consistency_target = self._consistency_target()
            if _consistency_target is not None:
                logger.info("[INCREMENTAL] Validating index consistency...")
                is_valid, issues = _consistency_target.validate_index_consistency()
                if not is_valid:
                    logger.error(
                        f"[INCREMENTAL] Index validation failed with {len(issues)} issues. "
                        "Triggering full re-index to recover."
                    )
                    return self._attempt_recovery(
                        f"Index validation failed after batch removal ({len(issues)} issues)",
                        project_path,
                        project_name,
                        start_time,
                    )

            # Re-inject resolver call edges (pyan/LibCST/LSP). Opt-in only —
            # the write stage owns the inject_on_incremental gate and
            # returns all-zero stats when it is off (ADR-0044).
            injection_stats = self._index_write_stage.inject_call_edges_if_enabled(
                project_path
            )

            # Update snapshot, index, BM25 sync, and GPU cache; build the result.
            # After processing changes, calculate cumulative stats.
            all_files = list(current_dag.get_all_files())
            supported_files = self._get_supported_files(project_path, all_files)
            total_chunks = self._get_total_chunks()

            return self._index_write_stage.finalize(
                dag=current_dag,
                project_name=project_name,
                all_files=all_files,
                supported_files=supported_files,
                total_chunks=total_chunks,
                is_full=False,
                repo_profile=None,
                start_time=start_time,
                log_prefix="INCREMENTAL",
                files_added=len(changes.added),
                files_removed=len(changes.removed),
                files_modified=len(changes.modified),
                chunks_added=chunks_added,
                chunks_removed=chunks_removed,
                call_edges_injected=injection_stats.injected,
                call_edge_resolvers=injection_stats.resolvers_run,
                metadata_changes={
                    "files_added": len(changes.added),
                    "files_removed": len(changes.removed),
                    "files_modified": len(changes.modified),
                },
            )

        except IndexFilesInUseError as e:
            # Recovery would clear the index and re-run it as a full index,
            # which hits the same locked file. Report the lock and stop.
            logger.error(f"Incremental indexing stopped: {e}")
            self._drop_snapshot_if_index_changed(e, project_path)
            return self._zero_result(start_time, success=False, error=str(e))

        except Exception as e:  # noqa: BLE001 - api-boundary: top-level indexing op converts failure to structured result
            logger.error(f"Incremental indexing failed: {e}")
            logger.error(traceback.format_exc())

            return self._attempt_recovery(
                f"Incremental indexing failed: {e}",
                project_path,
                project_name,
                start_time,
            )

    @staticmethod
    def _zero_result(
        start_time: float,
        *,
        success: bool,
        error: str | None = None,
    ) -> IncrementalIndexResult:
        """Return an all-zeros IncrementalIndexResult (no file changes, no chunks moved).

        Used for: no-changes detected (success=True), auto-reindex skipped (success=True),
        full-index failure (success=False), and recovery failure (success=False, error=...).
        ``time_taken`` is computed from ``start_time`` at the moment of the call.
        """
        return IncrementalIndexResult(
            files_added=0,
            files_removed=0,
            files_modified=0,
            chunks_added=0,
            chunks_removed=0,
            time_taken=time.time() - start_time,
            success=success,
            error=error,
            bm25_resynced=False,
            bm25_resync_count=0,
        )

    def _restore_repo_profile(self, project_path: str) -> None:
        """Restore the cached repo profile for adaptive chunk sizing.

        If the stored snapshot contains a ``repo_profile`` dict and the current chunking
        config uses ``sizing_mode == "adaptive"``, reconstruct the ``RepoProfile`` object
        and inject it into the parallel chunker so incremental updates use the same size
        calibration as the original full index.  No-ops silently when the profile is
        absent or adaptive sizing is disabled.
        """
        from chunking.repo_profiler import RepoProfile

        _incr_config = get_search_config()
        if _incr_config.chunking.sizing_mode != "adaptive":
            return
        _cached_meta = self.snapshot_manager.load_metadata(project_path)
        if not isinstance(_cached_meta, dict) or "repo_profile" not in _cached_meta:
            return
        _rp = _cached_meta["repo_profile"]
        _cached_profile = RepoProfile(
            function_count=_rp.get("function_count", 0),
            p25_chars=_rp.get("p25_chars", 0),
            p50_chars=_rp.get("p50_chars", 0),
            p75_chars=_rp.get("p75_chars", 0),
            p90_chars=_rp.get("p90_chars", 0),
            mean_chars=_rp.get("mean_chars", 0),
            max_complexity=_rp.get("max_complexity", 0),
        )
        self._parallel_chunker.chunker.tree_sitter_chunker.repo_profile = (
            _cached_profile
        )
        logger.info(
            f"[REPO_PROFILE] Loaded cached profile for incremental update: "
            f"P75={_cached_profile.p75_chars} chars, "
            f"max_cc={_cached_profile.max_complexity}"
        )

    def _consistency_target(self) -> Any:
        """Resolve the object that owns metadata_store + chunk_ids.

        self.indexer is a HybridSearcher in production (see
        mcp_server/tools/index_handlers.py's "indexer: HybridSearcher or
        CodeIndexManager" docstring) but a bare CodeIndexManager under most
        tests; only CodeIndexManager defines validate_index_consistency, so
        calling it unconditionally is dead code on the real path. Reuses the
        dense_index accessor idiom already used for the same purpose in
        index_write_stage.py's inject_call_edges.
        """
        if hasattr(self.indexer, "validate_index_consistency"):
            return self.indexer
        return getattr(self.indexer, "dense_index", None)

    @staticmethod
    def _is_sole_orphan_surplus_issue(issues: list[str]) -> bool:
        """True iff *issues* is exactly check 4's metadata-surplus message.

        Checks 1-3 (FAISS/chunk_ids size, missing metadata, invalid
        index_id) each append their own, independently-worded issue when
        triggered. Check 4 only appends the "orphaned row(s)" surplus form
        when ``metadata_size > chunk_ids_size``. So a single issue matching
        that exact form proves checks 1-3 are clean by construction — the
        FAISS/chunk_ids side of the index is provably intact, which is the
        only condition under which pruning surplus metadata rows is safe.
        Full-index only: a full index makes metadata == chunk_ids by
        construction, so any surplus here is provably stale debris rather
        than a real signal (unlike the incremental path, where recovery
        already owns this case).
        """
        return (
            len(issues) == 1
            and issues[0].startswith("Metadata database size (")
            and "orphaned row(s)" in issues[0]
        )

    def _prune_orphaned_metadata_and_revalidate(
        self, consistency_target: Any
    ) -> tuple[bool, list[str]]:
        """Delete surplus metadata rows left by a stale ``.deleting`` sibling
        surviving a prior clear, then re-run consistency validation.

        Only called when :meth:`_is_sole_orphan_surplus_issue` has already
        confirmed checks 1-3 passed — see that method's docstring for why
        that guard makes pruning safe here.
        """
        orphaned_keys = consistency_target.find_orphaned_metadata_keys()
        pruned = consistency_target.metadata_store.delete_batch(orphaned_keys)
        consistency_target.metadata_store.commit()
        logger.warning(
            f"[FULL_INDEX] Pruned {pruned} orphaned metadata row(s) left by a "
            f"stale prior generation, e.g. {orphaned_keys[:3]}"
        )
        return consistency_target.validate_index_consistency()

    _RECOVERY_MARKER_NAME = "index_recovery_failed.marker"

    def _index_storage_dir(self) -> Path | None:
        """Resolve the index storage directory for ``self.indexer``.

        Reused by ``_recovery_marker_path`` (recovery-marker file location)
        and by ``incremental_index`` (inter-process write lock, see
        ``search/index_write_lock.py``). Reuses ``_consistency_target`` to
        resolve to a CodeIndexManager regardless of whether ``self.indexer``
        is a HybridSearcher (production) or a bare CodeIndexManager (most
        tests).

        Returns:
            The storage directory, or ``None`` when no target resolved or
            it's an unconfigured test double (e.g. a bare ``Mock()`` with no
            ``storage_dir`` set) — either way there is no real directory to
            write a marker into or lock.
        """
        target = self._consistency_target()
        storage_dir = getattr(target, "storage_dir", None)
        if not isinstance(storage_dir, (str, os.PathLike)):
            return None
        return Path(storage_dir)

    def _recovery_marker_path(self) -> Path | None:
        """Resolve the recovery-marker path in the index storage directory.

        IncrementalIndexer is constructed fresh per MCP request
        (search_handlers.py, index_handlers.py), so a retry counter kept on
        ``self`` resets every call and can never bound anything — a marker
        file on disk is what actually survives across the request boundary
        that previously produced 62 consecutive recovery attempts.
        """
        storage_dir = self._index_storage_dir()
        if storage_dir is None:
            return None
        return storage_dir / self._RECOVERY_MARKER_NAME

    def _attempt_recovery(
        self,
        original_error: str,
        project_path: str,
        project_name: str,
        start_time: float,
    ) -> IncrementalIndexResult:
        """Attempt recovery via full re-index after failure.

        Bounded by a marker file (see ``_recovery_marker_path``): if a prior
        recovery attempt already failed, this returns an error immediately
        instead of retrying clear_index()/full-index again, since the
        underlying cause (e.g. a held file handle) will not have changed on
        its own.

        Args:
            original_error: Description of the original failure
            project_path: Path to the project
            project_name: Name of the project
            start_time: Start time for duration calculation

        Returns:
            IncrementalIndexResult from recovery attempt or error result
        """
        marker_path = self._recovery_marker_path()
        if marker_path is not None and marker_path.exists():
            error = (
                f"Recovery already failed previously ({marker_path.name} "
                "present) and was not retried automatically. Call "
                "cleanup_resources to release any held file handles, then "
                "run a force reindex (index_directory with incremental=False); "
                "a successful full index removes the marker."
            )
            logger.error(error)
            return self._zero_result(start_time, success=False, error=error)

        logger.warning(f"Attempting recovery via full re-index: {original_error}")
        try:
            self.indexer.clear_index()
            result = self._full_index(project_path, project_name, start_time)
        except Exception as recovery_error:  # noqa: BLE001 - api-boundary: recovery failure converted to structured error result
            # A locked index file is a known, user-actionable condition: one
            # log line, no traceback, and the lock message is the whole error.
            is_lock_error = isinstance(recovery_error, IndexFilesInUseError)
            if is_lock_error:
                logger.error(f"Recovery stopped: {recovery_error}")
                self._drop_snapshot_if_index_changed(recovery_error, project_path)
            else:
                logger.error(f"Recovery failed: {recovery_error}")
                logger.error(traceback.format_exc())
            if marker_path is not None:
                try:
                    marker_path.parent.mkdir(parents=True, exist_ok=True)
                    marker_path.write_text(
                        f"Original: {original_error}\nRecovery: {recovery_error}\n"
                        f"Timestamp: {time.time()}\n",
                        encoding="utf-8",
                    )
                except OSError as marker_error:  # noqa: BLE001 - best-effort: marker write failure must not mask the real error below
                    logger.warning(f"Could not write recovery marker: {marker_error}")
            return self._zero_result(
                start_time,
                success=False,
                error=(
                    str(recovery_error)
                    if is_lock_error
                    else (
                        f"Original: {original_error}, Recovery: {recovery_error}. "
                        "Call cleanup_resources to release held file handles "
                        "before retrying."
                    )
                ),
            )
        else:
            self._clear_recovery_marker()
            return result

    def _clear_recovery_marker(self) -> None:
        """Delete the recovery marker so automatic recovery can run again.

        The marker blocks recovery while a held file would only fail it again.
        Recovery is skipped while the marker exists, so a successful recovery
        can never be what removes it; a successful full index is the signal
        that the hold is gone. Best effort: a marker that cannot be deleted
        must not fail an index that succeeded.
        """
        marker_path = self._recovery_marker_path()
        if marker_path is None or not marker_path.exists():
            return
        try:
            marker_path.unlink()
        except OSError as marker_error:  # noqa: BLE001 - best-effort: stale marker cleanup, not fatal to a successful index
            logger.warning(f"Could not clear stale recovery marker: {marker_error}")

    def _drop_snapshot_if_index_changed(
        self, error: IndexFilesInUseError, project_path: str
    ) -> None:
        """Delete the Merkle snapshot when a locked-file failure left a partial clear.

        If part of the index is already deleted but the old snapshot stays, the
        next normal run diffs against it, finds "no changes" and reports success
        on an empty index. Best effort: the lock error is the real failure.
        """
        if not error.index_changed:
            return
        with contextlib.suppress(Exception):  # noqa: BLE001 - best-effort: never mask the lock error being reported
            self.snapshot_manager.delete_snapshot(project_path)

    def _full_index(
        self, project_path: str, project_name: str, start_time: float
    ) -> IncrementalIndexResult:
        """Perform full indexing of a project.

        Args:
            project_path: Path to project
            project_name: Project name
            start_time: Start time for timing

        Returns:
            IncrementalIndexResult
        """
        try:
            # === MANDATORY: Release resources before full reindex ===
            self.embedder, self.indexer = (
                self._resource_refresher.refresh_before_full_index(
                    project_path, self.embedder, self.indexer
                )
            )
            # Rebind write pipeline to freshly acquired embedder/indexer so the
            # stage never runs against the released (stale) objects.
            self._build_write_pipeline()
            # Defense in depth: Load filters from snapshot before deleting it
            # This handles cases where filters weren't passed during IncrementalIndexer creation
            if self.include_dirs is None or self.exclude_dirs is None:
                old_snapshot = self.snapshot_manager.load_snapshot(project_path)
                if old_snapshot and old_snapshot.directory_filter:
                    if (
                        self.include_dirs is None
                        and old_snapshot.directory_filter.include_dirs
                    ):
                        self.include_dirs = old_snapshot.directory_filter.include_dirs
                        logger.info(
                            f"[FULL_INDEX] Recovered include_dirs from snapshot: {self.include_dirs}"
                        )
                        # include_exclusive only means something alongside
                        # include_dirs, so recover it under the same condition.
                        if old_snapshot.path_filter:
                            self.include_exclusive = (
                                old_snapshot.path_filter.include_exclusive
                            )
                            logger.info(
                                f"[FULL_INDEX] Recovered include_exclusive from snapshot: {self.include_exclusive}"
                            )
                    if (
                        self.exclude_dirs is None
                        and old_snapshot.directory_filter.exclude_dirs
                    ):
                        self.exclude_dirs = old_snapshot.directory_filter.exclude_dirs
                        logger.info(
                            f"[FULL_INDEX] Recovered exclude_dirs from snapshot: {self.exclude_dirs}"
                        )

            # Build DAG for all files. Done BEFORE deleting the old snapshot /
            # clearing the existing index (below) so a bad filter set (e.g. an
            # include_dirs typo that matches nothing) can be caught and
            # reported without first destroying a good, existing index.
            dag = MerkleDAG(
                project_path,
                self.include_dirs,
                self.exclude_dirs,
                supported_extensions=self.supported_extensions,
                include_exclusive=self.include_exclusive,
            )
            dag.build()
            all_files = dag.get_all_files()
            # Reuse the DAG's own PathFilter (already carrying per-pattern
            # hit-count diagnostics from the walk that just produced
            # all_files) for the extension-only re-check below.
            self._path_filter = dag.path_filter

            # Filter supported files
            supported_files = self._get_supported_files(project_path, all_files)
            logger.info(
                f"Found {len(supported_files)} supported files out of {len(all_files)} total files"
            )
            self._report_duplicate_content(dag, supported_files)
            self._report_extension_skip_histogram(all_files, supported_files)

            self._warn_unmatched_patterns(self._path_filter, "FULL_INDEX")
            if self._path_filter.all_includes_unmatched():
                error = (
                    f"All include_dirs patterns matched 0 files: {self.include_dirs}. "
                    "Aborting before touching the existing index/snapshot — nothing "
                    "would be indexed. Check for typos or absent directories."
                )
                logger.error(f"[FULL_INDEX] {error}")
                return self._zero_result(start_time, success=False, error=error)

            # Backstop for the residual failure mode Part 1's additive-by-default
            # classification can't catch: a *narrowing* include pattern (or the
            # include_exclusive escape hatch, which forces every pattern back to
            # narrowing) that happens to resolve entirely inside a dependency
            # tree, silently wiping first-party source the same way the
            # original incident did. Checked here — before delete_snapshot/
            # clear_index below — so a bad filter is caught without first
            # destroying a good, existing index.
            if self._path_filter.only_dependency_paths_matched(supported_files):
                segments = self._path_filter.dependency_segments(supported_files)
                error = (
                    f"Every matched file lies inside a dependency tree "
                    f"{segments} — include_dirs={self.include_dirs} narrowed "
                    "the whole project down to library code only, with no "
                    "first-party source surviving."
                )
                if self.include_exclusive:
                    logger.warning(
                        f"[FULL_INDEX] {error} include_exclusive=True was passed "
                        "deliberately, so proceeding — this index will contain "
                        "dependency code only."
                    )
                else:
                    error += (
                        " Aborting before touching the existing index/snapshot. "
                        "If a dependency-only index is intentional, pass "
                        "include_exclusive=True to acknowledge and proceed."
                    )
                    logger.error(f"[FULL_INDEX] {error}")
                    return self._zero_result(start_time, success=False, error=error)

            # Clear existing index. This runs BEFORE the snapshot delete below:
            # a locked metadata.db makes clear_index() raise as a no-op
            # (IndexFilesInUseError), and the old index must then keep its
            # Merkle snapshot so the next incremental run still works.
            self.indexer.clear_index()

            # Delete old Merkle snapshot for current model only (preserves other models).
            # The index is already empty here. If this delete fails and the
            # snapshot stays, the next normal run would diff against it, find
            # "no changes" and report success on an empty index. So a lock on
            # the snapshot is reported as an incomplete index (force reindex).
            logger.info(
                f"[FULL_INDEX] Deleting old snapshot for current model: {project_name}"
            )
            with files_in_use_guard(
                self.snapshot_manager.get_snapshot_path(project_path),
                index_changed=True,
            ):
                self.snapshot_manager.delete_snapshot(project_path)
            logger.info("[FULL_INDEX] Deleted old snapshot for current model")

            # ========== Repository Profiling (Adaptive Sizing) ==========
            repo_profile = None
            _profile_config = get_search_config()
            if _profile_config.chunking.sizing_mode == "adaptive" and supported_files:
                from chunking.repo_profiler import profile_repository

                repo_profile = profile_repository(project_path, supported_files)
                if repo_profile:
                    logger.info(
                        f"[REPO_PROFILE] {repo_profile.function_count} functions analyzed: "
                        f"P75={repo_profile.p75_chars} chars, "
                        f"P90={repo_profile.p90_chars} chars, "
                        f"max_cc={repo_profile.max_complexity}"
                    )
                else:
                    logger.info(
                        "[REPO_PROFILE] Too few functions for profiling, using static defaults"
                    )
                self._parallel_chunker.chunker.tree_sitter_chunker.repo_profile = (
                    repo_profile
                )
            self.repo_profile = repo_profile
            # ========== END Repository Profiling ==========

            # ========== Auto-Tuning Probe: Pass 1 (ADR-0014) ==========
            # Writes <project_storage_dir>/search_overrides.json BEFORE the
            # get_search_config() call below, so this very run already sees
            # the merged overrides. Wired only here in _full_index —
            # incremental reindexes never re-probe, and an existing overrides
            # file keeps applying untouched. Storage dir comes from the
            # config layer's active-project seam (set by the MCP handlers);
            # when unset (CLI/tests), the probe is skipped entirely.
            probe_summary = None
            probe_storage = get_active_project_storage_dir()
            if probe_storage:
                try:
                    from .index_probe import probe_pre_chunking

                    probe_summary = probe_pre_chunking(
                        probe_storage,
                        supported_files,
                        repo_profile,
                        embedding_model=getattr(self.embedder, "model_name", None),
                    )
                except Exception as e:  # noqa: BLE001 - probe isolation: tuning must never break indexing
                    logger.warning(f"[INDEX_PROBE] Pass 1 failed: {e}")
            # ========== END Auto-Tuning Probe ==========

            # Collect all chunks first, then embed in a single pass for efficiency
            # Use parallel chunking for improved performance
            logger.info(
                f"Chunking files (parallel={'enabled' if self.enable_parallel_chunking else 'disabled'}, workers={self.max_chunking_workers})"
            )
            all_chunks = self._chunk_files_parallel(project_path, supported_files)

            # Zero-chunk files are now named directly by ParallelChunker's own
            # summary log (collected live during chunking, not reconciled here
            # afterwards by fragile file_path string-equality) — see
            # ParallelChunker._log_chunking_summary.
            logger.info(f"Total chunks collected: {len(all_chunks)}")

            # Stage 1: file-level module summaries (config-gated inside the stage)
            self._summary_stage.generate_and_extend(
                all_chunks,
                log_prefix="[FILE_SUMMARIES]",
                appended_noun="module summaries",
            )

            # Stage 2: embed, index, call-edge injection, snapshot, BM25, GPU
            result = self._index_write_stage.run(
                all_chunks,
                project_name,
                dag,
                all_files,
                supported_files,
                start_time,
                self.repo_profile,
                project_path=project_path,
            )
            result.probe_summary = probe_summary

            _consistency_target = self._consistency_target()
            if _consistency_target is not None:
                is_valid, issues = _consistency_target.validate_index_consistency()
                if not is_valid and self._is_sole_orphan_surplus_issue(issues):
                    is_valid, issues = self._prune_orphaned_metadata_and_revalidate(
                        _consistency_target
                    )
                if not is_valid:
                    logger.error(
                        f"[FULL_INDEX] Index inconsistent after full index: {issues}"
                    )
                    result.success = False
                    result.error = (
                        f"Index inconsistent after full index "
                        f"({len(issues)} issues): {issues}"
                    )
            if result.success:
                self._clear_recovery_marker()
            return result

        except IndexFilesInUseError as e:
            # Known, user-actionable condition (the message says what holds the
            # file and what to do): log it once, without a traceback.
            logger.error(f"Full indexing stopped: {e}")
            self._drop_snapshot_if_index_changed(e, project_path)
            with contextlib.suppress(Exception):  # noqa: BLE001 - best-effort cache invalidation, never mask the original failure
                self._resource_refresher.invalidate_searcher_cache()
            return self._zero_result(start_time, success=False, error=str(e))

        except Exception as e:
            logger.error(f"Full indexing failed: {e}", exc_info=True)
            # (#reindex-log-audit-2026-07-30) The searcher acquired above (see
            # the resource refresher's refresh_before_full_index) was built
            # with load_existing=False, so if this failure happened after
            # construction but before clear_hybrid_indices()/rebuild
            # completed, state.searcher is an empty write-only instance.
            # Invalidate it — the compensating inverse of
            # refresh_before_full_index — so the next call rebuilds from
            # disk instead of returning an empty cached searcher.
            with contextlib.suppress(Exception):  # noqa: BLE001 - best-effort cache invalidation, never mask the original failure
                self._resource_refresher.invalidate_searcher_cache()
            return self._zero_result(start_time, success=False, error=str(e))

    def _get_total_chunks(self) -> int:
        """Get total number of chunks currently in the index.

        Returns:
            Total chunk count from index stats or size
        """
        if hasattr(self.indexer, "get_stats"):
            stats = self.indexer.get_stats()
            return stats.get("total_chunks", 0)
        elif hasattr(self.indexer, "get_index_size"):
            return self.indexer.get_index_size()
        return 0

    def _get_supported_files(
        self, project_path: str, all_files: list[str]
    ) -> list[str]:
        """Filter files to only those supported for indexing.

        Args:
            project_path: Root project directory
            all_files: List of all file paths

        Returns:
            List of supported file paths
        """
        return [f for f in all_files if self._is_supported_file(project_path, f)]

    @staticmethod
    def _warn_unmatched_patterns(path_filter: PathFilter, log_prefix: str) -> None:
        """Log each include/exclude pattern that matched 0 files/dirs.

        A pattern that matched nothing is the exact silent-failure class
        this whole filtering system exists to catch (e.g. a typo'd or
        absent package name under site-packages) — surface it loudly
        instead of quietly indexing whatever ancestor files happened to
        survive. Shared by the full-index tree walk and the incremental
        per-change filter, which previously duplicated this loop.
        """
        for unmatched in path_filter.unmatched_patterns():
            logger.warning(
                f"[{log_prefix}] Directory filter pattern matched 0 files/dirs: {unmatched!r}"
            )

    def _report_duplicate_content(
        self, dag: MerkleDAG, supported_files: list[str]
    ) -> None:
        """Log byte-identical supported-file groups — report only, no skip.

        Reuses the content hash MerkleDAG.build_node already computed via
        hash_file() for every supported-extension file — zero additional
        I/O. Only supported_files are considered: non-code files hash by
        `name:size:mtime` (merkle_dag.py's fast-path sentinel for files
        outside supported_extensions), which is not a content hash and
        would produce meaningless "duplicate" groups.

        Reporting only, on purpose — actual dedup-skip is deferred until
        this report is read after B1 (vendoring ignore-defaults) lands, and
        chunk aliasing is out of scope: chunk_ids embed relative_path, and
        graph_storage.remove_file_nodes prunes by path prefix, so an alias
        would orphan every alias when the canonical file is deleted.

        Args:
            dag: The just-built MerkleDAG for this project (nodes carry the
                content hash and size computed during dag.build()).
            supported_files: Paths already filtered to supported extensions.
        """
        groups: dict[str, list[str]] = {}
        for path in supported_files:
            node = dag.nodes.get(path)
            if node is None or not node.is_file:
                continue
            groups.setdefault(node.hash, []).append(path)

        sized_groups: list[tuple[int, int, list[str]]] = []
        for paths in groups.values():
            if len(paths) < 2:
                continue
            node = dag.nodes[paths[0]]
            if node.size < _DUP_CONTENT_MIN_BYTES:
                continue
            group_wasted = node.size * (len(paths) - 1)
            sized_groups.append((group_wasted, node.size, paths))

        if not sized_groups:
            return

        sized_groups.sort(key=lambda g: g[0], reverse=True)
        total_wasted = sum(wasted for wasted, _, _ in sized_groups)
        logger.info(
            f"[DUP_CONTENT] {len(sized_groups)} duplicate-content group(s), "
            f"{total_wasted:,} redundant bytes "
            f"(>={_DUP_CONTENT_MIN_BYTES}B floor)"
        )
        for group_wasted, size, paths in sized_groups[:5]:
            logger.info(
                f"[DUP_CONTENT]   {len(paths)} copies x {size:,}B "
                f"({group_wasted:,}B wasted): {paths[0]} + {len(paths) - 1} more "
                f"({', '.join(paths[1:4])}{', ...' if len(paths) > 4 else ''})"
            )

    def _report_extension_skip_histogram(
        self, all_files: list[str], supported_files: list[str]
    ) -> None:
        """Log a per-extension histogram of files found but not indexed.

        Workstream C3: this is the single log line that would have made the
        `.cu`/`.cuh` registration gap (Workstream A3) self-evident without
        manual investigation — "found but unsupported" was previously
        inferrable only by diffing `Found N supported files out of M total`
        against a manual file listing.

        Reuses index_probe.language_histogram's exact lowercased-suffix
        bucketing shape rather than a new helper. Unlike that helper (which
        silently drops extensionless files — a `.py` vs. no-extension
        distinction that doesn't matter for its use), extensionless files
        are counted here explicitly, since silently folding them out would
        make the skip total not add up to `len(all_files) - len(supported_files)`.

        Args:
            all_files: Every file the DAG walk found, relative to project root.
            supported_files: The subset of all_files that passed
                _is_supported_file — already computed by the caller.
        """
        from .index_probe import language_histogram

        skipped = list(set(all_files) - set(supported_files))
        if not skipped:
            return

        extensionless = sum(1 for f in skipped if not Path(f).suffix)
        histogram = language_histogram(skipped)
        logger.info(
            f"[SKIP_HISTOGRAM] {len(skipped)} file(s) found but not indexed "
            f"(unsupported extension), {extensionless} extensionless"
        )
        top = sorted(histogram.items(), key=lambda kv: kv[1], reverse=True)[:15]
        for ext, count in top:
            logger.info(f"[SKIP_HISTOGRAM]   {ext}: {count}")

    def _build_snapshot_metadata(
        self,
        project_name: str,
        all_files: list,
        supported_files: list,
        total_chunks: int,
        is_full: bool = False,
        repo_profile: RepoProfile | None = None,
        **changes,
    ) -> dict[str, Any]:
        """Build metadata dictionary for snapshot storage.

        Args:
            project_name: Name of the project
            all_files: List of all files in project
            supported_files: List of supported files
            total_chunks: Total number of indexed chunks
            is_full: Whether this is a full index (vs incremental)
            repo_profile: Optional RepoProfile for adaptive sizing (cached for incremental reuse)
            **changes: Optional file change counts (files_added, files_removed, files_modified, etc.)

        Returns:
            Metadata dictionary for snapshot
        """
        metadata: dict[str, Any] = {
            "project_name": project_name,
            "incremental_update": not is_full,
            "total_files": len(all_files),
            "supported_files": len(supported_files),
            "chunks_indexed": total_chunks,
        }

        # Add change statistics if provided
        metadata.update(changes)

        # Set defaults for missing change counts
        metadata.setdefault("files_added", 0)
        metadata.setdefault("files_removed", 0)
        metadata.setdefault("files_modified", 0)

        # Cache repo profile for incremental indexing reuse
        if repo_profile is not None:
            metadata["repo_profile"] = {
                "function_count": repo_profile.function_count,
                "p25_chars": repo_profile.p25_chars,
                "p50_chars": repo_profile.p50_chars,
                "p75_chars": repo_profile.p75_chars,
                "p90_chars": repo_profile.p90_chars,
                "mean_chars": repo_profile.mean_chars,
                "max_complexity": repo_profile.max_complexity,
            }

        return metadata

    def _remove_old_chunks(self, changes: FileChanges, project_name: str) -> int:
        """Remove chunks for deleted and modified files.

        Args:
            changes: File changes
            project_name: Project name

        Returns:
            Number of chunks removed
        """
        files_to_remove = self.change_detector.get_files_to_remove(changes)

        chunks_removed = 0
        if files_to_remove:
            chunks_removed = self.indexer.remove_files(
                set(files_to_remove), project_name
            )
            logger.info(
                f"Removed {chunks_removed} chunks from {len(files_to_remove)} files"
            )

        # Prune stale call-graph nodes for all removed/modified files.
        # The call graph and the metadata store are maintained independently; without
        # this step, old node IDs (which embed line ranges) survive incremental
        # reindex and cause "Chunk not found" errors in find_connections.
        # The graph is persisted later by save_indices() — no explicit save needed here.
        from graph.graph_storage import CodeGraphStorage

        graph_storage = getattr(self.indexer, "graph_storage", None)
        if isinstance(graph_storage, CodeGraphStorage) and files_to_remove:
            graph_nodes_removed = 0
            for fp in files_to_remove:
                graph_nodes_removed += graph_storage.remove_file_nodes(fp)
            if graph_nodes_removed:
                logger.info(
                    f"[GRAPH_PRUNE] Pruned {graph_nodes_removed} stale graph nodes "
                    f"across {len(files_to_remove)} files"
                )

            # Workstream D: phantom placeholder nodes (unresolved call/symbol
            # targets) have no path: prefix, so remove_file_nodes above never
            # reaches them. Run right after it in the same pass — incident
            # edges from the just-deleted files are already gone, so a
            # phantom whose only referents were deleted drops to degree 0
            # here and is pruned instead of accumulating indefinitely.
            orphans_removed = graph_storage.prune_orphan_symbol_nodes()
            if orphans_removed:
                logger.info(
                    f"[GRAPH_PRUNE] Pruned {orphans_removed} orphan symbol node(s)"
                )

        return chunks_removed

    @timed("index.incremental")
    def _add_new_chunks(
        self, changes: FileChanges, project_path: str, project_name: str
    ) -> int:
        """Add chunks for new and modified files.

        Args:
            changes: File changes
            project_path: Project root path
            project_name: Project name

        Returns:
            Number of chunks added
        """
        files_to_index = self.change_detector.get_files_to_reindex(changes)

        # Filter supported files through the same include/exclude/default
        # precedence resolver used by the tree walk (reused via
        # self._path_filter — set from the DAG in incremental_index/
        # _full_index; lazily built here if unset, e.g. direct calls).
        path_filter = self._get_path_filter(project_path)
        supported_files = self._get_supported_files(project_path, files_to_index)
        self._warn_unmatched_patterns(path_filter, "INCREMENTAL")

        # Collect all chunks first, then embed in a single pass
        # Use parallel chunking for improved performance
        logger.info(
            f"[INCREMENTAL] Chunking {len(supported_files)} files (parallel={'enabled' if self.enable_parallel_chunking else 'disabled'})"
        )
        chunks_to_embed = self._chunk_files_parallel(project_path, supported_files)

        # File-level module summaries — shared with the full-index path via
        # SummaryStage.generate_and_extend (config-gated inside the stage).
        self._summary_stage.generate_and_extend(
            chunks_to_embed,
            log_prefix="[INCREMENTAL]",
            appended_noun="module summary chunks",
        )

        all_embedding_results = []
        if chunks_to_embed:
            # Let embed failures propagate — the caller's except routes to
            # _attempt_recovery, preventing a silent snapshot advance over
            # chunks that were removed but never re-embedded (#1).
            # PassKind.INCREMENTAL: this run's live_keys only covers the
            # handful of chunks that changed, never the whole project — see
            # ChunkEmbeddingCache._evict for why a full-pass cap here would
            # wrongly collapse a cache built by prior full indexes.
            all_embedding_results = self._index_write_stage.embed_and_attach_metadata(
                chunks_to_embed,
                project_name,
                pass_kind=PassKind.INCREMENTAL,
            )

        # Add all embeddings to index at once, through the shared write seam.
        # Guarded here rather than inside add_to_index: an incremental pass
        # with only removals legitimately adds nothing, so the empty-input
        # warning would be noise on this path.
        if not all_embedding_results:
            return 0
        logger.info(f"[INCREMENTAL] Indexer type: {type(self.indexer).__name__}")
        # add_to_index drops repeated chunk ids, so count what it wrote.
        return self._index_write_stage.add_to_index(
            all_embedding_results, log_prefix="[INCREMENTAL] "
        )

    def _clear_gpu_cache(self, log_prefix: str = "INCREMENTAL") -> None:
        """Clear GPU cache to free intermediate tensors from embedding batches.

        Args:
            log_prefix: Prefix for log messages (e.g., "INCREMENTAL" or "FULL_INDEX")
        """
        try:
            import torch

            gc.collect()  # Free Python wrapper objects first
            if torch.cuda.is_available():
                torch.cuda.empty_cache()  # Then release CUDA cache
                logger.info(f"[{log_prefix}] GPU cache cleared after indexing")
        except ImportError:
            pass

    def get_indexing_stats(self, project_path: str) -> dict | None:
        """Get indexing statistics for a project.

        Args:
            project_path: Path to project

        Returns:
            Dictionary with statistics or None
        """
        metadata = self.snapshot_manager.load_metadata(project_path)
        if not metadata:
            return None

        # Add current index stats
        metadata["current_chunks"] = self.indexer.get_index_size()
        metadata["snapshot_age"] = self.snapshot_manager.get_snapshot_age(project_path)

        return metadata

    def needs_reindex(self, project_path: str, max_age_minutes: float = 5) -> bool:
        """Check if a project needs reindexing: no snapshot, or the tree changed.

        Content-only, like ``mcp_server.tools.search_handlers._is_index_stale``:
        snapshot age is not consulted (an old snapshot of an unchanged tree is
        current).

        Args:
            project_path: Path to project
            max_age_minutes: Ignored; kept for API compatibility.

        Returns:
            True if reindex is needed
        """
        del max_age_minutes  # content-only verdict; see docstring
        if not self.snapshot_manager.has_snapshot(project_path):
            return True
        return self.change_detector.quick_check(project_path)

    def auto_reindex_if_needed(
        self,
        project_path: str,
        project_name: str | None = None,
        max_age_minutes: float = 5,
    ) -> IncrementalIndexResult:
        """Reindex *project_path* incrementally; a no-op when nothing changed.

        Runs no separate staleness pre-check: ``incremental_index`` detects
        changes itself, under the project's write lock, and returns a zero
        result for an unchanged tree. Its callers (the ``search_code``
        auto-reindex job) already ran ``_is_index_stale``, so a check here
        only walked and hashed the tree a second time; the walk under the
        lock still runs, so a racing writer's reindex still makes this call
        a cheap no-op.

        Args:
            project_path: Path to project
            project_name: Optional project name
            max_age_minutes: Ignored; kept for API compatibility.

        Returns:
            IncrementalIndexResult with statistics
        """
        del max_age_minutes  # content-only; see needs_reindex
        logger.info(f"Auto-reindexing {project_path} (checking for changes)")
        # NOTE: previously this tore down state.embedders / ModelPoolManager /
        # self.embedder ("prevent OOM in multi-model mode") before reindexing.
        # The multi-model regime has been removed — state.embedders is a
        # single-entry pool by construction (mcp_server/model_pool_manager.py),
        # so that teardown only ever destroyed and reloaded the one active
        # model. Worse, it raced concurrent searches: a search mid-flight
        # (embed_query / reranker inference) could hit the torn-down embedder
        # and raise "cleaned up" or fall back to degraded scoring. Reindex now
        # reuses the live self.embedder; no teardown, no race.
        return self.incremental_index(project_path, project_name)
