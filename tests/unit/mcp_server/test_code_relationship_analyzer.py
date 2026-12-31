"""Unit tests for RelationshipAnalyzer relationship extraction.

Tests the core relationship extraction logic including:
- Forward relationships (parent_classes, uses_types, imports)
- Reverse relationships (child_classes, used_as_type_in, imported_by)
- Edge case handling and graceful degradation
"""

from unittest.mock import Mock

import pytest

from graph.graph_queries import RelationshipEntry
from search.relationship_analyzer import RelationshipAnalyzer


# ============================================================================
# FIXTURES
# ============================================================================


@pytest.fixture
def mock_searcher():
    """Create a mock searcher with get_by_chunk_id method."""
    searcher = Mock()
    searcher.index_manager = Mock()
    searcher.dense_index = None
    searcher.chunk_ids = []
    return searcher


@pytest.fixture
def mock_graph_engine():
    """Create a mock GraphQueryEngine."""
    engine = Mock()
    engine.get_relationships.return_value = []
    engine.get_direct_successors.return_value = []
    engine.get_stats.return_value = {}
    engine.storage = None
    return engine


@pytest.fixture
def impact_analyzer(mock_searcher, mock_graph_engine):
    """Create a RelationshipAnalyzer instance with mocked dependencies."""
    return RelationshipAnalyzer(searcher=mock_searcher, graph_engine=mock_graph_engine)


# ============================================================================
# REVERSE RELATIONSHIP TESTS - child_classes
# ============================================================================


def test_reverse_inherits_found_by_symbol_name(impact_analyzer, mock_searcher):
    """Test child_classes reverse relationship from an inbound inherits entry.

    Scenario:
        - Our chunk: models.py:10-30:class:Parent (defines Parent class)
        - Graph yields an inbound edge: models.py:40-60:class:Child → Parent
        - Should find Child in child_classes
    """
    parent_chunk_id = "models.py:10-30:class:Parent"
    child_chunk_id = "models.py:40-60:class:Child"

    inbound = [
        RelationshipEntry(
            chunk_id=child_chunk_id,
            relationship_type="inherits",
            direction="inbound",
            depth=1,
            edge_data={"line_number": 40, "confidence": 1.0},
        )
    ]

    mock_child = Mock()
    mock_child.chunk_id = child_chunk_id
    mock_child.metadata = {
        "file": "models.py",
        "start_line": 40,
        "end_line": 60,
        "chunk_type": "class",
    }
    mock_child.name = "Child"

    mock_searcher.get_by_chunk_id.side_effect = lambda cid: {
        child_chunk_id: mock_child
    }.get(cid)

    result = impact_analyzer._build_graph_relationships(
        parent_chunk_id, inbound, [], None
    )

    assert "child_classes" in result
    assert len(result["child_classes"]) == 1

    child_rel = result["child_classes"][0]
    assert child_rel["chunk_id"] == child_chunk_id
    assert child_rel["file"] == "models.py"
    assert child_rel["relationship_type"] == "inherits"
    assert child_rel["line"] == 40


def test_reverse_inherits_graceful_degradation(impact_analyzer, mock_searcher):
    """Test graceful degradation when source chunk lookup fails.

    Scenario:
        - Graph has an inbound edge but source chunk not found in index
        - Should return partial info without crashing
    """
    parent_chunk_id = "models.py:10-30:class:Parent"
    child_chunk_id = "models.py:40-60:class:Child"

    inbound = [
        RelationshipEntry(
            chunk_id=child_chunk_id,
            relationship_type="inherits",
            direction="inbound",
            depth=1,
            edge_data={"line_number": 40, "confidence": 1.0},
        )
    ]

    mock_searcher.get_by_chunk_id.return_value = None

    result = impact_analyzer._build_graph_relationships(
        parent_chunk_id, inbound, [], None
    )

    assert "child_classes" in result
    assert len(result["child_classes"]) == 1

    child_rel = result["child_classes"][0]
    # Fix 2: source_chunk_id is cleared to "" when the chunk isn't in the store
    # so consumers can't accidentally re-query with a stale graph-node ID.
    assert child_rel["source_chunk_id"] == ""
    assert child_rel.get("resolvable") is False
    assert child_rel["relationship_type"] == "inherits"
    assert "note" in child_rel
    assert "not found" in child_rel["note"].lower()


# ============================================================================
# REVERSE RELATIONSHIP TESTS - used_as_type_in
# ============================================================================


def test_reverse_uses_type_found_by_symbol_name(impact_analyzer, mock_searcher):
    """Test used_as_type_in reverse relationship from an inbound uses_type entry.

    Scenario:
        - Our chunk: models.py:50-70:class:User (defines User class)
        - Graph yields an inbound edge: service.py:10-20:function:process uses User
        - Should find process() in used_as_type_in
    """
    user_chunk_id = "models.py:50-70:class:User"
    process_chunk_id = "service.py:10-20:function:process"

    inbound = [
        RelationshipEntry(
            chunk_id=process_chunk_id,
            relationship_type="uses_type",
            direction="inbound",
            depth=1,
            edge_data={
                "line_number": 15,
                "confidence": 1.0,
                "metadata": {"annotation_location": "parameter"},
            },
        )
    ]

    mock_process = Mock()
    mock_process.chunk_id = process_chunk_id
    mock_process.metadata = {
        "file": "service.py",
        "start_line": 10,
        "end_line": 20,
        "chunk_type": "function",
    }
    mock_process.name = "process"

    mock_searcher.get_by_chunk_id.side_effect = lambda cid: {
        process_chunk_id: mock_process
    }.get(cid)

    result = impact_analyzer._build_graph_relationships(
        user_chunk_id, inbound, [], None
    )

    assert "used_as_type_in" in result
    assert len(result["used_as_type_in"]) == 1

    usage_rel = result["used_as_type_in"][0]
    assert usage_rel["chunk_id"] == process_chunk_id
    assert usage_rel["file"] == "service.py"
    assert usage_rel["relationship_type"] == "uses_type"
    assert usage_rel["line"] == 15


def test_reverse_uses_type_multiple_usages(impact_analyzer, mock_searcher):
    """Test multiple functions using the same type."""
    user_chunk_id = "models.py:50-70:class:User"
    func1_chunk_id = "service.py:10-20:function:create_user"
    func2_chunk_id = "service.py:30-40:function:update_user"
    func3_chunk_id = "api.py:15-25:function:get_user"

    inbound = [
        RelationshipEntry(
            func1_chunk_id,
            "uses_type",
            "inbound",
            1,
            {"line_number": 10, "confidence": 1.0},
        ),
        RelationshipEntry(
            func2_chunk_id,
            "uses_type",
            "inbound",
            1,
            {"line_number": 30, "confidence": 1.0},
        ),
        RelationshipEntry(
            func3_chunk_id,
            "uses_type",
            "inbound",
            1,
            {"line_number": 15, "confidence": 1.0},
        ),
    ]

    mock_func1 = Mock(
        chunk_id=func1_chunk_id,
        metadata={
            "file": "service.py",
            "start_line": 10,
            "end_line": 20,
            "chunk_type": "function",
        },
        name="create_user",
    )
    mock_func2 = Mock(
        chunk_id=func2_chunk_id,
        metadata={
            "file": "service.py",
            "start_line": 30,
            "end_line": 40,
            "chunk_type": "function",
        },
        name="update_user",
    )
    mock_func3 = Mock(
        chunk_id=func3_chunk_id,
        metadata={
            "file": "api.py",
            "start_line": 15,
            "end_line": 25,
            "chunk_type": "function",
        },
        name="get_user",
    )

    mock_searcher.get_by_chunk_id.side_effect = lambda cid: {
        func1_chunk_id: mock_func1,
        func2_chunk_id: mock_func2,
        func3_chunk_id: mock_func3,
    }.get(cid)

    result = impact_analyzer._build_graph_relationships(
        user_chunk_id, inbound, [], None
    )

    assert "used_as_type_in" in result
    assert len(result["used_as_type_in"]) == 3

    chunk_ids = {rel["chunk_id"] for rel in result["used_as_type_in"]}
    assert chunk_ids == {func1_chunk_id, func2_chunk_id, func3_chunk_id}


# ============================================================================
# REVERSE RELATIONSHIP TESTS - imported_by
# ============================================================================


