"""
Graph query engine for code analysis.

Provides high-level query operations on code graphs.
"""

import logging
import math
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import networkx as nx

from chunking.language_registry import can_call
from utils.path_utils import normalize_path

from .graph_storage import CodeGraphStorage, function_node, is_ambiguous_call_edge
from .schema import (
    EDGE_ATTR_IS_METHOD,
    EDGE_ATTR_REFUSED,
    EDGE_ATTR_TYPE,
    NODE_ATTR_FILE,
    NODE_ATTR_NAME,
    NODE_ATTR_SPLIT_PART,
    NODE_ATTR_TYPE,
    edge_relation_type,
    is_python_method,
)
from .schema import (
    is_phantom_node as _is_phantom_node,
)


# ``RelationshipType.CONTAINS.value`` -- spelled out here so this module keeps
# graph/ free of an import-time dependency on chunking.relationships (the
# storage layer imports RelationshipType lazily for the same reason).
CONTAINMENT_EDGE_TYPE = "contains"


@dataclass
class RelationshipEntry:
    """A single relationship edge in the code graph.

    ``relationship_type``/``edge_data`` describe one edge — the primary edge when
    no filter was requested, or the first filter-matching type otherwise (see
    ``GraphQueryEngine._resolve_entry_type``). ``parallel_edges`` carries *every*
    relationship type that exists between this node and its neighbor (from
    ``CodeGraphStorage.get_all_edge_data``), so a consumer that wants every
    relationship — not just the one this entry happens to be labeled with — can
    fan out over it instead of re-querying the graph.

    ``uncertain`` is True when a call on the way from the queried node to this one
    is ambiguous, so this node may have nothing to do with it. The entry's own
    edge can still be exact.
    """

    chunk_id: str
    relationship_type: str
    direction: str  # "inbound" | "outbound"
    depth: int
    edge_data: dict[str, Any] = field(default_factory=dict)
    parallel_edges: list[dict[str, Any]] = field(default_factory=list)
    uncertain: bool = False


@dataclass
class TraversalBudget:
    """Wall-clock limit for one impact analysis; the traversal records where it stopped.

    ``deadline`` is a ``time.monotonic()`` value. Depth 1 is never cut: the
    inbound traversal checks the budget only from depth 2 on, so a stopped
    analysis still holds every direct caller. ``depth_reached`` is the deepest
    depth that finished; entries of the depth that was running when the budget
    ran out are partial.
    """

    deadline: float
    exhausted: bool = False
    depth_reached: int = 0

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline


