"""Relationship analysis: finds and enriches code connections for a given chunk.

Business logic lives here; the MCP tool handler is a thin adapter over
RelationshipAnalyzer.analyze_impact().

Graph traversal is fully delegated to GraphQueryEngine — this module never
calls CodeGraphStorage directly.
"""

from __future__ import annotations

import builtins
import dataclasses
import logging
import re
from collections.abc import Callable, Hashable, Iterable
from typing import TYPE_CHECKING, Any

from chunking.language_registry import (
    EXT_TO_LANGUAGE,
    PSEUDO_LANGUAGES,
    can_call,
    extension_key,
)
from graph.graph_queries import GraphQueryEngine, RelationshipEntry, TraversalBudget
from graph.graph_storage import function_node
from graph.schema import (
    EDGE_ATTR_IS_METHOD,
    EDGE_ATTR_REFUSED,
    NODE_ATTR_SPLIT_PART,
    is_phantom_node,
    is_python_method,
)
from search.chunk_id import ChunkId, dedup_key, derive_symbol_hint
from search.exceptions import AmbiguousSymbolError, SearchError, SymbolNotFoundError
from search.filters import (
    matches_directory_filter,
    normalize_path,
    normalize_path_lower,
    unescape_mcp_path,
)
from search.graph_integration import (
    _COMMON_METHODS,
    is_pseudo_language_node,
    prefer_real_language_nodes,
)
from search.graph_view import GraphView
from search.types import BUILTIN_TYPES, ImpactReport


if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


def _chunk_id_path_for_hint(chunk_id: str) -> str:
    """Drive-letter-safe file-path prefix of *chunk_id*, for same-file
    preference comparison against a ``path_hint``.

    A naive ``chunk_id.split(":")[0]`` truncates a Windows absolute path at
    its drive-letter colon (``"F:/proj/a.py:10-20:function:foo"`` -> ``"F"``),
    so the same-file preference below never matches on Windows. Falls back to
    that naive split only when ``derive_symbol_hint`` can't parse *chunk_id*
    (e.g. a nameless module chunk) -- narrower than the preference this
    feeds, so the fallback never widens what counts as a match.
    """
    hint = derive_symbol_hint(chunk_id)
    return hint[0] if hint is not None else chunk_id.split(":")[0]


# ---------------------------------------------------------------------------
# Name matching, shared by find_connections and find_path
# ---------------------------------------------------------------------------

#: Search hits checked for the name when the graph does not have it.
NAME_SEARCH_DEPTH = 30
#: Most chunk_ids a not-found reply or an ``other_matches`` list offers.
MAX_SYMBOL_CANDIDATES = 5
#: Most of those that are the owner itself (``Type`` for ``Type.method``), so a
#: type with many impl blocks cannot crowd the search hits out.
_MAX_OWNER_CANDIDATES = 2
_OWNER_DEFINITION_KINDS = frozenset({"class", "struct", "trait", "interface", "enum"})
#: Whole-file and leftover chunks: they define no symbol a caller could mean.
_NAMELESS_KINDS = frozenset({"module", "module_preamble", "merged"})
#: Chunks that carry the name of a symbol defined in another chunk.
_NOT_A_DEFINITION_KINDS = _NAMELESS_KINDS | {"impl", "include"}

_CALLABLE_KINDS = frozenset(
    {"function", "method", "decorated_definition", "split_block", "template"}
)

#: Links from code whose target is the bare name of a class.
_CLASS_NAME_LINKS = frozenset(
    {"inherits", "implements", "raises", "catches", "instantiates"}
)
#: What a class can extend or implement.
_BASE_KINDS = _OWNER_DEFINITION_KINDS - {"enum"}
_RUST_BASE_KINDS = frozenset({"trait"})


class SharedNameError(Exception):
    """Several symbols have a name: none of them is the answer.

    Attributes:
        chunk_ids: One chunk_id for each of them.
    """

    def __init__(self, chunk_ids: list[str]) -> None:
        super().__init__(f"{len(chunk_ids)} symbols share a name")
        self.chunk_ids = chunk_ids


def qualified_name(chunk_id: str) -> str:
    """The name *chunk_id* carries, with ``::`` written as ``.``.

    A C++ definition outside its class is stored as ``Type::method``.
    """
    hint = derive_symbol_hint(chunk_id)
    name = hint[1] if hint is not None else re.split(r"(?<!:):(?!:)", chunk_id)[-1]
    return name.replace("::", ".")


def _ends_in_name(qualified: str, name: str) -> bool:
    """True if *qualified* is *name* or ends in ``.<name>``."""
    return qualified == name or qualified.endswith(f".{name}")


def name_matches(chunk_id: str, symbol_name: str) -> bool:
    """True if *chunk_id* names *symbol_name*, bare or class-qualified."""
    return _ends_in_name(qualified_name(chunk_id), symbol_name.replace("::", "."))


def name_forms(symbol_name: str) -> list[str]:
    """The name as asked, then with ``::`` written as ``.``.

    Rust and C++ write ``Type::method``; chunk_ids store ``Type.method``.
    """
    if "::" in symbol_name:
        return [symbol_name, symbol_name.replace("::", ".")]
    return [symbol_name]


def nodes_ending_with(graph_storage: Any, symbol_name: str) -> list[str]:
    """Graph node ids ending in ``:<name>`` (bare) or ``.<name>`` (qualified)."""
    return ids_ending_with(GraphView(graph_storage).node_ids(), symbol_name)


def ids_ending_with(ids: Iterable[str], symbol_name: str) -> list[str]:
    """Those of *ids* that end in ``:<name>`` (bare) or ``.<name>`` (qualified)."""
    name = symbol_name.replace("::", ".")
    last = name.rsplit(".", 1)[-1]
    matches: list[str] = []
    for n in ids:
        if not n.endswith(last):
            continue  # cheap test first: there can be many ids
        qualified = qualified_name(n)
        # A node that is only the name is a placeholder, not a chunk.
        if qualified.endswith(f".{name}") or (qualified == name and n != name):
            matches.append(n)
    return matches


def _is_symbol_chunk(chunk_id: str, exclude_dirs: list[str] | None) -> bool:
    """True if *chunk_id* is a chunk that defines a symbol, outside *exclude_dirs*."""
    parsed = ChunkId.parse(chunk_id)
    return (
        parsed is not None
        and parsed.kind not in _NAMELESS_KINDS
        and matches_directory_filter(parsed.file_path, None, exclude_dirs)
    )


def _split_key(chunk_id: str, graph_storage: Any) -> Hashable:
    """One key for all pieces of a split function.

    Overloads share the file and name, and the graph knows the first piece of
    each. The pieces of a GLSL function are told apart by file and name only.
    """
    if graph_storage is not None:
        attrs = GraphView(graph_storage).node_attrs(normalize_path(chunk_id))
        if attrs.get(NODE_ATTR_SPLIT_PART) is not None:
            return function_node(graph_storage, normalize_path(chunk_id))
    return dedup_key(chunk_id)


def _one_per_symbol(chunk_ids: list[str], graph_storage: Any = None) -> list[str]:
    """One chunk_id for each symbol among *chunk_ids*, in their order.

    In one file, two functions with one qualified name are two symbols
    (overloads, ``fmt`` in two trait impls). One symbol are only the parts of a
    split function, and decorated chunks next to their implementation
    (``@overload`` stubs) or next to each other (a property and its setter).
    """
    parsed_ids = []
    for c in chunk_ids:
        parsed = ChunkId.parse(c)
        kind = parsed.kind if parsed is not None else None
        name = (normalize_path_lower(_chunk_id_path_for_hint(c)), qualified_name(c))
        parsed_ids.append((c, kind, name))
    implemented = {
        name
        for _, kind, name in parsed_ids
        if kind in _CALLABLE_KINDS and kind != "decorated_definition"
    }
    by_symbol: dict[Hashable, str] = {}
    for c, kind, name in parsed_ids:
        key: Hashable
        if kind not in _CALLABLE_KINDS:
            key = dedup_key(c)
        elif kind == "split_block":
            key = ("split", _split_key(c, graph_storage))
        elif kind == "decorated_definition":
            if name in implemented:
                continue
            key = ("decorated", name)
        else:
            key = c
        by_symbol.setdefault(key, c)
    return list(by_symbol.values())


def _language_of(chunk_id: str) -> str | None:
    """Language of the chunk's file, by its extension."""
    return EXT_TO_LANGUAGE.get(extension_key(_chunk_id_path_for_hint(chunk_id)))