def test_reverse_imports_found_by_symbol_name(impact_analyzer, mock_searcher):
    """Test imported_by reverse relationship from an inbound imports entry.

    Scenario:
        - Our chunk: utils.py:1-10:function:helper (defines helper function)
        - Graph yields an inbound edge: main.py:5-15:function:main imports helper
        - Should find main() in imported_by
    """
    helper_chunk_id = "utils.py:1-10:function:helper"
    main_chunk_id = "main.py:5-15:function:main"

    inbound = [
        RelationshipEntry(
            chunk_id=main_chunk_id,
            relationship_type="imports",
            direction="inbound",
            depth=1,
            edge_data={
                "line_number": 1,
                "confidence": 1.0,
                "metadata": {"import_type": "from", "module": "utils"},
            },
        )
    ]

    mock_main = Mock()
    mock_main.chunk_id = main_chunk_id
    mock_main.metadata = {
        "file": "main.py",
        "start_line": 5,
        "end_line": 15,
        "chunk_type": "function",
    }
    mock_main.name = "main"

    mock_searcher.get_by_chunk_id.side_effect = lambda cid: {
        main_chunk_id: mock_main
    }.get(cid)

    result = impact_analyzer._build_graph_relationships(
        helper_chunk_id, inbound, [], None
    )

    assert "imported_by" in result
    assert len(result["imported_by"]) == 1

    import_rel = result["imported_by"][0]
    assert import_rel["chunk_id"] == main_chunk_id
    assert import_rel["file"] == "main.py"
    assert import_rel["relationship_type"] == "imports"


# ============================================================================
# FORWARD RELATIONSHIP TESTS
# ============================================================================


def test_forward_uses_type(impact_analyzer, mock_searcher):
    """Test forward uses_type relationship (function using a type).

    Scenario:
        - Our chunk: service.py:10-20:function:process
        - Outbound edges to "User", "int", "str" (uses_type)
    """
    process_chunk_id = "service.py:10-20:function:process"

    outbound = [
        RelationshipEntry(
            "User",
            "uses_type",
            "outbound",
            1,
            {
                "line_number": 10,
                "confidence": 1.0,
                "metadata": {"annotation_location": "parameter"},
            },
        ),
        RelationshipEntry(
            "int",
            "uses_type",
            "outbound",
            1,
            {
                "line_number": 10,
                "confidence": 1.0,
                "metadata": {"annotation_location": "parameter"},
            },
        ),
        RelationshipEntry(
            "str",
            "uses_type",
            "outbound",
            1,
            {
                "line_number": 12,
                "confidence": 1.0,
                "metadata": {"annotation_location": "return"},
            },
        ),
    ]

    result = impact_analyzer._build_graph_relationships(
        process_chunk_id, [], outbound, None
    )

    assert "uses_types" in result
    assert len(result["uses_types"]) == 3

    type_names = {rel["target_name"] for rel in result["uses_types"]}
    assert type_names == {"User", "int", "str"}

    user_rel = next(r for r in result["uses_types"] if r["target_name"] == "User")
    assert user_rel["metadata"]["annotation_location"] == "parameter"


def test_forward_imports(impact_analyzer, mock_searcher):
    """Test forward imports relationship."""
    main_chunk_id = "main.py:1-50:function:main"

    outbound = [
        RelationshipEntry(
            "os",
            "imports",
            "outbound",
            1,
            {
                "line_number": 1,
                "confidence": 1.0,
                "metadata": {"import_type": "import"},
            },
        ),
        RelationshipEntry(
            "sys",
            "imports",
            "outbound",
            1,
            {
                "line_number": 2,
                "confidence": 1.0,
                "metadata": {"import_type": "import"},
            },
        ),
        RelationshipEntry(
            "typing.List",
            "imports",
            "outbound",
            1,
            {"line_number": 3, "confidence": 1.0, "metadata": {"import_type": "from"}},
        ),
    ]

    result = impact_analyzer._build_graph_relationships(
        main_chunk_id, [], outbound, None
    )

    assert "imports" in result
    assert len(result["imports"]) == 3

    import_names = {rel["target_name"] for rel in result["imports"]}
    assert import_names == {"os", "sys", "typing.List"}


def test_forward_inherits_with_fallback(impact_analyzer, mock_searcher):
    """Test forward inherits relationship with graceful fallback.

    Scenario:
        - Our chunk: Child class with two outbound inherits edges
        - Parent and BaseMixin not found in index → graceful degradation
    """
    child_chunk_id = "models.py:40-60:class:Child"

    outbound = [
        RelationshipEntry(
            "Parent", "inherits", "outbound", 1, {"line_number": 40, "confidence": 1.0}
        ),
        RelationshipEntry(
            "BaseMixin",
            "inherits",
            "outbound",
            1,
            {"line_number": 40, "confidence": 1.0},
        ),
    ]

    mock_searcher.get_by_chunk_id.return_value = None

    result = impact_analyzer._build_graph_relationships(
        child_chunk_id, [], outbound, None
    )

    assert "parent_classes" in result
    assert len(result["parent_classes"]) == 2

    parent_rel = next(
        r for r in result["parent_classes"] if r["target_name"] == "Parent"
    )
    assert parent_rel["target_name"] == "Parent"
    assert "note" in parent_rel
    assert "not in index" in parent_rel["note"].lower()


# ============================================================================
# EDGE CASE TESTS
# ============================================================================


def test_no_relationships_returns_empty_lists(impact_analyzer):
    """Test that empty input produces all-empty relationship lists."""
    result = impact_analyzer._build_graph_relationships("some_chunk_id", [], [], None)

    assert all(len(v) == 0 for v in result.values())


def test_unknown_relationship_type_skipped(impact_analyzer):
    """Test that entries with unknown relationship types are skipped gracefully."""
    chunk_id = "test.py:1-10:function:test"

    outbound = [RelationshipEntry("Target", "unknown_edge_type", "outbound", 1, {})]

    result = impact_analyzer._build_graph_relationships(chunk_id, [], outbound, None)

    assert all(len(v) == 0 for v in result.values())


def test_parallel_edges_fan_out_to_multiple_buckets(impact_analyzer):
    """Test that a single entry's parallel_edges fan out into every matching
    relationship-type bucket, not just the type the entry happens to be
    labeled with (the parallel-edge-collapse fix, ADR-0027).

    Scenario:
        - Our chunk: test.py:1-10:class:Concrete
        - Target base.py:1-5:class:ABC is reached by BOTH an 'implements'
          edge and a 'uses_constant' edge (the ALL_CAPS-base-class repro:
          both extractors fire on the same node pair).
        - The primary edge is 'uses_constant' (whichever type
          get_edge_data() would pick), but both types must be bucketed.
    """
    chunk_id = "test.py:1-10:class:Concrete"
    target_id = "base.py:1-5:class:ABC"

    outbound = [
        RelationshipEntry(
            chunk_id=target_id,
            relationship_type="uses_constant",  # primary; irrelevant to fan-out
            direction="outbound",
            depth=1,
            edge_data={"line_number": 3, "confidence": 1.0},
            parallel_edges=[
                {
                    "relationship_type": "uses_constant",
                    "line_number": 3,
                    "confidence": 1.0,
                },
                {
                    "relationship_type": "implements",
                    "line_number": 3,
                    "confidence": 1.0,
                },
            ],
        )
    ]

    result = impact_analyzer._build_graph_relationships(chunk_id, [], outbound, None)

    assert len(result["uses_constants"]) == 1
    assert len(result["implements_protocols"]) == 1
    assert result["uses_constants"][0]["relationship_type"] == "uses_constant"
    assert result["implements_protocols"][0]["relationship_type"] == "implements"


def test_no_parallel_edges_falls_back_to_single_type(impact_analyzer):
    """Test that an entry with an empty parallel_edges list (e.g. a
    hand-built test fixture that never populated it) still buckets under
    its own relationship_type — the fan-out helper's fallback path."""
    chunk_id = "test.py:1-10:class:Concrete"
    target_id = "base.py:1-5:class:ABC"

    outbound = [
        RelationshipEntry(
            chunk_id=target_id,
            relationship_type="implements",
            direction="outbound",
            depth=1,
            edge_data={"line_number": 3, "confidence": 1.0},
        )
    ]

    result = impact_analyzer._build_graph_relationships(chunk_id, [], outbound, None)

    assert len(result["implements_protocols"]) == 1
    assert "uses_constants" in result
    assert len(result["uses_constants"]) == 0


def test_skip_legacy_calls_relationships(impact_analyzer):
    """Test that 'calls' relationship entries are skipped (handled by caller enrichment)."""
    chunk_id = "test.py:1-10:function:test"

    outbound = [
        RelationshipEntry("target1", "calls", "outbound", 1, {"line_number": 5})
    ]
    inbound = [RelationshipEntry("source1", "calls", "inbound", 1, {"line_number": 3})]

    result = impact_analyzer._build_graph_relationships(
        chunk_id, inbound, outbound, None
    )

    assert all(len(v) == 0 for v in result.values())


def test_symbol_name_extraction(impact_analyzer, mock_searcher):
    """Test that inbound entries with arbitrary chunk_ids are correctly enriched."""
    chunk_id = "deep/path/file.py:100-200:class:ComplexClassName"

    inbound = [
        RelationshipEntry(
            "user_chunk",
            "uses_type",
            "inbound",
            1,
            {"line_number": 10, "confidence": 1.0},
        )
    ]

    mock_user = Mock(
        chunk_id="user_chunk",
        metadata={
            "file": "user.py",
            "start_line": 10,
            "end_line": 20,
            "chunk_type": "function",
        },
        name="use_it",
    )
    mock_searcher.get_by_chunk_id.return_value = mock_user

    result = impact_analyzer._build_graph_relationships(chunk_id, inbound, [], None)

    assert len(result["used_as_type_in"]) == 1


