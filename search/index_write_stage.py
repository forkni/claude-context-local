"""Pipeline stage: embed chunks, write index, save snapshot, sync BM25, clear GPU."""

from __future__ import annotations

import logging
import time
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from chunking.language_registry import td_network_indexing_enabled
from chunking.python_ast_chunker import CodeChunk
from embeddings.chunk_cache import ChunkEmbeddingCache, PassKind, resolve_chunk_cache
from merkle.merkle_dag import MerkleDAG
from merkle.snapshot_manager import SnapshotManager
from utils.console import phase_spinner

from .call_edge_injection import InjectionStats, inject_call_edges
from .config import get_search_config


if TYPE_CHECKING:
    from chunking.repo_profiler import RepoProfile
    from embeddings.embedder import EmbeddingResult
    from search.graph_integration import GraphIntegration
    from search.metadata import MetadataStore


logger = logging.getLogger(__name__)


@runtime_checkable
class IndexWriteTarget(Protocol):
    """What the index write pass needs from an indexer.

    Two adapters satisfy this structurally: ``CodeIndexManager`` (the plain
    on-disk index) and ``HybridSearcher`` (which forwards each member to its
    own wrapped ``CodeIndexManager`` / ``IndexSynchronizer``). Neither
    subclasses this protocol or imports it — see ``ResourceRefresher``
    (``search/resource_refresh.py``) for the precedent this mirrors.

    ``graph_integration`` and ``metadata_store`` are required members (not
    optional/duck-typed via ``getattr``) because both adapters always
    construct them at ``__init__`` time — ``metadata_store`` is never
    ``None``; ``graph_integration`` may be ``None`` on ``HybridSearcher`` if
    graph storage failed to load, matching its own ``graph_storage``
    property.
    """

    storage_dir: Path

    @property
    def graph_integration(self) -> GraphIntegration | None: ...

    @property
    def metadata_store(self) -> MetadataStore: ...

    def add_embeddings(self, embedding_results: list[EmbeddingResult]) -> None: ...

    def save_indices(self) -> None: ...

    def resync_if_desynced(self, log_prefix: str = ...) -> tuple[bool, int]: ...