def _is_prototype(chunk_id: str, result: Any) -> bool:
    """True if the chunk is a C or C++ declaration with no body (``void run(int);``).

    A Rust or C# method with no body is a symbol of its own.
    """
    if _language_of(chunk_id) not in ("c", "cpp"):
        return False
    metadata = getattr(result, "metadata", None)
    text = metadata.get("content_preview") if isinstance(metadata, dict) else None
    return isinstance(text, str) and text.rstrip().endswith(";") and "{" not in text


def _drop_extra_chunks(chunk_ids: list[str], load: Callable[[str], Any]) -> list[str]:
    """*chunk_ids* without those that only seem to be another symbol.

    A graph node whose chunk is gone is dropped, and so is a prototype next to
    its definition. The header often leaves the namespace out, so a qualified
    name can be the end of another. A bare name must be the same name: ``run``
    does not declare ``Worker::run``.
    """
    loaded = {c: result for c in chunk_ids if (result := load(c))}
    if not loaded:
        return chunk_ids
    prototypes = {c for c, result in loaded.items() if _is_prototype(c, result)}
    defined = [qualified_name(c) for c in loaded if c not in prototypes]

    def _is_defined(chunk_id: str) -> bool:
        name = qualified_name(chunk_id)
        return name in defined or any(
            "." in name
            and "." in d
            and (_ends_in_name(d, name) or _ends_in_name(name, d))
            for d in defined
        )

    return [c for c in loaded if c not in prototypes or not _is_defined(c)]


def only_definition(
    chunk_ids: list[str],
    graph_storage: Any,
    path_hint: str | None,
    load: Callable[[str], Any] | None = None,
) -> list[str]:
    """The chunks of the one symbol that *chunk_ids* define.

    Placeholders are no definitions, as in
    ``GraphQueryEngine._bare_name_is_unambiguous``. An impl block and a
    constructor (``Timer.Timer``) are part of their type; see
    ``_one_per_symbol`` for the rest. A definition in *path_hint* wins. *load*
    reads a chunk, and is used only when several symbols seem to be left.

    Raises:
        SharedNameError: Several symbols are left.
    """
    if graph_storage is not None:
        view = GraphView(graph_storage)
        chunk_ids = [c for c in chunk_ids if not is_phantom_node(view.node_attrs(c))]
    if path_hint:
        hint = normalize_path_lower(path_hint)
        chunk_ids = [
            c
            for c in chunk_ids
            if normalize_path_lower(_chunk_id_path_for_hint(c)) == hint
        ] or chunk_ids

    def _defines(chunk_id: str) -> bool:
        parsed = ChunkId.parse(chunk_id)
        return parsed is None or parsed.kind not in _NOT_A_DEFINITION_KINDS

    def _constructs(chunk_id: str) -> bool:
        parts = qualified_name(chunk_id).split(".")
        return len(parts) > 1 and parts[-1] == parts[-2]

    chunk_ids = [c for c in chunk_ids if _defines(c)] or chunk_ids
    chunk_ids = [c for c in chunk_ids if not _constructs(c)] or chunk_ids
    symbols = _one_per_symbol(chunk_ids, graph_storage)
    if len(symbols) > 1 and load is not None:
        chunk_ids = _drop_extra_chunks(chunk_ids, load)
        symbols = _one_per_symbol(chunk_ids, graph_storage)
    if len(symbols) > 1:
        raise SharedNameError(symbols)
    # An @overload stub has no body, so the implementation goes first. When every
    # chunk is decorated the order stays: the first can be a property getter.
    return sorted(chunk_ids, key=lambda c: ":decorated_definition:" in c)


def narrow_to_asked(chunk_ids: list[str], chunk_id: str, symbol_name: str) -> list[str]:
    """The chunks among *chunk_ids* that a *chunk_id* which is gone can mean.

    Only those in its file: the ones with its kind and name, else the ones with
    the full name, else all of them ("a.py:run" means the function run before a
    method A.run). Empty when its file has none.
    """
    hint = derive_symbol_hint(chunk_id)
    if hint is None:
        return []
    path = normalize_path_lower(hint[0])
    in_file = [
        c for c in chunk_ids if normalize_path_lower(_chunk_id_path_for_hint(c)) == path
    ]
    wanted = symbol_name.replace("::", ".")
    return (
        [c for c in in_file if dedup_key(c) == dedup_key(chunk_id)]
        or [c for c in in_file if qualified_name(c) == wanted]
        or in_file
    )


def match_decorated(chunk_ids: list[str], chunk_id: str) -> str | None:
    """Which of several decorated chunks a *chunk_id* which is gone means.

    A property getter and its setter share a file, a kind and a name, and their
    lines move together: the line count tells them apart, the start line does
    not. A *chunk_id* that is one of *chunk_ids* is the answer. None when this
    does not apply (fewer than two such chunks, or a *chunk_id* without a line
    range).

    Raises:
        SharedNameError: No single chunk has the line count of *chunk_id*.
    """
    asked = ChunkId.parse(chunk_id)
    if asked is None or asked.kind != "decorated_definition":
        return None
    same = [c for c in chunk_ids if dedup_key(c) == dedup_key(chunk_id)]
    if chunk_id in same:
        return chunk_id
    if len(same) < 2:
        return None
    fits = [
        c
        for c in same
        if (parsed := ChunkId.parse(c)) and parsed.line_count == asked.line_count
    ]
    if len(fits) != 1:
        raise SharedNameError(same)
    return fits[0]


def symbol_candidates(
    symbol_name: str,
    searcher: Any,
    graph_storage: Any = None,
    exclude_dirs: list[str] | None = None,
) -> list[str]:
    """chunk_ids to offer when *symbol_name* matches nothing.

    The owner's own chunks first (``Type`` for ``Type.method``), then search
    hits in rank order. A split function is listed once. These are suggestions
    for the caller to choose from, never an answer.
    """
    owner_ids: list[str] = []
    parts = name_forms(symbol_name)[-1].split(".")
    if (
        len(parts) > 1
        and graph_storage is not None
        and hasattr(graph_storage, "get_nodes_by_name")
    ):
        owners = [
            cid
            for cid in graph_storage.get_nodes_by_name(parts[-2])
            if _is_symbol_chunk(cid, exclude_dirs)
        ]
        owners.sort(key=lambda c: c.split(":")[2] not in _OWNER_DEFINITION_KINDS)
        owner_ids = owners[:_MAX_OWNER_CANDIDATES]

    filters = {"exclude_dirs": exclude_dirs} if exclude_dirs else None
    try:
        hits = searcher.search(symbol_name, k=10, filters=filters)
        hit_ids = [r.chunk_id for r in hits]
    except Exception as exc:  # noqa: BLE001 - resilience: candidates are optional, the miss is still reported
        logger.debug(f"Candidate search failed for '{symbol_name}': {exc}")
        hit_ids = []

    by_symbol: dict[str, str] = {}
    for cid in owner_ids + [c for c in hit_ids if _is_symbol_chunk(c, exclude_dirs)]:
        by_symbol.setdefault(dedup_key(cid), cid)
    return list(by_symbol.values())[:MAX_SYMBOL_CANDIDATES]