# ============================================================================
# EXCLUDE_DIRS FILTER TESTS (Issue #4)
# ============================================================================


def test_analyze_impact_filters_similar_code_by_exclude_dirs(
    impact_analyzer, mock_searcher, mock_graph_engine
):
    """Test that similar_code results respect exclude_dirs filter (Issue #4)."""
    target_id = "src/main.py:10-20:function:process"

    # Target chunk must be findable
    mock_target = Mock()
    mock_target.metadata = {
        "file": "src/main.py",
        "start_line": 10,
        "end_line": 20,
        "chunk_type": "function",
    }
    mock_searcher.get_by_chunk_id.return_value = mock_target

    # No callers from graph
    mock_graph_engine.get_relationships.return_value = []

    # similar_code results (thin SearchResult format) - one from tests/, one from src/
    mock_similar_1 = Mock()
    mock_similar_1.chunk_id = "tests/test_main.py:5-15:function:test_process"
    mock_similar_1.score = 0.95
    mock_similar_1.source = "similarity"
    mock_similar_1.metadata = {
        "relative_path": "tests/test_main.py",
        "file_path": "tests/test_main.py",
        "start_line": 5,
        "end_line": 15,
        "chunk_type": "function",
    }

    mock_similar_2 = Mock()
    mock_similar_2.chunk_id = "src/utils.py:30-40:function:helper"
    mock_similar_2.score = 0.85
    mock_similar_2.source = "similarity"
    mock_similar_2.metadata = {
        "relative_path": "src/utils.py",
        "file_path": "src/utils.py",
        "start_line": 30,
        "end_line": 40,
        "chunk_type": "function",
    }

    mock_searcher.find_similar_to_chunk.return_value = [
        mock_similar_1,
        mock_similar_2,
    ]

    report = impact_analyzer.analyze_impact(chunk_id=target_id, exclude_dirs=["tests/"])

    assert len(report.similar_code) == 1


# ============================================================================
# INDIRECT_CALLERS DEDUP/SORT TESTS
# ============================================================================


def test_analyze_impact_dedups_and_sorts_indirect_callers(
    impact_analyzer, mock_searcher, mock_graph_engine
):
    """indirect_callers must be routed through _dedup_and_sort_edges just like
    direct_callers/direct_callees. Two depth>1 inbound edges resolving to the
    same chunk_id (e.g. via different graph-node variants of one symbol) must
    collapse to a single entry, keeping the higher-resolver_confidence
    provenance -- previously this list shipped raw, so both entries and their
    non-deterministic relative order would have survived into the report.
    """
    target_id = "src/main.py:10-20:function:process"

    mock_target = Mock()
    mock_target.metadata = {
        "file": "src/main.py",
        "start_line": 10,
        "end_line": 20,
        "chunk_type": "function",
    }

    dup_chunk_id = "src/callers.py:1-5:function:dup_caller"
    mock_dup_caller = Mock()
    mock_dup_caller.metadata = {
        "file": "src/callers.py",
        "start_line": 1,
        "end_line": 5,
        "chunk_type": "function",
    }
    mock_dup_caller.score = 1.0

    def _get_by_chunk_id(cid):
        return {target_id: mock_target, dup_chunk_id: mock_dup_caller}.get(cid)

    mock_searcher.get_by_chunk_id.side_effect = _get_by_chunk_id
    mock_searcher.find_similar_to_chunk.return_value = []

    # Same chunk_id reached at two different depths/provenances -- exactly the
    # _enrich_callers collision _dedup_and_sort_edges exists to resolve.
    indirect_entries = [
        RelationshipEntry(
            chunk_id=dup_chunk_id,
            relationship_type="calls",
            direction="inbound",
            depth=2,
            edge_data={"resolver_source": "ast", "resolver_confidence": 0.5},
        ),
        RelationshipEntry(
            chunk_id=dup_chunk_id,
            relationship_type="calls",
            direction="inbound",
            depth=3,
            edge_data={"resolver_source": "lsp", "resolver_confidence": 0.98},
        ),
    ]

    def _get_relationships(
        chunk_id, direction, relation_types=None, max_depth=1, budget=None
    ):
        # Both entries are `calls` edges, so they pass the caller-list filter;
        # the 1-hop typed-section query (max_depth=1) sees no depth-1 entries.
        return (
            [e for e in indirect_entries if e.depth <= max_depth]
            if direction == "inbound"
            else []
        )

    mock_graph_engine.get_relationships.side_effect = _get_relationships

    report = impact_analyzer.analyze_impact(chunk_id=target_id)

    assert len(report.indirect_callers) == 1
    entry = report.indirect_callers[0]
    assert entry["chunk_id"] == dup_chunk_id
    assert entry["resolver_confidence"] == 0.98  # best-provenance kept
    assert entry["resolver_source"] == "lsp"
    # total_impacted must reflect the deduped length, not the raw pre-dedup count.
    assert report.total_impacted == len(report.direct_callers) + 1 + len(
        report.similar_code
    )


# ============================================================================
# _resolve_target TESTS
# ============================================================================


def _make_mock_result(chunk_id: str, chunk_type: str = "function"):
    r = Mock()
    r.chunk_id = chunk_id
    r.metadata = {"chunk_type": chunk_type, "file": chunk_id.split(":")[0]}
    r.chunk_type = chunk_type
    r.file_path = chunk_id.split(":")[0]
    return r


