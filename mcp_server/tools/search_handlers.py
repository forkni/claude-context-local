"""Search and query tool handlers for MCP server.

Handlers for code search, similarity finding, and connection analysis.
"""

import asyncio
import copy
import logging
import time
from typing import Any

from graph.graph_queries import TraversalBudget
from graph.schema import is_phantom_node
from mcp_server.config_schema import arg
from mcp_server.guidance import add_system_message
from mcp_server.search_factory import (
    get_searcher,
)
from mcp_server.services import get_state
from mcp_server.tools import responses
from mcp_server.tools.decorators import error_handler, require_indexed_project
from mcp_server.tools.job_registry import JobSpec, env_seconds, get_job_registry
from mcp_server.tools.result_view import _format_search_results
from mcp_server.tools.search_orchestrator import SearchOrchestrator
from search.chunk_id import derive_symbol_hint
from search.config import get_search_config
from search.exceptions import AmbiguousSymbolError, SymbolNotFoundError
from search.filters import normalize_path_lower
from search.graph_integration import prefer_real_language_nodes
from search.graph_view import GraphView
from search.metadata import MetadataStore
from search.relationship_analyzer import (
    NAME_SEARCH_DEPTH,
    RelationshipAnalyzer,
    filter_ambiguous_edges,
    name_forms,
    name_matches,
    symbol_candidates,
)


logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------------
# Search Code Helper Functions
# ----------------------------------------------------------------------------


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


def _graph_lookup_info(symbol_name: str, node_id: str, view: GraphView) -> dict:
    """The ``*_resolved`` block of a find_path reply for a graph name lookup.

    ``unresolved`` marks a placeholder: calls to that name which the index could
    not bind to a definition.
    """
    info: dict[str, Any] = {
        "resolved_from": symbol_name,
        "chunk_id": node_id,
        "resolution_method": "graph_lookup",
    }
    if is_phantom_node(view.node_attrs(node_id)):
        info["unresolved"] = True
    return info


