"""Search and query tool handlers for MCP server.

Handlers for code search, similarity finding, and connection analysis.
"""

import asyncio
import copy
import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any

from graph.graph_queries import TraversalBudget
from mcp_server.config_schema import arg
from mcp_server.guidance import add_system_message
from mcp_server.model_pool_manager import get_embedder
from mcp_server.search_factory import (
    build_hybrid_searcher,
    build_incremental_indexer,
    get_index_manager,
    get_searcher,
)
from mcp_server.services import get_config, get_state
from mcp_server.storage_manager import get_project_storage_dir
from mcp_server.tools import responses
from mcp_server.tools.decorators import error_handler, require_indexed_project
from mcp_server.tools.job_registry import Job, get_job_registry
from mcp_server.tools.result_view import _format_search_results
from mcp_server.tools.search_orchestrator import SearchOrchestrator
from mcp_server.utils.config_helpers import temporary_ram_fallback_off
from search.chunk_id import derive_symbol_hint
from search.config import get_search_config
from search.exceptions import DimensionMismatchError
from search.filters import normalize_path_lower
from search.graph_integration import prefer_real_language_nodes
from search.graph_view import GraphView
from search.metadata import MetadataStore
from search.relationship_analyzer import RelationshipAnalyzer, filter_ambiguous_edges
from utils.activity import get_activity


logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------------
# Search Code Helper Functions
# ----------------------------------------------------------------------------


def _is_index_stale(project_path: str, max_age_minutes: float) -> bool:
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


