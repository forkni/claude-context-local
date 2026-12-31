"""Rendering seam: SearchResult -> MCP JSON.

Pure functions with no MCP-framework, orchestrator, or global-state
dependencies — a leaf module. Complements ``search/result_factory.py``,
which is the *input* side (raw tuples -> ``SearchResult``); this module is
the *output* side (``SearchResult`` -> MCP JSON dicts).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from chunking.language_registry import can_call
from graph.graph_storage import function_node
from graph.schema import EDGE_ATTR_REFUSED, get_reverse_relation
from search.filters import normalize_path
from search.graph_view import EdgeRecord, GraphView
from search.types import ResultSource


if TYPE_CHECKING:
    from search.indexer import CodeIndexManager

logger = logging.getLogger(__name__)


def _get_reverse_relation_name(rel_type: str) -> str:
    """Get the reverse name for a relationship type.

    Delegates to ``graph.schema.get_reverse_relation`` — the single owner
    of the forward→reverse mapping.

    Args:
        rel_type: Forward relationship type (e.g., "calls", "inherits")

    Returns:
        Reverse relationship name (e.g., "called_by", "inherited_by")
    """
    return get_reverse_relation(rel_type)


def _can_mean(graph: GraphView, edge: EdgeRecord, chunk_id: str) -> bool:
    """Whether an edge into the bare name of *chunk_id* can mean that chunk.

    A call cannot when the index knows that it means something else, or when the
    caller's language cannot call the chunk's.
    """
    if edge.rel_type != "calls":
        return True
    return not edge.attrs.get(EDGE_ATTR_REFUSED) and can_call(
        graph.node_attrs(edge.source).get("language"),
        graph.node_attrs(chunk_id).get("language"),
    )


def _get_graph_data_for_chunk(
    index_manager: CodeIndexManager, chunk_id: str, max_per_type: int = 5
) -> dict | None:
    """Get all graph relationship data for a chunk (30 relationship types).

    Iterates outgoing and incoming edges, grouping by relationship type.
    Also checks incoming edges by bare symbol name, since edges often
    target symbol names (e.g., "login") rather than full chunk_ids.

    Args:
        index_manager: The index manager with graph storage
        chunk_id: The chunk to get graph data for
        max_per_type: Maximum targets/sources per relationship type (default: 5)

    Returns:
        dict mapping relationship names to lists of chunk_ids/symbols, or None
    """
    try:
        graph = GraphView(index_manager.graph_storage)
        normalized = normalize_path(
            function_node(index_manager.graph_storage, chunk_id)
        )
        result: dict[str, list[str]] = {}

        # Early return if node not in graph
        if not graph.contains(normalized):
            return None

        # Outgoing edges (this chunk is source) -> forward relation names
        for edge in graph.out_edges(normalized):
            lst = result.setdefault(edge.rel_type, [])
            if len(lst) < max_per_type:
                lst.append(edge.target)

        # Incoming edges by chunk_id -> reverse relation names
        for edge in graph.in_edges(normalized):
            reverse = _get_reverse_relation_name(edge.rel_type)
            lst = result.setdefault(reverse, [])
            if len(lst) < max_per_type:
                lst.append(edge.source)

        # Incoming edges by symbol name (edges often target bare names)
        symbol_name = normalized.rsplit(":", 1)[-1] if ":" in normalized else None
        if symbol_name and symbol_name != normalized and graph.contains(symbol_name):
            for edge in graph.in_edges(symbol_name):
                if not _can_mean(graph, edge, normalized):
                    continue
                reverse = _get_reverse_relation_name(edge.rel_type)
                lst = result.setdefault(reverse, [])
                if len(lst) < max_per_type and edge.source not in lst:
                    lst.append(edge.source)

        return result if result else None
    except Exception as e:  # noqa: BLE001 - resilience: optional graph enrichment, degrade to no graph data
        logger.debug(f"Failed to get graph data for {chunk_id}: {e}")
    return None


def _format_search_results(results: list) -> list[dict]:
    """Format search results to JSON-serializable dicts.

    Args:
        results: List of SearchResult objects

    Returns:
        List of formatted result dictionaries
    """
    formatted_results = []
    for result in results:
        # Unified thin SearchResult format (reranker.SearchResult — all results)
        item = {
            "file": result.metadata.get("relative_path", ""),
            "lines": f"{result.metadata.get('start_line', 0)}-{result.metadata.get('end_line', 0)}",
            "kind": result.metadata.get("chunk_type", "unknown"),
            "score": round(result.score, 2),
            "chunk_id": result.chunk_id,
        }
        # Add name for module-type results (helps identify what the chunk represents)
        name = result.metadata.get("name", "")
        if name:
            item["name"] = name
        # Add docstring preview for module summaries (compressed context).
        # §V-B note: this is unsanitized resource content (paper term) — the raw
        # docstring text from the indexed repo, truncated but not filtered.
        # Accepted residual risk: exposure is metadata-only (never code bodies,
        # never executed/eval'd, capped at 200 chars) and the source is the
        # user's own indexed codebase, not an untrusted external fetch. A repo
        # containing a hostile docstring could still relay prompt-injection-like
        # text to the calling LLM as part of a search result; no content
        # filtering is applied here today.
        if result.metadata.get("chunk_type") == "module":
            doc = result.metadata.get("docstring", "")
            if doc:
                item["summary"] = doc[:200]
        # Add reranker score if available (neural reranking)
        if "reranker_score" in result.metadata:
            item["reranker_score"] = round(result.metadata["reranker_score"], 4)
        # Add complexity score if available (functions only)
        if result.metadata.get("complexity_score"):
            item["complexity_score"] = result.metadata["complexity_score"]
        # Propagate source field for ego-graph neighbor identification
        if hasattr(result, "source") and result.source:
            item["source"] = result.source
        # Flag fabricated-score results (D9) so a caller can tell unranked
        # context (e.g. parent-expansion's fixed 0.0) from an actual ranked
        # hit. Only added when true -- matches this function's existing
        # only-add-when-relevant convention for source/reranker_score/etc.
        if getattr(result, "is_unscored", False):
            item["is_unscored"] = True
        formatted_results.append(item)
    return formatted_results


def _parse_line(lines_str: str, part: int = 0) -> int:
    """Extract start (part=0) or end (part=-1) line from 'start-end' format."""
    try:
        return int(lines_str.split("-")[part])
    except (ValueError, IndexError, AttributeError):
        return 0


def _reorder_by_source_position(results: list[dict]) -> list[dict]:
    """Reorder results by file source position (DOS RAG technique).

    Groups results by file path and sorts each group by start line number.
    Inter-file ordering is preserved by each file group's highest score.
    Gap indicators are added between non-contiguous chunks from the same file.

    Based on: "Stronger Baselines for RAG with Long-Context LMs" (EMNLP 2025).
    Sorting retrieved chunks into original document order gives +5.3% accuracy
    over similarity-ranked order at zero retrieval cost.

    Args:
        results: List of formatted result dicts with "file" and "lines" fields

    Returns:
        Results reordered by source position, with gap indicators inserted
    """
    if not results:
        return results

    # Group results by file, preserving highest score per group for inter-file ordering
    file_groups: dict[str, list[dict]] = {}
    file_best_score: dict[str, float] = {}

    for result in results:
        file_key = result.get("file", "")
        bs = result.get("blended_score")
        score = bs if bs is not None else result.get("score", 0.0)
        if file_key not in file_groups:
            file_groups[file_key] = []
            file_best_score[file_key] = score
        else:
            file_best_score[file_key] = max(file_best_score[file_key], score)
        file_groups[file_key].append(result)

    # Sort file groups by their best score (descending)
    sorted_files = sorted(
        file_groups.keys(), key=lambda f: file_best_score[f], reverse=True
    )

    reordered: list[dict] = []
    for file_key in sorted_files:
        group = file_groups[file_key]
        # Sort chunks within each file by start line
        group.sort(key=lambda r: _parse_line(r.get("lines", "0"), 0))

        # Annotate gap info on the preceding chunk (gap_after field) to avoid
        # injecting synthetic rows that would dilute downstream [:k] slices.
        for i, chunk in enumerate(group):
            reordered.append(chunk)
            if i < len(group) - 1:
                curr_end = _parse_line(group[i].get("lines", "0"), -1)
                next_start = _parse_line(group[i + 1].get("lines", "0"), 0)
                gap = next_start - curr_end - 1
                if gap > 0:
                    chunk["gap_after"] = f"[... {gap} lines omitted ...]"

    return reordered


def _skip_leading_attributes(lines: list[str]) -> list[str]:
    """Drop the comments and `#[..]` attributes above a Rust item.

    Rust chunks start at them (ADR-0095). Brackets are counted without regard
    to string literals; when nothing would be left, all lines are returned.
    """
    depth = 0
    in_block = False
    for i, line in enumerate(lines):
        text = line.strip()
        if in_block:
            in_block = "*/" not in text
        elif depth > 0:
            depth += text.count("[") - text.count("]")
        elif text.startswith("/*"):
            in_block = "*/" not in text
        elif text.startswith("#["):
            depth = text.count("[") - text.count("]")
            if depth <= 0 and not text.endswith("]"):
                return lines[i:]  # `#[inline] fn f()`: the item is on this line
        elif text and not text.startswith("//"):
            return lines[i:]
    return lines


def _extract_signature_estimate(
    text: str,
    max_lines: int = 15,
    no_anchor_lines: int = 3,
    max_chars: int = 600,
) -> str:
    """Extract a signature-only prefix from raw chunk source text.

    Line-scans for a ``def ``/``async def ``/``class `` anchor and stops at the
    first line ending in ``:`` seen at or after the anchor, capped at
    ``max_lines``. Originally ported from a probe-only reimplementation in
    ``scripts/benchmark/probe_context_cost.py``; that copy has since been
    retired (ADR-0040) in favor of importing this function directly, so this
    is now the single implementation both the wire field and the offline
    ``_signature_view_tokens`` estimate use. Two additions beyond the
    original line-scan:

    1. When no anchor is seen within ``max_lines`` — non-Python chunks, whose
       grammars don't share Python's ``def``/``class`` keywords, and
       ``module_preamble``/``module`` chunks with no anchor at all — only the
       first ``no_anchor_lines`` lines after any leading comments and
       ``#[..]`` attributes are returned instead of the full
       15-line body. Without this, an un-anchored chunk would silently
       degenerate from a signature into an arbitrary body excerpt.
    2. The result is truncated to ``max_chars``. The line caps bound *line
       count*, not line *length*: a minified/single-line chunk (e.g. bundled
       JS) can pack thousands of characters into one "line" and blow past any
       reasonable token budget despite passing both line caps untouched.
       Measured on a 9,610-chunk corpus: 0.9% of chunks carry 7.5% of all
       signature tokens, with one minified-JS chunk alone producing a
       3,877-token "signature". ``max_chars=600`` sits between the p99 (420)
       and p99.9 (672) character length of legitimate anchored signatures, so
       it clips well under 1% of real signatures while bounding the tail.

    Args:
        text: Raw chunk source (``bm25_text`` from the metadata store).
        max_lines: Cap on the anchored scan (default: 15).
        no_anchor_lines: Cap when no anchor is found (default: 3).
        max_chars: Cap on the final extracted text length (default: 600).

    Returns:
        The extracted signature text (may be shorter than either cap).
    """
    lines = text.split("\n")
    sig_lines: list[str] = []
    seen_start = False
    for line in lines[:max_lines]:
        sig_lines.append(line)
        stripped = line.strip()
        if stripped.startswith(("def ", "async def ", "class ")):
            seen_start = True
        if seen_start and stripped.endswith(":"):
            break
    if not seen_start:
        sig_lines = _skip_leading_attributes(lines)[:no_anchor_lines]
    return "\n".join(sig_lines)[:max_chars]


_NON_SIGNATURE_CHUNK_TYPES = frozenset({"module_preamble", "module"})
"""Chunk kinds with no callable contract to summarize.