class RelationshipAnalyzer:
    """Analyses the impact radius of code changes."""

    def __init__(
        self,
        searcher: Any,
        graph_engine: GraphQueryEngine | None,
    ) -> None:
        self.searcher = searcher
        self.graph_engine = graph_engine

        if graph_engine is None:
            logger.warning(
                "[INIT] No GraphQueryEngine supplied — relationship queries will be empty"
            )
        else:
            logger.debug(f"[INIT] GraphQueryEngine ready: {graph_engine.get_stats()}")

    @classmethod
    def from_searcher(cls, searcher: Any) -> RelationshipAnalyzer:
        """Convenience constructor: resolve GraphQueryEngine from a HybridSearcher."""
        engine: GraphQueryEngine | None = None
        if hasattr(searcher, "dense_index") and hasattr(
            searcher.dense_index, "graph_storage"
        ):
            engine = GraphQueryEngine(searcher.dense_index.graph_storage)
        elif hasattr(searcher, "graph_storage"):
            engine = GraphQueryEngine(searcher.graph_storage)
        return cls(searcher, engine)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def analyze_impact(
        self,
        chunk_id: str | None = None,
        symbol_name: str | None = None,
        max_depth: int = 3,
        exclude_dirs: list[str] | None = None,
        relationship_types: list[str] | None = None,
        budget: TraversalBudget | None = None,
    ) -> ImpactReport:
        """Analyse the impact radius of changes to a symbol.

        Args:
            chunk_id: Direct chunk ID lookup (preferred).
            symbol_name: Symbol name; it must fit one symbol only.
            max_depth: Maximum depth for caller traversal.
            exclude_dirs: Directories to exclude.
            relationship_types: Edge types to include in the typed
                ``relationships`` sections; None = all. The caller/callee
                lists are always ``calls``-edge only.
            budget: Optional wall-clock limit. Direct callers always finish;
                the indirect traversal and its enrichment stop when it runs
                out, and the report is marked ``truncated``.

        Returns:
            ImpactReport with structured impact data.

        Raises:
            SearchError: If neither chunk_id nor symbol_name is provided,
                or the target cannot be found.
            SymbolNotFoundError: No symbol has the name.
            AmbiguousSymbolError: Several symbols have the name.
        """
        if not chunk_id and not symbol_name:
            raise SearchError("Must provide either chunk_id or symbol_name")

        # Un-double-escape MCP JSON transport encoding before graph queries
        if chunk_id:
            chunk_id = unescape_mcp_path(chunk_id)

        # Step 1: resolve target
        target_result, target_id = self._resolve_target(
            chunk_id, symbol_name, exclude_dirs
        )
        target_result, target_id, others = self._settle_name(
            chunk_id, symbol_name, target_result, target_id, exclude_dirs
        )
        symbol_info = self._extract_symbol_info(target_result, target_id, symbol_name)

        # Step 2+3: inbound `calls` edges up to max_depth → callers.
        # Only real call edges qualify; contains/docked_to/inherits/... neighbours
        # are surfaced in their typed `relationships` sections (Step 5), never as
        # callers. The outbound side (Step 5b) applies the same rule.
        stale_count = 0
        exact_d = recovered_d = ambiguous_d = unresolved_d = 0
        direct_callers: list[dict[str, Any]] = []
        indirect_callers: list[dict[str, Any]] = []

        if self.graph_engine:
            inbound_calls = self.graph_engine.get_relationships(
                target_id,
                direction="inbound",
                relation_types=["calls"],
                max_depth=max_depth,
                budget=budget,
            )
            direct_raw = [e for e in inbound_calls if e.depth == 1]
            indirect_raw = [e for e in inbound_calls if e.depth > 1]

            (
                enriched_direct,
                stale_d,
                exact_d,
                recovered_d,
                ambiguous_d,
                unresolved_d,
            ) = self._enrich_callers(direct_raw, exclude_dirs)
            enriched_indirect, stale_i, *_ = self._enrich_callers(
                indirect_raw, exclude_dirs, budget
            )
            direct_callers = self._dedup_and_sort_edges(enriched_direct)
            indirect_callers = self._dedup_and_sort_edges(enriched_indirect)
            stale_count = stale_d + stale_i

        # Step 4: semantically similar code
        similar_code = self._find_similar(target_id, exclude_dirs)

        # Step 5: graph relationships (inheritance, type usage, imports, …) —
        # every edge type, one hop, both directions. Queried separately from the
        # calls-only caller traversal above.
        graph_relationships: dict[str, list[dict[str, Any]]] = {}
        direct_callees: list[dict[str, Any]] = []
        exact_ce = recovered_ce = ambiguous_ce = unresolved_ce = 0
        if self.graph_engine:
            outbound = self.graph_engine.get_relationships(
                target_id, direction="outbound", max_depth=1
            )
            inbound_1hop = self.graph_engine.get_relationships(
                target_id, direction="inbound", max_depth=1
            )
            graph_relationships = self._build_graph_relationships(
                target_id, inbound_1hop, outbound, exclude_dirs
            )

            # Step 5b: outbound `calls` edges → direct callees (bidirectional).
            # _build_graph_relationships explicitly skips calls edges; pull them here.
            calls_outbound = [e for e in outbound if e.relationship_type == "calls"]
            (
                enriched_callees,
                _stale_ce,
                exact_ce,
                recovered_ce,
                ambiguous_ce,
                unresolved_ce,
            ) = self._enrich_callees(calls_outbound, exclude_dirs, target_id)
            direct_callees = self._dedup_and_sort_edges(enriched_callees)

        # Step 5.5: filter to requested relationship types
        if relationship_types and graph_relationships:
            graph_relationships = self._filter_by_types(
                graph_relationships, relationship_types
            )

        # Step 6: dependency graph
        dependency_graph = self._build_dependency_graph(
            target_id, direct_callers, indirect_callers
        )

        # Step 7: unique files
        unique_files: set[str] = set()
        for item in [symbol_info] + direct_callers + indirect_callers + similar_code:
            path = self._extract_normalized_path(item)
            if path:
                unique_files.add(path)

        # A direct caller by an ambiguous call can be an indirect one too.
        caller_ids = {c["chunk_id"] for c in direct_callers + indirect_callers}
        total_impacted = len(caller_ids) + len(similar_code)

        return ImpactReport(
            symbol=symbol_info,
            chunk_id=target_id,
            direct_callers=direct_callers,
            indirect_callers=indirect_callers,
            similar_code=similar_code,
            total_impacted=total_impacted,
            unique_files=unique_files,
            dependency_graph=dependency_graph,
            relationships=graph_relationships,
            stale_chunk_count=stale_count,
            direct_callers_exact=exact_d if self.graph_engine else 0,
            direct_callers_recovered=recovered_d if self.graph_engine else 0,
            direct_callers_ambiguous=ambiguous_d if self.graph_engine else 0,
            direct_callers_unresolved=unresolved_d,
            direct_callees=direct_callees,
            direct_callees_exact=exact_ce if self.graph_engine else 0,
            direct_callees_recovered=recovered_ce if self.graph_engine else 0,
            direct_callees_ambiguous=ambiguous_ce if self.graph_engine else 0,
            direct_callees_unresolved=unresolved_ce,
            truncated=budget is not None and budget.exhausted,
            depth_reached=(
                budget.depth_reached
                if budget is not None and budget.exhausted
                else None
            ),
            other_match_count=len(others),
            other_matches=others[:MAX_SYMBOL_CANDIDATES],
        )

    # ------------------------------------------------------------------
    # Dedup + sort helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _dedup_and_sort_edges(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Dedup by ``chunk_id`` (keep highest ``resolver_confidence``) and sort
        by ``(-resolver_confidence, chunk_id)``.

        ``_enrich_callers``/``_enrich_callees`` can emit the same ``chunk_id``
        more than once with different provenance — e.g. a symbol-name AST edge
        recovered at 0.5 confidence and a directly-resolved LSP/libcst edge at
        0.9-0.98 pointing at the same target. Graph edge-iteration order is
        otherwise unordered and non-deterministic (it depends on which resolver
        finishes first under the thread pool), so keeping the first-seen entry
        both discards the better provenance and makes output order irreproducible
        run-to-run. Keeping the best-provenance entry per chunk_id and sorting
        explicitly fixes both problems for every consumer of these lists.
        """
        best: dict[str, dict[str, Any]] = {}
        for entry in entries:
            cid = entry.get("chunk_id", "")
            current = best.get(cid)
            if current is None or entry.get("resolver_confidence", 0.5) > current.get(
                "resolver_confidence", 0.5
            ):
                best[cid] = entry
        return sorted(
            best.values(),
            key=lambda e: (-e.get("resolver_confidence", 0.5), e.get("chunk_id", "")),
        )

    # ------------------------------------------------------------------
    # Graph relationship building  (consumes RelationshipEntry lists)
    # ------------------------------------------------------------------

    def _build_graph_relationships(
        self,
        chunk_id: str,
        inbound_1hop: list[RelationshipEntry],
        outbound_1hop: list[RelationshipEntry],
        exclude_dirs: list[str] | None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Build the per-relationship-type dicts from pre-traversed entries.

        Outbound entries → forward fields (parent_classes, uses_types, …).
        Inbound entries  → reverse fields (child_classes, used_as_type_in, …).
        'calls' edges are handled separately (direct/indirect callers) and skipped here.

        A node pair can carry more than one relationship type in parallel (e.g. an
        `implements` edge to a target also reached by a `uses_constant` edge) — each
        entry's ``parallel_edges`` (populated by ``GraphQueryEngine._traverse_*`` from
        ``CodeGraphStorage.get_all_edge_data``) carries every one of them, not just the
        single type the entry happens to be labeled with. Fanning out over
        ``parallel_edges`` here — rather than only reading ``entry.relationship_type``
        — buckets every parallel type instead of just the primary edge's, on both the
        filtered and the unfiltered path.
        """
        from chunking.relationships.relationship_types import (
            get_relationship_field_mapping,
        )

        field_mapping = get_relationship_field_mapping()

        result: dict[str, list[dict[str, Any]]] = {}
        for fwd, rev in field_mapping.values():
            if fwd:
                result[fwd] = []
            if rev:
                result[rev] = []

        def _should_include(file_path: str) -> bool:
            if not file_path:
                return True
            return matches_directory_filter(file_path, None, exclude_dirs)

        logger.debug(
            f"[BUILD_REL] chunk={chunk_id} "
            f"outbound={len(outbound_1hop)} inbound={len(inbound_1hop)}"
        )

        def _fanout(entry: RelationshipEntry) -> list[RelationshipEntry]:
            """One entry per parallel edge type, or just the entry itself when
            ``parallel_edges`` wasn't populated (e.g. hand-built test fixtures)."""
            if not entry.parallel_edges:
                return [entry]
            return [
                dataclasses.replace(
                    entry,
                    relationship_type=d.get("relationship_type", "unknown"),
                    edge_data=d,
                )
                for d in entry.parallel_edges
            ]

        for entry in outbound_1hop:
            for typed_entry in _fanout(entry):
                if typed_entry.relationship_type == "calls":
                    continue
                fwd_field, _ = field_mapping.get(
                    typed_entry.relationship_type, (None, None)
                )
                if not fwd_field or fwd_field not in result:
                    continue
                enriched = self._enrich_forward(typed_entry, _should_include, chunk_id)
                if enriched is not None:
                    result[fwd_field].append(enriched)

        for entry in inbound_1hop:
            for typed_entry in _fanout(entry):
                if typed_entry.relationship_type == "calls":
                    continue
                fwd_field, rev_field = field_mapping.get(
                    typed_entry.relationship_type, (None, None)
                )
                if not rev_field or rev_field not in result:
                    continue
                enriched = self._enrich_reverse(typed_entry, _should_include)
                if enriched is None:
                    continue
                # Symmetric relationships (fwd_field == rev_field, e.g. shares_tag)
                # are stored as one edge per direction, so the same peer arrives
                # once outbound and once inbound. Report each peer once.
                if fwd_field == rev_field and enriched.get("chunk_id") in {
                    e.get("chunk_id") for e in result[rev_field]
                }:
                    continue
                result[rev_field].append(enriched)

        return result

    def _enrich_forward(
        self,
        entry: RelationshipEntry,
        should_include: Any,
        source_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Enrich an outbound RelationshipEntry with metadata from the searcher.

        *source_id* is the chunk that the link starts at.
        """
        rel_type = entry.relationship_type
        target = entry.chunk_id  # symbol name for uses_type/imports; chunk_id otherwise
        edge_data = entry.edge_data
        line = edge_data.get("line_number") or edge_data.get("line", 0)
        confidence = edge_data.get("confidence", 1.0)

        if rel_type in ("uses_type", "imports"):
            if rel_type == "uses_type" and target in BUILTIN_TYPES:
                if not should_include(""):
                    return None
                return {
                    "chunk_id": "",
                    "target_name": target,
                    "relationship_type": rel_type,
                    "file": "",
                    "lines": "",
                    "kind": "builtin",
                    "line": line,
                    "confidence": confidence,
                    "metadata": edge_data.get("metadata", {}),
                    "note": "Python builtin type (not searchable)",
                }

            resolved = self._resolve_type_chunk(target)
            if resolved:
                file_path = getattr(resolved, "file_path", "") or getattr(
                    resolved, "relative_path", ""
                )
                if not should_include(file_path):
                    return None
                return {
                    "chunk_id": resolved.chunk_id,
                    "target_name": target,
                    "relationship_type": rel_type,
                    "file": file_path,
                    "lines": (
                        f"{getattr(resolved, 'start_line', 0)}"
                        f"-{getattr(resolved, 'end_line', 0)}"
                    ),
                    "kind": getattr(resolved, "chunk_type", "unknown"),
                    "line": line,
                    "confidence": confidence,
                    "metadata": edge_data.get("metadata", {}),
                }
            else:
                if not should_include(""):
                    return None
                return {
                    "chunk_id": "",
                    "target_name": target,
                    "relationship_type": rel_type,
                    "file": "",
                    "lines": "",
                    "kind": "external",
                    "line": line,
                    "confidence": confidence,
                    "metadata": edge_data.get("metadata", {}),
                    "note": "Type not found in index (external or built-in)",
                }

        # All other outbound types (inherits, decorates, raises, …)
        result_obj, found_id = self.searcher.get_by_chunk_id(target), target
        same_name: list[str] | None = None
        if not result_obj and rel_type in _CLASS_NAME_LINKS:
            language, itself = _language_of(source_id or ""), None
            kinds = _OWNER_DEFINITION_KINDS
            if rel_type in ("inherits", "implements"):
                # A class is never its own base: "class Foo(Foo)" extends another
                # Foo. "impl Drop for X" never means a struct Drop.
                itself = source_id
                kinds = _RUST_BASE_KINDS if language == "rust" else _BASE_KINDS
            try:
                found = self._class_named(target, language, kinds, itself)
            except SharedNameError as shared:
                found, same_name = None, shared.chunk_ids
            if found is not None:
                result_obj, found_id = found
        if result_obj:
            info = self._extract_result_info(result_obj, found_id)
            if not should_include(info.get("file", "")):
                return None
            info.update(
                {
                    "target_name": edge_data.get("target_name", target.split(":")[-1]),
                    "relationship_type": rel_type,
                    "line": line,
                    "confidence": confidence,
                }
            )
            if found_id != target:
                # An import or a namespace can mean another class of this name.
                info["note"] = "Found by name only"
            return info

        candidates = [
            c for c in same_name or () if should_include(_chunk_id_path_for_hint(c))
        ]
        if not should_include("") or (same_name and not candidates):
            return None
        missing = {
            "chunk_id": "",
            "target_name": target,
            "relationship_type": rel_type,
            "line": line,
            "confidence": confidence,
            "note": "External or builtin type (not in index)",
            "resolvable": False,
        }
        if candidates:
            missing["note"] = "Several classes in the index have this name"
            missing["candidates"] = candidates[:MAX_SYMBOL_CANDIDATES]
        return missing

    def _class_named(
        self,
        name: str,
        language: str | None,
        kinds: frozenset[str],
        itself: str | None = None,
    ) -> tuple[Any, str] | None:
        """The one class of *kinds* with this *name* that code in *language* can use.

        *name* is as the link holds it. ``lib.Base`` finds nothing, because the
        index does not say which file ``lib`` is. *itself* is no answer.

        Raises:
            SharedNameError: Several classes have the name.
        """
        storage = self._graph_storage()
        if storage is None:
            return None
        if language in (None, "python") and hasattr(builtins, name):
            return None
        # A specialization has its own name (Base<int>); else its template counts.
        for form in dict.fromkeys([name, re.sub(r"<.*>$", "", name)]):
            classes = [
                c
                for c in storage.get_nodes_by_name(
                    form, exclude_languages=PSEUDO_LANGUAGES
                )
                if c != itself
                and can_call(language, _language_of(c))
                and self._defines_class(c, kinds)
            ]
            classes = only_definition(
                classes, storage, None, self.searcher.get_by_chunk_id
            )
            found = self._first_loadable(storage, classes, True, None)
            if found is not None:
                return found
        return None

    def _defines_class(self, chunk_id: str, kinds: frozenset[str]) -> bool:
        """True when the chunk is a type of *kinds* or a decorated class."""
        parsed = ChunkId.parse(chunk_id)
        if parsed is None or parsed.kind != "decorated_definition":
            return parsed is not None and parsed.kind in kinds
        metadata = getattr(self.searcher.get_by_chunk_id(chunk_id), "metadata", None)
        text = metadata.get("content_preview") if isinstance(metadata, dict) else None
        first = re.search(r"^\s*(?:async\s+)?(def|class)\s", str(text or ""), re.M)
        if first:
            return first[1] == "class"
        # Long decorators can fill the stored text. Only a class has members.
        return self.graph_engine is not None and bool(
            self.graph_engine.get_relationships(
                chunk_id, direction="outbound", relation_types=["contains"]
            )
        )

    def _enrich_reverse(
        self,
        entry: RelationshipEntry,
        should_include: Any,
    ) -> dict[str, Any] | None:
        """Enrich an inbound (non-`calls`) RelationshipEntry from the searcher."""
        source = entry.chunk_id
        edge_data = entry.edge_data
        line = edge_data.get("line_number") or edge_data.get("line", 0)
        confidence = edge_data.get("confidence", 1.0)

        source_result = self.searcher.get_by_chunk_id(source)
        if source_result:
            info = self._extract_result_info(source_result, source)
            if not should_include(info.get("file", "")):
                return None
            info.update(
                {
                    "source_name": edge_data.get("source_id", source).split(":")[-1],
                    "relationship_type": entry.relationship_type,
                    "line": line,
                    "confidence": confidence,
                }
            )
            return info

        logger.debug(
            f"Could not find chunk for source {source} in reverse relationship"
        )
        if not should_include(""):
            return None
        return {
            "source_chunk_id": "",
            "relationship_type": entry.relationship_type,
            "line": line,
            "confidence": confidence,
            "note": "Source chunk not found in index",
            "resolvable": False,
        }

    def _enrich_callers(
        self,
        entries: list[RelationshipEntry],
        exclude_dirs: list[str] | None,
        budget: TraversalBudget | None = None,
    ) -> tuple[list[dict[str, Any]], int, int, int, int, int]:
        """Convert inbound `calls` RelationshipEntry objects to caller dicts.

        With a *budget*, enrichment stops at the first entry after it expired
        and marks it exhausted; the entries enriched so far are returned.

        On exact lookup miss, retries via the Tier 1→2 symbol-resolution cascade
        (_resolve_by_symbol) instead of silently discarding graph-found callers.
        Callers are tagged with ``confidence``:
          - ``"exact"``     — found directly by chunk_id; edge was unambiguous
          - ``"recovered"`` — exact lookup missed (line-range drift / split_block
                              divergence), but re-resolution by symbol succeeded
          - ``"ambiguous"`` — stored as ambiguous at indexing time (Phase 2 edges),
                              or a call between this caller and the target is
                              (``RelationshipEntry.uncertain``)

        Returns:
            (callers, stale_count, exact_count, recovered_count, ambiguous_count,
            unresolved_count); unresolved entries are also in stale_count
        """
        callers: list[dict[str, Any]] = []
        stale = 0
        exact_count = 0
        recovered_count = 0
        ambiguous_count = 0
        unresolved = 0

        for entry in entries:
            if budget is not None and budget.expired():
                budget.exhausted = True
                # Entries from this one on are dropped: the report is complete
                # only for the depths before this entry's.
                budget.depth_reached = min(budget.depth_reached, entry.depth - 1)
                break
            caller_id = entry.chunk_id
            # Edge-level confidence may be stored at indexing time (e.g. "ambiguous")
            edge_confidence: str | None = entry.edge_data.get("confidence")
            resolver_source: str = entry.edge_data.get("resolver_source", "ast")
            resolver_confidence: float = entry.edge_data.get("resolver_confidence", 0.5)

            result = self.searcher.get_by_chunk_id(caller_id)
            if result:
                assigned_confidence = edge_confidence if edge_confidence else "exact"
                if entry.uncertain:
                    assigned_confidence = "ambiguous"
                d = self._result_to_dict(result, caller_id)
                d["confidence"] = assigned_confidence
                d["resolver_source"] = resolver_source
                d["resolver_confidence"] = resolver_confidence
                file_path = (
                    caller_id.split(":")[0] if ":" in caller_id else d.get("file", "")
                )
                if matches_directory_filter(file_path, None, exclude_dirs):
                    callers.append(d)
                    if assigned_confidence == "ambiguous":
                        ambiguous_count += 1
                    else:
                        exact_count += 1
            else:
                # Exact lookup missed — likely line-range drift after incremental
                # reindex, split_block fragmentation, or graph/metadata divergence.
                # Derive the symbol name and retry via Tier 1→2 resolution cascade.
                recovered, shared = self._recover_edge_end(caller_id, exclude_dirs)
                unresolved += shared
                if recovered is not None:
                    result2, cid2 = recovered
                    d = self._result_to_dict(result2, cid2)
                    d["confidence"] = "ambiguous" if entry.uncertain else "recovered"
                    d["original_chunk_id"] = caller_id
                    d["resolver_source"] = resolver_source
                    d["resolver_confidence"] = resolver_confidence
                    file_path = cid2.split(":")[0] if ":" in cid2 else d.get("file", "")
                    if matches_directory_filter(file_path, None, exclude_dirs):
                        callers.append(d)
                        if entry.uncertain:
                            ambiguous_count += 1
                        else:
                            recovered_count += 1
                        logger.debug(
                            f"[ENRICH_CALLERS] Recovered stale '{caller_id}' → '{cid2}'"
                        )
                    else:
                        stale += 1
                else:
                    stale += 1
        if stale:
            logger.info(
                f"[ENRICH_CALLERS] {stale} of {len(entries)} chunk_ids unresolvable"
            )
        return (
            callers,
            stale,
            exact_count,
            recovered_count,
            ambiguous_count,
            unresolved,
        )

    def _enrich_callees(
        self,
        entries: list[RelationshipEntry],
        exclude_dirs: list[str] | None,
        caller_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, int, int, int, int]:
        """Convert outbound ``calls`` RelationshipEntry objects to enriched callee dicts.

        Mirrors :meth:`_enrich_callers` for the outbound direction.  For each entry the
        ``chunk_id`` field is the *callee* node (a full chunk_id for pyan/libcst-resolved
        edges, or a symbol name for in-house AST edges).

        On exact lookup miss, retries via the Tier 1→2 symbol-resolution cascade
        (:meth:`_resolve_by_symbol`) so that symbol-name callee nodes from the in-house
        extractor are still surfaced when they can be re-resolved.  Callees are tagged
        with ``confidence``:
          - ``"exact"``     — found directly by chunk_id; edge was unambiguous
          - ``"recovered"`` — symbol-name node re-resolved by ``_resolve_by_symbol``
          - ``"ambiguous"`` — stored as ambiguous at indexing time

        Each dict also includes ``resolver_source`` and ``resolver_confidence`` from the
        edge's provenance data (populated when the edge was injected by a named resolver).

        A symbol that the language of *caller_id* cannot call is not recovered.

        Returns:
            (callees, stale_count, exact_count, recovered_count, ambiguous_count,
            unresolved_count); unresolved entries are also in stale_count
        """
        callees: list[dict[str, Any]] = []
        stale = 0
        exact_count = 0
        recovered_count = 0
        ambiguous_count = 0
        unresolved = 0

        for entry in entries:
            callee_id = entry.chunk_id
            edge_confidence: str | None = entry.edge_data.get("confidence")
            resolver_source: str = entry.edge_data.get("resolver_source", "ast")
            resolver_confidence: float = entry.edge_data.get("resolver_confidence", 0.5)

            # warn_on_miss=False: callee_id may be a bare symbol name rather than a
            # real chunk_id (see the recovery cascade below) -- a miss here is
            # expected control flow, not a defect, so it should not WARN.
            result = self.searcher.get_by_chunk_id(callee_id, warn_on_miss=False)
            if result:
                assigned_confidence = edge_confidence if edge_confidence else "exact"
                d = self._result_to_dict(result, callee_id)
                d["confidence"] = assigned_confidence
                d["resolver_source"] = resolver_source
                d["resolver_confidence"] = resolver_confidence
                file_path = (
                    callee_id.split(":")[0] if ":" in callee_id else d.get("file", "")
                )
                if matches_directory_filter(file_path, None, exclude_dirs):
                    callees.append(d)
                    if assigned_confidence == "ambiguous":
                        ambiguous_count += 1
                    else:
                        exact_count += 1
            else:
                # Callee may be stored as a symbol name (in-house AST edges) or a
                # stale/drifted chunk_id.  Derive the symbol and retry via the cascade.
                # A refused call means something outside the index, not a chunk
                # that happens to have that name.
                recovered, shared = (
                    (None, False)
                    if entry.edge_data.get(EDGE_ATTR_REFUSED)
                    else self._recover_edge_end(callee_id, exclude_dirs)
                )
                unresolved += shared
                if (
                    recovered is not None
                    and caller_id
                    and not can_call(
                        _language_of(caller_id), _language_of(recovered[1])
                    )
                ):
                    recovered = None
                if (
                    recovered is not None
                    and ":" not in callee_id
                    and entry.edge_data.get(EDGE_ATTR_IS_METHOD) is False
                    and self._is_python_method(recovered[1])
                ):
                    recovered = None  # "close()" does not call a method "close"
                if recovered is not None:
                    result2, cid2 = recovered
                    d = self._result_to_dict(result2, cid2)
                    d["confidence"] = "recovered"
                    d["original_chunk_id"] = callee_id
                    d["resolver_source"] = resolver_source
                    d["resolver_confidence"] = resolver_confidence
                    file_path = cid2.split(":")[0] if ":" in cid2 else d.get("file", "")
                    if matches_directory_filter(file_path, None, exclude_dirs):
                        callees.append(d)
                        recovered_count += 1
                        logger.debug(
                            f"[ENRICH_CALLEES] Recovered stale '{callee_id}' → '{cid2}'"
                        )
                    else:
                        stale += 1
                else:
                    stale += 1
        if stale:
            logger.info(
                f"[ENRICH_CALLEES] {stale} of {len(entries)} chunk_ids unresolvable"
            )
        return (
            callees,
            stale,
            exact_count,
            recovered_count,
            ambiguous_count,
            unresolved,
        )

    def _is_python_method(self, chunk_id: str) -> bool:
        storage = self._graph_storage()
        return storage is not None and is_python_method(
            chunk_id, GraphView(storage).node_attrs(chunk_id) or {}
        )

    def _recover_edge_end(
        self, node_id: str, exclude_dirs: list[str] | None
    ) -> tuple[tuple[Any, str] | None, bool]:
        """The chunk a call edge means when its *node_id* is no chunk in the index.

        *node_id* is a bare name (a call the index could not bind) or a chunk_id
        whose lines have moved. Returns ``(found, shared)``: ``shared`` is True
        when several symbols have the name, so that naming one would be a guess.
        """
        # Single colons only: C++ writes a call to another namespace "ns::name".
        written = symbol = re.split(r"(?<!:):(?!:)", node_id)[-1]
        # A call can write template arguments that the chunk's name does not have
        # (Foo<int>::bar). The "<" of operator<< is part of the name, so stripping
        # stops at that word; "operator_count" is no operator.
        operator = re.search(r"(?<!\w)operator(?!\w)", symbol)
        cut = operator.start() if operator else len(symbol)
        head, stripped = symbol[:cut], 1
        while stripped:
            head, stripped = re.subn(r"<[^<>]*>", "", head)
        symbol = head + symbol[cut:]
        # Builtins and common method names stay unresolved, as at index time
        # (graph_integration._resolve_call_target): len() or append() is not a
        # project function that happens to have that name. "fs::open" is not
        # such a name: only a definition with its qualifier matches it.
        if hasattr(builtins, symbol) or symbol in _COMMON_METHODS:
            return None, False
        parts = symbol.split("::")
        parsed = ChunkId.parse(node_id)
        # A chunk name keeps only the innermost parent, so "b::C::m" is looked
        # up as "b.C.m", then "C.m". A qualified call never falls back to "m".
        names = [".".join(parts[i:]) for i in range(max(len(parts) - 1, 1))]
        if parsed is not None and written != symbol:
            # A chunk_id has the name as the chunk has it. A specialization
            # (grow<int>) is another function than its template (grow).
            specialization = operator is None and written.endswith(">")
            names = [written] if specialization else [written, *names]
        for name in names:
            try:
                found = self._resolve_by_symbol(
                    name,
                    exclude_dirs,
                    strict_name_match=True,
                    path_hint=parsed.file_path if parsed else None,
                )
            except SharedNameError:
                return None, True
            if found is not None:
                return found, False
        return None, False

    # ------------------------------------------------------------------
    # Target resolution
    # ------------------------------------------------------------------

    def _resolve_by_symbol(
        self,
        symbol_name: str,
        exclude_dirs: list[str] | None,
        strict_name_match: bool = False,
        path_hint: str | None = None,
    ) -> tuple[Any, str] | None:
        """Resolve a symbol name to (result, chunk_id) via the Tier 1→2 cascade.

        Unlike _resolve_target, returns ``None`` on failure instead of raising
        ``SearchError``.  Extracted for reuse in _enrich_callers fallback so that
        stale/drifted caller IDs can be re-resolved by symbol rather than dropped.

        Tiers:
          1. Graph exact-name lookup + suffix scan (":<name>" / ".<name>").
          2. ``strict_name_match``: every chunk_id of the index with that name.
             Else semantic search, keeping only hits with that name.

        Neither tier ever returns a symbol with another name.

        Args:
            strict_name_match: Set by the edge-recovery callers
                (_enrich_callers/_enrich_callees): pseudo-language nodes are
                then never candidates (ADR-0062), and a name that several
                symbols share raises ``SharedNameError``. The default is for user
                lookups, which keep them reachable and also run the suffix scan
                when the name index holds no loadable chunk.
            path_hint: File path recovered alongside symbol_name (from a stale or
                shorthand chunk_id) — a same-file *preference*, not a filter. Many
                symbol names are defined in multiple files (e.g. ``onValueChange``
                across TouchDesigner extensions), so without this a stale ID for a
                common name can silently re-resolve to an unrelated file. Both
                tiers stable-sort matches so a same-file candidate wins ties;
                candidates outside path_hint remain reachable, just ranked after.
        """
        # Tier 1: graph exact-name lookup + suffix scan
        graph_storage = self._graph_storage()
        hint_path = normalize_path_lower(path_hint) if path_hint else None

        def _wanted(node_id: str) -> bool:
            # An excluded chunk must not keep the search tier from running. The
            # file that a chunk_id names is never excluded.
            if not exclude_dirs or ChunkId.parse(node_id) is None:
                return True
            path = _chunk_id_path_for_hint(node_id)
            return normalize_path_lower(path) == hint_path or matches_directory_filter(
                path, None, exclude_dirs
            )

        if graph_storage is not None and hasattr(graph_storage, "get_nodes_by_name"):
            # Name-resolution fence (ADR-0062): the strict path recovers
            # call-graph edges, so a TD operator named like a Python symbol
            # must never be a candidate. The lenient path (user symbol
            # queries) keeps pseudo-language nodes reachable but orders them
            # after real code.
            if strict_name_match:
                matches = graph_storage.get_nodes_by_name(
                    symbol_name, exclude_languages=PSEUDO_LANGUAGES
                )
            else:
                matches = graph_storage.get_nodes_by_name(symbol_name)
            matches = [n for n in matches if _wanted(n)]
            scanned = not matches
            if scanned:
                matches = [
                    n
                    for n in nodes_ending_with(graph_storage, symbol_name)
                    if _wanted(n)
                ]
                if strict_name_match:
                    matches = [
                        n
                        for n in matches
                        if not is_pseudo_language_node(graph_storage, n)
                    ]
            if strict_name_match:
                matches = only_definition(
                    matches, graph_storage, path_hint, self.searcher.get_by_chunk_id
                )
            found = self._first_loadable(
                graph_storage, matches, strict_name_match, path_hint
            )
            if found is None and not scanned and not strict_name_match:
                # The name index can hold only a placeholder ("Type.method" from
                # an unresolved self call) while the real chunk ends in the name.
                found = self._first_loadable(
                    graph_storage,
                    [
                        n
                        for n in nodes_ending_with(graph_storage, symbol_name)
                        if _wanted(n)
                    ],
                    strict_name_match,
                    path_hint,
                )
            if found is not None:
                logger.debug(
                    f"[RESOLVE_SYM] '{symbol_name}' → '{found[1]}' (graph_lookup)"
                )
                return found

        if strict_name_match:
            # Most edge ends without a chunk are names from outside the project
            # (``startswith``). A search costs seconds for each and sees 30 hits;
            # the chunk_ids show at once whether the index has the name. A file
            # with the name (module chunk) is not what a call means.
            matches = only_definition(
                [
                    c
                    for c in ids_ending_with(self.searcher.chunk_ids, symbol_name)
                    if _wanted(c)
                    and _is_symbol_chunk(c, None)
                    and not (
                        graph_storage is not None
                        and is_pseudo_language_node(graph_storage, c)
                    )
                ],
                graph_storage,
                path_hint,
                self.searcher.get_by_chunk_id,
            )
            return self._first_loadable(
                graph_storage, matches, strict_name_match, path_hint
            )

        # Tier 2: semantic search fallback
        filters = {"exclude_dirs": exclude_dirs} if exclude_dirs else None
        try:
            results = self.searcher.search(
                symbol_name, k=NAME_SEARCH_DEPTH, filters=filters
            )
        except Exception as exc:  # noqa: BLE001 - resilience: Tier 2 semantic search fallback, resolution returns None
            logger.debug(f"Tier 2 semantic search failed for '{symbol_name}': {exc}")
            return None
        candidates = [
            r for r in results if name_matches(getattr(r, "chunk_id", ""), symbol_name)
        ]
        if not candidates:
            # Don't guess: the nearest search hit is another symbol.
            return None
        only = only_definition(
            [r.chunk_id for r in candidates],
            None,
            path_hint,
            self.searcher.get_by_chunk_id,
        )
        candidates.sort(key=lambda r: r.chunk_id != only[0])

        best = candidates[0]
        cid = best.chunk_id
        logger.debug(
            f"[RESOLVE_SYM] '{symbol_name}' → '{cid}' "
            f"(semantic, {len(candidates)} candidates)"
        )
        return best, cid

    def _resolve_target(
        self,
        chunk_id: str | None,
        symbol_name: str | None,
        exclude_dirs: list[str] | None,
    ) -> tuple[Any, str]:
        path_hint: str | None = None
        if chunk_id:
            result = self.searcher.get_by_chunk_id(chunk_id)
            if result:
                return result, chunk_id
            # Chunk not found. Two cases share this path:
            #   1. Stale ID — the index was incrementally reindexed and the line
            #      range has drifted (e.g. after editing a file, `path:339-342:
            #      method:Cls.m` becomes `path:350-353:method:Cls.m` but the old
            #      node survives in the call graph).
            #   2. Shorthand — an agent passed `"file.py:symbol"` instead of the
            #      full canonical form documented in the tool schema.
            # Both cases carry a derivable (file_path, symbol_name); fall through
            # to the Tier 1→2 symbol-resolution block below, using the recovered
            # path as a same-file preference so a common symbol name (e.g. a
            # TouchDesigner callback defined in 100+ files) doesn't silently
            # re-resolve to the wrong file.
            hint = derive_symbol_hint(chunk_id)
            if hint is not None:
                path_hint, derived_symbol = hint
                # An explicit symbol_name argument is more trustworthy than one
                # derived from a malformed chunk_id — don't overwrite it.
                symbol_name = symbol_name or derived_symbol
                logger.warning(
                    f"[RESOLVE] chunk_id '{chunk_id}' not in index; "
                    f"retrying by symbol '{symbol_name}' in '{path_hint}'"
                )
            else:
                raise SearchError(
                    f"Chunk not found: {chunk_id}. Expected "
                    f"'path:start-end:type:name' from search_code results, "
                    f"or pass symbol_name= instead."
                )

        # Delegate Tier 1→2 cascade to shared helper; raise on failure.
        if symbol_name is None:
            raise SearchError(
                "No chunk_id or symbol_name provided for target resolution"
            )
        for name in name_forms(symbol_name):
            try:
                resolved = self._resolve_by_symbol(
                    name, exclude_dirs, path_hint=path_hint
                )
            except SharedNameError as shared:
                raise self._ambiguous(symbol_name, shared) from None
            if resolved is not None:
                return resolved
        raise self._not_found(symbol_name, exclude_dirs)

    def _graph_storage(self) -> Any:
        """The code graph behind the engine or the searcher, else None."""
        storage = None
        if self.graph_engine is not None:
            storage = getattr(self.graph_engine, "storage", None)
        if storage is None and hasattr(self.searcher, "dense_index"):
            storage = getattr(self.searcher.dense_index, "graph_storage", None)
        return storage

    def _first_loadable(
        self,
        graph_storage: Any,
        chunk_ids: list[str],
        strict_name_match: bool,
        path_hint: str | None,
    ) -> tuple[Any, str] | None:
        """The first of *chunk_ids* the searcher can load, in preference order."""
        if not strict_name_match:
            chunk_ids = prefer_real_language_nodes(graph_storage, chunk_ids)
        if path_hint:
            # Stable sort: same-file candidates win ties without disturbing
            # the pseudo-language ordering just established above.
            hint = normalize_path_lower(path_hint)
            chunk_ids = sorted(
                chunk_ids,
                key=lambda cid: (
                    normalize_path_lower(_chunk_id_path_for_hint(cid)) != hint
                ),
            )
        for cid in chunk_ids:
            result = self.searcher.get_by_chunk_id(cid)
            if result:
                return result, cid
        return None

    def _settle_name(
        self,
        chunk_id: str | None,
        symbol_name: str | None,
        found: Any,
        found_id: str,
        exclude_dirs: list[str] | None,
    ) -> tuple[Any, str, list[str]]:
        """Check that the name the target was found by fits one symbol only.

        A chunk_id that is gone names one symbol when the index still has its
        file, kind and name. When only its file has the name, the other files do
        not count.

        Returns:
            The target, its chunk_id, and the other chunks with its name that
            are not symbols of their own (the impl blocks of a struct, overload
            stubs, a prototype, a TouchDesigner operator next to real code).

        Raises:
            AmbiguousSymbolError: Several symbols have the name.
            SymbolNotFoundError: Only an excluded folder has the name.
        """
        if chunk_id == found_id:
            return found, found_id, []
        hint = derive_symbol_hint(chunk_id) if chunk_id else None
        asked_name = symbol_name or (hint[1] if hint else None)
        if asked_name is None:
            return found, found_id, []

        in_file: list[str] = []
        if chunk_id and hint:
            # exclude_dirs does not apply to the file that was asked for.
            in_file = narrow_to_asked(
                self._same_name_chunks(asked_name, None), chunk_id, asked_name
            )
            if in_file and dedup_key(in_file[0]) == dedup_key(chunk_id):
                # Two overloads share the file, kind and name: that is no answer.
                siblings: list[str] = []
                try:
                    first = match_decorated(in_file, chunk_id)
                    if first is not None:
                        siblings = [c for c in in_file if c != first]
                    else:
                        first = only_definition(
                            in_file,
                            self._graph_storage(),
                            None,
                            self.searcher.get_by_chunk_id,
                        )[0]
                except SharedNameError as shared:
                    raise self._ambiguous(asked_name, shared) from None
                return self.searcher.get_by_chunk_id(first), first, siblings

        pool = in_file or self._same_name_chunks(asked_name, exclude_dirs)
        if not pool:
            if matches_directory_filter(
                _chunk_id_path_for_hint(found_id), None, exclude_dirs
            ):
                return found, found_id, []
            raise self._not_found(asked_name, exclude_dirs)

        graph_storage = self._graph_storage()
        real_code = [c for c in pool if not is_pseudo_language_node(graph_storage, c)]
        try:
            definitions = only_definition(
                real_code or pool,
                graph_storage,
                None,
                self.searcher.get_by_chunk_id,
            )
        except SharedNameError as shared:
            raise self._ambiguous(asked_name, shared) from None
        if found_id != definitions[0]:
            # The first match was in an excluded folder, or only a part of the type.
            found_id = definitions[0]
            found = self.searcher.get_by_chunk_id(found_id)

        def _part_key(c: str) -> Hashable:
            # The parts of a split function are listed once.
            return _split_key(c, graph_storage) if ":split_block:" in c else c

        others: dict[Hashable, str] = {}
        for c in pool:
            others.setdefault(_part_key(c), c)
        others.pop(_part_key(found_id), None)
        return found, found_id, list(others.values())

    def _not_found(
        self, symbol_name: str, exclude_dirs: list[str] | None
    ) -> SymbolNotFoundError:
        return SymbolNotFoundError(
            symbol_name,
            symbol_candidates(
                symbol_name, self.searcher, self._graph_storage(), exclude_dirs
            ),
        )

    @staticmethod
    def _ambiguous(symbol_name: str, shared: SharedNameError) -> AmbiguousSymbolError:
        return AmbiguousSymbolError(
            symbol_name,
            shared.chunk_ids[:MAX_SYMBOL_CANDIDATES],
            len(shared.chunk_ids),
        )

    def _same_name_chunks(
        self, symbol_name: str, exclude_dirs: list[str] | None
    ) -> list[str]:
        """Every loadable symbol chunk with that name, outside *exclude_dirs*."""
        graph_storage = self._graph_storage()
        if graph_storage is None or not hasattr(graph_storage, "get_nodes_by_name"):
            return []
        view = GraphView(graph_storage)
        name = name_forms(symbol_name)[-1]
        chunk_ids = dict.fromkeys(
            graph_storage.get_nodes_by_name(name)
            + nodes_ending_with(graph_storage, name)
        )
        return [
            cid
            for cid in chunk_ids
            if _is_symbol_chunk(cid, exclude_dirs)
            and not is_phantom_node(view.node_attrs(cid))
            and self.searcher.get_by_chunk_id(cid)
        ]

    # ------------------------------------------------------------------
    # Type resolution
    # ------------------------------------------------------------------

    def _resolve_type_chunk(self, target: str) -> Any | None:
        """Resolve a type/module name to a chunk via the searcher."""
        try:
            search_results = self.searcher.search(target, k=4)
            for sr in search_results:
                sr_name = sr.chunk_id.split(":")[-1] if hasattr(sr, "chunk_id") else ""
                sr_type = getattr(sr, "chunk_type", "")
                if sr_name == target and sr_type in (
                    "class",
                    "type_definition",
                    "interface",
                ):
                    return sr
            for sr in search_results:
                sr_name = sr.chunk_id.split(":")[-1] if hasattr(sr, "chunk_id") else ""
                if sr_name == target:
                    return sr
        except Exception as exc:  # noqa: BLE001 - resilience: type resolution search failure, returns None
            logger.debug(f"Failed to resolve type {target}: {exc}")
        return None

    # ------------------------------------------------------------------
    # Similar-code search
    # ------------------------------------------------------------------

    def _find_similar(
        self, target_id: str, exclude_dirs: list[str] | None
    ) -> list[dict[str, Any]]:
        similar: list[dict[str, Any]] = []
        try:
            similar_results = self.searcher.find_similar_to_chunk(
                target_id, k=10, rerank=True
            )
            for result in similar_results:
                result_id = result.chunk_id
                file_path = result.metadata.get("relative_path", "")
                if result_id == target_id:
                    continue
                if not matches_directory_filter(file_path, None, exclude_dirs):
                    continue
                try:
                    final_score = (
                        round(float(result.score), 2)
                        if result.score is not None
                        else 0.0
                    )
                except (TypeError, ValueError):
                    final_score = 0.0
                similar.append(
                    {
                        "chunk_id": result_id,
                        "file": normalize_path(file_path) if file_path else "",
                        "lines": f"{result.metadata.get('start_line', 0)}-{result.metadata.get('end_line', 0)}",
                        "kind": result.metadata.get("chunk_type", "unknown"),
                        "score": final_score,
                    }
                )
        except Exception as exc:  # noqa: BLE001 - resilience: similar-code search failure, returns partial/empty list
            logger.warning(f"Failed to find similar code: {exc}")
        return similar

    # ------------------------------------------------------------------
    # Post-processing helpers
    # ------------------------------------------------------------------

    def _filter_by_types(
        self,
        graph_relationships: dict[str, list[dict[str, Any]]],
        relationship_types: list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        from chunking.relationships.relationship_types import (
            get_relationship_field_mapping,
        )

        field_mapping = get_relationship_field_mapping()
        allowed: set[str] = set()
        for rel_type in relationship_types:
            fwd, rev = field_mapping.get(rel_type, (None, None))
            if fwd:
                allowed.add(fwd)
            if rev:
                allowed.add(rev)
        return {k: v for k, v in graph_relationships.items() if k in allowed}

    def _build_dependency_graph(
        self,
        target_id: str,
        direct_callers: list[dict[str, Any]],
        indirect_callers: list[dict[str, Any]],
    ) -> dict[str, list[str]]:
        dep: dict[str, list[str]] = {target_id: [c["chunk_id"] for c in direct_callers]}
        for caller in direct_callers:
            caller_id = caller["chunk_id"]
            caller_callers = [
                c["chunk_id"]
                for c in indirect_callers
                if self._is_caller_of(c["chunk_id"], caller_id)
            ]
            if caller_callers:
                dep[caller_id] = caller_callers
        return dep

    def _is_caller_of(self, potential_caller_id: str, callee_id: str) -> bool:
        if not self.graph_engine or not potential_caller_id:
            return False
        callees = self.graph_engine.get_direct_successors(potential_caller_id)
        callee_symbol = callee_id.split(":")[-1] if ":" in callee_id else callee_id
        return callee_id in callees or callee_symbol in callees

    # ------------------------------------------------------------------
    # Result → dict adapters  (handles both SearchResult types)
    # ------------------------------------------------------------------

    def _result_to_dict(self, result: Any, chunk_id: str) -> dict[str, Any]:
        if isinstance(result, dict):
            result["chunk_id"] = chunk_id
            if "file" in result:
                result["file"] = normalize_path(result["file"])
            return result
        projected = self._project_result(result, chunk_id, include_score=True)
        file_value = projected["file"]
        projected["file"] = normalize_path(file_value) if file_value else ""
        return projected

    def _extract_result_info(self, result: Any, chunk_id: str) -> dict[str, Any]:
        projected = self._project_result(result, chunk_id, include_score=False)
        file_value = projected["file"]
        if file_value:
            projected["file"] = normalize_path(file_value)
        return projected

    def _extract_symbol_info(
        self, result: Any, target_id: str, symbol_name: str | None
    ) -> dict[str, Any]:
        projected = self._project_result(
            result,
            target_id,
            include_score=False,
            name=symbol_name or target_id.split(":")[-1],
        )
        file_value = projected["file"]
        if file_value:
            projected["file"] = normalize_path(file_value)
        return projected

    @staticmethod
    def _project_result(
        result: Any,
        chunk_id: str,
        *,
        include_score: bool,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Shared core of the three result -> display dict adapters.

        Handles both SearchResult shapes (``.metadata`` dict vs. flat
        attributes). Callers are responsible for any `file` normalization —
        this core never calls normalize_path; each of the three adapters
        applies it as its own post-step, so falsy-file handling can stay
        adapter-specific.
        """
        if hasattr(result, "metadata"):
            meta = result.metadata
            file_value = meta.get("file", meta.get("file_path", ""))
            start = meta.get("start_line", 0)
            end = meta.get("end_line", 0)
            kind = meta.get("chunk_type", "unknown")
            score = result.score if include_score else None
        else:
            file_value = getattr(
                result, "file_path", getattr(result, "relative_path", "")
            )
            start = getattr(result, "start_line", 0)
            end = getattr(result, "end_line", 0)
            kind = getattr(result, "chunk_type", "unknown")
            score = getattr(result, "similarity_score", 0.0) if include_score else None

        projected: dict[str, Any] = {
            "chunk_id": chunk_id,
            "file": file_value,
            "lines": f"{start}-{end}",
            "kind": kind,
        }
        if include_score:
            projected["score"] = score
        if name is not None:
            projected["name"] = name
        return projected

    @staticmethod
    def _extract_normalized_path(item: dict[str, Any]) -> str:
        cid = item.get("chunk_id", "")
        if cid and ":" in cid:
            return normalize_path(cid.split(":")[0])
        file_path = item.get("file", "")
        return normalize_path(file_path) if file_path else ""


_AMBIGUOUS_FILTERED_KEYS = ("direct_callers", "direct_callees", "indirect_callers")

# The two of the three filtered keys that ImpactReport.to_dict() now emits
# unconditionally (D13, matching output_formatter.NEVER_DROP_EMPTY_KEYS) --
# filtering ALL of a symbol's callers/callees down to nothing must leave the
# key present as [], not delete it, or this filter would silently re-open the
# hole D13 closed. indirect_callers stays conditional (to_dict() still omits
# it when empty; ordinary absence-of-data, not a contract-carrying key).
_NEVER_DROP_FILTERED_KEYS = frozenset({"direct_callers", "direct_callees"})


def filter_ambiguous_edges(report_dict: dict[str, Any]) -> dict[str, Any]:
    """Drop call edges tagged ``confidence == "ambiguous"`` from a report dict.

    Display-layer filter for ``find_connections``' ``hide_ambiguous`` option.
    Operates on the output of :meth:`ImpactReport.to_dict` and touches ONLY the
    three call-edge lists (``direct_callers``, ``direct_callees``,
    ``indirect_callers``) and the hidden callers in ``dependency_graph`` — the
    ``confidence`` key is polymorphic and holds a *float* on the non-call
    relationship buckets, which must pass through untouched.

    Aggregate fields (``total_impacted``, ``file_count``/``affected_files``,
    ``caller_confidence``/``callee_confidence``) are deliberately left as
    pre-filter totals: the confidence breakdowns are the "N ambiguous edges
    existed but were hidden" signal for the direct lists. Indirect callers have
    no breakdown, so ``hidden_indirect_callers`` counts those left out here.

    A list emptied by the filter is removed entirely, matching ``to_dict()``'s
    omit-empty contract for ``indirect_callers``. ``direct_callers`` and
    ``direct_callees`` are the opposite: ``to_dict()`` emits them
    unconditionally (D13), so an all-ambiguous list is kept here too, as
    ``[]`` — deleting it would reintroduce the exact "key silently absent"
    defect D13 fixed, one layer downstream of the producer.
    """
    filtered = dict(report_dict)
    hidden_indirect = sum(
        e.get("confidence") == "ambiguous"
        for e in filtered.get("indirect_callers") or ()
    )
    if hidden_indirect:
        filtered["hidden_indirect_callers"] = hidden_indirect
    for key in _AMBIGUOUS_FILTERED_KEYS:
        entries = filtered.get(key)
        if not entries:
            continue
        kept = [e for e in entries if e.get("confidence") != "ambiguous"]
        if kept or key in _NEVER_DROP_FILTERED_KEYS:
            filtered[key] = kept
        else:
            del filtered[key]
    graph = filtered.get("dependency_graph")
    if graph:
        direct = {e["chunk_id"] for e in filtered.get("direct_callers") or ()}
        shown = direct | {e["chunk_id"] for e in filtered.get("indirect_callers") or ()}
        target = filtered.get("chunk_id")
        kept = {
            node: [c for c in callers if c in (direct if node == target else shown)]
            for node, callers in graph.items()
            if node == target or node in direct
        }
        filtered["dependency_graph"] = {
            node: callers for node, callers in kept.items() if callers or node == target
        }
    return filtered