@dataclass
class IncrementalIndexResult:
    """Result of an incremental or full index pass."""

    files_added: int
    files_removed: int
    files_modified: int
    chunks_added: int
    chunks_removed: int
    time_taken: float
    success: bool
    error: str | None = None
    bm25_resynced: bool = False
    bm25_resync_count: int = 0
    call_edges_injected: int = 0
    call_edge_resolvers: tuple[str, ...] = ()
    # Pass-1 auto-tuning probe summary (ADR-0014). Attached by _full_index
    # after the write stage returns; always None on incremental passes.
    probe_summary: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary.

        Uses dataclasses.asdict so a new field is never silently omitted here
        (the previous hand-listed version required updating this method too).
        """
        return asdict(self)


class IndexWriteStage:
    """Pipeline stage that embeds chunks, writes the FAISS index, saves the snapshot, syncs BM25, and clears GPU cache."""

    def __init__(
        self,
        embedder: Any,
        indexer: IndexWriteTarget,
        snapshot_manager: SnapshotManager,
        build_metadata_fn: Callable[..., dict[str, Any]],
        clear_gpu_fn: Callable[[str], None],
    ) -> None:
        self._embedder = embedder
        self._indexer = indexer
        self._snapshot_manager = snapshot_manager
        self._build_metadata = build_metadata_fn
        self._clear_gpu = clear_gpu_fn

    def run(
        self,
        all_chunks: list[CodeChunk],
        project_name: str,
        dag: MerkleDAG,
        all_files: list[Any],
        supported_files: list[Any],
        start_time: float,
        repo_profile: RepoProfile | None,
        project_path: str = "",
    ) -> IncrementalIndexResult:
        """Embed, index, snapshot, BM25-sync, and GPU-clear for a full index pass.

        Args:
            all_chunks: Final chunk list after summary injection.
            project_name: Name used to key the snapshot and embedding metadata.
            dag: Merkle DAG built during this index pass.
            all_files: All files discovered by the DAG walker.
            supported_files: Subset of all_files with supported extensions.
            start_time: Epoch timestamp from the start of the full index pass.
            repo_profile: Repository profile computed during adaptive sizing, or None.
            project_path: Absolute path to the project root.  Used to gather
                Python files for pyan3 cross-module call-edge injection.
                Defaults to empty string (injection skipped when absent).

        Returns:
            IncrementalIndexResult describing the outcome of the index pass.
        """
        # Embed all chunks in one batched call
        all_embedding_results = []
        embed_error: str | None = None
        if all_chunks:
            try:
                logger.info(f"Starting embedding for {len(all_chunks)} chunks")
                all_embedding_results = self.embed_and_attach_metadata(
                    all_chunks, project_name, pass_kind=PassKind.FULL
                )
                logger.info(
                    f"Successfully embedded {len(all_embedding_results)} chunks"
                )
            except Exception as e:  # noqa: BLE001 - api-boundary: embedding failure converted to structured error result
                logger.error(f"Embedding failed: {e}")
                logger.error(traceback.format_exc())
                embed_error = str(e)

        if embed_error is not None:
            self._clear_gpu("FULL_INDEX")
            return IncrementalIndexResult(
                files_added=0,
                files_removed=0,
                files_modified=0,
                chunks_added=0,
                chunks_removed=0,
                time_taken=time.time() - start_time,
                success=False,
                error=embed_error,
            )

        # Add all embeddings to index at once
        chunks_added = self.add_to_index(all_embedding_results)

        # Join TD scripted_by/via=file edges onto their script chunks (no-op
        # unless TD network indexing is enabled).
        self.retarget_td_script_edges()

        # Inject cross-module call edges from the resolver pipeline.
        # Must run after add_embeddings (graph populated) and before
        # save_indices (graph persisted).
        injection_stats = InjectionStats()
        if project_path:
            injection_stats = self.inject_call_edges(project_path)

        return self.finalize(
            dag=dag,
            project_name=project_name,
            all_files=all_files,
            supported_files=supported_files,
            total_chunks=chunks_added,
            is_full=True,
            repo_profile=repo_profile,
            start_time=start_time,
            log_prefix="FULL_INDEX",
            files_added=len(supported_files),
            files_removed=0,
            files_modified=0,
            chunks_added=chunks_added,
            chunks_removed=0,
            call_edges_injected=injection_stats.injected,
            call_edge_resolvers=injection_stats.resolvers_run,
        )

    def add_to_index(
        self,
        embedding_results: list[Any],
        *,
        log_prefix: str = "",
    ) -> int:
        """Add embedding results to the index; return the count added.

        Owns the single ``add_embeddings`` write, and the call resolution that
        follows it (:meth:`resolve_call_edges`), for both index passes: the
        full path (:meth:`run`) and the incremental path
        (``IncrementalIndexer._add_new_chunks``). The empty-input warning is
        full-path semantics — an incremental pass with nothing new to add
        guards at the call site instead of calling this with an empty list.

        A result whose ``chunk_id`` repeats an earlier one in the batch is
        dropped with one warning. The metadata store upserts by id, so the
        repeat would leave it one row short of FAISS and fail a full
        reindex's position check; dropping it costs one chunk instead
        (ADR-0087 addendum).

        Args:
            embedding_results: Batched embedding results to add.
            log_prefix: Log-line prefix (e.g. ``"[INCREMENTAL] "``); empty
                for the full-index pass.
        """
        embedding_results = self._drop_duplicate_chunk_ids(
            embedding_results, log_prefix
        )
        if embedding_results:
            logger.info(
                f"{log_prefix}Adding {len(embedding_results)} embeddings to index"
            )
            self._indexer.add_embeddings(embedding_results)
            logger.info(f"{log_prefix}Successfully added embeddings to index")
            self.resolve_call_edges(embedding_results)
        else:
            logger.warning(f"{log_prefix}No embedding results to add to index")
        return len(embedding_results)

    @staticmethod
    def _drop_duplicate_chunk_ids(
        embedding_results: list[Any], log_prefix: str
    ) -> list[Any]:
        """Keep the first result for each ``chunk_id``, warning once on repeats."""
        seen: set[str] = set()
        kept: list[Any] = []
        dropped: list[str] = []
        for result in embedding_results:
            if result.chunk_id in seen:
                dropped.append(result.chunk_id)
            else:
                seen.add(result.chunk_id)
                kept.append(result)
        if not dropped:
            return embedding_results
        logger.warning(
            f"{log_prefix}Dropped {len(dropped)} duplicate chunk id(s) before the "
            f"index write; first: {dropped[:5]}"
        )
        return kept

    def finalize(
        self,
        *,
        dag: MerkleDAG,
        project_name: str,
        all_files: list[Any],
        supported_files: list[Any],
        total_chunks: int,
        is_full: bool,
        repo_profile: RepoProfile | None,
        start_time: float,
        log_prefix: str,
        files_added: int,
        files_removed: int,
        files_modified: int,
        chunks_added: int,
        chunks_removed: int,
        call_edges_injected: int = 0,
        call_edge_resolvers: tuple[str, ...] = (),
        metadata_changes: dict[str, int] | None = None,
    ) -> IncrementalIndexResult:
        """Save snapshot + index, resync BM25, clear GPU, and build the result.

        Shared tail of the full-index path (:meth:`run`) and the incremental
        path (``IncrementalIndexer.incremental_index``) — the part of an
        index pass that always runs once chunks are already embedded/added
        (or removed) and just needs to be persisted. Both passes inject
        before calling this — :meth:`run` unconditionally via
        :meth:`inject_call_edges`, the incremental path opt-in via
        :meth:`inject_call_edges_if_enabled` — and thread the stats through
        ``call_edges_injected``/``call_edge_resolvers``.
        """
        metadata = self._build_metadata(
            project_name=project_name,
            all_files=all_files,
            supported_files=supported_files,
            total_chunks=total_chunks,
            is_full=is_full,
            repo_profile=repo_profile,
            **(metadata_changes or {}),
        )
        self._snapshot_manager.save_snapshot(dag, metadata)

        logger.info(f"[{log_prefix}] Saving index...")
        with phase_spinner("Saving index..."):
            self._indexer.save_indices()
        logger.info(f"[{log_prefix}] Index saved")

        bm25_resynced, bm25_resync_count = self._indexer.resync_if_desynced(log_prefix)

        self._clear_gpu(log_prefix)

        return IncrementalIndexResult(
            files_added=files_added,
            files_removed=files_removed,
            files_modified=files_modified,
            chunks_added=chunks_added,
            chunks_removed=chunks_removed,
            time_taken=time.time() - start_time,
            success=True,
            bm25_resynced=bm25_resynced,
            bm25_resync_count=bm25_resync_count,
            call_edges_injected=call_edges_injected,
            call_edge_resolvers=call_edge_resolvers,
        )

    # ------------------------------------------------------------------
    # Helpers shared with the incremental path
    # ------------------------------------------------------------------

    def embed_and_attach_metadata(
        self,
        chunks: list[CodeChunk],
        project_name: str,
        *,
        pass_kind: PassKind,
    ) -> list[Any]:
        """Batch-embed chunks and attach project_name/content to each result's metadata.

        Shared by the full-index path (via :meth:`run`) and the incremental
        path (``IncrementalIndexer._add_new_chunks``). Raises on embedding
        failure rather than catching it — :meth:`run` wraps this call in its
        own try/except to produce a structured failure result; the
        incremental path deliberately lets the exception propagate so its
        caller's except routes to ``_attempt_recovery`` instead.
        """
        embedding_results = self._embedder.embed_chunks(
            chunks,
            cache=self._resolve_chunk_cache(),
            pass_kind=pass_kind,
        )
        # strict=True: embed_chunks guarantees a 1:1, order-preserved result
        # per input chunk (see embedder.py's un-permute step). A length
        # mismatch here would otherwise silently attach the wrong chunk's
        # source text to a vector's metadata — better to fail loudly than
        # corrupt metadata across an entire index pass.
        for chunk, embedding_result in zip(chunks, embedding_results, strict=True):
            embedding_result.metadata["project_name"] = project_name
            embedding_result.metadata["content"] = chunk.content
        return embedding_results

    def _resolve_chunk_cache(self) -> ChunkEmbeddingCache | None:
        """Resolve this run's persistent chunk-embedding cache, if enabled.

        Resolved lazily here — inside :meth:`run`, never at ``__init__`` —
        for two reasons. First, ``IndexWriteStage`` is rebuilt in
        ``incremental_indexer.py``'s ``_build_write_pipeline`` after the
        resource refresher runs, so a cache captured at construction time
        could outlive that rebind stale; resolving per-run sidesteps that.
        Second, several existing tests construct
        ``IndexWriteStage(indexer=Mock(), ...)``, so eagerly building a
        ``Path`` from ``storage_dir`` at construction time would raise on a
        ``Mock``.

        Thin wrapper over ``embeddings.chunk_cache.resolve_chunk_cache`` —
        shared with the incremental embed site so both resolve a cache the
        same fail-soft way.
        """
        return resolve_chunk_cache(
            self._indexer.storage_dir, self._embedder, self._indexer
        )

    def resolve_call_edges(self, embedding_results: list[Any]) -> None:
        """Resolve the calls of the chunks just written and add the call edges.

        Delegates to ``GraphIntegration.resolve_call_edges``. Runs after
        ``add_embeddings`` (each chunk's node and bare-name call edges exist)
        and before :meth:`inject_call_edges` (the resolver tiers upgrade these
        edges). It is here, not in an ``add_embeddings`` adapter, so that the
        dense-only index gets resolved calls too.
        """
        graph_integration = self._indexer.graph_integration
        if graph_integration is None:
            return
        with phase_spinner("Building graph..."):
            graph_integration.resolve_call_edges(
                (r.chunk_id, r.metadata) for r in embedding_results
            )

    def inject_call_edges(self, project_path: str) -> InjectionStats:
        """Resolve this run's collaborators and run the resolver pipeline.

        Delegates to the module-level function of the same name in
        ``search.call_edge_injection`` (the bare ``inject_call_edges(...)``
        call below resolves to that import, not to this method).

        Runs *after* :meth:`add_embeddings` (graph nodes already populated) and
        *before* :meth:`save_indices` (edges persisted). A no-op (with a
        warning, and an ``InjectionStats.error`` set) if the graph or metadata
        store is unavailable — the resolver pipeline itself lives in
        ``search.call_edge_injection`` and is pure with respect to this class.

        Args:
            project_path: Absolute path to the project root (passed through from
                :meth:`run`).
        """
        # Resolve graph storage.
        graph_integration = self._indexer.graph_integration
        if graph_integration is None:
            logger.warning(
                "[CALL_EDGES] Graph integration not available — skipping edge injection"
            )
            return InjectionStats(error="graph integration not available")
        storage = getattr(graph_integration, "storage", None)
        if storage is None:
            logger.warning(
                "[CALL_EDGES] Graph storage not available — skipping edge injection"
            )
            return InjectionStats(error="graph storage not available")

        # Resolve metadata store (always present per IndexWriteTarget).
        meta_store = self._indexer.metadata_store

        cg_cfg = getattr(get_search_config(), "call_graph", None)
        return inject_call_edges(storage, meta_store, project_path, cg_cfg)

    def retarget_td_script_edges(self) -> int:
        """Join TD ``scripted_by``/``via=file`` edges onto real script chunks.

        Delegates to ``GraphIntegration.retarget_scripted_by_edges`` (ADR-0062
        C6). Runs after :meth:`add_to_index` on both index passes -- the full
        pass (:meth:`run`) and the incremental pass
        (``IncrementalIndexer.incremental_index``, unconditionally, not behind
        ``inject_on_incremental``) -- because the per-chunk ``add_chunk`` write
        lands those edges on a phantom module node and only a storage-wide
        pass after the whole batch can see the script's chunks. Gated on
        ``td_network_indexing_enabled()`` (the single ADR-0062 feature gate)
        so non-TD projects pay nothing.

        Returns:
            Number of edges retargeted; 0 when gated off or no graph.
        """
        if not td_network_indexing_enabled():
            return 0
        graph_integration = self._indexer.graph_integration
        if graph_integration is None:
            return 0
        return graph_integration.retarget_scripted_by_edges()

    def inject_call_edges_if_enabled(self, project_path: str) -> InjectionStats:
        """Run :meth:`inject_call_edges` only when the incremental opt-in is set.

        Owns the ``CallGraphConfig.inject_on_incremental`` gate for the
        incremental path (``IncrementalIndexer.incremental_index``): the
        incremental pass destroys resolver edges for changed/removed files
        via ``remove_file_nodes`` and restores only the always-on AST-level
        edges, so re-injection is available — but opt-in only (default
        ``False``, see ADR-0044) until its per-pass cost is priced in.
        When the gate is off this does zero injection work and returns an
        all-zero ``InjectionStats()``.
        """
        if not get_search_config().call_graph.inject_on_incremental:
            return InjectionStats()
        return self.inject_call_edges(project_path)