Measured over 2,534 corpus chunks (reproduced on a second, 9,610-chunk
corpus): every ``method``/``function``/``split_block``/``decorated_definition``/
``class`` chunk is 100% anchored by ``_extract_signature_estimate``, while
``module_preamble``/``module`` chunks are 0% anchored — their "signature" is
whatever the first ``no_anchor_lines`` lines happen to be (a docstring line,
an import, a comment). Skipping these two kinds removes ~20-22% of signature
tokens and 0% of callable contracts; see ``_enrich_results_with_signatures``.
"""


def _annotate_each(
    results: list[dict],
    index_manager: CodeIndexManager | None,
    *,
    storage_attr: str,
    skip_ego: bool,
    skip_kinds: frozenset[str],
    annotate: Callable[[dict, str], None],
) -> list[dict]:
    """Run *annotate* over each enrichable item, owning guard/skip/resilience.

    Shared scaffolding hand-copied by all three result enrichers before this
    extraction: the index-manager/storage guard, the per-item falsy-``chunk_id``
    skip, the optional ego-graph skip, the optional kind skip, and a per-item
    ``try/except Exception`` -> ``logger.debug`` so one bad chunk cannot abort
    enrichment for the rest of the batch. ``annotate`` receives the
    already-guarded ``(item, chunk_id)`` pair and mutates ``item`` in place;
    its return value is ignored.

    Args:
        results: List of formatted result dicts.
        index_manager: Index manager providing the storage named by
            ``storage_attr``; enrichment is skipped entirely when this is
            ``None`` or that storage attribute is ``None``.
        storage_attr: Attribute name on ``index_manager`` whose presence
            gates enrichment (``"graph_storage"`` or ``"metadata_store"``).
        skip_ego: Skip results whose ``source`` is ``"ego_graph"``.
        skip_kinds: Skip results whose ``kind`` is in this set.
        annotate: Per-item callable ``(item, chunk_id) -> None``.

    Returns:
        The same ``results`` list, mutated in place.
    """
    if not index_manager or getattr(index_manager, storage_attr) is None:
        return results

    for item in results:
        chunk_id = item.get("chunk_id")
        if not chunk_id:
            continue
        if skip_ego and item.get("source") == ResultSource.EGO_GRAPH:
            continue
        if item.get("kind") in skip_kinds:
            continue
        try:
            annotate(item, chunk_id)
        except Exception as e:  # noqa: BLE001 - resilience: optional result enrichment, degrade to no field
            logger.debug(f"Failed to enrich result for {chunk_id}: {e}")

    return results


def _enrich_results_with_signatures(
    results: list[dict],
    index_manager: CodeIndexManager | None,
) -> list[dict]:
    """Attach a ``signature`` field (signature-only view) to each result.

    ``search_code`` returns coordinates only (file/lines/kind/score) — no
    chunk content. A context agent that finds the right chunk still needs a
    follow-up ``Read`` to judge it (measured: 0% of results carry any content
    field, `evaluation/CONTEXT_COST_PROBE_20260818.md`). This attaches a
    cheap, opt-in counterfactual: the first def/class line(s) of the chunk,
    extracted from ``bm25_text`` via ``_extract_signature_estimate``.

    Results whose ``kind`` is in ``_NON_SIGNATURE_CHUNK_TYPES`` are skipped
    entirely (no ``signature`` field attached, matching the existing
    skip-on-falsy behavior below) — these kinds carry no def/class anchor, so
    their "signature" would be filler rather than a callable contract.

    ``bm25_text`` — the raw chunk source persisted by the indexer
    (``hybrid_searcher.py``) — is read via ``index_manager.metadata_store``
    rather than any field on the formatted result dict: results reach this
    function post-``_format_search_results``, which carries no ``.metadata``.
    The same metadata entry already carries ``chunk_type``, so the kind-gate
    above costs no extra lookup.

    §V-B note: this is unsanitized resource content (paper term) — raw source
    text from the indexed repo, truncated but not filtered. Accepted residual
    risk: exposure is metadata-only (never a full code body — capped at 15
    lines and 600 chars — never executed/eval'd) and the source is the user's
    own indexed codebase, not an untrusted external fetch. A repo containing a
    hostile docstring or comment could still relay prompt-injection-like text
    to the calling LLM as part of a search result; no content filtering is
    applied here today. Same exposure class already accepted for the
    ``summary`` field above.

    Args:
        results: List of formatted result dicts
        index_manager: Index manager with metadata storage

    Returns:
        Results with ``signature`` added where ``bm25_text`` is available
    """

    def _annotate(item: dict, chunk_id: str) -> None:
        entry = index_manager.metadata_store.get(chunk_id)
        if not entry:
            return
        bm25_text = entry.get("metadata", {}).get("bm25_text")
        if not bm25_text:
            return
        item["signature"] = _extract_signature_estimate(bm25_text)

    return _annotate_each(
        results,
        index_manager,
        storage_attr="metadata_store",
        skip_ego=False,
        skip_kinds=_NON_SIGNATURE_CHUNK_TYPES,
        annotate=_annotate,
    )


def _enrich_results_with_top_callers(
    results: list[dict],
    index_manager: CodeIndexManager | None,
    max_callers: int = 2,
) -> list[dict]:
    """Attach a ``top_callers`` hint (up to ``max_callers``) to each result.

    Per result, scans raw incoming ``calls``-type edges on the chunk_id node.
    Unresolved AST call edges target the bare symbol-name node rather than the
    chunk_id node (see ``graph_storage.add_call_edge``) — the common case when
    the ``[callgraph]`` extras are absent — so the bare-symbol node is
    consulted as a *fallback*, mirroring ``_get_graph_data_for_chunk``'s
    two-lookup pattern, and only when the chunk node alone yields fewer than
    ``max_callers`` candidates.

    The symbol-node fallback is unreliable in a way the chunk-node lookup is
    not: an edge into a bare symbol name like ``get`` or ``add`` conflates
    every definition of that name across the whole project (100% of these
    edges carry no confidence tag at all — see the Fix #2 census), so a
    common method name produces false hints while a unique name produces true
    ones. There is no per-edge signal to distinguish the two cases, so this
    function treats the *lookup tier* itself as the confidence signal:
    chunk-node candidates always sort before symbol-node candidates,
    regardless of any ``resolver_confidence`` float either carries. Within
    each tier, ranking is ``resolver_confidence`` descending where the float
    exists, insertion order otherwise. Skips silently when the graph or node
    is absent.

    Args:
        results: List of formatted result dicts
        index_manager: Index manager with graph storage
        max_callers: Maximum caller entries per result (default: 2)

    Returns:
        Results with ``top_callers: [{name, file}]`` added where callers exist
    """
    if not index_manager or index_manager.graph_storage is None:
        return results

    storage = index_manager.graph_storage
    graph = GraphView(storage)

    def _collect(node: str, seen: set[str], normalized: str) -> list[EdgeRecord]:
        """In-edge ``calls`` candidates at ``node``, deduped against ``seen``."""
        found: list[EdgeRecord] = []
        for edge in graph.in_edges(node):
            if edge.rel_type != "calls":
                continue
            source = edge.source
            if source in seen or source == normalized:
                continue
            seen.add(source)
            found.append(edge)
        return found

    def _annotate(item: dict, chunk_id: str) -> None:
        normalized = normalize_path(function_node(storage, chunk_id))
        symbol_name = normalized.rsplit(":", 1)[-1] if ":" in normalized else None

        seen: set[str] = set()
        chunk_candidates = _collect(normalized, seen, normalized)

        symbol_candidates: list[EdgeRecord] = []
        if (
            len(chunk_candidates) < max_callers
            and symbol_name
            and symbol_name != normalized
        ):
            symbol_candidates = [
                edge
                for edge in _collect(symbol_name, seen, normalized)
                if _can_mean(graph, edge, normalized)
            ]

        hints = _render_call_hints(
            graph, chunk_candidates, symbol_candidates, max_callers, callers=True
        )
        if hints:
            item["top_callers"] = hints

    return _annotate_each(
        results,
        index_manager,
        storage_attr="graph_storage",
        skip_ego=False,
        skip_kinds=frozenset(),
        annotate=_annotate,
    )


def _render_call_hints(
    graph: GraphView,
    primary: list[EdgeRecord],
    secondary: list[EdgeRecord],
    limit: int,
    *,
    callers: bool,
) -> list[dict]:
    """Rank two tiers of edge-record candidates and render ``{name, file}``.

    Shared by the caller and callee enrichers. ``primary`` always sorts
    before ``secondary``; within a tier, float-confident edges first
    (``resolver_confidence`` descending), the rest keep discovery order via
    missing-confidence -> 0.0. Node ids without a ``:`` (bare symbol nodes)
    render with ``file: ""``.
    """
    tiered = [(c, False) for c in primary] + [(c, True) for c in secondary]
    tiered.sort(key=lambda t: (t[1], -(t[0].resolver_confidence or 0.0)))
    hints = []
    for edge, _is_secondary in tiered[:limit]:
        node = edge.source if callers else edge.target
        node_name = graph.node_attrs(node).get("name")
        hints.append(
            {
                "name": node_name or (node.rsplit(":", 1)[-1] if ":" in node else node),
                "file": node.split(":")[0] if ":" in node else "",
            }
        )
    return hints


def _enrich_results_with_top_callees(
    results: list[dict],
    index_manager: CodeIndexManager | None,
    max_callees: int = 2,
) -> list[dict]:
    """Attach a ``top_callees`` hint (up to ``max_callees``) to each result.

    Mirror of ``_enrich_results_with_top_callers`` over raw outgoing
    ``calls``-type edges on the chunk_id node. The callers' bare-symbol-node
    *lookup* fallback has no callee analogue (bare symbol nodes carry no
    out-edges); instead, unresolved callees appear as out-edges *to* bare
    symbol (phantom) nodes. Those are the lower tier: resolved chunk targets
    rank first (``resolver_confidence`` descending, discovery order
    otherwise), phantom targets follow and render as ``{name, file: ""}``.
    Skips silently when the graph or node is absent.

    Args:
        results: List of formatted result dicts
        index_manager: Index manager with graph storage
        max_callees: Maximum callee entries per result (default: 2)

    Returns:
        Results with ``top_callees: [{name, file}]`` added where callees exist
    """
    if not index_manager or index_manager.graph_storage is None:
        return results

    storage = index_manager.graph_storage
    graph = GraphView(storage)

    def _annotate(item: dict, chunk_id: str) -> None:
        normalized = normalize_path(function_node(storage, chunk_id))
        if not graph.contains(normalized):
            return
        seen: set[str] = set()
        chunk_targets: list[EdgeRecord] = []
        phantom_targets: list[EdgeRecord] = []
        for edge in graph.out_edges(normalized):
            if edge.rel_type != "calls":
                continue
            target = edge.target
            if target in seen or target == normalized:
                continue
            seen.add(target)
            if ":" in target:
                chunk_targets.append(edge)
            else:
                phantom_targets.append(edge)

        hints = _render_call_hints(
            graph, chunk_targets, phantom_targets, max_callees, callers=False
        )
        if hints:
            item["top_callees"] = hints

    return _annotate_each(
        results,
        index_manager,
        storage_attr="graph_storage",
        skip_ego=False,
        skip_kinds=frozenset(),
        annotate=_annotate,
    )


def _enrich_results_with_graph_data(
    results: list[dict], index_manager: CodeIndexManager | None
) -> list[dict]:
    """Add graph relationship data to search results.

    Args:
        results: List of formatted result dicts
        index_manager: Index manager with graph storage

    Returns:
        Results with graph data added where available
    """

    def _annotate(item: dict, chunk_id: str) -> None:
        graph_data = _get_graph_data_for_chunk(index_manager, chunk_id)
        if graph_data:
            item["graph"] = graph_data

    # Skip per-result graph data for ego-graph neighbors (captured in
    # subgraph_edges instead) — saves ~400 chars per ego neighbor, ~8K chars
    # total for 20 neighbors. Unlike the other two enrichers, this one had no
    # per-item try/except of its own: routing it through the shared one in
    # _annotate_each is a narrowing of failure surface, not a widening —
    # _get_graph_data_for_chunk already swallows its own exceptions and
    # returns None.
    return _annotate_each(
        results,
        index_manager,
        storage_attr="graph_storage",
        skip_ego=True,
        skip_kinds=frozenset(),
        annotate=_annotate,
    )


@dataclass(frozen=True)
class ResultEnricher:
    """One registry row: a gate key, the field it writes, and its apply function."""

    key: str
    field: str
    apply: Callable[[list[dict], CodeIndexManager | None], list[dict]]


RESULT_ENRICHERS: tuple[ResultEnricher, ...] = (
    ResultEnricher("graph", "graph", _enrich_results_with_graph_data),
    ResultEnricher("top_callers", "top_callers", _enrich_results_with_top_callers),
    ResultEnricher("top_callees", "top_callees", _enrich_results_with_top_callees),
    ResultEnricher("signatures", "signature", _enrich_results_with_signatures),
)
"""Every result enricher, in application order (today's ``_assemble`` order).

Rows join on ``key`` to the wire-interface specs in
``mcp_server/enricher_specs.py``: a request-scoped enricher's schema property,
published default, and plan/gate wiring are all derived from its
``EnricherSpec`` row, so adding one is a spec row plus an apply function and
its row here — no schema, defaults-table, plan, or gate edits. ``graph`` is
the one config-scoped row (no spec; gated by
``OutputConfig.include_result_graph`` in ``_enrichment_gates``). The join is
drift-tested in ``tests/unit/mcp_server/test_search_orchestrator.py``.
"""


def enrich_results(
    results: list[dict],
    index_manager: CodeIndexManager | None,
    gates: Mapping[str, bool],
) -> list[dict]:
    """Apply every gated enricher in ``RESULT_ENRICHERS`` order.

    Args:
        results: List of formatted result dicts.
        index_manager: Index manager passed through to each enricher.
        gates: Per-enricher on/off decision, keyed by ``ResultEnricher.key``.
            A missing key is treated as off, not an error.

    Returns:
        The same ``results`` list, mutated in place by whichever enrichers
        were gated on.
    """
    for enricher in RESULT_ENRICHERS:
        if gates.get(enricher.key):
            results = enricher.apply(results, index_manager)
    return results