async def _resolve_symbol_to_chunk_id(
    symbol_name: str,
    searcher: Any,
    path_hint: str | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve a symbol name to a chunk_id via a 2-tier cascade.

    Returns ``(chunk_id, resolution_info)`` on success, or ``(None, None)`` when
    the symbol cannot be resolved.  Callers are responsible for returning an
    appropriate error response.

    Tier 1: graph node name index + suffix scan (both ``:name`` and ``.name`` so
            class-qualified names like ``ClassName.method_name`` are handled)
    Tier 2: semantic search, keeping only hits with that name

    A name written ``Type::method`` is tried again as ``Type.method``. A symbol
    with another name is never returned.

    Args:
        path_hint: File path recovered alongside symbol_name (e.g. from
            ``derive_symbol_hint`` on an unresolvable chunk_id) — a same-file
            *preference*, not a filter. Without it, a common symbol name (a
            TouchDesigner callback defined in 100+ files, say) can resolve to
            an unrelated file. Mirrors ``RelationshipAnalyzer._resolve_by_symbol``.
    """
    from mcp_server.tools.searcher_view import SearcherView

    gs = SearcherView(searcher).graph_storage
    for name in name_forms(symbol_name):
        # Tier 1 — graph node name index + suffix scan
        if gs:
            view = GraphView(gs)
            indexed = (
                gs.get_nodes_by_name(name) if hasattr(gs, "get_nodes_by_name") else []
            )
            matches = [n for n in indexed if not is_phantom_node(view.node_attrs(n))]
            if not matches:
                # Plain ":name" (chunk_id suffix) or class-qualified ".name"
                scanned = [
                    n
                    for n in view.node_ids()
                    if n.endswith(f":{name}") or n.endswith(f".{name}")
                ]
                matches = [
                    n for n in scanned if not is_phantom_node(view.node_attrs(n))
                ]
                # A name with no definition in the project: only placeholders.
                matches = matches or indexed or scanned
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
                return matches[0], _graph_lookup_info(symbol_name, matches[0], view)

        # Tier 2 — semantic search, only hits with that name
        results = await asyncio.to_thread(searcher.search, name, k=NAME_SEARCH_DEPTH)
        candidates = [r for r in results if name_matches(r.chunk_id, name)]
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


async def _unresolved_reply(
    message: str,
    name: str | None,
    searcher: Any,
    graph_storage: Any,
    **context: Any,
) -> dict:
    """find_path error for an endpoint that matched nothing, with candidates."""
    candidates = (
        await asyncio.to_thread(symbol_candidates, name, searcher, graph_storage)
        if name
        else []
    )
    if candidates:
        context["candidates"] = candidates
    return responses.error(message, **context)


def _symbol_of(chunk_id: str) -> str | None:
    """The symbol name a chunk_id carries, if it carries one."""
    hint = derive_symbol_hint(chunk_id)
    return hint[1] if hint is not None else None


async def _recover_unindexed_chunk_id(
    chunk_id: str,
    searcher: Any,
) -> tuple[str | None, dict[str, Any] | None]:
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


def _find_connections_busy(project: str, job_id: str | None) -> dict:
    """Busy reply naming the running analysis (``status: busy`` is no tool error)."""
    return responses.busy(
        project,
        responses.activity_with_job(project, job_id, "find_connections"),
        job_id=job_id,
        retry_after_seconds=_FIND_CONNECTIONS_RETRY_SECONDS,
    )


def _name_lookup_error(
    error: SymbolNotFoundError | AmbiguousSymbolError, chunk_id: str | None
) -> dict:
    """The find_connections reply for a name that fits no symbol, or several."""
    context: dict[str, Any] = {}
    retry = "Call find_connections again with chunk_id set to one of the candidates"
    if isinstance(error, AmbiguousSymbolError):
        context["match_count"] = error.match_count
        qualified = "." in error.symbol_name or "::" in error.symbol_name
        narrow = "exclude_dirs" if qualified else "Type.method or exclude_dirs"
        message = f"{retry}, or narrow the name with {narrow}."
    elif error.candidates:
        message = f"{retry}."
    else:
        message = "Find the symbol with search_code, then pass its chunk_id."
    return responses.error(
        str(error),
        symbol_name=error.symbol_name,
        chunk_id=chunk_id,
        candidates=error.candidates,
        message=message,
        **context,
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
    hard_limit = env_seconds(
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
        try:
            report = _analyzer.analyze_impact(
                chunk_id=chunk_id,
                symbol_name=symbol_name,
                max_depth=max_depth,
                exclude_dirs=exclude_dirs,
                relationship_types=relationship_types,
                budget=budget,
            )
        except (SymbolNotFoundError, AmbiguousSymbolError) as e:
            # Returned here, not raised, so a polled job keeps the candidates.
            return _name_lookup_error(e, chunk_id)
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

    async def _analyze() -> dict:
        return await asyncio.to_thread(_work)

    spec = JobSpec(
        kind="find_connections",
        target=project or ".",
        activity_kind="find_connections",
        activity_project=project or None,
        key=key,
        # A copy: the reply goes through output formatting, the job result is
        # polled later, and neither may see the other's changes.
        result=copy.deepcopy,
    )
    run = await get_job_registry().start(spec, _analyze)
    wait_seconds = env_seconds(
        FIND_CONNECTIONS_WAIT_ENV,
        DEFAULT_FIND_CONNECTIONS_WAIT_SECONDS,
        allow_zero=True,
    )
    try:
        response, err = await run.wait(wait_seconds)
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
            return await _unresolved_reply(
                f"Could not resolve source symbol: {source}",
                source,
                searcher,
                graph_storage,
                path_found=False,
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
            return await _unresolved_reply(
                f"Chunk not found: {source_chunk_id}. Expected "
                f"'path:start-end:type:name' from search_code results, "
                f"or pass source= instead.",
                _symbol_of(resolved_source),
                searcher,
                graph_storage,
            )

    if not resolved_target and target:
        resolved_target, target_info = await _resolve_symbol_to_chunk_id(
            target, searcher
        )
        if not resolved_target:
            return await _unresolved_reply(
                f"Could not resolve target symbol: {target}",
                target,
                searcher,
                graph_storage,
                path_found=False,
            )
    elif resolved_target and not GraphView(graph_storage).contains(resolved_target):
        recovered, recovered_info = await _recover_unindexed_chunk_id(
            resolved_target, searcher
        )
        if recovered:
            resolved_target, target_info = recovered, recovered_info
        else:
            return await _unresolved_reply(
                f"Chunk not found: {target_chunk_id}. Expected "
                f"'path:start-end:type:name' from search_code results, "
                f"or pass target= instead.",
                _symbol_of(resolved_target),
                searcher,
                graph_storage,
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
        if response.get("via_symbol_name"):
            # The path ends on a call to that name which the index could not bind,
            # so it may mean another symbol with the same name.
            target_info["unresolved"] = True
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