class TestResolveTarget:
    """_resolve_target should prefer exact lookups over semantic search."""

    def _make_analyzer_with_caches(self, mock_searcher, graph_storage=None):
        """Build a RelationshipAnalyzer with an optional pre-wired graph_storage mock."""
        from graph.graph_queries import GraphQueryEngine
        from search.relationship_analyzer import RelationshipAnalyzer

        engine = None
        if graph_storage is not None:
            engine = Mock(spec=GraphQueryEngine)
            engine.storage = graph_storage

        return RelationshipAnalyzer(searcher=mock_searcher, graph_engine=engine)

    def test_resolve_via_graph_lookup_does_not_call_search(self, mock_searcher):
        """Tier-1 exact lookup: graph name index hit avoids searcher.search."""
        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = ["pkg/mod.py:10-20:function:my_func"]

        mock_result = _make_mock_result("pkg/mod.py:10-20:function:my_func", "function")
        mock_searcher.get_by_chunk_id.return_value = mock_result

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(None, "my_func", None)

        assert cid == "pkg/mod.py:10-20:function:my_func"
        mock_searcher.search.assert_not_called()

    def test_resolve_via_graph_suffix_scan_class_qualified(self, mock_searcher):
        """Tier-1 suffix scan: chunk_id ending with '.method_name' is matched."""
        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = []  # "get_project_storage_dir" not in _name_index as bare

        # Graph nodes include the qualified chunk_id
        qualified_cid = "mcp_server/storage_manager.py:206-340:method:StorageManager.get_project_storage_dir"
        mock_gs.graph.nodes.return_value = [
            "scripts/list_projects_parseable.py:27-78:function:main",  # caller — should NOT match
            qualified_cid,
        ]

        mock_result = _make_mock_result(qualified_cid, "method")
        mock_searcher.get_by_chunk_id.return_value = mock_result

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(None, "get_project_storage_dir", None)

        assert cid == qualified_cid
        mock_searcher.search.assert_not_called()

    def test_resolve_semantic_fallback_prefers_method_over_class(self, mock_searcher):
        """Tier-2 semantic: inverted type priority picks method/function before class."""
        # Both exact tiers miss
        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = []
        mock_gs.graph.nodes.return_value = []

        class_result = _make_mock_result("a.py:1-200:class:SearchFactory", "class")
        method_result = _make_mock_result(
            "b.py:10-20:method:StorageManager.get_project_storage_dir", "method"
        )
        mock_searcher.search.return_value = [class_result, method_result]
        mock_searcher.get_by_chunk_id.return_value = None

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(None, "get_project_storage_dir", None)

        assert cid == method_result.chunk_id, (
            f"Expected the method chunk id to win under inverted type "
            f"priority, got {cid}"
        )
        assert result.chunk_type == "method"

    def test_resolve_name_matching_handles_class_qualified_method(self, mock_searcher):
        """Name-match filter accepts 'Foo.bar' when querying bare 'bar'."""
        # Both exact tiers miss → falls to semantic
        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = []
        mock_gs.graph.nodes.return_value = []

        # chunk_id last segment is qualified
        qualified_method = _make_mock_result("file.py:10-20:method:Foo.bar", "method")
        # class result would win under old priority
        class_result = _make_mock_result("file.py:1-100:class:Foo", "class")
        mock_searcher.search.return_value = [class_result, qualified_method]
        mock_searcher.get_by_chunk_id.return_value = None

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(None, "bar", None)

        # The qualified method matches via .split(".")[-1] == "bar"; class does not match
        # so matching = [qualified_method], candidates = [qualified_method]
        assert cid == "file.py:10-20:method:Foo.bar"

    def test_resolve_symbol_not_found_raises(self, mock_searcher):
        """All tiers miss → SearchError raised."""
        from search.exceptions import SearchError

        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = []
        mock_gs.graph.nodes.return_value = []
        mock_searcher.search.return_value = []

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)

        import pytest

        with pytest.raises(SearchError):
            analyzer._resolve_target(None, "nonexistent_symbol", None)

    # ------------------------------------------------------------------
    # Fix 1: stale chunk_id falls back to symbol resolution
    # ------------------------------------------------------------------

    def test_stale_chunk_id_falls_back_via_graph_lookup(self, mock_searcher):
        """A chunk_id that misses the store but whose symbol is in the graph resolves.

        Reproduces: find_connections('path:339-342:method:Cls.method') where the
        file was edited and the current chunk is at 'path:350-353:method:Cls.method'.
        The graph name index maps 'Cls.method' → current chunk_id.
        """
        stale_id = "td_exporter/CUDAIPCExtension.py:339-342:method:CUDAIPCExtension.verbose_performance"
        current_id = "td_exporter/CUDAIPCExtension.py:350-353:method:CUDAIPCExtension.verbose_performance"

        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = [current_id]

        current_result = _make_mock_result(current_id, "method")
        mock_searcher.get_by_chunk_id.side_effect = lambda cid: (
            current_result if cid == current_id else None
        )

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(stale_id, None, None)

        assert cid == current_id
        assert result is current_result

    def test_stale_chunk_id_falls_back_via_semantic_search(self, mock_searcher):
        """A stale chunk_id falls through all the way to semantic search."""

        stale_id = "src/auth.py:10-20:method:AuthManager.validate"

        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = []
        mock_gs.graph.nodes.return_value = []

        current_result = _make_mock_result(
            "src/auth.py:15-25:method:AuthManager.validate", "method"
        )
        mock_searcher.get_by_chunk_id.return_value = None
        mock_searcher.search.return_value = [current_result]

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(stale_id, None, None)

        # mock_gs.get_nodes_by_name/.graph.nodes are both empty and
        # get_by_chunk_id returns None, so current_result's line range
        # (15-25, distinct from stale_id's 10-20) is reachable only via
        # mock_searcher.search.return_value -- this equality already proves
        # search() fired and its result was consumed, making a separate
        # assert_called_once() redundant.
        assert cid == "src/auth.py:15-25:method:AuthManager.validate"

    def test_chunk_id_ending_in_line_range_still_raises(self, mock_searcher):
        """A chunk_id whose last segment is a line range has no symbol to derive.

        Discriminator is "does the last segment look like a line range", not
        colon-part count — this id is genuinely nameless (path + range only),
        so no fallback is possible and the miss must raise immediately.
        """
        from search.exceptions import SearchError

        short_id = "src/auth.py:10-20"  # last segment is a line range
        mock_searcher.get_by_chunk_id.return_value = None

        analyzer = self._make_analyzer_with_caches(mock_searcher)
        with pytest.raises(SearchError, match="Chunk not found"):
            analyzer._resolve_target(short_id, None, None)

    def test_bare_symbol_as_chunk_id_raises_with_actionable_message(
        self, mock_searcher
    ):
        """A bare symbol name (no colon at all) passed as chunk_id gets a clear,
        actionable error naming the expected format and the symbol_name= escape hatch.
        """
        from search.exceptions import SearchError

        mock_searcher.get_by_chunk_id.return_value = None

        analyzer = self._make_analyzer_with_caches(mock_searcher)
        with pytest.raises(SearchError, match=r"Expected 'path:start-end:type:name'"):
            analyzer._resolve_target("score_layout", None, None)

    # ------------------------------------------------------------------
    # H1/H2 fix: shorthand "file.py:symbol" chunk_ids resolve, and a path
    # hint recovered alongside the symbol prefers same-file candidates.
    # ------------------------------------------------------------------

    def test_shorthand_file_symbol_chunk_id_resolves_via_symbol(self, mock_searcher):
        """The reported bug: 'file.py:symbol' shorthand resolves via the symbol cascade.

        Reproduces find_connections(chunk_id="tools/td_layout.py:score_layout").
        """
        shorthand_id = "tools/td_layout.py:score_layout"
        current_id = "tools/td_layout.py:498-535:function:score_layout"

        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = [current_id]

        current_result = _make_mock_result(current_id, "function")
        mock_searcher.get_by_chunk_id.side_effect = lambda cid: (
            current_result if cid == current_id else None
        )

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(shorthand_id, None, None)

        assert cid == current_id
        assert result is current_result

    def test_shorthand_prefers_same_file_candidate(self, mock_searcher):
        """H2: a shorthand's recovered path hint picks the same-file candidate
        among multiple graph name-index matches (e.g. a symbol defined in many
        files, like a TouchDesigner ``onValueChange`` callback).
        """
        shorthand_id = "extensions/Foo.py:onValueChange"
        other_file_id = "extensions/Bar.py:12-20:function:onValueChange"
        same_file_id = "extensions/Foo.py:30-45:function:onValueChange"

        mock_gs = Mock()
        # Same-file match is NOT first in the raw graph-index order.
        mock_gs.get_nodes_by_name.return_value = [other_file_id, same_file_id]

        same_file_result = _make_mock_result(same_file_id, "function")
        other_file_result = _make_mock_result(other_file_id, "function")
        mock_searcher.get_by_chunk_id.side_effect = lambda cid: {
            other_file_id: other_file_result,
            same_file_id: same_file_result,
        }.get(cid)

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(shorthand_id, None, None)

        assert cid == same_file_id

    def test_stale_chunk_id_prefers_same_file_candidate(self, mock_searcher):
        """H2 on the 4-part stale-ID path: same-file candidate wins the Tier-2
        semantic fallback even when the cross-file match ranks higher in
        raw search order.
        """
        stale_id = "extensions/Foo.py:10-20:function:onValueChange"

        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = []
        mock_gs.graph.nodes.return_value = []

        same_file_result = _make_mock_result(
            "extensions/Foo.py:30-45:function:onValueChange", "function"
        )
        other_file_result = _make_mock_result(
            "extensions/Bar.py:12-20:function:onValueChange", "function"
        )
        mock_searcher.get_by_chunk_id.return_value = None
        # Semantic search ranks the cross-file match first — would win without path_hint.
        mock_searcher.search.return_value = [other_file_result, same_file_result]

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(stale_id, None, None)

        assert cid == "extensions/Foo.py:30-45:function:onValueChange"

    def test_explicit_symbol_name_survives_chunk_id_miss(self, mock_searcher):
        """An explicit symbol_name argument wins over one derived from a
        mismatched chunk_id, rather than being silently overwritten.
        """
        shorthand_id = "tools/td_layout.py:wrong_symbol"
        explicit_symbol = "score_layout"
        current_id = "tools/td_layout.py:498-535:function:score_layout"

        mock_gs = Mock()
        mock_gs.get_nodes_by_name.return_value = [current_id]

        current_result = _make_mock_result(current_id, "function")
        mock_searcher.get_by_chunk_id.side_effect = lambda cid: (
            current_result if cid == current_id else None
        )

        analyzer = self._make_analyzer_with_caches(mock_searcher, graph_storage=mock_gs)
        result, cid = analyzer._resolve_target(shorthand_id, explicit_symbol, None)

        assert cid == current_id
        # Queried by the caller's explicit symbol, not "wrong_symbol" derived
        # from the shorthand.
        mock_gs.get_nodes_by_name.assert_called_once_with(explicit_symbol)


# ============================================================================
# Fix 2: unresolvable graph-edge IDs marked as non-queryable
# ============================================================================