def _check_auto_reindex(project_path: str, max_age_minutes: int) -> tuple[bool, None]:
    """Build full reindex machinery and reindex. Assumes staleness already confirmed.

    Callers reach this only after ``_is_index_stale`` returned True (see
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


def _chunk_id_path_for_hint(chunk_id: str) -> str:
    """Drive-letter-safe file-path prefix of *chunk_id*, for same-file
    preference comparison against a ``path_hint``.

    A naive ``chunk_id.split(":")[0]`` truncates a Windows absolute path at
    its drive-letter colon (``"F:/proj/a.py:10-20:function:foo"`` -> ``"F"``),
    so the same-file preference below never matches on Windows. Falls back to
    that naive split only when ``derive_symbol_hint`` can't parse *chunk_id*
    (e.g. a nameless module chunk) -- narrower than the preference this
    feeds, so the fallback never widens what counts as a match. Mirrors
    ``search.relationship_analyzer._chunk_id_path_for_hint``.
    """
    hint = derive_symbol_hint(chunk_id)
    return hint[0] if hint is not None else chunk_id.split(":")[0]


async def _resolve_symbol_to_chunk_id(
    symbol_name: str,
    searcher: Any,
    path_hint: str | None = None,
) -> tuple[str | None, dict[str, str] | None]:
    """Resolve a symbol name to a chunk_id via a 2-tier cascade.

    Returns ``(chunk_id, resolution_info)`` on success, or ``(None, None)`` when
    the symbol cannot be resolved.  Callers are responsible for returning an
    appropriate error response.

    Tier 1: graph node name index + suffix scan (both ``:name`` and ``.name`` so
            class-qualified names like ``ClassName.method_name`` are handled)
    Tier 2: semantic search with name-preference filter

    Args:
        path_hint: File path recovered alongside symbol_name (e.g. from
            ``derive_symbol_hint`` on an unresolvable chunk_id) — a same-file
            *preference*, not a filter. Without it, a common symbol name (a
            TouchDesigner callback defined in 100+ files, say) can resolve to
            an unrelated file. Mirrors ``RelationshipAnalyzer._resolve_by_symbol``.
    """
    # Tier 1 — graph node name index + suffix scan
    from mcp_server.tools.searcher_view import SearcherView

    gs = SearcherView(searcher).graph_storage
    if gs:
        matches = (
            gs.get_nodes_by_name(symbol_name)
            if hasattr(gs, "get_nodes_by_name")
            else []
        )
        if not matches:
            # Plain ":name" (chunk_id suffix) or class-qualified ".name"
            matches = [
                n
                for n in GraphView(gs).node_ids()
                if n.endswith(f":{symbol_name}") or n.endswith(f".{symbol_name}")
            ]
        if matches:
            # User-facing lookup: keep pseudo-language (TD operator) nodes
            # reachable, but prefer real code when both share the name.
            matches = prefer_real_language_nodes(gs, matches)
            if path_hint:
                hint = normalize_path_lower(path_hint)
                matches = sorted(
                    matches,
                    key=lambda cid: (
                        normalize_path_lower(_chunk_id_path_for_hint(cid)) != hint
                    ),
                )
            return matches[0], {
                "resolved_from": symbol_name,
                "chunk_id": matches[0],
                "resolution_method": "graph_lookup",
            }

    # Tier 2 — semantic search with name-preference filter
    results = await asyncio.to_thread(searcher.search, symbol_name, k=5)
    matching = [
        r
        for r in results
        if (r.metadata if hasattr(r, "metadata") else {}).get("name") == symbol_name
    ]
    candidates = matching or results
    if path_hint and candidates:
        hint = normalize_path_lower(path_hint)
        candidates = sorted(
            candidates,
            key=lambda r: (
                normalize_path_lower(_chunk_id_path_for_hint(r.chunk_id)) != hint
            ),
        )
    if candidates:
        best = candidates[0]
        return best.chunk_id, {
            "resolved_from": symbol_name,
            "chunk_id": best.chunk_id,
            "resolution_method": "semantic_search",
        }

    return None, None


async def _recover_unindexed_chunk_id(
    chunk_id: str,
    searcher: Any,
) -> tuple[str | None, dict[str, str] | None]:
    """Recover a chunk_id that is not a graph node (stale ID or agent-invented
    shorthand like ``file.py:symbol``).

    Derives a ``(path, symbol_name)`` hint from the malformed ID and re-runs
    the symbol resolution cascade with that path as a same-file preference —
    the same recovery ``RelationshipAnalyzer._resolve_target`` performs for
    ``search_code``/``find_connections``. Returns ``(None, None)`` when no
    symbol is derivable (e.g. the ID's last segment is a line range).
    """
    hint = derive_symbol_hint(chunk_id)
    if hint is None:
        return None, None
    path_hint, symbol_name = hint
    return await _resolve_symbol_to_chunk_id(symbol_name, searcher, path_hint=path_hint)


# ----------------------------------------------------------------------------
# Main Search Handlers
# ----------------------------------------------------------------------------


@error_handler("Search")
@require_indexed_project
async def handle_search_code(arguments: dict[str, Any]) -> dict:
    """Search code with natural language query. Delegates to SearchOrchestrator.run()."""
    return await SearchOrchestrator().run(arguments)


@error_handler("Find similar")
@require_indexed_project
async def handle_find_similar_code(arguments: dict[str, Any]) -> dict:
    """Find code chunks similar to a reference chunk."""
    chunk_id = arguments["chunk_id"]
    # Default k from config (search_mode.default_k) — the deployed config
    # raised default_k to 7 as a deliberate recall adjustment, and this
    # handler's old hardcoded fallback (4) silently never picked it up.
    # Explicit per-request k is passed through untouched.
    k = arguments.get("k", get_search_config().search_mode.default_k)
    exclude_same_file = arg(arguments, "find_similar_code.exclude_same_file")

    # Normalize chunk_id path separators
    # Use CodeIndexManager's normalize_chunk_id for proper cross-platform handling
    if chunk_id:
        chunk_id = MetadataStore.normalize_chunk_id(chunk_id)

    # Offload blocking get_searcher + find_similar_to_chunk off the event loop.
    def _run_find_similar() -> list:
        _searcher = get_searcher()
        return _searcher.find_similar_to_chunk(
            chunk_id, k=k, exclude_same_file=exclude_same_file
        )

    results = await asyncio.to_thread(_run_find_similar)

    formatted_results = _format_search_results(results)

    return {
        "reference_chunk": chunk_id,
        "similar_chunks": formatted_results,
    }


# ----------------------------------------------------------------------------
# find_connections: bounded wait, background job and time limit
# (ADR-0008 amendment 2026-12-15)
# ----------------------------------------------------------------------------

#: Seconds a find_connections call waits for its analysis before it returns the
#: busy reply with a job_id. The MCP client gives up at 60 s, so 20 s leaves room
#: for the reply. Covers only the wait; the analysis goes on as a job.
DEFAULT_FIND_CONNECTIONS_WAIT_SECONDS = 20.0
FIND_CONNECTIONS_WAIT_ENV = "MCP_FIND_CONNECTIONS_WAIT_SECONDS"
#: Wall-clock limit of the analysis itself. Past it the job ends with the partial
#: report (``truncated: true``): an abandoned call cannot run for minutes, since a
#: thread cannot be cancelled. 2026-12-15: one call ran 176 s and another 11+ min.
DEFAULT_FIND_CONNECTIONS_HARD_LIMIT_SECONDS = 120.0
FIND_CONNECTIONS_HARD_LIMIT_ENV = "MCP_FIND_CONNECTIONS_HARD_LIMIT_SECONDS"
_FIND_CONNECTIONS_RETRY_SECONDS = 10


def _env_seconds(name: str, default: float, *, allow_zero: bool) -> float:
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


@dataclass
class _FindConnectionsRun:
    """One find_connections analysis in flight (its job and its task)."""

    task: asyncio.Task | None = None
    job_id: str | None = None
    #: Set once ``task`` exists (or the start failed), for identical calls that
    #: arrive while the job is being registered.
    started: asyncio.Event = field(default_factory=asyncio.Event)


#: Request key -> its analysis in flight. Event-loop only; an entry is checked and
#: added with no ``await`` in between, so identical calls share one analysis.
_FIND_CONNECTIONS_RUNS: dict[tuple, _FindConnectionsRun] = {}


async def _run_find_connections_job(
    key: tuple, run: _FindConnectionsRun, job: Job, work: Any
) -> tuple[dict | None, BaseException | None]:
    """Body of the background ``find_connections`` job (*job* is already registered).

    Returns ``(response, error)`` instead of raising, so a failure after the
    calling request stopped waiting still lands on the job and never surfaces as
    an unretrieved task exception.
    """
    registry = get_job_registry()
    try:
        try:
            with get_activity().operation(
                "find_connections", project=key[0] or None, job_id=job.job_id
            ):
                response = await asyncio.to_thread(work)
        except asyncio.CancelledError:
            await asyncio.shield(registry.mark_error(job.job_id, "cancelled"))
            raise
        except Exception as e:  # noqa: BLE001 - background job boundary: recorded on the job, re-raised by a caller still waiting
            logger.error(f"[FIND_CONNECTIONS] {job.job_id} failed: {e}", exc_info=True)
            await registry.mark_error(job.job_id, str(e))
            return None, e
        # A copy: the reply goes through output formatting, the job result is
        # polled later, and neither may see the other's changes.
        await registry.mark_done(job.job_id, copy.deepcopy(response))
        return response, None
    finally:
        if _FIND_CONNECTIONS_RUNS.get(key) is run:
            del _FIND_CONNECTIONS_RUNS[key]


def _find_connections_busy(project: str, job_id: str | None) -> dict:
    """Busy reply naming the running analysis (``status: busy`` is no tool error)."""
    activity = get_activity().snapshot(project or None)
    if job_id is not None and not any(op.get("job_id") == job_id for op in activity):
        # The job's thread has not started yet (busy wait of 0).
        activity.insert(
            0,
            {
                "kind": "find_connections",
                "project": project,
                "job_id": job_id,
                "phase": "starting",
                "elapsed_seconds": 0.0,
            },
        )
    return responses.busy(
        project,
        activity,
        job_id=job_id,
        retry_after_seconds=_FIND_CONNECTIONS_RETRY_SECONDS,
    )


@error_handler(
    "Impact analysis",
    error_context=lambda args: {
        "chunk_id": args.get("chunk_id"),
        "symbol_name": args.get("symbol_name"),
    },
)
@require_indexed_project
async def handle_find_connections(arguments: dict[str, Any]) -> dict:
    """Find all code connections to a given symbol."""
    chunk_id = arguments.get("chunk_id")
    symbol_name = arguments.get("symbol_name")
    max_depth = arg(arguments, "find_connections.max_depth")
    exclude_dirs = arguments.get("exclude_dirs")
    relationship_types = arguments.get("relationship_types")
    hide_ambiguous = arguments.get(
        "hide_ambiguous",
        get_search_config().graph_enhanced.hide_ambiguous_edges_default,
    )

    # Validate inputs
    if not chunk_id and not symbol_name:
        return responses.error(
            "Missing required parameter",
            message="Provide either chunk_id or symbol_name",
        )

    # Normalize chunk_id path separators for cross-platform compatibility
    if chunk_id:
        chunk_id = MetadataStore.normalize_chunk_id(chunk_id)

    logger.info(
        f"[FIND_CONNECTIONS] chunk_id={chunk_id}, symbol_name={symbol_name}, depth={max_depth}"
    )

    project = get_state().current_project or ""
    hard_limit = _env_seconds(
        FIND_CONNECTIONS_HARD_LIMIT_ENV,
        DEFAULT_FIND_CONNECTIONS_HARD_LIMIT_SECONDS,
        allow_zero=False,
    )

    # Blocking get_searcher + analyze_impact run in a thread, as a background job
    # with a wall-clock budget: the thread cannot be cancelled, so the budget is
    # what ends an analysis whose client has gone.
    def _work() -> dict:
        budget = TraversalBudget(deadline=time.monotonic() + hard_limit)
        _searcher = get_searcher()
        _analyzer = RelationshipAnalyzer.from_searcher(_searcher)
        report = _analyzer.analyze_impact(
            chunk_id=chunk_id,
            symbol_name=symbol_name,
            max_depth=max_depth,
            exclude_dirs=exclude_dirs,
            relationship_types=relationship_types,
            budget=budget,
        )
        response = report.to_dict()
        if hide_ambiguous:
            response = filter_ambiguous_edges(response)
        return add_system_message(
            response,
            tool_name="find_connections",
            total_impacted=report.total_impacted,
            file_count=len(report.unique_files),
        )

    key = (
        project,
        chunk_id,
        symbol_name,
        max_depth,
        tuple(exclude_dirs or ()),
        tuple(relationship_types or ()),
        bool(hide_ambiguous),
    )
    run = _FIND_CONNECTIONS_RUNS.get(key)
    if run is None:
        # Check and register with no await in between, so identical calls that
        # arrive together start one analysis, not several.
        run = _FindConnectionsRun()
        _FIND_CONNECTIONS_RUNS[key] = run
        registry = get_job_registry()
        try:
            job = await registry.create("find_connections", project or ".")
            run.job_id = job.job_id
            run.task = asyncio.create_task(
                _run_find_connections_job(key, run, job, _work)
            )
            registry.track_background_task(run.task)
        except BaseException:
            del _FIND_CONNECTIONS_RUNS[key]
            raise
        finally:
            run.started.set()
    else:
        await run.started.wait()
        if run.task is None:
            raise RuntimeError("The find_connections job could not be started")

    wait_seconds = _env_seconds(
        FIND_CONNECTIONS_WAIT_ENV,
        DEFAULT_FIND_CONNECTIONS_WAIT_SECONDS,
        allow_zero=True,
    )
    try:
        # shield: a timeout or a client cancel here must not stop the analysis.
        response, err = await asyncio.wait_for(asyncio.shield(run.task), wait_seconds)
    except TimeoutError:
        return _find_connections_busy(project, run.job_id)
    if err is not None:
        raise err
    if response is None:  # a finished job has a response or an error, never neither
        raise RuntimeError("The find_connections job returned no result")
    return response


@error_handler(
    "Find path",
    error_context=lambda args: {
        "source": args.get("source") or args.get("source_chunk_id"),
        "target": args.get("target") or args.get("target_chunk_id"),
    },
)
@require_indexed_project
async def handle_find_path(arguments: dict[str, Any]) -> dict:
    """Find shortest path between two code entities."""
    # Extract parameters
    source = arguments.get("source")
    target = arguments.get("target")
    source_chunk_id = arguments.get("source_chunk_id")
    target_chunk_id = arguments.get("target_chunk_id")
    max_hops = min(arg(arguments, "find_path.max_hops"), 20)
    edge_types = arguments.get("edge_types")

    # Validate: need at least one source and one target identifier
    if not source and not source_chunk_id:
        return responses.error(
            "Missing source",
            message="Provide either source (symbol name) or source_chunk_id",
        )
    if not target and not target_chunk_id:
        return responses.error(
            "Missing target",
            message="Provide either target (symbol name) or target_chunk_id",
        )

    # Normalize chunk_ids
    if source_chunk_id:
        source_chunk_id = MetadataStore.normalize_chunk_id(source_chunk_id)
    if target_chunk_id:
        target_chunk_id = MetadataStore.normalize_chunk_id(target_chunk_id)

    # Offload get_searcher off the event loop (can construct HybridSearcher on miss).
    searcher = await asyncio.to_thread(get_searcher)

    # Get graph query engine up front — chunk_id recovery below needs graph
    # membership (not just a non-empty string) to detect a bad ID (H5).
    from mcp_server.tools.searcher_view import SearcherView

    graph_storage = SearcherView(searcher).graph_storage

    if not graph_storage:
        return responses.error(
            "Graph not available",
            message="Call graph not initialized. Re-index the project.",
        )

    # Resolve symbol names to chunk_ids if needed
    resolved_source = source_chunk_id
    resolved_target = target_chunk_id
    source_info = None
    target_info = None

    if not resolved_source and source:
        resolved_source, source_info = await _resolve_symbol_to_chunk_id(
            source, searcher
        )
        if not resolved_source:
            return responses.error(
                f"Could not resolve source symbol: {source}", path_found=False
            )
    elif resolved_source and not GraphView(graph_storage).contains(resolved_source):
        # A supplied source_chunk_id that isn't a graph node used to be handed
        # straight to find_path, which silently reported "no path" instead of
        # "this ID doesn't exist" (H5 — worse than a loud error, since the
        # answer looks like a real "not connected" result). Recover the same
        # way search_code / find_connections do: derive a symbol+path hint
        # from the bad ID and re-resolve through the symbol cascade.
        recovered, recovered_info = await _recover_unindexed_chunk_id(
            resolved_source, searcher
        )
        if recovered:
            resolved_source, source_info = recovered, recovered_info
        else:
            return responses.error(
                f"Chunk not found: {source_chunk_id}. Expected "
                f"'path:start-end:type:name' from search_code results, "
                f"or pass source= instead."
            )

    if not resolved_target and target:
        resolved_target, target_info = await _resolve_symbol_to_chunk_id(
            target, searcher
        )
        if not resolved_target:
            return responses.error(
                f"Could not resolve target symbol: {target}", path_found=False
            )
    elif resolved_target and not GraphView(graph_storage).contains(resolved_target):
        recovered, recovered_info = await _recover_unindexed_chunk_id(
            resolved_target, searcher
        )
        if recovered:
            resolved_target, target_info = recovered, recovered_info
        else:
            return responses.error(
                f"Chunk not found: {target_chunk_id}. Expected "
                f"'path:start-end:type:name' from search_code results, "
                f"or pass target= instead."
            )

    # Create query engine and find path
    from graph.graph_queries import GraphQueryEngine

    query_engine = GraphQueryEngine(graph_storage)

    result = await asyncio.to_thread(
        query_engine.find_path,
        source_id=resolved_source,
        target_id=resolved_target,
        max_hops=max_hops,
        edge_types=edge_types,
    )

    if result is None:
        # Get node info for error message
        source_node = graph_storage.get_node_data(resolved_source)
        target_node = graph_storage.get_node_data(resolved_target)

        response: dict[str, Any] = {
            "path_found": False,
            "source": {
                "chunk_id": resolved_source,
                "name": (
                    source_node.get("name")
                    if source_node
                    else resolved_source.split(":")[-1]
                ),
                "exists_in_graph": GraphView(graph_storage).contains(resolved_source),
            },
            "target": {
                "chunk_id": resolved_target,
                "name": (
                    target_node.get("name")
                    if target_node
                    else resolved_target.split(":")[-1]
                ),
                "exists_in_graph": GraphView(graph_storage).contains(resolved_target),
            },
            "reason": "No path exists"
            + (f" with edge_types={edge_types}" if edge_types else ""),
        }
    else:
        # Add source/target metadata
        response: dict[str, Any] = result
        response["source"] = result["path"][0]["node"] if result["path"] else {}
        response["target"] = result["path"][-1]["node"] if result["path"] else {}

    # Add resolution info if symbols were searched
    if source_info:
        response["source_resolved"] = source_info
    if target_info:
        response["target_resolved"] = target_info

    # Add system message
    if response.get("path_found"):
        path_len = response["path_length"]
        src_name = response["source"].get("name", "source")
        tgt_name = response["target"].get("name", "target")
        # pyrefly: ignore [no-matching-overload]
        edge_summary = ", ".join(response.get("edge_types_traversed", [])) or "various"
        response["system_message"] = (
            f"Found path of length {path_len} from {src_name} to {tgt_name} "
            f"via {edge_summary} relationships."
        )
    else:
        response["system_message"] = (
            "No path found. Try: (1) removing edge_types filter, "
            "(2) increasing max_hops, (3) verifying both symbols exist in graph."
        )

    return response