class GraphQueryEngine:
    """
    High-level query engine for code graphs.

    Provides convenient methods for common graph queries and analysis.
    """

    def __init__(self, graph_storage: CodeGraphStorage) -> None:
        """
        Initialize query engine.

        Args:
            graph_storage: CodeGraphStorage instance
        """
        self.storage = graph_storage
        self.logger = logging.getLogger(__name__)
        # bare name -> (real definition count, capped at 2; the first one's id).
        # Rebuilt per name on demand and dropped when the graph version moves.
        self._definitions: dict[str, tuple[int, str | None]] = {}
        self._definitions_version = -1

    def find_call_chain(
        self, start_chunk_id: str, end_chunk_id: str, max_depth: int = 10
    ) -> list[str] | None:
        """
        Find shortest call chain from start to end function.

        Args:
            start_chunk_id: Starting function chunk ID
            end_chunk_id: Target function chunk ID
            max_depth: Maximum chain length to search

        Returns:
            List of chunk IDs forming the call chain, or None if no path exists
        """
        # Normalize path separators before graph lookup (#40). chunk_ids on
        # Windows may use backslashes while the graph was built with forward
        # slashes (or vice-versa), causing spurious "not in graph" misses.
        start_chunk_id = normalize_path(start_chunk_id)
        end_chunk_id = normalize_path(end_chunk_id)

        if start_chunk_id not in self.storage.graph:
            self.logger.warning(f"Start chunk {start_chunk_id} not in graph")
            return None

        if end_chunk_id not in self.storage.graph:
            self.logger.warning(f"End chunk {end_chunk_id} not in graph")
            return None

        try:
            # Use NetworkX shortest path
            # pyrefly: ignore [missing-attribute]
            path = nx.shortest_path(
                self.storage.graph, source=start_chunk_id, target=end_chunk_id
            )

            if len(path) > max_depth:
                self.logger.info(
                    f"Call chain exceeds max_depth ({len(path)} > {max_depth})"
                )
                return None

            return path

        # pyrefly: ignore [missing-attribute]
        except nx.NetworkXNoPath:
            self.logger.debug(f"No call chain from {start_chunk_id} to {end_chunk_id}")
            return None

    def find_path(
        self,
        source_id: str,
        target_id: str,
        max_hops: int = 10,
        edge_types: list[str] | None = None,
        one_symbol: Callable[[list[str]], bool] | None = None,
    ) -> dict[str, Any] | None:
        """
        Find shortest path between two nodes with optional edge type filtering.

        Uses multi-strategy approach to handle graph structure where edges point
        from chunk_ids to symbol names (not chunk_id to chunk_id).

        Strategies:
        1. Try direct chunk_id → chunk_id path (may work for some edges)
        2. Try chunk_id → target_symbol_name path (edges point to symbol names)
        3. Try chunk_id → bare_method_name path (for qualified names)

        A path without ambiguous calls always wins, even when it is longer. Only
        when there is none within *max_hops* does the search follow ambiguous
        calls; the result then has ``ambiguous_calls`` (their number) and each such
        edge says ``confidence: "ambiguous"``. A call that holds only the name of
        the target counts as ambiguous too, as in ``get_edge_data``.

        Args:
            source_id: Source chunk ID
            target_id: Target chunk ID
            max_hops: Maximum path length
            edge_types: Filter by relationship types (None = all types)
            one_symbol: Says whether several chunks with one name are one
                symbol (the parts of a split function). Without it, each chunk
                counts as its own.

        Returns:
            Dict with path nodes, edges, and metadata, or None if no path
        """
        # Normalize paths
        source_id = normalize_path(function_node(self.storage, source_id))
        target_id = normalize_path(function_node(self.storage, target_id))

        # Check source exists (required)
        if source_id not in self.storage.graph:
            self.logger.warning(f"Source node {source_id} not in graph")
            return None

        # Target might exist as chunk_id OR we need symbol name fallback
        target_exists = target_id in self.storage.graph

        # Extract target symbol name for fallback lookup
        # Handles: "file.py:10-20:function:my_func" → "my_func"
        # Also handles qualified names: "ClassName.method" → try both
        target_symbol = target_id.split(":")[-1] if ":" in target_id else target_id
        bare_target = target_symbol.split(".")[-1] if "." in target_symbol else None

        # Get graph (filtered or full)
        if edge_types:
            graph = self._create_filtered_subgraph(edge_types)
        else:
            graph = self.storage.graph

        # Without the ambiguous calls first: such a call can mean another function.
        found = None
        for view in (self._without_ambiguous_calls(graph), graph):
            found = self._shortest_path(
                view, source_id, target_id, (target_symbol, bare_target), one_symbol
            )
            if found is None:
                continue
            if len(found[0]) - 1 <= max_hops:
                break
            self.logger.info(
                f"Path exceeds max_hops ({len(found[0]) - 1} > {max_hops})"
            )
            found = None

        if found is None:
            self.logger.debug(f"No path from {source_id} to {target_id}")
            return None
        path_nodes, actual_target_symbol = found

        # Build result with node and edge metadata
        result = self._build_path_result(path_nodes, view)

        # If path ends at symbol name node, enrich with actual target info
        if actual_target_symbol is not None and target_exists:
            result["via_symbol_name"] = actual_target_symbol
            result["resolved_target_chunk_id"] = target_id
            # Update last node in path to show actual target chunk_id
            if result["path"]:
                target_node_data = self.storage.get_node_data(target_id) or {}
                result["path"][-1]["node"]["chunk_id"] = target_id
                result["path"][-1]["node"]["name"] = target_node_data.get(
                    NODE_ATTR_NAME, target_symbol
                )
                result["path"][-1]["node"]["type"] = target_node_data.get(
                    NODE_ATTR_TYPE, "unknown"
                )
                result["path"][-1]["node"]["file"] = target_node_data.get(
                    NODE_ATTR_FILE, target_id.split(":")[0]
                )

        return result

    def _shortest_path(
        self,
        graph: Any,
        source_id: str,
        target_id: str,
        names: tuple[str | None, ...],
        one_symbol: Callable[[list[str]], bool] | None,
    ) -> tuple[list[str], str | None] | None:
        """Shortest path in *graph* to *target_id*, else to one of its *names*.

        Returns:
            The nodes of the path, and the name it ends on (None when it ends on
            *target_id* itself), or None when there is no path.
        """
        if target_id in graph:
            try:
                # pyrefly: ignore [missing-attribute]
                return nx.bidirectional_shortest_path(graph, source_id, target_id), None
            # pyrefly: ignore [missing-attribute]
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                pass

        # Edges can point to a name: the qualified one, then the bare one.
        for symbol in names:
            if not symbol or symbol not in graph:
                continue
            bare = "." not in symbol
            view = graph
            if bare:
                view = self._without_other_language_callers(graph, symbol, target_id)
            try:
                # pyrefly: ignore [missing-attribute]
                found = nx.bidirectional_shortest_path(view, source_id, symbol)
            # pyrefly: ignore [missing-attribute]
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                continue
            # A call that holds only a name proves nothing about a target that
            # shares it. Asked after the search: it loads every same-named chunk.
            if bare and not self._name_means_target(symbol, target_id, one_symbol):
                continue
            return found, symbol
        return None

    @staticmethod
    def _without_ambiguous_calls(graph: Any) -> Any:
        """*graph* without the call edges that can mean another function.

        An edge to an unbound name stays: it can only end a path, and
        ``_shortest_path`` takes such an end only when no path leads to the
        target itself and no other definition has the name.
        """

        def _is_certain(source: str, target: str, key: str) -> bool:
            return not is_ambiguous_call_edge(graph[source][target][key])

        # pyrefly: ignore [missing-attribute]
        return nx.subgraph_view(graph, filter_edge=_is_certain)

    def _name_means_target(
        self,
        name: str,
        target_id: str,
        one_symbol: Callable[[list[str]], bool] | None,
    ) -> bool:
        """True when a call that holds only *name* can mean no symbol but
        *target_id*.

        A definition in a language group that cannot call the target's does not
        count: the callers of that group are not on the path.
        """
        language = self.storage.get_node_language(target_id)
        nodes = self.storage.graph.nodes
        definitions = []
        for cid in self.storage.get_nodes_by_name(
            name, exclude_languages=self._FULL_ID_EDGE_LANGUAGES
        ):
            if cid not in nodes or _is_phantom_node(nodes[cid]):
                continue
            if can_call(self.storage.get_node_language(cid), language):
                definitions.append(cid)
        if not definitions or definitions == [target_id]:
            return True
        if one_symbol is None:
            return False
        return target_id in definitions and one_symbol(definitions)

    def _without_other_language_callers(
        self, graph: Any, name_node: str, target_id: str
    ) -> Any:
        """*graph* without the calls of *name_node* that cannot reach *target_id*.

        A caller or a target with no known language keeps its edge.
        """
        language = self.storage.get_node_language(target_id)
        if not language:
            return graph
        method = is_python_method(target_id, graph.nodes.get(target_id) or {})

        def _can_call(source: str, target: str, key: str) -> bool:
            if target != name_node:
                return True
            if method and graph[source][target][key].get(EDGE_ATTR_IS_METHOD) is False:
                return False
            return can_call(self.storage.get_node_language(source), language)

        # pyrefly: ignore [missing-attribute]
        return nx.subgraph_view(graph, filter_edge=_can_call)

    # pyrefly: ignore [missing-attribute]
    def _create_filtered_subgraph(self, edge_types: list[str]) -> nx.DiGraph:
        """
        Create subgraph containing only edges of specified types.

        Args:
            edge_types: List of relationship types to include

        Returns:
            Filtered subgraph view
        """
        # Collect (u, v, key) triples — MultiDiGraph.edge_subgraph requires keys.
        filtered_edges = [
            (u, v, k)
            for u, v, k, d in self.storage.graph.edges(keys=True, data=True)
            if d.get("relationship_type") in edge_types
            or d.get(EDGE_ATTR_TYPE) in edge_types
        ]
        return self.storage.graph.edge_subgraph(filtered_edges)

    def _build_path_result(self, path_nodes: list[str], graph: Any) -> dict[str, Any]:
        """
        Build detailed path result with node and edge metadata.

        Args:
            path_nodes: List of chunk IDs forming the path
            graph: The graph or view that the path was found in. Only its edges
                are shown: the pair can also have edges that the search left out.

        Returns:
            Dict with path, nodes, edges, and metadata
        """
        path = []
        edge_types_traversed = set()
        ambiguous_calls = 0

        for i, node_id in enumerate(path_nodes):
            node_data = self.storage.get_node_data(node_id) or {}

            # Get edge to next node (if not last node)
            edge_to_next = None
            if i < len(path_nodes) - 1:
                next_node = path_nodes[i + 1]
                edge_data = self._path_edge(node_id, next_node, graph)
                if edge_data:
                    rel_type = edge_relation_type(edge_data)
                    edge_to_next = {
                        "relationship_type": rel_type,
                        "line": edge_data.get("line"),
                    }
                    if is_ambiguous_call_edge(edge_data):
                        edge_to_next["confidence"] = "ambiguous"
                        ambiguous_calls += 1
                    if rel_type:
                        edge_types_traversed.add(rel_type)

            path.append(
                {
                    "node": {
                        "chunk_id": node_id,
                        "name": node_data.get("name", node_id.split(":")[-1]),
                        "type": node_data.get("type", "unknown"),
                        "file": node_data.get("file", node_id.split(":")[0]),
                    },
                    "edge_to_next": edge_to_next,
                }
            )

        result: dict[str, Any] = {
            "path_found": True,
            "path_length": len(path_nodes) - 1,
            "path": path,
            "edge_types_traversed": list(edge_types_traversed),
        }
        if ambiguous_calls:
            result["ambiguous_calls"] = ambiguous_calls
        return result

    def _path_edge(self, source: str, target: str, graph: Any) -> dict[str, Any] | None:
        """The edge of the pair to show, of those that *graph* has.

        The primary one, unless it is a guess and another edge is not.
        """
        primary = edge_relation_type(self.storage.get_edge_data(source, target) or {})
        edges = (
            self.storage.get_edge_data(source, target, relationship_type=key)
            for key in graph[source][target]
        )
        return min(
            (edge for edge in edges if edge),
            key=lambda edge: (
                is_ambiguous_call_edge(edge),
                edge_relation_type(edge) != primary,
            ),
            default=None,
        )

    def get_function_call_count(self, chunk_id: str) -> dict[str, int]:
        """
        Get call statistics for a function.

        Args:
            chunk_id: Function chunk ID

        Returns:
            Dictionary with call statistics
        """
        if chunk_id not in self.storage.graph:
            return {"calls_made": 0, "called_by_count": 0}

        # Use distinct-neighbor counts to preserve "unique callee/caller" semantics
        # under MultiDiGraph (out_degree/in_degree would count each parallel edge).
        return {
            "calls_made": len(set(self.storage.graph.successors(chunk_id))),
            "called_by_count": len(set(self.storage.graph.predecessors(chunk_id))),
        }

    def score_call_evidence(
        self,
        chunk_id: str,
        reference_ids: frozenset[str] | set[str],
        lambda_weight: float,
    ) -> float:
        """
        Query-conditioned call-evidence score for a candidate chunk.

        Returns ``lambda_weight * log2(1 + shared)`` where ``shared`` is the
        number of distinct *reference_ids* (typically the hop-1 result set)
        that *chunk_id* shares a ``calls``-keyed edge with, in either
        direction. Returns 0.0 when the chunk is not in the graph, the
        reference set is empty, or no call link to any reference exists.

        Deliberately counts distinct reference links, NOT global fan-in:
        graph-hop candidates are call-adjacent to their own anchor by
        construction, so a fan-in term would collapse into a static
        popularity boost (the measured-and-rejected centrality_alpha
        failure mode). Breadth of support from what the query already
        surfaced is what keeps this signal query-conditioned.

        Args:
            chunk_id: Candidate chunk ID to score
            reference_ids: Chunk IDs the score is conditioned on
            lambda_weight: Multiplier per log2 unit of shared call links

        Returns:
            Call-evidence score >= 0.0
        """
        graph = self.storage.graph
        if lambda_weight <= 0.0 or not reference_ids or chunk_id not in graph:
            return 0.0

        call_neighbors: set[str] = set()
        for _, target, key in graph.out_edges(chunk_id, keys=True):
            if key == "calls":
                call_neighbors.add(target)
        for source, _, key in graph.in_edges(chunk_id, keys=True):
            if key == "calls":
                call_neighbors.add(source)

        shared = len(call_neighbors.intersection(reference_ids))
        if shared == 0:
            return 0.0
        return lambda_weight * math.log2(1 + shared)

    def find_entry_points(self) -> list[str]:
        """
        Find potential entry point functions (not called by anyone).

        Returns:
            List of chunk IDs that have no callers
        """
        entry_points = []

        for node in self.storage.graph.nodes():
            if self.storage.graph.in_degree(node) == 0:
                entry_points.append(node)

        return entry_points

    def find_leaf_functions(self) -> list[str]:
        """
        Find leaf functions (don't call anything).

        Returns:
            List of chunk IDs that make no calls
        """
        leaf_functions = []

        for node in self.storage.graph.nodes():
            if self.storage.graph.out_degree(node) == 0:
                leaf_functions.append(node)

        return leaf_functions

    def _scoring_graph_view(
        self, exclude_phantoms: bool, exclude_containment: bool = False
    ):
        """Return the raw multigraph, or a read-only filtered view of it.

        ``exclude_phantoms`` drops phantom placeholder nodes (see
        ``_is_phantom_node``); ``exclude_containment`` drops every
        ``contains`` edge (class → method containment, emitted from
        ``parent_chunk_id`` by ``search/graph_integration.py``) so centrality
        can be scored on the call/type/import topology alone. Edges are
        matched on their multigraph key, which ``CodeGraphStorage
        .add_relationship_edge`` sets to the relationship-type value.

        Read-only view (``nx.subgraph_view``) -- never mutates
        ``self.storage.graph``. Both filters default off, returning the raw
        graph object itself so the unfiltered path stays byte-identical.
        """
        graph = self.storage.graph
        if not exclude_phantoms and not exclude_containment:
            return graph
        filters: dict[str, Any] = {}
        if exclude_phantoms:
            nodes = graph.nodes
            filters["filter_node"] = lambda n: not _is_phantom_node(nodes[n])
        if exclude_containment:
            filters["filter_edge"] = lambda u, v, k: k != CONTAINMENT_EDGE_TYPE
        return nx.subgraph_view(graph, **filters)

    def _simple_digraph_view(
        self, exclude_phantoms: bool = False, exclude_containment: bool = False
    ) -> "nx.DiGraph":
        """Collapse the MultiDiGraph to a simple DiGraph (one edge per (u,v) pair).

        Used to preserve pre-multigraph parity for degree-based and pagerank
        centrality so this correctness batch introduces no score drift.

        Args:
            exclude_phantoms: When True, phantom placeholder nodes (see
                ``_is_phantom_node``) are removed before collapsing.
            exclude_containment: When True, ``contains`` edges are removed
                before collapsing (see ``_scoring_graph_view``).

        .. note::
            TODO: switch ``degree`` and ``pagerank`` to native MultiDiGraph counts
            (degree = total relationship sites, pagerank weighted by edge multiplicity)
            once dedicated value-shift tests are written.  Deferred from Batch 2A.
        """
        return nx.DiGraph(
            self._scoring_graph_view(exclude_phantoms, exclude_containment)
        )

    def compute_centrality(
        self,
        method: str = "degree",
        exclude_phantoms: bool = False,
        exclude_containment: bool = False,
    ) -> dict[str, float]:
        """
        Compute centrality scores for functions.

        Args:
            method: Centrality method ("degree", "betweenness", "closeness", "pagerank")
            exclude_phantoms: When True, phantom placeholder nodes (unresolved
                call/symbol targets, e.g. "str"/"int"/"__init__") are excluded
                from the graph before scoring, for all four methods. Default
                False preserves the pre-existing byte-identical behavior.
            exclude_containment: When True, class → method ``contains`` edges
                are excluded from the graph before scoring, for all four
                methods (``GraphEnhancedConfig.centrality_exclude_containment``).
                Default False preserves the pre-existing byte-identical behavior.

        Returns:
            Dictionary mapping chunk_id → centrality score (float for all methods)
        """
        if method == "degree":
            # Route through simple DiGraph view to preserve pre-multigraph parity.
            # TODO: embrace multigraph counts once dedicated value-shift tests exist.
            simple = self._simple_digraph_view(
                exclude_phantoms=exclude_phantoms,
                exclude_containment=exclude_containment,
            )
            return {node: float(deg) for node, deg in simple.degree()}
        elif method == "betweenness":
            # betweenness_centrality is invariant to parallel edges (unweighted
            # shortest paths), so no projection needed.
            # pyrefly: ignore [missing-attribute]
            return nx.betweenness_centrality(
                self._scoring_graph_view(exclude_phantoms, exclude_containment)
            )
        elif method == "closeness":
            # closeness_centrality is invariant to parallel edges.
            # pyrefly: ignore [missing-attribute]
            return nx.closeness_centrality(
                self._scoring_graph_view(exclude_phantoms, exclude_containment)
            )
        elif method == "pagerank":
            # Route through simple DiGraph view to preserve pre-multigraph parity.
            # TODO: embrace multigraph pagerank (parallel edges → weight sum) once
            # dedicated value-shift tests are written.
            # pyrefly: ignore [missing-attribute]
            return nx.pagerank(
                self._simple_digraph_view(
                    exclude_phantoms=exclude_phantoms,
                    exclude_containment=exclude_containment,
                )
            )
        else:
            raise ValueError(
                f"Unknown centrality method: {method}. "
                f"Supported: degree, betweenness, closeness, pagerank"
            )

    # ------------------------------------------------------------------
    # Relationship traversal (deep interface over CodeGraphStorage)
    # ------------------------------------------------------------------

    def get_relationships(
        self,
        chunk_id: str,
        direction: str = "both",
        relation_types: list[str] | None = None,
        max_depth: int = 1,
        budget: TraversalBudget | None = None,
    ) -> list[RelationshipEntry]:
        """Find all relationships for a chunk up to max_depth hops.

        Handles the graph's symbol-name edge storage: edges go from
        caller_chunk_id → target_symbol_name (not → target_chunk_id), so both
        the chunk_id and its symbol-name variants are queried as targets when
        traversing inbound edges.

        Args:
            chunk_id: Origin chunk to analyse.
            direction: "inbound" (callers), "outbound" (callees), or "both".
            relation_types: Edge types to include; None = all types.
            max_depth: Maximum traversal depth.
            budget: Optional wall-clock limit for the inbound traversal (see
                ``TraversalBudget``); outbound traversal ignores it.

        Returns:
            Flat list of RelationshipEntry, each tagged with direction and depth.
        """
        chunk_id = function_node(self.storage, chunk_id)
        results: list[RelationshipEntry] = []
        if direction in ("inbound", "both"):
            results.extend(
                self._traverse_inbound(chunk_id, relation_types, max_depth, budget)
            )
        if direction in ("outbound", "both"):
            results.extend(self._traverse_outbound(chunk_id, relation_types, max_depth))
        return results

    def get_direct_successors(self, chunk_id: str) -> list[str]:
        """Return direct outbound neighbour IDs (depth-1 callees)."""
        return self.storage.get_callees(chunk_id)

    def get_stats(self) -> dict[str, Any]:
        """Return graph statistics from the underlying storage."""
        return self.storage.get_stats()

    # ------------------------------------------------------------------
    # Private BFS helpers
    # ------------------------------------------------------------------

    # Languages whose relationship edges always target full chunk ids, so a
    # symbol-name variant can only ever alias an *unrelated* node from another
    # language (e.g. a TD operator named ``Logger`` vs a Python ``Logger`` class).
    _FULL_ID_EDGE_LANGUAGES: frozenset[str] = frozenset({"td_network"})
    # Fallback when the node is absent from the graph: chunk kinds only the
    # full-id-edge languages produce.
    _FULL_ID_EDGE_KINDS: frozenset[str] = frozenset({"operator", "network"})

    def _node_variants(self, chunk_id: str) -> list[str]:
        """Return lookup variants for a node.

        Graph edges point to symbol names, not full chunk_ids.  For a chunk
        like ``file.py:10:function:bar`` the callers store an edge to ``bar``
        (and possibly ``ClassName.bar`` → bare ``bar``).  Querying both forms
        finds callers regardless of which variant they stored.

        Chunks from ``_FULL_ID_EDGE_LANGUAGES`` (TouchDesigner ``.tdgraph.json``
        operators/networks) get no symbol-name variants: their edges already
        carry full chunk ids, and the bare name would collide with any Python
        symbol node of the same name, attaching that symbol's callers to the
        operator.

        The bare-name variant is a same-name fan-out hazard: ``new`` is the
        target of every unresolved ``new`` call in the workspace, so querying
        it returns the callers of every ``new``. It is therefore added only
        when no other real definition shares the name
        (``_bare_name_is_unambiguous``). The full chunk id and the qualified
        ``Type.method`` form name one definition and are always queried.
        """
        variants = [chunk_id]
        if self._uses_full_id_edges(chunk_id):
            return variants
        if ":" in chunk_id:
            symbol = chunk_id.split(":")[-1]
            if symbol and symbol != chunk_id:
                bare = symbol.split(".")[-1]
                if bare != symbol:
                    variants.append(symbol)
                if bare and self._bare_name_is_unambiguous(bare, chunk_id):
                    variants.append(bare)
        return variants

    def _bare_name_is_unambiguous(self, name: str, chunk_id: str) -> bool:
        """True when no *other* real definition shares the bare *name* with *chunk_id*.

        Counts real chunk nodes only: phantom symbol-name nodes are no
        definitions, and ``_FULL_ID_EDGE_LANGUAGES`` nodes never receive
        bare-name edges. A split function counts once. A name with no
        definition in the graph counts as unambiguous (a chunk with no edges is
        absent from the graph). A name with exactly one definition is
        unambiguous only when it is *chunk_id* itself.
        """
        version = self.storage.version
        if version != self._definitions_version:
            self._definitions = {}
            self._definitions_version = version
        found = self._definitions.get(name)
        if found is None:
            nodes = self.storage.graph.nodes
            real: list[str] = []
            for cid in self.storage.get_nodes_by_name(
                name, exclude_languages=self._FULL_ID_EDGE_LANGUAGES
            ):
                if (
                    cid in nodes
                    and not _is_phantom_node(nodes[cid])
                    and nodes[cid].get(NODE_ATTR_SPLIT_PART) != "rest"
                ):
                    real.append(cid)
                    if len(real) == 2:
                        break
            found = (len(real), real[0] if real else None)
            self._definitions[name] = found
        count, only = found
        if count == 0:
            return True
        return count == 1 and only == normalize_path(chunk_id)

    def _uses_full_id_edges(self, chunk_id: str) -> bool:
        """True when ``chunk_id`` belongs to a language whose edges target full
        chunk ids (see ``_node_variants``). Reads the graph node's ``language``
        when present, else falls back to the chunk kind embedded in the id."""
        node = self.storage.graph.nodes.get(chunk_id)
        if node is not None and node.get("language"):
            return node["language"] in self._FULL_ID_EDGE_LANGUAGES
        parts = chunk_id.split(":")
        return len(parts) >= 4 and parts[-2] in self._FULL_ID_EDGE_KINDS

    def _authority_order(self, nodes: Iterable[str]) -> list[str]:
        """Deterministic, authority-first ordering: real chunk nodes before phantom
        symbol-name nodes, then lexicographic.

        Every call site can write two edges into the graph -- a resolved edge
        (chunk_id -> real chunk_id, carrying the confidence tag) and a phantom
        edge (chunk_id -> bare symbol-name node, untagged) for the same callee.
        Both share the same caller, so the traversal's first-visit-wins dedup
        (``reported`` in ``_traverse_inbound``/``_traverse_outbound``) races
        between them. Without this ordering the race is resolved by Python's
        per-process, hash-randomized ``set`` iteration order -- the resolved
        edge's data must always win, not whichever edge happens to hash first.
        """
        node_attrs = self.storage.graph.nodes
        return sorted(nodes, key=lambda n: (_is_phantom_node(node_attrs.get(n, {})), n))

    @staticmethod
    def _resolve_entry_type(
        edge_data: dict[str, Any],
        parallel_edges: list[dict[str, Any]],
        relation_types: list[str] | None,
    ) -> tuple[bool, str]:
        """Decide whether a (u, v) pair should be reported and which
        ``relationship_type`` the resulting :class:`RelationshipEntry` carries.

        ``relation_types=None`` reports unconditionally using the primary edge's
        type — unchanged from the pre-fix behavior. When a filter is given, a
        node is reported if *any* parallel edge type matches the filter, even
        when that type is not the primary edge (the parallel-edge-collapse fix);
        ties among matching types are broken by sorted name for reproducibility.
        """
        primary_type = edge_relation_type(edge_data) or "unknown"
        if relation_types is None:
            return True, primary_type

        matching_types = sorted(
            {
                d.get("relationship_type", "unknown")
                for d in parallel_edges
                if d.get("relationship_type", "unknown") in relation_types
            }
        )
        if matching_types:
            return True, matching_types[0]
        return False, primary_type

    def _traverse_inbound(
        self,
        chunk_id: str,
        relation_types: list[str] | None,
        max_depth: int,
        budget: TraversalBudget | None = None,
    ) -> list[RelationshipEntry]:
        """BFS over inbound edges with dual symbol-name lookup at each hop.

        With a *budget*, the traversal stops once it has expired, checked at
        each depth from 2 on and before each query node there. Depth 1 always
        completes.

        Uses two separate sets to prevent the "visited-before-filter" bug (#23):
        - ``visited``: tracks nodes queued for BFS expansion (prevents loops).
        - ``reported``: tracks nodes already added to results (prevents duplicates).

        With ``relation_types`` set, the BFS only *expands* through edges that
        match the filter, so every depth-N entry sits at the end of a chain of N
        matching edges. Without a filter every edge matches and expansion is
        unrestricted (unchanged behaviour).

        Without this separation, a predecessor reachable from two different
        query-nodes via edges of different types would be marked visited on the
        first (possibly non-matching) encounter, silently suppressing the second
        (possibly matching) edge.

        Each reported node's entry carries every parallel edge type between it
        and its neighbor (``RelationshipEntry.parallel_edges``, populated from
        ``CodeGraphStorage.get_all_edge_data``), not just the primary one — see
        ``_resolve_entry_type``.

        A chain that holds an ambiguous call proves nothing about the callers
        above it: their entries are ``uncertain``. A node that such a chain
        reached first is taken again when a chain without one reaches it, so
        the second chain decides. A direct caller by an ambiguous call keeps its
        entry and gets a second one for the longer chain.
        """
        started = time.perf_counter()
        results: list[RelationshipEntry] = []
        # Languages of the chunks that each name variant stands for.
        name_languages: dict[str, set[str]] = {}
        # Bare name variants, by whether they stand for a Python method.
        method_names: set[str] = set()
        other_names: set[str] = set()

        def _variants(node_id: str) -> list[str]:
            variants = self._node_variants(node_id)
            for name in variants[1:]:
                name_languages.setdefault(name, set()).add(
                    self.storage.get_node_language(node_id)
                )
                method = "." not in name and is_python_method(
                    node_id, self.storage.graph.nodes.get(node_id) or {}
                )
                (method_names if method else other_names).add(name)
            return variants

        origin_set = set(_variants(chunk_id))
        # Node -> whether the chain it was queued with is uncertain.
        visited: dict[str, bool] = dict.fromkeys(origin_set, False)
        # Node -> index of its entry in `results`.
        reported: dict[str, int] = {}
        fanout: list[tuple[int, str]] = []  # (callers returned, query node) per lookup

        # query_nodes: the node IDs whose predecessors we will inspect at this depth
        current_query: set[str] = {v for v in origin_set if v in self.storage.graph}
        uncertain_now: set[str] = set()  # those of them behind an ambiguous call

        for depth in range(1, max_depth + 1):
            if budget is not None and depth >= 2 and budget.expired():
                budget.exhausted = True
                break
            next_query: set[str] = set()
            uncertain_next: set[str] = set()
            stopped = False

            for query_node in self._authority_order(current_query):
                if budget is not None and depth >= 2 and budget.expired():
                    budget.exhausted = True
                    stopped = True
                    break
                callers = self.storage.get_callers(query_node)
                fanout.append((len(callers), query_node))
                for pred in callers:
                    edge_data = self.storage.get_edge_data(pred, query_node) or {}
                    parallel_edges = self.storage.get_all_edge_data(
                        pred, query_node
                    ) or [edge_data]
                    # A call that the index knows to mean something else. The
                    # pair can have another relation, as `Point {..}` has.
                    if edge_data.get(EDGE_ATTR_REFUSED):
                        parallel_edges = [
                            e for e in parallel_edges if not e.get(EDGE_ATTR_REFUSED)
                        ]
                        if not parallel_edges:
                            continue
                        edge_data = parallel_edges[0]
                    matches, chosen_type = self._resolve_entry_type(
                        edge_data, parallel_edges, relation_types
                    )

                    # A call that holds only a name says nothing about a chunk
                    # that the caller's language cannot call.
                    if (
                        chosen_type == "calls"
                        and query_node in name_languages
                        and not any(
                            can_call(self.storage.get_node_language(pred), language)
                            for language in name_languages[query_node]
                        )
                    ):
                        continue
                    # Nor does "close()" call a method "close".
                    if (
                        chosen_type == "calls"
                        and query_node in method_names
                        and query_node not in other_names
                        and edge_data.get(EDGE_ATTR_IS_METHOD) is False
                    ):
                        continue

                    uncertain = query_node in uncertain_now or (
                        chosen_type == "calls" and is_ambiguous_call_edge(edge_data)
                    )

                    # Report once per node on first matching edge (#23); a
                    # certain chain replaces an uncertain one.
                    earlier = reported.get(pred)
                    if matches and (
                        earlier is None
                        or (results[earlier].uncertain and not uncertain)
                    ):
                        entry = RelationshipEntry(
                            chunk_id=pred,
                            relationship_type=chosen_type,
                            direction="inbound",
                            depth=depth,
                            edge_data=edge_data,
                            parallel_edges=parallel_edges,
                            uncertain=uncertain,
                        )
                        if earlier is not None and (
                            results[earlier].depth > 1 or depth == 1
                        ):
                            results[earlier] = entry
                        else:
                            reported[pred] = len(results)
                            results.append(entry)

                    # Queue for BFS expansion using a separate visited guard.
                    # Only expand through *matching* edges: with a filter set, a
                    # depth-N entry must be reachable via N edges of the requested
                    # types, not via an unrelated hop (contains/docked_to/...)
                    # followed by one matching edge.
                    if depth < max_depth and matches:
                        for v in _variants(pred):
                            if v not in visited or (visited[v] and not uncertain):
                                next_query.add(v)
                                visited[v] = uncertain
                                if uncertain:
                                    uncertain_next.add(v)
                                else:
                                    uncertain_next.discard(v)

            if stopped:
                break
            if budget is not None:
                budget.depth_reached = depth
            if not next_query:
                break
            current_query = next_query
            uncertain_now = uncertain_next

        # A replaced entry can be deeper than those after it. A caller that runs
        # out of time counts on the order to say which depths are complete.
        results.sort(key=lambda entry: entry.depth)
        self._log_inbound_summary(chunk_id, results, fanout, started, budget)
        return results

    def _log_inbound_summary(
        self,
        chunk_id: str,
        results: list[RelationshipEntry],
        fanout: list[tuple[int, str]],
        started: float,
        budget: TraversalBudget | None,
    ) -> None:
        """One DEBUG line per inbound traversal: lookups, callers, top fan-outs."""
        if not self.logger.isEnabledFor(logging.DEBUG):
            return
        top = sorted(fanout, reverse=True)[:5]
        self.logger.debug(
            f"[TRAVERSE_INBOUND] {chunk_id}: {len(fanout)} lookups, "
            f"{sum(n for n, _ in fanout)} callers returned, {len(results)} reported, "
            f"top fan-out {[(name, n) for n, name in top]}, "
            f"{(time.perf_counter() - started) * 1000:.0f} ms"
            f"{', stopped by budget' if budget is not None and budget.exhausted else ''}"
        )

    def _traverse_outbound(
        self,
        chunk_id: str,
        relation_types: list[str] | None,
        max_depth: int,
    ) -> list[RelationshipEntry]:
        """BFS over outbound edges.

        Uses two separate sets for the same reason as _traverse_inbound (#23):
        - ``visited``: BFS expansion dedup.
        - ``reported``: result dedup.

        Each reported node's entry carries every parallel edge type between it
        and its neighbor (``RelationshipEntry.parallel_edges``, populated from
        ``CodeGraphStorage.get_all_edge_data``), not just the primary one — see
        ``_resolve_entry_type``.
        """
        results: list[RelationshipEntry] = []
        visited: set[str] = {chunk_id}  # nodes queued for BFS expansion
        reported: set[str] = set()  # nodes already in results
        current_nodes: set[str] = (
            {chunk_id} if chunk_id in self.storage.graph else set()
        )

        for depth in range(1, max_depth + 1):
            next_nodes: set[str] = set()

            for node in self._authority_order(current_nodes):
                for succ in self.storage.get_callees(node):
                    edge_data = self.storage.get_edge_data(node, succ) or {}
                    parallel_edges = self.storage.get_all_edge_data(node, succ) or [
                        edge_data
                    ]
                    matches, chosen_type = self._resolve_entry_type(
                        edge_data, parallel_edges, relation_types
                    )

                    # Report once per node on first matching edge (#23).
                    if succ not in reported and matches:
                        results.append(
                            RelationshipEntry(
                                chunk_id=succ,
                                relationship_type=chosen_type,
                                direction="outbound",
                                depth=depth,
                                edge_data=edge_data,
                                parallel_edges=parallel_edges,
                            )
                        )
                        reported.add(succ)

                    # Queue for BFS expansion -- through matching edges only
                    # (same rule as _traverse_inbound).
                    if depth < max_depth and matches and succ not in visited:
                        next_nodes.add(succ)
                        visited.add(succ)

            if not next_nodes:
                break
            current_nodes = next_nodes

        return results