class TestLeakPrevention:
    """_enrich_forward/_enrich_reverse should not emit queryable dead chunk_ids."""

    def _make_analyzer(self, get_by_chunk_id_return=None):
        """Build a minimal RelationshipAnalyzer with a mock searcher."""
        from search.relationship_analyzer import RelationshipAnalyzer

        searcher = Mock()
        searcher.get_by_chunk_id.return_value = get_by_chunk_id_return
        searcher.dense_index = None
        searcher.chunk_ids = []

        engine = Mock()
        engine.get_relationships.return_value = []
        engine.get_direct_successors.return_value = []
        engine.get_stats.return_value = {}
        engine.storage = None

        return RelationshipAnalyzer(searcher=searcher, graph_engine=engine)

    def test_enrich_reverse_miss_has_empty_source_chunk_id(self):
        """_enrich_reverse: when source chunk is not in store, source_chunk_id must be ''."""
        analyzer = self._make_analyzer(get_by_chunk_id_return=None)
        entry = RelationshipEntry(
            chunk_id="some/file.py:100-120:method:Cls.gone",
            relationship_type="inherits",
            direction="inbound",
            depth=1,
            edge_data={"line_number": 100, "confidence": 1.0},
        )

        result = analyzer._enrich_reverse(entry, lambda fp: True)

        assert result is not None
        assert result.get("source_chunk_id") == ""
        assert result.get("resolvable") is False
        assert "note" in result

    def test_enrich_forward_inherits_miss_has_no_live_chunk_id(self):
        """_enrich_forward: when target chunk is not in store, chunk_id must not be a live ID."""
        analyzer = self._make_analyzer(get_by_chunk_id_return=None)
        entry = RelationshipEntry(
            chunk_id="some/file.py:50-60:class:MissingBase",
            relationship_type="inherits",
            direction="outbound",
            depth=1,
            edge_data={"line_number": 50, "confidence": 1.0},
        )

        result = analyzer._enrich_forward(entry, lambda fp: True)

        assert result is not None
        # chunk_id must be absent or empty — never a non-empty unresolvable id
        chunk_id = result.get("chunk_id", "")
        assert chunk_id == ""
        assert result.get("resolvable") is False


# ============================================================================
# Lookup by a name that does not match
# ============================================================================


class TestNameDoesNotMatch:
    """A symbol_name that matches nothing gives candidates, never another symbol."""

    TRAIT = "src/frames.rs:53-57:trait:ProgramFrames"
    OTHER = "src/lib.rs:64-66:function:error"

    def _analyzer(self, tmp_path, chunks, hits=(), previews=None):
        """Analyzer over a real graph; *chunks* are (chunk_id, name) pairs,
        *hits* is what the semantic search returns, best first (in the index,
        also when not in the graph), and *previews* maps a chunk_id to the text
        its metadata holds."""
        from graph.graph_queries import GraphQueryEngine
        from graph.graph_storage import CodeGraphStorage

        storage = CodeGraphStorage("t", storage_dir=tmp_path)
        for chunk_id, name in chunks:
            path, _, kind = chunk_id.split(":")[:3]
            storage.add_node(chunk_id, name, kind, path, "rust")
        indexed = [*(chunk_id for chunk_id, _ in chunks), *hits]
        known = {chunk_id: _make_mock_result(chunk_id) for chunk_id in indexed}
        for chunk_id, text in (previews or {}).items():
            known[chunk_id].metadata["content_preview"] = text
        searcher = Mock()
        searcher.get_by_chunk_id.side_effect = lambda cid, **kwargs: known.get(cid)
        searcher.chunk_ids = list(known)
        searcher.search.return_value = [_make_mock_result(cid) for cid in hits]
        searcher.find_similar_to_chunk.return_value = []
        return RelationshipAnalyzer(searcher, GraphQueryEngine(storage)), storage

    def test_unmatched_name_raises_with_the_owner_first(self, tmp_path):
        from search.exceptions import SymbolNotFoundError

        module = "src/frames.rs:0-0:module:frames"
        analyzer, _ = self._analyzer(
            tmp_path,
            [(self.TRAIT, "ProgramFrames"), (self.OTHER, "error")],
            hits=[self.OTHER, module],
        )

        with pytest.raises(SymbolNotFoundError) as caught:
            analyzer.analyze_impact(symbol_name="ProgramFrames.render")

        assert caught.value.symbol_name == "ProgramFrames.render"
        assert caught.value.candidates == [self.TRAIT, self.OTHER]

    def test_split_function_is_one_candidate(self, tmp_path):
        from search.exceptions import SymbolNotFoundError

        first = "src/a.rs:1-9:split_block:big"
        second = "src/a.rs:10-19:split_block:big"
        analyzer, _ = self._analyzer(
            tmp_path, [(first, "big"), (second, "big")], hits=[first, second]
        )

        with pytest.raises(SymbolNotFoundError) as caught:
            analyzer.analyze_impact(symbol_name="bigger")

        assert caught.value.candidates == [first]

    def test_double_colon_name_resolves_as_dotted(self, tmp_path):
        method = "src/w.rs:5-9:method:Widget.save"
        analyzer, _ = self._analyzer(tmp_path, [(method, "save")], hits=[self.OTHER])

        report = analyzer.analyze_impact(symbol_name="Widget::save")

        assert report.chunk_id == method

    def test_placeholder_name_does_not_hide_the_real_method(self, tmp_path):
        """An unresolved self.method() call adds a placeholder named
        'Type.method'; the name index then returns only that placeholder."""
        method = "src/t.rs:5-9:method:Timer.start"
        caller = "src/t.rs:11-15:method:Timer.run"
        analyzer, storage = self._analyzer(
            tmp_path, [(method, "start"), (caller, "run")]
        )
        storage.add_call_edge(caller, "Timer.start")
        # The server reads a saved graph, and load() indexes placeholders by name.
        storage.save()
        storage.load()
        assert storage.get_nodes_by_name("Timer.start") == ["Timer.start"]

        report = analyzer.analyze_impact(symbol_name="Timer.start")

        assert report.chunk_id == method

    def _ambiguous(self, analyzer, **asked):
        from search.exceptions import AmbiguousSymbolError

        with pytest.raises(AmbiguousSymbolError) as caught:
            analyzer.analyze_impact(**asked)
        return caught.value

    def test_shared_name_raises_with_each_symbol_once(self, tmp_path):
        first = "src/a.rs:1-9:split_block:render"
        fragment = "src/a.rs:10-19:split_block:render"
        second = "src/b.rs:1-9:method:Card.render"
        analyzer, storage = self._analyzer(
            tmp_path,
            [(first, "render"), (fragment, "render"), (second, "render")],
        )
        storage.add_call_edge(second, "render")

        error = self._ambiguous(analyzer, symbol_name="render")

        assert error.symbol_name == "render"
        assert error.candidates == [first, second]
        assert error.match_count == 2

    def test_shared_qualified_name_raises(self, tmp_path):
        """Two crates can each have a Worker with a run method."""
        first = "a/src/worker.rs:5-9:method:Worker.run"
        second = "b/src/worker.rs:7-30:method:Worker.run"
        analyzer, _ = self._analyzer(tmp_path, [(first, "run"), (second, "run")])

        for name in ("Worker.run", "Worker::run"):
            error = self._ambiguous(analyzer, symbol_name=name)
            assert error.candidates == [first, second]

    def test_shared_name_lists_five_and_counts_all(self, tmp_path):
        chunks = [(f"src/m{i}.rs:1-9:function:new", "new") for i in range(8)]
        analyzer, _ = self._analyzer(tmp_path, chunks)

        error = self._ambiguous(analyzer, symbol_name="new")

        assert len(error.candidates) == 5
        assert error.match_count == 8

    def test_exclude_dirs_leaves_one_symbol(self, tmp_path):
        double = "tests/fake.py:1-9:class:UserService"
        wanted = "src/user.py:1-9:class:UserService"
        analyzer, _ = self._analyzer(
            tmp_path, [(double, "UserService"), (wanted, "UserService")]
        )

        report = analyzer.analyze_impact(
            symbol_name="UserService", exclude_dirs=["tests/"]
        )

        assert report.chunk_id == wanted
        assert "other_matches" not in report.to_dict()

    def test_name_only_in_an_excluded_folder_is_not_found(self, tmp_path):
        from search.exceptions import SymbolNotFoundError

        analyzer, _ = self._analyzer(tmp_path, [("tests/fake.py:1-9:class:Svc", "Svc")])

        with pytest.raises(SymbolNotFoundError) as caught:
            analyzer.analyze_impact(symbol_name="Svc", exclude_dirs=["tests/"])

        assert caught.value.candidates == []

    def test_short_chunk_id_shared_inside_its_file_raises(self, tmp_path):
        methods = ["src/a.py:1-9:method:A.run", "src/a.py:11-19:method:B.run"]
        other = "src/b.py:1-9:method:C.run"
        analyzer, _ = self._analyzer(
            tmp_path, [(cid, "run") for cid in [other, *methods]]
        )

        error = self._ambiguous(analyzer, chunk_id="src/a.py:run")

        assert error.candidates == methods
        assert error.match_count == 2

    @pytest.mark.parametrize(
        "asked",
        ["src/a.py:40-49:function:run", "src/a.py:function:run", "src/a.py:run"],
        ids=["old-lines", "no-lines", "name-only"],
    )
    def test_moved_function_wins_over_a_method_in_its_file(self, tmp_path, asked):
        method = "src/a.py:1-9:method:A.run"
        moved = "src/a.py:11-19:function:run"
        analyzer, _ = self._analyzer(tmp_path, [(method, "run"), (moved, "run")])

        assert analyzer.analyze_impact(chunk_id=asked).chunk_id == moved

    def test_old_chunk_id_in_an_excluded_folder_keeps_its_symbol(self, tmp_path):
        """exclude_dirs must not swap the symbol that was asked for by chunk_id."""
        moved = "tests/fake.py:11-19:function:run"
        analyzer, _ = self._analyzer(
            tmp_path, [("src/a.py:1-9:function:run", "run"), (moved, "run")]
        )

        for asked in ("tests/fake.py:1-9:function:run", "tests/fake.py:run"):
            report = analyzer.analyze_impact(chunk_id=asked, exclude_dirs=["tests/"])
            assert report.chunk_id == moved

    def test_overloads_and_their_implementation_are_one_symbol(self, tmp_path):
        stub = "src/a.py:3-4:decorated_definition:A.go"
        body = "src/a.py:5-9:method:A.go"
        analyzer, _ = self._analyzer(tmp_path, [(stub, "go"), (body, "go")])

        report = analyzer.analyze_impact(symbol_name="A.go")

        assert report.chunk_id == body
        assert report.to_dict()["other_matches"] == [stub]

    def test_overload_stub_loses_in_every_lookup(self):
        """Edge recovery and "similar to X" take the first of only_definition."""
        from search.relationship_analyzer import only_definition

        stub = "src/a.py:3-4:decorated_definition:go"
        body = "src/a.py:5-9:function:go"
        getter = "src/a.py:11-12:decorated_definition:A.size"
        setter = "src/a.py:13-14:decorated_definition:A.size"

        assert only_definition([stub, body], None, None) == [body, stub]
        assert only_definition([getter, setter], None, None) == [getter, setter]

    def test_type_and_its_impl_block_are_one_symbol(self, tmp_path):
        impl = "src/w.rs:11-40:impl:Widget"
        struct = "src/w.rs:1-9:struct:Widget"
        analyzer, _ = self._analyzer(tmp_path, [(impl, "Widget"), (struct, "Widget")])

        report = analyzer.analyze_impact(symbol_name="Widget")

        assert report.chunk_id == struct
        assert report.other_match_count == 1
        assert report.to_dict()["other_matches"] == [impl]

    def test_node_without_a_chunk_does_not_make_a_name_shared(self, tmp_path):
        """A graph node whose chunk is gone could not be looked up as a candidate."""
        gone = "src/gone.rs:1-9:function:render"
        wanted = "src/a.rs:1-9:function:render"
        analyzer, storage = self._analyzer(tmp_path, [(wanted, "render")])
        storage.add_node(gone, "render", "function", "src/gone.rs", "rust")

        report = analyzer.analyze_impact(symbol_name="render")

        assert report.chunk_id == wanted
        assert "other_matches" not in report.to_dict()

    def test_name_shared_only_in_search_hits_raises(self, tmp_path):
        """The graph can lack chunks that the search index has."""
        hits = ["a.sh:1-9:function:run", "b.sh:1-9:function:run"]
        analyzer, _ = self._analyzer(tmp_path, [], hits=hits)

        assert self._ambiguous(analyzer, symbol_name="run").candidates == hits

    def test_chunk_id_lookup_lists_no_other_matches(self, tmp_path):
        first = "src/a.rs:1-9:function:render"
        second = "src/b.rs:1-9:method:Card.render"
        analyzer, _ = self._analyzer(tmp_path, [(first, "render"), (second, "render")])

        report = analyzer.analyze_impact(chunk_id=first)

        assert "other_matches" not in report.to_dict()

    def test_chunk_id_without_lines_stays_in_its_file(self, tmp_path):
        """The kind in 'path:kind:name' is not part of the path."""
        elsewhere = "src/a.rs:1-9:function:main"
        wanted = "src/b.rs:1-9:function:main"
        analyzer, _ = self._analyzer(tmp_path, [(elsewhere, "main"), (wanted, "main")])

        report = analyzer.analyze_impact(chunk_id="src/b.rs:function:main")

        assert report.chunk_id == wanted
        assert "other_matches" not in report.to_dict()

    def test_gone_chunk_id_with_a_shared_name_raises(self, tmp_path):
        first = "src/a.rs:1-9:function:main"
        second = "src/b.rs:1-9:function:main"
        analyzer, _ = self._analyzer(tmp_path, [(first, "main"), (second, "main")])

        error = self._ambiguous(analyzer, chunk_id="src/gone.rs:3-9:function:main")

        assert error.candidates == [first, second]

    def test_gone_chunk_id_with_a_unique_name_is_answered(self, tmp_path):
        moved = "src/a.rs:1-9:function:main"
        analyzer, _ = self._analyzer(tmp_path, [(moved, "main")])

        report = analyzer.analyze_impact(chunk_id="src/gone.rs:3-9:function:main")

        assert report.chunk_id == moved


class TestWhatIsOneSymbol:
    """Chunk ids are the ones the C, C++, Rust and Python chunkers write."""

    _analyzer = TestNameDoesNotMatch._analyzer
    _ambiguous = TestNameDoesNotMatch._ambiguous

    HEADER = "w.h:9-9:method:Out.execute"
    SOURCE = "w.cpp:10-12:function:n.Out::execute"
    PREVIEWS = {
        HEADER: "void execute(int x);",
        SOURCE: "void Out::execute(int x) {\n  publish(x);\n}",
    }

    def _execute(self, tmp_path):
        chunks = [(self.HEADER, "execute"), (self.SOURCE, "Out::execute")]
        analyzer, _ = self._analyzer(tmp_path, chunks, previews=self.PREVIEWS)
        return analyzer

    @pytest.mark.parametrize(
        "asked",
        ["execute", "Out.execute", "Out::execute"],
        ids=["bare", "dotted", "double-colon"],
    )
    def test_header_prototype_and_definition_answer_the_definition(
        self, tmp_path, asked
    ):
        report = self._execute(tmp_path).analyze_impact(symbol_name=asked)

        assert report.chunk_id == self.SOURCE
        assert report.to_dict()["other_matches"] == [self.HEADER]

    def test_prototype_with_no_definition_is_answered(self, tmp_path):
        analyzer, _ = self._analyzer(
            tmp_path,
            [(self.HEADER, "execute")],
            previews={self.HEADER: self.PREVIEWS[self.HEADER]},
        )

        assert analyzer.analyze_impact(symbol_name="execute").chunk_id == self.HEADER

    def test_class_with_an_out_of_line_constructor_is_the_class(self, tmp_path):
        cls = "w.h:5-12:class:n.Out"
        declared = "w.h:7-7:method:Out.Out"
        defined = "w.cpp:7-9:function:n.Out::Out"
        analyzer, _ = self._analyzer(
            tmp_path, [(cls, "Out"), (declared, "Out"), (defined, "Out::Out")]
        )

        assert analyzer.analyze_impact(symbol_name="Out").chunk_id == cls

    @pytest.mark.parametrize(
        ("first", "second", "asked"),
        [
            ("x.cpp:1-5:function:A::run", "x.cpp:7-9:function:B::run", "run"),
            ("o.cpp:1-3:function:add", "o.cpp:4-6:function:add", "add"),
            ("a.rs:3-5:method:A.fmt", "a.rs:8-10:method:A.fmt", "A.fmt"),
        ],
        ids=["two-classes-one-file", "overloads", "two-trait-impls"],
    )
    def test_two_functions_in_one_file_are_shared(self, tmp_path, first, second, asked):
        name = first.split(":", 3)[3]
        analyzer, _ = self._analyzer(
            tmp_path, [(first, name), (second, second.split(":", 3)[3])]
        )

        error = self._ambiguous(analyzer, symbol_name=asked)

        assert error.candidates == [first, second]

    def test_old_chunk_id_that_fits_two_overloads_raises(self, tmp_path):
        ids = ["o.cpp:1-3:function:add", "o.cpp:4-6:function:add"]
        analyzer, _ = self._analyzer(tmp_path, [(c, "add") for c in ids])

        error = self._ambiguous(analyzer, chunk_id="o.cpp:20-22:function:add")

        assert error.candidates == ids

    def test_two_definitions_in_two_files_stay_shared(self, tmp_path):
        first = "a.cpp:1-5:function:publish"
        second = "b.cpp:1-5:function:publish"
        previews = {first: "void publish() {\n}", second: "void publish() {\n}"}
        analyzer, _ = self._analyzer(
            tmp_path, [(first, "publish"), (second, "publish")], previews=previews
        )

        error = self._ambiguous(analyzer, symbol_name="publish")

        assert error.candidates == [first, second]

    @pytest.mark.parametrize(
        ("declared", "defined", "asked", "text"),
        [
            (
                "src/r.rs:2-2:method:Runner.run",
                "src/main.rs:10-14:function:run",
                "run",
                "fn run(&self);",
            ),
            (
                "api.h:5-5:function:execute",
                "w.cpp:1-4:function:Worker::execute",
                "execute",
                "void execute(int);",
            ),
        ],
        ids=["trait-method-and-free-function", "c-prototype-and-class-method"],
    )
    def test_unrelated_declaration_stays_a_symbol(
        self, tmp_path, declared, defined, asked, text
    ):
        analyzer, _ = self._analyzer(
            tmp_path,
            [(declared, asked), (defined, defined.split(":", 3)[3])],
            previews={declared: text},
        )

        error = self._ambiguous(analyzer, symbol_name=asked)

        assert error.candidates == [declared, defined]

    def test_old_chunk_id_skips_a_forward_declaration(self, tmp_path):
        declared = "w.c:3-3:function:helper"
        defined = "w.c:20-30:function:helper"
        analyzer, _ = self._analyzer(
            tmp_path,
            [(declared, "helper"), (defined, "helper")],
            previews={declared: "static void helper(int x);"},
        )

        report = analyzer.analyze_impact(chunk_id="w.c:40-50:function:helper")

        assert report.chunk_id == defined

    def test_excluded_graph_match_leaves_the_search_hits(self, tmp_path):
        double = "tests/fake.py:1-9:class:Svc"
        real = "scripts/svc.sh:1-9:function:Svc"
        analyzer, _ = self._analyzer(tmp_path, [(double, "Svc")], hits=[real])

        report = analyzer.analyze_impact(symbol_name="Svc", exclude_dirs=["tests/"])

        assert report.chunk_id == real


class TestSharedCalleeNames:
    """An edge that holds only a name is recovered only when one symbol has it."""

    _analyzer = TestNameDoesNotMatch._analyzer

    def _callees(self, tmp_path, chunks, target, hits=(), caller_suffix=None):
        """Callees of a function in the language of the first chunk or hit."""
        first = [cid for cid, _ in chunks] or list(hits)
        suffix = caller_suffix or first[0].split(":")[0].rsplit(".", 1)[-1]
        caller = f"src/m.{suffix}:1-9:function:run"
        analyzer, storage = self._analyzer(tmp_path, [(caller, "run"), *chunks], hits)
        storage.add_call_edge(caller, target)
        # The server reads a saved graph, and load() indexes placeholders by name.
        storage.save()
        storage.load()
        report = analyzer.analyze_impact(chunk_id=caller).to_dict()
        ids = [c["chunk_id"] for c in report["direct_callees"]]
        return ids, report.get("callee_confidence", {})

    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            ("fs::read_all", ["src/a.cpp:1-9:function:fs.read_all"]),
            ("net::close", []),
            ("x::y::fs::read_all", ["src/a.cpp:1-9:function:fs.read_all"]),
            (
                "fs<std::pair<int, int>>::read_all",
                ["src/a.cpp:1-9:function:fs.read_all"],
            ),
        ],
        ids=["qualifier-picks-one", "other-qualifier", "long-qualifier", "template"],
    )
    def test_qualified_name_keeps_its_qualifier(self, tmp_path, target, expected):
        chunks = [
            ("src/a.cpp:1-9:function:fs.read_all", "read_all"),
            ("src/b.cpp:1-9:function:db.read_all", "read_all"),
            ("src/c.cpp:1-9:function:close", "close"),
        ]

        ids, _ = self._callees(tmp_path, chunks, target)

        assert ids == expected

    @pytest.mark.parametrize(
        ("target", "name"),
        [
            ("Box<int>::operator_count<int>", "operator_count"),
            ("Box<int>::operator[]", "operator[]"),
            ("Box::operator<<", "operator<<"),
        ],
        ids=["not-an-operator", "templated-class-operator", "shift-operator"],
    )
    def test_templates_are_stripped_up_to_an_operator(self, tmp_path, target, name):
        defined = f"src/a.cpp:1-9:method:Box.{name}"

        ids, _ = self._callees(tmp_path, [(defined, name)], target)

        assert ids == [defined]

    @pytest.mark.parametrize("name", ["open", "get"], ids=["builtin", "common"])
    def test_qualified_name_can_end_in_a_builtin_or_common_name(self, tmp_path, name):
        defined = f"src/a.cpp:1-9:function:fs.{name}"

        ids, _ = self._callees(tmp_path, [(defined, name)], f"fs::{name}")

        assert ids == [defined]

    @pytest.mark.parametrize("name", ["min", "get"], ids=["builtin", "common"])
    @pytest.mark.parametrize("prefix", ["std::", ""], ids=["library", "bare"])
    def test_library_name_binds_to_no_project_symbol(self, tmp_path, prefix, name):
        chunks = [(f"src/a.py:1-9:method:Writer.{name}", name)]

        ids, _ = self._callees(tmp_path, chunks, f"{prefix}{name}")

        assert ids == []

    @pytest.mark.parametrize(
        ("caller_suffix", "found"),
        [("rs", False), ("py", True)],
        ids=["rust", "python"],
    )
    def test_name_of_another_language_is_no_callee(
        self, tmp_path, caller_suffix, found
    ):
        defined = "src/a.py:1-9:function:load"

        ids, _ = self._callees(
            tmp_path, [(defined, "load")], "load", caller_suffix=caller_suffix
        )

        assert ids == [defined] * found

    def test_shared_name_is_counted_not_guessed(self, tmp_path):
        ids, counts = self._callees(
            tmp_path,
            [
                ("src/a.rs:1-9:method:Recorder.active", "active"),
                ("src/b.rs:1-9:method:Work.active", "active"),
            ],
            "active",
        )

        assert ids == []
        assert counts == {"exact": 0, "recovered": 0, "ambiguous": 0, "unresolved": 1}

    @pytest.mark.parametrize(
        "chunks",
        [
            [("src/a.rs:1-9:method:Recorder.active", "active")],
            [
                ("src/a.rs:1-9:split_block:active", "active"),
                ("src/a.rs:10-19:split_block:active", "active"),
            ],
            [
                ("src/a.rs:1-9:struct:active", "active"),
                ("src/a.rs:11-19:impl:active", "active"),
            ],
            [
                ("src/a.py:5-9:function:active", "active"),
                ("src/a.py:1-2:decorated_definition:active", "active"),
            ],
            [
                ("src/a.cs:1-90:class:active", "active"),
                ("src/a.cs:5-9:constructor:active.active", "active"),
            ],
        ],
        ids=[
            "one-method",
            "split-function",
            "struct-and-impl",
            "overloads",
            "class-and-ctor",
        ],
    )
    def test_one_definition_is_recovered(self, tmp_path, chunks):
        ids, counts = self._callees(tmp_path, chunks, "active")

        assert ids == [chunks[0][0]]
        assert counts == {"exact": 0, "recovered": 1, "ambiguous": 0}

    def test_moved_chunk_id_is_recovered_in_its_own_file(self, tmp_path):
        moved = "src/b.rs:20-29:function:active"
        ids, counts = self._callees(
            tmp_path,
            [("src/a.rs:1-9:function:active", "active"), (moved, "active")],
            "src/b.rs:1-9:function:active",
        )

        assert ids == [moved]
        assert counts["recovered"] == 1

    def test_chunks_without_a_node_follow_the_same_rule(self, tmp_path):
        """Two chunks with the name are as shared as two graph nodes."""
        hits = ["src/a.rs:1-9:function:active", "src/b.rs:1-9:function:active"]

        shared, counts = self._callees(tmp_path / "two", [], "active", hits)
        assert shared == []
        assert counts["unresolved"] == 1

        single, counts = self._callees(tmp_path / "one", [], "active", hits[:1])
        assert single == hits[:1]
        assert "unresolved" not in counts


class TestOldDecoratedChunkId:
    """A property getter and setter share a file, a kind and a name."""

    GETTER = "src/a.py:10-12:decorated_definition:A.size"
    SETTER = "src/a.py:14-19:decorated_definition:A.size"

    def _analyzer(self, tmp_path):
        chunks = [(self.GETTER, "size"), (self.SETTER, "size")]
        return TestNameDoesNotMatch()._analyzer(tmp_path, chunks)[0]

    @pytest.mark.parametrize(
        ("asked_lines", "answer", "other"),
        [("15-20", SETTER, GETTER), ("5-7", GETTER, SETTER)],
        ids=["setter-moved-down", "getter-moved-up"],
    )
    def test_line_count_picks_the_chunk(self, tmp_path, asked_lines, answer, other):
        report = self._analyzer(tmp_path).analyze_impact(
            chunk_id=f"src/a.py:{asked_lines}:decorated_definition:A.size"
        )

        assert report.chunk_id == answer
        assert report.to_dict()["other_matches"] == [other]

    def test_an_asked_candidate_is_answered(self):
        """Equal lengths do not matter when the chunk_id itself is offered."""
        from search.relationship_analyzer import match_decorated

        twin = "src/a.py:20-22:decorated_definition:A.size"

        assert match_decorated([self.GETTER, twin], twin) == twin

    def test_no_single_line_count_match_returns_candidates(self, tmp_path):
        from search.exceptions import AmbiguousSymbolError

        with pytest.raises(AmbiguousSymbolError) as caught:
            self._analyzer(tmp_path).analyze_impact(
                chunk_id="src/a.py:40-49:decorated_definition:A.size"
            )

        assert caught.value.candidates == [self.GETTER, self.SETTER]


class TestLinkToANameInTheIndex:
    """A link from code holds the bare name of a base class, not its chunk_id."""

    CHILD = "src/child.py:1-9:class:Child"
    BASE = "src/base.py:3-20:class:Base"

    def _links(
        self,
        tmp_path,
        indexed,
        target="Base",
        rel_type="inherits",
        child=CHILD,
        previews=None,
        contains=(),
        **kwargs,
    ):
        """The answers for one link from *child* to *target*."""
        from chunking.relationships.relationship_types import (
            get_relationship_field_mapping,
        )

        chunks = [(c, c.split(":")[-1].split(".")[-1]) for c in [child, *indexed]]
        analyzer, storage = TestNameDoesNotMatch()._analyzer(
            tmp_path, chunks, previews=previews
        )
        storage.graph.add_edge(
            child, target, key=rel_type, type=rel_type, line_number=1
        )
        for owner, member in contains:
            storage.graph.add_edge(owner, member, key="contains", type="contains")
        report = analyzer.analyze_impact(chunk_id=child, **kwargs)
        return report.relationships[get_relationship_field_mapping()[rel_type][0]]

    @pytest.mark.parametrize(
        "rel_type",
        ["inherits", "implements", "raises", "catches", "instantiates"],
        ids=str,
    )
    def test_the_only_definition_is_the_answer(self, tmp_path, rel_type):
        (answer,) = self._links(tmp_path, [self.BASE], rel_type=rel_type)

        assert answer["chunk_id"] == self.BASE
        assert answer["target_name"] == "Base"
        assert answer["note"] == "Found by name only"

    def test_a_function_of_that_name_does_not_count(self, tmp_path):
        function = "src/make.py:3-20:function:Base"

        (answer,) = self._links(tmp_path, [function, self.BASE])

        assert answer["chunk_id"] == self.BASE

    def test_a_class_can_extend_another_class_of_its_name(self, tmp_path):
        base = "src/base.py:3-20:class:Child"

        (answer,) = self._links(tmp_path, [base], "Child")

        assert answer["chunk_id"] == base

    def test_template_arguments_are_no_part_of_the_class_name(self, tmp_path):
        base = "src/base.h:3-20:struct:Base"

        (answer,) = self._links(
            tmp_path, [base], "Base<int>", child="src/child.cpp:1-9:class:Child"
        )

        assert answer["chunk_id"] == base

    @pytest.mark.parametrize(
        ("name", "text", "is_class"),
        [
            ("Base", "@dataclass\nclass Base(Root):\n", True),
            ("Größe", "@dataclass\r\nclass Größe:\r\n", True),
            ("Base", "@fixture\ndef Base():\n", False),
            ("Base", "@fixture\nasync def Base():\n    class Base:\n", False),
            ("Maker.Base", "@property\n    def Base(self):\n", False),
            ("Base", "@mark.skipif(\n    reason='a long text...", False),
        ],
        ids=[
            "class",
            "non-ascii-name",
            "function",
            "function-with-a-class-of-its-name",
            "property",
            "definition-not-in-the-stored-text",
        ],
    )
    def test_a_decorated_chunk_counts_only_as_a_class(
        self, tmp_path, name, text, is_class
    ):
        chunk_id = f"src/base.py:3-20:decorated_definition:{name}"

        (answer,) = self._links(
            tmp_path, [chunk_id], name.split(".")[-1], previews={chunk_id: text}
        )

        assert answer["chunk_id"] == (chunk_id if is_class else "")

    def test_methods_show_that_a_decorated_chunk_is_a_class(self, tmp_path):
        """The index stores 200 characters, and long decorators can fill them."""
        chunk_id = "src/base.py:3-20:decorated_definition:Base"

        (answer,) = self._links(
            tmp_path,
            [chunk_id],
            previews={chunk_id: "@app.cls(\n    memory=32768,..."},
            contains=[(chunk_id, "src/base.py:9-20:method:Base.run")],
        )

        assert answer["chunk_id"] == chunk_id

    def test_a_function_template_is_no_class(self, tmp_path):
        """Class templates are stored as "class" or "struct" chunks."""
        (answer,) = self._links(
            tmp_path,
            ["src/base.h:3-20:template:Base"],
            child="src/child.cpp:1-9:class:Child",
        )

        assert answer["chunk_id"] == ""

    @pytest.mark.parametrize("rel_type", ["implements", "inherits"], ids=str)
    @pytest.mark.parametrize("kind", ["struct", "enum"], ids=str)
    def test_only_a_trait_can_be_implemented_in_rust(self, tmp_path, kind, rel_type):
        """ "impl Drop for X" means the standard trait, not a struct Drop."""
        other, trait = f"src/a.rs:3-9:{kind}:Drop", "src/b.rs:3-9:trait:Drop"
        link = {
            "target": "Drop",
            "rel_type": rel_type,
            "child": "src/x.rs:1-9:impl:X",
        }

        (alone,) = self._links(tmp_path / "alone", [other], **link)
        (both,) = self._links(tmp_path / "both", [other, trait], **link)

        assert alone["chunk_id"] == ""
        assert both["chunk_id"] == trait

    def test_a_rust_struct_can_be_created(self, tmp_path):
        """The rule for traits is not for created objects."""
        struct = "src/a.rs:3-9:struct:Drop"

        (answer,) = self._links(
            tmp_path, [struct], "Drop", "instantiates", "src/x.rs:1-9:function:x"
        )

        assert answer["chunk_id"] == struct

    def test_a_cpp_enum_is_no_base_class(self, tmp_path):
        (answer,) = self._links(
            tmp_path, ["src/a.h:3-9:enum:Base"], child="src/x.cpp:1-9:class:X"
        )

        assert answer["chunk_id"] == ""

    def test_a_python_builtin_name_is_free_in_rust(self, tmp_path):
        rust, python = "src/map.rs:3-20:trait:map", "src/map.py:3-20:class:map"

        (in_rust,) = self._links(
            tmp_path / "rust", [rust], "map", child="src/a.rs:1-9:trait:Child"
        )
        (in_python,) = self._links(tmp_path / "python", [python], "map")

        assert in_rust["chunk_id"] == rust
        assert in_python["chunk_id"] == ""

    def test_shared_name_says_so_and_names_no_class(self, tmp_path):
        other = "src/other.py:3-20:class:Base"

        (answer,) = self._links(tmp_path, [self.BASE, other])

        assert answer["chunk_id"] == ""
        assert answer["resolvable"] is False
        assert answer["note"] == "Several classes in the index have this name"
        assert sorted(answer["candidates"]) == [self.BASE, other]

    def test_an_excluded_folder_gives_no_candidate(self, tmp_path):
        other = "vendor/other.py:3-20:class:Base"

        (answer,) = self._links(tmp_path, [self.BASE, other], exclude_dirs=["vendor"])

        assert answer["candidates"] == [self.BASE]

    def test_a_name_shared_only_in_excluded_folders_is_left_out(self, tmp_path):
        bases = ["vendor/a.py:3-20:class:Base", "vendor/b.py:3-20:class:Base"]

        assert self._links(tmp_path, bases, exclude_dirs=["vendor"]) == []

    @pytest.mark.parametrize(
        ("indexed", "target"),
        [
            ("src/base.py:3-20:class:BaseModel", "Base"),
            ("src/base.py:3-20:class:Base", "lib.Base"),
            ("src/base.py:3-20:function:Base", "Base"),
            ("src/base.py:3-20:method:Maker.Base", "Base"),
            ("src/base.rs:3-20:struct:Base", "Base"),
            ("src/child.py:20-30:class:Other", "Child"),
        ],
        ids=[
            "longer-name",
            "name-in-another-module",
            "function",
            "method",
            "other-language",
            "the-class-itself",
        ],
    )
    def test_another_symbol_is_no_base_class(self, tmp_path, indexed, target):
        """Guards the lookup by name: without that lookup, these hold too."""
        (answer,) = self._links(tmp_path, [indexed], target)

        assert answer["chunk_id"] == ""
        assert "not in index" in answer["note"]

    def test_a_raised_variable_is_not_the_function_of_that_name(self, tmp_path):
        """Guards the lookup by name, as above."""
        function = "src/fake.py:3-4:function:err"

        (answer,) = self._links(tmp_path, [function], "err", "raises")

        assert answer["chunk_id"] == ""

    def test_base_class_in_an_excluded_folder_is_left_out(self, tmp_path):
        base = "vendor/base.py:3-20:class:Base"

        assert self._links(tmp_path, [base], exclude_dirs=["vendor"]) == []
