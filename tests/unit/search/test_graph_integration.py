"""Unit tests for GraphIntegration class."""

import ast
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import pytest

from chunking.relationships.relationship_types import RelationshipEdge, RelationshipType
from graph.graph_storage import CodeGraphStorage
from graph.schema import is_phantom_node
from search.graph_integration import GraphIntegration, _rust_name_match


class TestGraphIntegration(TestCase):
    """Test GraphIntegration functionality."""

    def setUp(self):
        """Set up test environment."""
        self.temp_dir = tempfile.mkdtemp()
        self.storage_dir = Path(self.temp_dir) / "storage"
        self.storage_dir.mkdir(parents=True)

    def tearDown(self):
        """Clean up test environment."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_init_with_project_id(self, mock_graph_storage):
        """Test initialization with project ID."""
        project_id = "test_project"
        graph = GraphIntegration(project_id, self.storage_dir)

        # Should initialize graph storage
        mock_graph_storage.assert_called_once_with(
            project_id=project_id, storage_dir=self.storage_dir.parent
        )
        self.assertIsNotNone(graph.storage)
        self.assertTrue(graph.is_available)

    def test_init_without_project_id(self):
        """Test initialization without project ID."""
        graph = GraphIntegration(None, self.storage_dir)

        # Should not initialize graph storage
        self.assertIsNone(graph.storage)
        self.assertFalse(graph.is_available)
        self.assertEqual(graph.node_count, 0)

    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", False)
    def test_init_when_unavailable(self):
        """Test initialization when graph storage is unavailable."""
        graph = GraphIntegration("test_project", self.storage_dir)

        # Should not initialize graph storage
        self.assertIsNone(graph.storage)
        self.assertFalse(graph.is_available)

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_add_chunk_function(self, mock_graph_storage):
        """Test adding a function chunk to graph."""
        mock_storage = Mock()
        mock_graph_storage.return_value = mock_storage

        graph = GraphIntegration("test_project", self.storage_dir)

        metadata = {
            "chunk_type": "function",
            "name": "test_function",
            "file_path": "test.py",
            "language": "python",
            "calls": [
                {
                    "callee_name": "helper",
                    "line_number": 10,
                    "is_method_call": False,
                }
            ],
            "relationships": [],
        }

        graph.add_chunk("test.py:1-10:function:test_function", metadata)

        # Should add node
        mock_storage.add_node.assert_called_once_with(
            chunk_id="test.py:1-10:function:test_function",
            name="test_function",
            chunk_type="function",
            file_path="test.py",
            language="python",
        )

        # Should add call edge
        mock_storage.add_call_edge.assert_called_once_with(
            caller_id="test.py:1-10:function:test_function",
            callee_name="helper",
            line_number=10,
            is_method_call=False,
        )

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_add_chunk_skips_macro_call_candidates(self, mock_graph_storage):
        """A macro call candidate becomes an edge only through the SCIP tier
        in a full build; add_chunk writes no edge for it."""
        mock_storage = Mock()
        mock_graph_storage.return_value = mock_storage
        graph = GraphIntegration("test_project", self.storage_dir)
        call = {"callee_name": "ready", "line_number": 2, "is_method_call": False}
        metadata = {
            "chunk_type": "function",
            "name": "checks",
            "file_path": "lib.rs",
            "language": "rust",
            "calls": [{**call, "in_macro": True}, {**call, "callee_name": "plain"}],
            "relationships": [],
        }

        graph.add_chunk("lib.rs:1-5:function:checks", metadata)

        mock_storage.add_call_edge.assert_called_once_with(
            caller_id="lib.rs:1-5:function:checks",
            callee_name="plain",
            line_number=2,
            is_method_call=False,
        )

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_add_chunk_class(self, mock_graph_storage):
        """Test adding a class chunk to graph."""
        mock_storage = Mock()
        mock_graph_storage.return_value = mock_storage

        graph = GraphIntegration("test_project", self.storage_dir)

        metadata = {
            "chunk_type": "class",
            "name": "TestClass",
            "file_path": "test.py",
            "language": "python",
            "calls": [],
            "relationships": [],
        }

        graph.add_chunk("test.py:1-10:class:TestClass", metadata)

        # Should add node
        mock_storage.add_node.assert_called_once()

    def test_add_chunk_without_storage(self):
        """Test adding chunk when storage is not available."""
        graph = GraphIntegration(None, self.storage_dir)

        metadata = {
            "chunk_type": "function",
            "name": "test_function",
        }

        # Should not raise error
        graph.add_chunk("test.py:1-10:function:test_function", metadata)
        assert graph.storage is None
        assert graph.node_count == 0

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_add_chunk_non_semantic_type(self, mock_graph_storage):
        """Test adding non-semantic chunk type."""
        mock_storage = Mock()
        mock_graph_storage.return_value = mock_storage

        graph = GraphIntegration("test_project", self.storage_dir)

        metadata = {
            "chunk_type": "comment",
            "name": "test_comment",
            "file_path": "test.py",
            "language": "python",
            "calls": [],
            "relationships": [],
        }

        graph.add_chunk("test.py:1-10:comment:test_comment", metadata)

        # Should not add node for non-semantic type
        mock_storage.add_node.assert_not_called()

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_save_with_nodes(self, mock_graph_storage):
        """Test saving graph with nodes."""
        mock_storage = Mock()
        mock_storage.__len__ = Mock(return_value=5)
        mock_storage.graph_path = Path("/test/graph.db")
        mock_graph_storage.return_value = mock_storage

        graph = GraphIntegration("test_project", self.storage_dir)
        graph.save()

        # Should call save
        mock_storage.save.assert_called_once()

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_save_without_nodes(self, mock_graph_storage):
        """Test saving graph without nodes."""
        mock_storage = Mock()
        mock_storage.__len__ = Mock(return_value=0)
        mock_graph_storage.return_value = mock_storage

        graph = GraphIntegration("test_project", self.storage_dir)
        graph.save()

        # Should not call save for empty graph
        mock_storage.save.assert_not_called()

    def test_save_without_storage(self):
        """Test saving when storage is not available."""
        graph = GraphIntegration(None, self.storage_dir)

        # Should not raise error
        graph.save()
        assert graph.storage is None

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_clear(self, mock_graph_storage):
        """Test clearing graph."""
        mock_storage = Mock()
        mock_graph_storage.return_value = mock_storage

        graph = GraphIntegration("test_project", self.storage_dir)
        graph.clear()

        # Should call clear
        mock_storage.clear.assert_called_once()

    def test_clear_without_storage(self):
        """Test clearing when storage is not available."""
        graph = GraphIntegration(None, self.storage_dir)

        # Should not raise error
        graph.clear()
        assert graph.storage is None

    @patch("search.graph_integration.CodeGraphStorage")
    @patch("search.graph_integration.GRAPH_STORAGE_AVAILABLE", True)
    def test_node_count(self, mock_graph_storage):
        """Test node count property."""
        mock_storage = Mock()
        mock_storage.__len__ = Mock(return_value=10)
        mock_graph_storage.return_value = mock_storage

        graph = GraphIntegration("test_project", self.storage_dir)

        self.assertEqual(graph.node_count, 10)
        self.assertEqual(len(graph), 10)

    def test_node_count_without_storage(self):
        """Test node count when storage is not available."""
        graph = GraphIntegration(None, self.storage_dir)

        self.assertEqual(graph.node_count, 0)
        self.assertEqual(len(graph), 0)

    def test_split_block_disambiguation_logic(self):
        """_resolve_call_target should resolve GLSL split_block candidates to
        the first block by start_line.

        Previously this reimplemented the filter/sort logic inline and
        asserted on its own reimplementation -- the disambiguation branch in
        GraphIntegration._resolve_call_target (search/graph_integration.py)
        was never actually exercised, so a regression there could pass
        indefinitely. Calling the real method closes that gap.
        """
        graph = GraphIntegration(None, self.storage_dir)
        name_to_chunk_ids = {
            "process_data": [
                "test.glsl:201-250:split_block:process_data",
                "test.glsl:100-150:split_block:process_data",
                "test.glsl:151-200:split_block:process_data",
            ]
        }

        resolved = graph._resolve_call_target(
            "process_data", name_to_chunk_ids, caller_file="test.glsl", language="glsl"
        )

        # Should resolve to the one with lowest start_line (100)
        assert resolved == "test.glsl:100-150:split_block:process_data"

    def test_mixed_candidates_not_all_split_blocks(self):
        """Split_block disambiguation should NOT activate when candidates are
        a mix of split_blocks and non-split_blocks -- _resolve_call_target
        should fall through to None (still-ambiguous) rather than picking one.
        """
        graph = GraphIntegration(None, self.storage_dir)
        name_to_chunk_ids = {
            "helper": [
                "test.glsl:10-50:function:helper",
                "test.glsl:100-150:split_block:helper",
            ]
        }

        resolved = graph._resolve_call_target(
            "helper", name_to_chunk_ids, caller_file="test.glsl", language="glsl"
        )

        assert resolved is None


class TestFromStorage(TestCase):
    """Tests for GraphIntegration.from_storage classmethod."""

    def test_from_storage_wraps_existing_storage(self):
        """from_storage should expose the passed storage as .storage."""
        mock_storage = Mock()
        mock_storage.__len__ = Mock(return_value=5)

        graph = GraphIntegration.from_storage(mock_storage)

        self.assertIs(graph.storage, mock_storage)
        self.assertTrue(graph.is_available)
        self.assertEqual(len(graph), 5)

    def test_from_storage_none(self):
        """from_storage(None) should yield an instance with storage=None."""
        graph = GraphIntegration.from_storage(None)

        self.assertIsNone(graph.storage)
        self.assertFalse(graph.is_available)
        self.assertEqual(graph.node_count, 0)

    def test_from_storage_independent_of_init(self):
        """from_storage should not call CodeGraphStorage constructor."""
        with patch("search.graph_integration.CodeGraphStorage") as mock_cls:
            mock_storage = Mock()
            GraphIntegration.from_storage(mock_storage)
            mock_cls.assert_not_called()


def _make_result(
    chunk_id: str,
    chunk_type: str = "function",
    name: str = "foo",
    parent_name: str | None = None,
    calls: list | None = None,
    relationships: list | None = None,
    file_path: str = "src/module.py",
    language: str = "python",
) -> Mock:
    """Build a mock EmbeddingResult: a chunk id with its metadata."""
    result = Mock()
    result.chunk_id = chunk_id
    result.metadata = {
        "chunk_type": chunk_type,
        "name": name,
        "parent_name": parent_name,
        "file_path": file_path,
        "language": language,
        "calls": calls or [],
        "relationships": relationships or [],
    }
    return result


def _add_chunk(graph: GraphIntegration, result: Mock) -> None:
    graph.add_chunk(result.chunk_id, result.metadata)


def _resolve(graph: GraphIntegration, results: list) -> None:
    """Resolve the results' calls among the results themselves."""
    specs = [
        spec
        for r in results
        if (spec := graph._make_spec_from_embedding(r.chunk_id, r.metadata))
    ]
    graph._two_pass_build(specs, specs)


class TestCallResolution(TestCase):
    """How a call finds its target, and the node and relationship writes that
    add_chunk makes before."""

    def _make_graph(self) -> tuple[GraphIntegration, Mock]:
        storage = Mock()
        storage.__len__ = Mock(return_value=0)
        graph = GraphIntegration.from_storage(storage)
        return graph, storage

    def test_no_storage_is_noop(self):
        """resolve_call_edges on a None-storage instance should be silent."""
        graph = GraphIntegration.from_storage(None)
        graph.resolve_call_edges(Mock())  # must not raise
        assert graph.storage is None
        assert graph.node_count == 0

    def test_writes_only_call_edges(self):
        """add_chunk is the one writer of nodes, relationships and containment."""
        graph, storage = self._make_graph()
        child = _make_result(
            "f.py:1-5:class:Child",
            chunk_type="class",
            name="Child",
            calls=[{"callee_name": "helper", "line_number": 2}],
            relationships=[
                {
                    "source_id": "f.py:1-5:class:Child",
                    "target_name": "Base",
                    "relationship_type": "inherits",
                    "line_number": 1,
                }
            ],
        )
        child.metadata["parent_chunk_id"] = "f.py:1-9:class:Outer"

        _resolve(graph, [child])

        storage.add_call_edge.assert_called_once()
        storage.add_node.assert_not_called()
        storage.add_relationship_edge.assert_not_called()

    def test_nodes_added_for_semantic_types(self):
        """Only semantic-type chunks get nodes; non-semantic types are skipped."""
        graph, storage = self._make_graph()

        semantic = _make_result(
            "f.py:1-5:function:do_thing", chunk_type="function", name="do_thing"
        )
        non_semantic = _make_result("f.py:6-8:module:f", chunk_type="module")

        _add_chunk(graph, semantic)
        _add_chunk(graph, non_semantic)

        # Exactly one node added (the function, not the module)
        storage.add_node.assert_called_once_with(
            chunk_id="f.py:1-5:function:do_thing",
            name="do_thing",
            chunk_type="function",
            file_path="src/module.py",
            language="python",
        )

    def test_non_semantic_chunk_with_relationships_kept(self):
        """A non-semantic chunk that carries relationship edges (e.g. a GLSL
        include chunk with an imports edge) must get its node and edges
        instead of being dropped."""
        graph, storage = self._make_graph()

        include = _make_result(
            "shader.glsl:5-5:include:common",
            chunk_type="include",
            name="common",
            file_path="shaders/shader.glsl",
            relationships=[
                {
                    "source_id": "shader.glsl:5-5:include:common",
                    "target_name": "common.glslinc",
                    "relationship_type": "imports",
                    "line_number": 5,
                    "confidence": 0.9,
                }
            ],
        )

        _add_chunk(graph, include)

        storage.add_node.assert_called_once()
        self.assertEqual(
            storage.add_node.call_args.kwargs["chunk_id"],
            "shader.glsl:5-5:include:common",
        )
        storage.add_relationship_edge.assert_called_once()
        edge = storage.add_relationship_edge.call_args.args[0]
        self.assertEqual(edge.target_name, "common.glslinc")
        self.assertEqual(edge.relationship_type.value, "imports")

    def test_non_semantic_chunk_without_relationships_still_skipped(self):
        """The hatch only opens for chunks with relationships — a bare
        non-semantic chunk (empty relationships) stays skipped."""
        graph, storage = self._make_graph()

        bare = _make_result(
            "shader.glsl:1-3:module_preamble:shader",
            chunk_type="module_preamble",
            name="shader",
            relationships=[],
        )

        _add_chunk(graph, bare)

        storage.add_node.assert_not_called()
        storage.add_relationship_edge.assert_not_called()

    def test_unique_call_target_resolved(self):
        """A callee whose name maps to exactly one chunk_id resolves with is_resolved=True."""
        graph, storage = self._make_graph()

        callee = _make_result("f.py:10-15:function:helper", name="helper")
        caller = _make_result(
            "f.py:20-30:function:main",
            name="main",
            calls=[
                {"callee_name": "helper", "line_number": 25, "is_method_call": False}
            ],
        )

        _resolve(graph, [callee, caller])

        call_args = storage.add_call_edge.call_args_list
        assert len(call_args) == 1
        kwargs = call_args[0].kwargs
        self.assertEqual(kwargs["callee_name"], "f.py:10-15:function:helper")
        self.assertTrue(kwargs["is_resolved"])

    def test_common_method_name_resolves_when_project_defines_it(self):
        """Phase 2 refinement: common method names (get, join, append) now resolve to
        project definitions when the project actually defines a symbol of that name.
        The old behavior was to always drop them; the new behavior only drops them
        when NO project definition exists (i.e. the call is definitely stdlib/builtin).
        """
        graph, storage = self._make_graph()

        # A project function named "get" exists in the batch
        project_get = _make_result("f.py:1-5:function:get", name="get")
        # A caller that calls "get" — now resolves to the project's "get" definition
        caller = _make_result(
            "f.py:10-20:function:process",
            name="process",
            calls=[{"callee_name": "get", "line_number": 15, "is_method_call": True}],
        )

        _resolve(graph, [project_get, caller])

        call_args = storage.add_call_edge.call_args_list
        assert len(call_args) == 1
        kwargs = call_args[0].kwargs
        # With exactly one project definition, "get" now resolves
        self.assertEqual(kwargs["callee_name"], "f.py:1-5:function:get")
        self.assertTrue(kwargs["is_resolved"])
        self.assertEqual(kwargs.get("confidence"), "exact")

    def test_common_method_name_stays_phantom_without_project_definition(self):
        """Common method names (get, join, append) that have NO matching project
        definition stay phantom — they are assumed to be stdlib/builtin targets."""
        graph, storage = self._make_graph()

        # No project function named "get" — only a caller that calls "get"
        caller = _make_result(
            "f.py:10-20:function:process",
            name="process",
            calls=[{"callee_name": "get", "line_number": 15, "is_method_call": True}],
        )

        _resolve(graph, [caller])

        call_args = storage.add_call_edge.call_args_list
        assert len(call_args) == 1
        kwargs = call_args[0].kwargs
        # No project definition for "get" — stays phantom
        self.assertEqual(kwargs["callee_name"], "get")
        self.assertFalse(kwargs["is_resolved"])

    def test_qualified_parent_name_resolves_intra_class_calls(self):
        """Calls to 'ClassName.method' should resolve via the qualified-name index
        that Pass 1 builds. The inline copy lacked this indexing
        and would leave intra-class self.method() calls as phantom."""
        graph, storage = self._make_graph()

        method = _make_result(
            "c.py:10-20:method:MyClass.process",
            chunk_type="method",
            name="process",
            parent_name="MyClass",
        )
        caller = _make_result(
            "c.py:30-40:method:MyClass.run",
            chunk_type="method",
            name="run",
            parent_name="MyClass",
            calls=[
                {
                    "callee_name": "MyClass.process",
                    "line_number": 35,
                    "is_method_call": True,
                }
            ],
        )

        _resolve(graph, [method, caller])

        call_args = storage.add_call_edge.call_args_list
        assert len(call_args) == 1
        kwargs = call_args[0].kwargs
        self.assertEqual(kwargs["callee_name"], "c.py:10-20:method:MyClass.process")
        self.assertTrue(kwargs["is_resolved"])

    def test_relationship_edges_added(self):
        """Relationship edges in metadata should be forwarded to add_relationship_edge."""
        graph, storage = self._make_graph()

        result = _make_result(
            "child.py:1-10:class:Child",
            chunk_type="class",
            name="Child",
            relationships=[
                {
                    "source_id": "child.py:1-10:class:Child",
                    "target_name": "Base",
                    "relationship_type": "inherits",
                    "line_number": 1,
                    "confidence": 1.0,
                    "metadata": {},
                }
            ],
        )

        _add_chunk(graph, result)
        storage.add_relationship_edge.assert_called_once_with(
            RelationshipEdge(
                source_id="child.py:1-10:class:Child",
                target_name="Base",
                relationship_type=RelationshipType.INHERITS,
                line_number=1,
                confidence=1.0,
                metadata={},
            )
        )

    def test_ambiguous_same_file_preferred(self):
        """When two candidates share a name, the one in the caller's file is preferred."""
        graph, storage = self._make_graph()

        local_helper = _make_result(
            "src/module.py:1-5:function:helper",
            name="helper",
            file_path="src/module.py",
        )
        other_helper = _make_result(
            "src/other.py:10-15:function:helper",
            name="helper",
            file_path="src/other.py",
        )
        caller = _make_result(
            "src/module.py:20-30:function:main",
            name="main",
            file_path="src/module.py",
            calls=[
                {"callee_name": "helper", "line_number": 25, "is_method_call": False}
            ],
        )

        _resolve(graph, [local_helper, other_helper, caller])

        call_args = storage.add_call_edge.call_args_list
        assert len(call_args) == 1
        kwargs = call_args[0].kwargs
        # Same-file preference: resolves to local_helper, not other_helper
        self.assertEqual(kwargs["callee_name"], "src/module.py:1-5:function:helper")
        self.assertTrue(kwargs["is_resolved"])


def _def_line(file_path: str, function_name: str) -> int:
    """The line where *function_name* is defined, so an edit above it does not
    move a hardcoded line number out of the function."""
    source = Path(file_path).read_text(encoding="utf-8")
    return next(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == function_name
    )


class TestExtractSplitBlockCalls(TestCase):
    """Regression tests for _extract_split_block_calls whole-method-from-file fix.

    The correct implementation reads the full source file (not the split_block
    content fragment) and locates the enclosing method by line-range containment.
    This ensures that split_block chunks — whose stored ``content`` is not valid
    Python — still contribute call edges to the persisted call graph.
    """

    def _make_gi(self) -> GraphIntegration:
        """Create a GraphIntegration with no real graph storage."""
        return GraphIntegration.from_storage(None)

    def test_extract_calls_from_real_file(self):
        """Recovering calls from a real split_block locator yields the expected callee.

        Scenario: analyze_impact is large enough to be split into split_block chunks.
        The helper must re-read relationship_analyzer.py, locate the FunctionDef
        whose lineno <= start_line, and return call edges that include the qualified
        callee ``RelationshipAnalyzer._enrich_callers``.
        """
        import os

        # Locate the real file relative to this test file's directory
        repo_root = Path(__file__).parent.parent.parent.parent
        file_path = str(repo_root / "search" / "relationship_analyzer.py")
        if not os.path.isfile(file_path):
            self.skipTest(f"Source file not found: {file_path}")

        gi = self._make_gi()
        # A start_line inside the method (simulating a split_block chunk of it)
        calls = gi._extract_split_block_calls(
            file_path=file_path,
            parent_name="RelationshipAnalyzer",
            name="analyze_impact",
            start_line=_def_line(file_path, "analyze_impact") + 8,
            language="python",
        )

        callee_names = {c["callee_name"] for c in calls}
        self.assertIn(
            "RelationshipAnalyzer._enrich_callers",
            callee_names,
            f"Expected 'RelationshipAnalyzer._enrich_callers' in callee names; "
            f"got: {sorted(callee_names)}",
        )

    def test_non_python_language_returns_empty(self):
        """Non-Python chunks are skipped (no AST extractor for them)."""
        gi = self._make_gi()
        calls = gi._extract_split_block_calls(
            file_path="/some/file.js",
            parent_name=None,
            name="doSomething",
            start_line=10,
            language="javascript",
        )
        self.assertEqual(calls, [])

    def test_missing_file_returns_empty(self):
        """A missing file path returns [] without raising."""
        gi = self._make_gi()
        calls = gi._extract_split_block_calls(
            file_path="/nonexistent/totally_fake_path.py",
            parent_name="Foo",
            name="bar",
            start_line=5,
            language="python",
        )
        self.assertEqual(calls, [])

    def test_per_method_dedup_across_split_blocks(self):
        """Two split_block chunks for the same method emit edges only once.

        The seen_split_methods set should suppress the second call for the
        same (file_path, name, func.lineno) tuple.
        """
        import os

        repo_root = Path(__file__).parent.parent.parent.parent
        file_path = str(repo_root / "search" / "relationship_analyzer.py")
        if not os.path.isfile(file_path):
            self.skipTest(f"Source file not found: {file_path}")

        gi = self._make_gi()
        inside = _def_line(file_path, "analyze_impact") + 8
        # Warm the cache and record first-call result
        calls_first = gi._extract_split_block_calls(
            file_path=file_path,
            parent_name="RelationshipAnalyzer",
            name="analyze_impact",
            start_line=inside,
            language="python",
        )
        # Second split_block of the same method: must return [] (deduped)
        calls_second = gi._extract_split_block_calls(
            file_path=file_path,
            parent_name="RelationshipAnalyzer",
            name="analyze_impact",
            start_line=inside + 50,  # different fragment, same method
            language="python",
        )
        self.assertGreater(len(calls_first), 0, "First split_block should return calls")
        self.assertEqual(
            calls_second, [], "Second split_block of same method should be deduped"
        )


class TestResolveCallEdges(TestCase):
    """resolve_call_edges on a real graph, one index pass after another.

    ``tests/integration/test_incremental_call_graph_matches_full.py`` checks the
    same rule through the indexer; these cases reach what a small project cannot.
    """

    HELPER = "lib.py:1-3:function:helper"
    HELPER_MOVED = "lib.py:4-6:function:helper"
    HELPER_2 = "other.py:1-3:function:helper"
    CALLER = "app.py:1-5:function:main"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.storage = CodeGraphStorage(
            project_id="resolve", storage_dir=Path(self.temp_dir)
        )
        self.graph = GraphIntegration.from_storage(self.storage)
        self.stored: dict[str, dict] = {}
        self.lookups: list[str] = []

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def get_chunk_metadata(self, chunk_id):  # this test case is the metadata store
        self.lookups.append(chunk_id)
        return self.stored.get(chunk_id)

    def _index_pass(self, *added, removed_files=()):
        for file in removed_files:
            self.storage.remove_file_nodes(file)
            self.stored = {
                c: m for c, m in self.stored.items() if not c.startswith(f"{file}:")
            }
        for chunk_id, calls in added:
            self.stored[chunk_id] = _make_result(
                chunk_id,
                chunk_type=chunk_id.split(":")[2],
                name=chunk_id.split(":")[3],
                file_path=chunk_id.split(":")[0],
                calls=[
                    {"callee_name": name, "line_number": 2, "is_method_call": False}
                    for name in calls
                ],
            ).metadata
            self.graph.add_chunk(chunk_id, self.stored[chunk_id])
        self.lookups.clear()
        self.graph.resolve_call_edges(self)

    def _resolved(self, caller=CALLER):
        return {
            callee: data.get("confidence")
            for _, callee, data in self.storage.graph.out_edges(caller, data=True)
            if data["type"] == "calls" and data["is_resolved"]
        }

    def test_new_caller_resolves_to_a_stored_definition(self):
        self._index_pass((self.HELPER, []))
        self._index_pass((self.CALLER, ["helper"]))

        self.assertEqual(self._resolved(), {self.HELPER: "exact"})

    def test_qualified_cpp_call_resolves_when_its_definition_arrives(self):
        caller = _make_result(
            "app.cpp:1-5:function:main",
            name="main",
            file_path="app.cpp",
            language="cpp",
            calls=[
                {"callee_name": "in::flat", "line_number": 2, "is_method_call": False}
            ],
        )
        definition = _make_result(
            "lib.cpp:1-3:function:out::in.flat",
            name="flat",
            parent_name="out::in",
            file_path="lib.cpp",
            language="cpp",
        )
        for result in (caller, definition):
            self.stored[result.chunk_id] = result.metadata
            _add_chunk(self.graph, result)
            self.graph.resolve_call_edges(self)

        self.assertEqual(
            self._resolved(caller.chunk_id), {definition.chunk_id: "exact"}
        )

    def test_edge_follows_a_definition_that_moved(self):
        self._index_pass((self.HELPER, []), (self.CALLER, ["helper"]))
        self._index_pass((self.HELPER_MOVED, []), removed_files=["lib.py"])

        self.assertEqual(self._resolved(), {self.HELPER_MOVED: "exact"})
        # The caller itself did not need a look.
        self.assertEqual(self.lookups, [self.HELPER_MOVED])

    def test_second_definition_makes_the_call_ambiguous_and_back(self):
        self._index_pass((self.HELPER, []), (self.CALLER, ["helper"]))
        self._index_pass((self.HELPER_2, []))
        self.assertEqual(
            self._resolved(), {self.HELPER: "ambiguous", self.HELPER_2: "ambiguous"}
        )

        self._index_pass(removed_files=["other.py"])
        self.assertEqual(self._resolved(), {self.HELPER: "exact"})

    def test_removed_definition_leaves_only_the_bare_name(self):
        self._index_pass((self.HELPER, []), (self.CALLER, ["helper"]))
        self._index_pass(removed_files=["lib.py"])

        self.assertEqual(self._resolved(), {})
        self.assertTrue(self.storage.graph.has_edge(self.CALLER, "helper", "calls"))

    def test_resolver_tier_edge_keeps_its_attributes(self):
        """pyan/LibCST/LSP edges are not this pass's to drop or to overwrite."""
        lsp = {"resolver_source": "lsp", "resolver_confidence": 0.98, "line": 7}
        self._index_pass((self.HELPER, []), (self.CALLER, ["helper"]))
        self.storage.upgrade_call_edge(self.CALLER, self.HELPER, **lsp)

        self._index_pass((self.HELPER_2, []))

        edge = self.storage.graph.edges[self.CALLER, self.HELPER, "calls"]
        self.assertEqual({k: edge[k] for k in lsp}, lsp)
        self.assertEqual(set(self._resolved()), {self.HELPER, self.HELPER_2})

    def test_resolver_tier_edge_follows_a_definition_that_moved(self):
        self._index_pass((self.HELPER, []), (self.CALLER, ["helper"]))
        self.storage.upgrade_call_edge(
            self.CALLER, self.HELPER, resolver_source="lsp", resolver_confidence=0.98
        )

        self._index_pass((self.HELPER_MOVED, []), removed_files=["lib.py"])

        edge = self.storage.graph.edges[self.CALLER, self.HELPER_MOVED, "calls"]
        self.assertEqual(edge["resolver_source"], "lsp")

    def test_name_change_reaches_callers_of_the_same_language_group_only(self):
        self._index_pass((self.HELPER, []), (self.CALLER, ["helper"]))
        self.storage.graph.nodes[self.CALLER]["language"] = "rust"

        self._index_pass((self.HELPER_2, []))

        self.assertEqual(self.lookups, [self.HELPER_2])

    def test_pass_without_node_changes_does_nothing(self):
        self._index_pass((self.HELPER, []), (self.CALLER, ["helper"]))
        version = self.storage.version

        self._index_pass()

        self.assertEqual(self.storage.version, version)
        self.assertEqual(self.lookups, [])

    def test_caller_without_stored_metadata_keeps_its_edges(self):
        self._index_pass((self.HELPER, []), (self.CALLER, ["helper"]))
        del self.stored[self.CALLER]

        self._index_pass((self.HELPER_2, []))

        self.assertEqual(self._resolved(), {self.HELPER: "exact"})


class TestTwoPassBuild(TestCase):
    """Direct tests for GraphIntegration._two_pass_build."""

    def _make_graph(self) -> tuple[GraphIntegration, Mock]:
        storage = Mock()
        storage.__len__ = Mock(return_value=0)
        graph = GraphIntegration.from_storage(storage)
        return graph, storage

    def test_empty_specs_returns_empty_dict(self):
        """No callers: returns {} without touching storage."""
        graph, storage = self._make_graph()

        stats = graph._two_pass_build([], [])
        self.assertEqual(stats, {})
        storage.add_node.assert_not_called()

    def test_no_storage_returns_empty_dict(self):
        """_two_pass_build on a None-storage instance returns {}."""
        graph = GraphIntegration.from_storage(None)
        from search.graph_integration import _BuildSpec

        spec = _BuildSpec(
            chunk_id="f.py:1-5:function:foo",
            name="foo",
            chunk_type="function",
            file_path="f.py",
            language="python",
            parent_name=None,
            calls=[],
        )
        stats = graph._two_pass_build([spec], [spec])
        self.assertEqual(stats, {})

    def test_stats_keys_present(self):
        """_two_pass_build returns all expected stat keys."""
        graph, storage = self._make_graph()
        from search.graph_integration import _BuildSpec

        spec = _BuildSpec(
            chunk_id="f.py:1-5:function:foo",
            name="foo",
            chunk_type="function",
            file_path="f.py",
            language="python",
            parent_name=None,
            calls=[],
        )
        stats = graph._two_pass_build([spec], [spec])
        for key in (
            "call_edges",
            "resolved_edges",
            "ambiguous_edges",
            "phantom_edges",
        ):
            self.assertIn(key, stats)

    def test_resolved_call_edge_counted(self):
        """A call whose callee appears in the spec list is counted as resolved."""
        graph, storage = self._make_graph()
        from search.graph_integration import _BuildSpec

        callee_spec = _BuildSpec(
            chunk_id="f.py:10-15:function:helper",
            name="helper",
            chunk_type="function",
            file_path="f.py",
            language="python",
            parent_name=None,
            calls=[],
        )
        caller_spec = _BuildSpec(
            chunk_id="f.py:20-30:function:main",
            name="main",
            chunk_type="function",
            file_path="f.py",
            language="python",
            parent_name=None,
            calls=[
                {"callee_name": "helper", "line_number": 25, "is_method_call": False}
            ],
        )
        stats = graph._two_pass_build(
            [callee_spec, caller_spec], [callee_spec, caller_spec]
        )
        self.assertEqual(stats["resolved_edges"], 1)
        self.assertEqual(stats["call_edges"], 1)
        self.assertEqual(stats["phantom_edges"], 0)

    def test_ambiguous_call_counted_separately_from_phantom(self):
        """Workstream C2: a call resolving to multiple same-named candidates
        (still-ambiguous, no unique winner) must increment ambiguous_edges,
        not phantom_edges -- it creates edges between real chunk nodes only,
        no phantom node at all."""
        graph, storage = self._make_graph()
        from search.graph_integration import _BuildSpec

        callee_a = _BuildSpec(
            chunk_id="a.py:1-5:function:helper",
            name="helper",
            chunk_type="function",
            file_path="a.py",
            language="python",
            parent_name=None,
            calls=[],
        )
        callee_b = _BuildSpec(
            chunk_id="b.py:1-5:function:helper",
            name="helper",
            chunk_type="function",
            file_path="b.py",
            language="python",
            parent_name=None,
            calls=[],
        )
        caller_spec = _BuildSpec(
            chunk_id="c.py:1-5:function:main",
            name="main",
            chunk_type="function",
            file_path="c.py",
            language="python",
            parent_name=None,
            calls=[
                {"callee_name": "helper", "line_number": 3, "is_method_call": False}
            ],
        )
        stats = graph._two_pass_build(
            [callee_a, callee_b, caller_spec], [callee_a, callee_b, caller_spec]
        )
        self.assertEqual(stats["ambiguous_edges"], 1)
        self.assertEqual(stats["phantom_edges"], 0)
        self.assertEqual(stats["resolved_edges"], 0)
        self.assertEqual(stats["call_edges"], 1)

    def test_true_phantom_call_counted_separately_from_ambiguous(self):
        """A call to a name with zero project-side candidates increments
        phantom_edges, not ambiguous_edges -- this is the only branch that
        creates a bare-symbol phantom node."""
        graph, storage = self._make_graph()
        from search.graph_integration import _BuildSpec

        caller_spec = _BuildSpec(
            chunk_id="c.py:1-5:function:main",
            name="main",
            chunk_type="function",
            file_path="c.py",
            language="python",
            parent_name=None,
            calls=[
                {
                    "callee_name": "totally_unresolvable_symbol",
                    "line_number": 3,
                    "is_method_call": False,
                }
            ],
        )
        stats = graph._two_pass_build([caller_spec], [caller_spec])
        self.assertEqual(stats["phantom_edges"], 1)
        self.assertEqual(stats["ambiguous_edges"], 0)
        self.assertEqual(stats["resolved_edges"], 0)
        self.assertEqual(stats["call_edges"], 1)


class TestQualifiedToFileSuffix(TestCase):
    """Direct tests for the module-level _qualified_to_file_suffix helper
    (Part 3 of the call-graph-resolution deepening).

    Converts a dotted qualified callee name (from CallEdge.callee_qualified,
    sourced from the extractor's import-alias map) into a project-relative
    ``.py`` file-path suffix, so _resolve_call_target can scope-match
    candidates by the file the caller's own import actually points at.
    """

    def test_absolute_qualified_name(self):
        from search.graph_integration import _qualified_to_file_suffix

        result = _qualified_to_file_suffix(
            "evaluation.metrics.normalize_chunk_id",
            "tools/analyze_batch_results.py",
        )
        self.assertEqual(result, "evaluation/metrics.py")

    def test_single_segment_absolute_is_undecidable(self):
        from search.graph_integration import _qualified_to_file_suffix

        # "import os as o; o()" -- qualified="os" has no module/symbol split.
        result = _qualified_to_file_suffix("os", "pkg/mod.py")
        self.assertIsNone(result)

    def test_relative_single_dot_same_directory(self):
        from search.graph_integration import _qualified_to_file_suffix

        result = _qualified_to_file_suffix(
            ".dedent_utils.smart_dedent",
            "chunking/relationships/call_graph_extractor.py",
        )
        self.assertEqual(result, "chunking/relationships/dedent_utils.py")

    def test_relative_double_dot_parent_directory(self):
        from search.graph_integration import _qualified_to_file_suffix

        result = _qualified_to_file_suffix(
            "..utils.Parser",
            "chunking/relationships/resolvers/import_resolver.py",
        )
        self.assertEqual(result, "chunking/relationships/utils.py")

    def test_bare_relative_single_segment_treated_as_submodule(self):
        """'from . import helper' -> '.helper': the lone segment is treated
        as the submodule name itself."""
        from search.graph_integration import _qualified_to_file_suffix

        result = _qualified_to_file_suffix(".helper", "pkg/mod.py")
        self.assertEqual(result, "pkg/helper.py")

    def test_relative_level_exceeds_caller_depth_returns_none(self):
        from search.graph_integration import _qualified_to_file_suffix

        # 3 leading dots (go up 2 dirs) but caller_file has no directory at all.
        result = _qualified_to_file_suffix("...deep.Thing", "mod.py")
        self.assertIsNone(result)

    def test_none_qualified_returns_none(self):
        from search.graph_integration import _qualified_to_file_suffix

        self.assertIsNone(_qualified_to_file_suffix(None, "pkg/mod.py"))

    def test_empty_qualified_returns_none(self):
        from search.graph_integration import _qualified_to_file_suffix

        self.assertIsNone(_qualified_to_file_suffix("", "pkg/mod.py"))

    def test_normalizes_backslash_caller_file(self):
        from search.graph_integration import _qualified_to_file_suffix

        result = _qualified_to_file_suffix(
            ".dedent_utils.smart_dedent",
            "chunking\\relationships\\call_graph_extractor.py",
        )
        self.assertEqual(result, "chunking/relationships/dedent_utils.py")


class TestResolveCallTargetScopeAware(TestCase):
    """Direct tests for _resolve_call_target's callee_qualified disambiguation
    and the same-file tiebreak's absolute-vs-relative path fix (Part 3)."""

    def _make_graph(self) -> GraphIntegration:
        storage = Mock()
        storage.__len__ = Mock(return_value=0)
        return GraphIntegration.from_storage(storage)

    def test_qualified_name_disambiguates_same_name_candidates(self):
        graph = self._make_graph()
        name_to_chunk_ids = {
            "helper": ["a.py:1-2:function:helper", "b.py:1-2:function:helper"]
        }
        resolved = graph._resolve_call_target(
            "helper",
            name_to_chunk_ids,
            caller_file="c.py",
            callee_qualified="a.helper",
        )
        self.assertEqual(resolved, "a.py:1-2:function:helper")

    def test_qualified_name_none_falls_back_to_unchanged_behavior(self):
        graph = self._make_graph()
        name_to_chunk_ids = {
            "helper": ["a.py:1-2:function:helper", "b.py:1-2:function:helper"]
        }
        resolved = graph._resolve_call_target(
            "helper", name_to_chunk_ids, caller_file="c.py", callee_qualified=None
        )
        self.assertIsNone(resolved)  # still ambiguous, same as pre-Part-3 behavior

    def test_qualified_name_no_match_falls_through_to_same_file(self):
        """When the derived suffix doesn't match any candidate file, fall
        through to the existing same-file tiebreak rather than erroring."""
        graph = self._make_graph()
        name_to_chunk_ids = {
            "helper": ["c.py:1-2:function:helper", "b.py:1-2:function:helper"]
        }
        resolved = graph._resolve_call_target(
            "helper",
            name_to_chunk_ids,
            caller_file="c.py",
            callee_qualified="nonexistent.module.helper",
        )
        self.assertEqual(resolved, "c.py:1-2:function:helper")

    def test_same_file_tiebreak_matches_absolute_caller_file(self):
        """Regression: caller_file is the ABSOLUTE OS path in production
        (ChunkMetadata.file_path), while chunk_id file portions are
        project-relative. The same-file tiebreak must match across that
        boundary -- this is the fix for the previously-silent same-file
        mismatch (a raw `caller_file in c` substring check never matches an
        absolute caller_file against a relative chunk_id)."""
        graph = self._make_graph()
        name_to_chunk_ids = {
            "helper": ["a.py:1-2:function:helper", "d.py:1-2:function:helper"]
        }
        resolved = graph._resolve_call_target(
            "helper",
            name_to_chunk_ids,
            caller_file="D:\\proj\\d.py",
            callee_qualified=None,
        )
        self.assertEqual(resolved, "d.py:1-2:function:helper")

    def test_same_file_tiebreak_no_false_positive_on_suffix_overlap(self):
        """Regression guard: 'oauth.py' must not match a same-file tiebreak
        intended for 'auth.py' just because one string ends with the other."""
        graph = self._make_graph()
        name_to_chunk_ids = {
            "helper": ["auth.py:1-2:function:helper", "oauth.py:1-2:function:helper"]
        }
        resolved = graph._resolve_call_target(
            "helper",
            name_to_chunk_ids,
            caller_file="/repo/oauth.py",
            callee_qualified=None,
        )
        self.assertEqual(resolved, "oauth.py:1-2:function:helper")


class TestWall2CFamilyResolution(TestCase):
    """Wall-2 resolution fixes (search/graph_integration.py): the Python-
    builtins gate, the C-family common-member blocklist, separator-agnostic
    Pass-1 indexing, and prefer-definition disambiguation. Each behavior
    change is gated on `language`, so every "byte-identical" test below
    exercises the exact code path a real Python build already used before
    this change, alongside a same-shaped C-family test proving the new
    behavior actually fires."""

    def _make_graph(self) -> tuple[GraphIntegration, Mock]:
        storage = Mock()
        storage.__len__ = Mock(return_value=0)
        graph = GraphIntegration.from_storage(storage)
        return graph, storage

    # ----- item 1: Python-builtins gate is language-scoped -----

    def test_python_builtin_still_phantoms_python_caller(self):
        """Byte-identical: a Python call to a builtin name (`len`) with no
        project definition still becomes a phantom node."""
        graph, storage = self._make_graph()
        caller = _make_result(
            "f.py:1-5:function:main",
            name="main",
            calls=[{"callee_name": "len", "line_number": 2, "is_method_call": False}],
        )

        _resolve(graph, [caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "len")
        self.assertFalse(kwargs["is_resolved"])

    def test_cpp_project_function_named_like_python_builtin_resolves(self):
        """Defect fix: a C++ project function literally named `min` must NOT
        be phantom-suppressed by the Python-builtins check -- that check now
        only runs for `language == "python"` callers."""
        graph, storage = self._make_graph()
        project_min = _make_result(
            "f.cpp:1-5:function:min",
            name="min",
            file_path="f.cpp",
            language="cpp",
        )
        caller = _make_result(
            "f.cpp:10-20:function:main",
            name="main",
            file_path="f.cpp",
            language="cpp",
            calls=[{"callee_name": "min", "line_number": 15, "is_method_call": False}],
        )

        _resolve(graph, [project_min, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "f.cpp:1-5:function:min")
        self.assertTrue(kwargs["is_resolved"])

    # ----- item 2: C-family common-member blocklist -----

    def test_cpp_stl_member_call_stays_phantom_without_project_definition(self):
        """`.size()` with no project-defined `size` symbol stays phantom --
        the C-family sibling of the existing Python `_COMMON_METHODS` rule."""
        graph, storage = self._make_graph()
        caller = _make_result(
            "f.cpp:1-10:function:describe",
            name="describe",
            file_path="f.cpp",
            language="cpp",
            calls=[{"callee_name": "size", "line_number": 3, "is_method_call": True}],
        )

        _resolve(graph, [caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "size")
        self.assertFalse(kwargs["is_resolved"])

    def test_cpp_project_defined_size_resolves(self):
        """When the project itself defines a `size` symbol, the call resolves
        to it instead of being dropped -- same "unless the project defines
        it" rule as `_COMMON_METHODS`."""
        graph, storage = self._make_graph()
        project_size = _make_result(
            "f.cpp:1-3:function:size", name="size", file_path="f.cpp", language="cpp"
        )
        caller = _make_result(
            "f.cpp:10-20:function:describe",
            name="describe",
            file_path="f.cpp",
            language="cpp",
            calls=[{"callee_name": "size", "line_number": 15, "is_method_call": True}],
        )

        _resolve(graph, [project_size, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "f.cpp:1-3:function:size")
        self.assertTrue(kwargs["is_resolved"])

    def test_python_call_to_c_family_only_common_name_still_resolves(self):
        """Regression guard: `size` is in the new `_C_FAMILY_COMMON_MEMBERS`
        set but not in `_COMMON_METHODS`. A Python caller resolving a
        project-defined `size` symbol must be unaffected by the new set's
        existence -- resolution proceeds exactly as before."""
        graph, storage = self._make_graph()
        project_size = _make_result("f.py:1-3:function:size", name="size")
        caller = _make_result(
            "f.py:10-20:function:describe",
            name="describe",
            calls=[{"callee_name": "size", "line_number": 15, "is_method_call": True}],
        )

        _resolve(graph, [project_size, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "f.py:1-3:function:size")
        self.assertTrue(kwargs["is_resolved"])

    # ----- items 3+4: separator-agnostic indexing + prefer-definition -----

    def test_cpp_decl_def_pair_resolves_to_definition(self):
        """The live voro-td shape from the plan: a header declaration
        (`Foo.execute`, dot-joined via parent_name) and an out-of-class
        source definition (`Foo::execute`, verbatim `::`) must collide into
        one resolution bucket (item 3) and then resolve to the definition,
        not the declaration (item 4), since the definition carries the body
        and outbound edges. The call site is a method call, so its confidence
        is downgraded to "ambiguous" (hidden by default) regardless of the
        unique decl/def resolution -- see the type-blindness downgrade in
        `_two_pass_build`."""
        graph, storage = self._make_graph()
        header_decl = _make_result(
            "foo.h:5-5:method:Foo.execute",
            chunk_type="method",
            name="execute",
            parent_name="Foo",
            file_path="foo.h",
            language="cpp",
        )
        source_def = _make_result(
            "foo.cpp:10-20:function:Foo::execute",
            chunk_type="function",
            name="Foo::execute",
            file_path="foo.cpp",
            language="cpp",
        )
        caller = _make_result(
            "bar.cpp:1-10:function:run",
            name="run",
            file_path="bar.cpp",
            language="cpp",
            calls=[
                {
                    "callee_name": "execute",
                    "line_number": 5,
                    "is_method_call": True,
                }
            ],
        )

        _resolve(graph, [header_decl, source_def, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "foo.cpp:10-20:function:Foo::execute")
        self.assertTrue(kwargs["is_resolved"])
        self.assertEqual(kwargs.get("confidence"), "ambiguous")

    def test_python_dotted_name_indexing_unaffected_by_cpp_separator_logic(self):
        """Byte-identical: a Python qualified-name resolution (`ClassName.
        method`) is untouched by the new `::`-aware indexing, which is
        gated to C-family languages only."""
        graph, storage = self._make_graph()
        method = _make_result(
            "c.py:10-20:method:MyClass.process",
            chunk_type="method",
            name="process",
            parent_name="MyClass",
        )
        caller = _make_result(
            "c.py:30-40:method:MyClass.run",
            chunk_type="method",
            name="run",
            parent_name="MyClass",
            calls=[
                {
                    "callee_name": "process",
                    "line_number": 35,
                    "is_method_call": True,
                }
            ],
        )

        _resolve(graph, [method, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "c.py:10-20:method:MyClass.process")
        self.assertTrue(kwargs["is_resolved"])

    # ----- item 5: build-time ambiguous fan-out cap -----

    def test_python_ambiguous_fanout_uncapped_regardless_of_cap_value(self):
        """Byte-identical: a Python ambiguous call with more candidates than
        `fanout_cap` still returns every candidate -- the cap is gated on
        `language`, not on whether a cap value happens to be supplied."""
        graph, _storage = self._make_graph()
        name_to_chunk_ids = {
            "helper": [
                "a.py:1-2:function:helper",
                "b.py:1-2:function:helper",
                "c.py:1-2:function:helper",
                "d.py:1-2:function:helper",
            ]
        }
        candidates = graph._get_ambiguous_candidates(
            "helper", name_to_chunk_ids, language="python", fanout_cap=2
        )
        self.assertEqual(len(candidates), 4)

    def test_cpp_ambiguous_fanout_capped(self):
        """New behavior: a C++ ambiguous call with more candidates than
        `fanout_cap` is truncated to the cap, preserving candidate order."""
        graph, _storage = self._make_graph()
        name_to_chunk_ids = {
            "execute": [
                "a.cpp:1-2:function:execute",
                "b.cpp:1-2:function:execute",
                "c.cpp:1-2:function:execute",
                "d.cpp:1-2:function:execute",
            ]
        }
        candidates = graph._get_ambiguous_candidates(
            "execute", name_to_chunk_ids, language="cpp", fanout_cap=2
        )
        self.assertEqual(
            candidates,
            ["a.cpp:1-2:function:execute", "b.cpp:1-2:function:execute"],
        )

    def test_cpp_ambiguous_fanout_cap_none_disables_capping(self):
        """`fanout_cap=None` (the default) disables capping entirely even
        for a C-family language -- the value every pre-existing direct
        caller (one that predates this parameter) gets."""
        graph, _storage = self._make_graph()
        name_to_chunk_ids = {
            "execute": [
                "a.cpp:1-2:function:execute",
                "b.cpp:1-2:function:execute",
                "c.cpp:1-2:function:execute",
            ]
        }
        candidates = graph._get_ambiguous_candidates(
            "execute", name_to_chunk_ids, language="cpp"
        )
        self.assertEqual(len(candidates), 3)

    def test_ambiguous_fanout_cap_wired_from_call_graph_config(self):
        """End-to-end: `_two_pass_build` reads
        `get_search_config().call_graph.ambiguous_fanout_cap` once per build
        and threads it into `_get_ambiguous_candidates` -- the only test
        here that exercises that plumbing rather than calling
        `_get_ambiguous_candidates` directly. Three same-named `.cpp`
        definitions all qualify as source files, so prefer-definition
        (item 4) does not disambiguate them -- they stay genuinely
        ambiguous, which is what makes the cap observable."""
        graph, storage = self._make_graph()
        candidate_a = _make_result(
            "a.cpp:1-2:function:execute",
            name="execute",
            file_path="a.cpp",
            language="cpp",
        )
        candidate_b = _make_result(
            "b.cpp:1-2:function:execute",
            name="execute",
            file_path="b.cpp",
            language="cpp",
        )
        candidate_c = _make_result(
            "c.cpp:1-2:function:execute",
            name="execute",
            file_path="c.cpp",
            language="cpp",
        )
        caller = _make_result(
            "bar.cpp:1-10:function:run",
            name="run",
            file_path="bar.cpp",
            language="cpp",
            calls=[
                {"callee_name": "execute", "line_number": 5, "is_method_call": True}
            ],
        )
        fake_config = Mock()
        fake_config.call_graph.ambiguous_fanout_cap = 2

        with patch(
            "search.graph_integration.get_search_config", return_value=fake_config
        ):
            _resolve(graph, [candidate_a, candidate_b, candidate_c, caller])

        ambiguous_calls = [
            c
            for c in storage.add_call_edge.call_args_list
            if c.kwargs.get("confidence") == "ambiguous"
        ]
        self.assertEqual(len(ambiguous_calls), 2)


class TestWall2RustResolution(TestCase):
    """Wall-2 Rust resolution (search/graph_integration.py): the qualified-
    first lookup (item 3), the Rust common-member blocklist (item 4),
    separator-agnostic Pass-1 indexing extended to Rust (item 2), the
    ambiguous fan-out cap extended to Rust (item 5), and the confidence-
    tagging divergence from C-family's blanket method-call downgrade
    (item 6). Each Rust-only behavior change is paired with a Python
    byte-identical test proving the existing Python path is untouched."""

    def _make_graph(self) -> tuple[GraphIntegration, Mock]:
        storage = Mock()
        storage.__len__ = Mock(return_value=0)
        graph = GraphIntegration.from_storage(storage)
        return graph, storage

    # ----- items 2+3: Pass-1 "::" indexing + qualified-first lookup -----

    def test_rust_self_call_resolves_via_qualified_lookup(self):
        """New behavior: a `self.`-receiver call whose Wall-1 walk already
        rewrote `callee_qualified` to `Point::compute` resolves through the
        qualified-first lookup (item 3) once Pass-1 indexes the callee
        under its `Parent::name` spelling (item 2) -- the combination that
        converts `self.m()` into an exact edge, the exactness lever the
        whole feature is built around. Because it resolved through the
        qualified spelling, `_rust_qualified_resolved` keeps the edge
        tagged "exact" rather than the "ambiguous" downgrade a name-only
        guess would get."""
        graph, storage = self._make_graph()
        method = _make_result(
            "point.rs:10-12:method:compute",
            chunk_type="method",
            name="compute",
            parent_name="Point",
            file_path="point.rs",
            language="rust",
        )
        caller = _make_result(
            "point.rs:20-24:method:combined",
            chunk_type="method",
            name="combined",
            parent_name="Point",
            file_path="point.rs",
            language="rust",
            calls=[
                {
                    "callee_name": "compute",
                    "line_number": 21,
                    "is_method_call": True,
                    "callee_qualified": "Point::compute",
                }
            ],
        )

        _resolve(graph, [method, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "point.rs:10-12:method:compute")
        self.assertTrue(kwargs["is_resolved"])
        self.assertEqual(kwargs.get("confidence"), "exact")

    def test_rust_qualified_lookup_falls_through_when_qualified_name_ambiguous(
        self,
    ):
        """When `callee_qualified` itself matches more than one chunk (two
        unrelated `impl Widget` blocks across files coincidentally sharing
        one qualified path), the qualified-first lookup (item 3)
        deliberately does not attempt further disambiguation -- it falls
        through unchanged to ordinary bare-name resolution (here, same-file
        preference), same as if no qualified name had been supplied at
        all."""
        graph, storage = self._make_graph()
        method_a = _make_result(
            "a.rs:1-3:method:compute",
            chunk_type="method",
            name="compute",
            parent_name="Widget",
            file_path="a.rs",
            language="rust",
        )
        method_b = _make_result(
            "b.rs:1-3:method:compute",
            chunk_type="method",
            name="compute",
            parent_name="Widget",
            file_path="b.rs",
            language="rust",
        )
        caller = _make_result(
            "a.rs:10-14:method:run",
            chunk_type="method",
            name="run",
            parent_name="Widget",
            file_path="a.rs",
            language="rust",
            calls=[
                {
                    "callee_name": "compute",
                    "line_number": 11,
                    "is_method_call": True,
                    "callee_qualified": "Widget::compute",
                }
            ],
        )

        _resolve(graph, [method_a, method_b, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "a.rs:1-3:method:compute")
        self.assertTrue(kwargs["is_resolved"])

    def test_python_dotted_name_indexing_unaffected_by_rust_qualified_indexing(
        self,
    ):
        """Byte-identical: a Python qualified-name resolution (`ClassName.
        method`) is untouched by the Rust-specific `Parent::name` Pass-1
        indexing and the qualified-first lookup, both gated to
        `language == "rust"` only."""
        graph, storage = self._make_graph()
        method = _make_result(
            "c.py:10-20:method:MyClass.process",
            chunk_type="method",
            name="process",
            parent_name="MyClass",
        )
        caller = _make_result(
            "c.py:30-40:method:MyClass.run",
            chunk_type="method",
            name="run",
            parent_name="MyClass",
            calls=[
                {
                    "callee_name": "process",
                    "line_number": 35,
                    "is_method_call": True,
                }
            ],
        )

        _resolve(graph, [method, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "c.py:10-20:method:MyClass.process")
        self.assertTrue(kwargs["is_resolved"])

    # ----- item 4: Rust common-member blocklist -----

    def test_rust_std_common_member_stays_phantom_without_project_definition(
        self,
    ):
        """`.unwrap()` with no project-defined `unwrap` symbol stays
        phantom -- the Rust sibling of the C-family `_C_FAMILY_COMMON_MEMBERS`
        rule."""
        graph, storage = self._make_graph()
        caller = _make_result(
            "f.rs:1-5:function:process",
            name="process",
            file_path="f.rs",
            language="rust",
            calls=[
                {
                    "callee_name": "unwrap",
                    "line_number": 2,
                    "is_method_call": True,
                    "callee_qualified": None,
                }
            ],
        )

        _resolve(graph, [caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "unwrap")
        self.assertFalse(kwargs["is_resolved"])

    def test_rust_project_defined_unwrap_resolves(self):
        """When the project itself defines an `unwrap` symbol, the call
        resolves to it instead of being dropped -- same "unless the
        project defines it" rule as `_COMMON_METHODS`/
        `_C_FAMILY_COMMON_MEMBERS`. It still did not resolve through its
        qualified spelling (no `impl` context here), so item 6 still
        downgrades it to "ambiguous"."""
        graph, storage = self._make_graph()
        project_unwrap = _make_result(
            "f.rs:1-3:method:Maybe.unwrap",
            chunk_type="method",
            name="unwrap",
            parent_name="Maybe",
            file_path="f.rs",
            language="rust",
        )
        caller = _make_result(
            "f.rs:10-20:function:process",
            name="process",
            file_path="f.rs",
            language="rust",
            calls=[
                {
                    "callee_name": "unwrap",
                    "line_number": 15,
                    "is_method_call": True,
                    "callee_qualified": None,
                }
            ],
        )

        _resolve(graph, [project_unwrap, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "f.rs:1-3:method:Maybe.unwrap")
        self.assertTrue(kwargs["is_resolved"])
        self.assertEqual(kwargs.get("confidence"), "ambiguous")

    def test_python_call_to_rust_only_common_name_still_resolves(self):
        """Regression guard: `map` is in the new `_RUST_COMMON_MEMBERS` set
        but not in `_COMMON_METHODS`. A Python caller resolving a
        project-defined `map` symbol must be unaffected by the new set's
        existence -- resolution proceeds exactly as before."""
        graph, storage = self._make_graph()
        project_map = _make_result("f.py:1-3:function:map", name="map")
        caller = _make_result(
            "f.py:10-20:function:describe",
            name="describe",
            calls=[{"callee_name": "map", "line_number": 15, "is_method_call": True}],
        )

        _resolve(graph, [project_map, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "f.py:1-3:function:map")
        self.assertTrue(kwargs["is_resolved"])

    # ----- item 6: confidence-tagging divergence from C-family -----

    def test_rust_other_receiver_method_call_downgraded_to_ambiguous(self):
        """The `_rust_qualified_resolved` divergence (item 6): a method
        call that did NOT resolve through its qualified spelling (a bare
        `h.compute()` "other receiver" shape, no `callee_qualified`) is
        downgraded to "ambiguous" -- the same suppression C-family gets
        unconditionally, but Rust only applies it when the type-scoped
        signal was unavailable."""
        graph, storage = self._make_graph()
        method = _make_result(
            "helper.rs:1-3:method:compute",
            chunk_type="method",
            name="compute",
            parent_name="Helper",
            file_path="helper.rs",
            language="rust",
        )
        caller = _make_result(
            "helper.rs:10-12:function:other_receiver_call",
            chunk_type="function",
            name="other_receiver_call",
            file_path="helper.rs",
            language="rust",
            calls=[
                {
                    "callee_name": "compute",
                    "line_number": 11,
                    "is_method_call": True,
                    "callee_qualified": None,
                }
            ],
        )

        _resolve(graph, [method, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "helper.rs:1-3:method:compute")
        self.assertTrue(kwargs["is_resolved"])
        self.assertEqual(kwargs.get("confidence"), "ambiguous")

    def test_rust_free_function_call_stays_exact_even_when_unqualified(self):
        """The downgrade to "ambiguous" is gated on `is_method_call` for
        both families. A free-function Rust call (`is_method_call=False`,
        no `callee_qualified`) is never downgraded; it keeps the ordinary
        "exact" tag once uniquely resolved by bare name."""
        graph, storage = self._make_graph()
        callee = _make_result(
            "util.rs:1-3:function:helper",
            chunk_type="function",
            name="helper",
            file_path="util.rs",
            language="rust",
        )
        caller = _make_result(
            "util.rs:10-12:function:free_function_calls",
            chunk_type="function",
            name="free_function_calls",
            file_path="util.rs",
            language="rust",
            calls=[
                {
                    "callee_name": "helper",
                    "line_number": 11,
                    "is_method_call": False,
                    "callee_qualified": None,
                }
            ],
        )

        _resolve(graph, [callee, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "util.rs:1-3:function:helper")
        self.assertTrue(kwargs["is_resolved"])
        self.assertEqual(kwargs.get("confidence"), "exact")

    def test_python_method_call_confidence_unaffected_by_rust_downgrade_rule(
        self,
    ):
        """Byte-identical: a Python method-call edge is tagged "exact" as
        before -- the Rust half of the downgrade is gated
        to `language in _RUST_LANGUAGES`, so a Python caller never reaches
        `_rust_qualified_resolved` at all."""
        graph, storage = self._make_graph()
        method = _make_result(
            "c.py:1-3:method:process",
            chunk_type="method",
            name="process",
            parent_name="MyClass",
        )
        caller = _make_result(
            "c.py:10-20:method:run",
            chunk_type="method",
            name="run",
            parent_name="MyClass",
            calls=[
                {
                    "callee_name": "process",
                    "line_number": 15,
                    "is_method_call": True,
                }
            ],
        )

        _resolve(graph, [method, caller])

        kwargs = storage.add_call_edge.call_args_list[0].kwargs
        self.assertEqual(kwargs["callee_name"], "c.py:1-3:method:process")
        self.assertEqual(kwargs.get("confidence"), "exact")

    # ----- item 5: build-time ambiguous fan-out cap extended to Rust -----

    def test_rust_ambiguous_fanout_capped(self):
        """New behavior: a Rust ambiguous call (e.g. the `new` trait-object
        fan-out) with more candidates than `fanout_cap` is truncated to the
        cap, preserving candidate order -- Rust reuses the same
        `ambiguous_fanout_cap` C-family measured."""
        graph, _storage = self._make_graph()
        name_to_chunk_ids = {
            "new": [
                "a.rs:1-2:function:new",
                "b.rs:1-2:function:new",
                "c.rs:1-2:function:new",
                "d.rs:1-2:function:new",
            ]
        }
        candidates = graph._get_ambiguous_candidates(
            "new", name_to_chunk_ids, language="rust", fanout_cap=2
        )
        self.assertEqual(
            candidates,
            ["a.rs:1-2:function:new", "b.rs:1-2:function:new"],
        )

    def test_rust_ambiguous_fanout_cap_none_disables_capping(self):
        """`fanout_cap=None` (the default) disables capping entirely even
        for Rust -- the value every pre-existing direct caller (one that
        predates this parameter) gets."""
        graph, _storage = self._make_graph()
        name_to_chunk_ids = {
            "new": [
                "a.rs:1-2:function:new",
                "b.rs:1-2:function:new",
                "c.rs:1-2:function:new",
            ]
        }
        candidates = graph._get_ambiguous_candidates(
            "new", name_to_chunk_ids, language="rust"
        )
        self.assertEqual(len(candidates), 3)


# ---------------------------------------------------------------------------
# ADR-0062 C6 / name-resolution fence
# ---------------------------------------------------------------------------


def _spec(
    chunk_id,
    name,
    *,
    language="python",
    chunk_type="function",
    calls=None,
):
    from search.graph_integration import _BuildSpec

    return _BuildSpec(
        chunk_id=chunk_id,
        name=name,
        chunk_type=chunk_type,
        file_path=chunk_id.split(":")[0],
        language=language,
        parent_name=None,
        calls=calls or [],
    )


def _file_edge(source_id, file="Scripts/X__td.py", synced=True):
    stem = file.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return RelationshipEdge(
        source_id=source_id,
        target_name=f"{file}:0-0:module:{stem}",
        relationship_type=RelationshipType.SCRIPTED_BY,
        line_number=0,
        confidence=1.0,
        metadata={
            "td_edge_type": "scripted_by",
            "via": "file",
            "file": file,
            "synced": synced,
            "resolver_source": "td_live",
        },
    )


class TestScriptedByRetarget(TestCase):
    """``scripted_by``/``via=file`` edges are retargeted from the (never
    materialised) module-summary id onto the file's first real chunk.

    Runs against a real ``CodeGraphStorage``: the retarget is a storage-wide
    post-pass (``GraphIntegration.retarget_scripted_by_edges``), and the bug it
    fixes only shows when the per-chunk ``add_chunk`` path has already written
    the phantom module node -- a ``Mock`` storage cannot reproduce that.
    """

    OP = "Graph/net.tdgraph.json:10-20:operator:info1"
    PY_FILE = "Scripts/X__td.py"
    PY_SETUP = "Scripts/X__td.py:5-12:function:setup"
    PY_ONSTART = "Scripts/X__td.py:30-40:function:onStart"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.storage = CodeGraphStorage(
            project_id="td_retarget", storage_dir=Path(self.temp_dir)
        )
        self.graph = GraphIntegration.from_storage(self.storage)
        self.edge = _file_edge(self.OP, file=self.PY_FILE)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _meta(
        chunk_id,
        name,
        *,
        language="python",
        chunk_type="function",
        relationships=(),
    ):
        """Metadata dict shaped like ``Embedder._build_chunk_metadata``."""
        return {
            "chunk_type": chunk_type,
            "name": name,
            "file_path": chunk_id.split(":")[0],
            "language": language,
            "calls": [],
            "relationships": [r.to_dict() for r in relationships],
        }

    def _result(self, chunk_id, name, **kw):
        """EmbeddingResult stand-in: a chunk id with its metadata."""
        return SimpleNamespace(
            chunk_id=chunk_id, metadata=self._meta(chunk_id, name, **kw)
        )

    def _td(self):
        return self._result(
            self.OP,
            "info1",
            language="td_network",
            chunk_type="operator",
            relationships=[self.edge],
        )

    def _py_setup(self):
        return self._result(self.PY_SETUP, "setup")

    def _py_onstart(self):
        return self._result(self.PY_ONSTART, "onStart")

    def _add_chunk(self, result):
        self.graph.add_chunk(result.chunk_id, result.metadata)

    def _file_edges(self):
        return [
            (target, data)
            for _, target, data in self.storage.graph.out_edges(self.OP, data=True)
            if data.get("type") == "scripted_by" and data.get("via") == "file"
        ]

    def _assert_retargeted(self, target=None):
        target = target or self.PY_SETUP
        rows = self._file_edges()
        self.assertEqual(len(rows), 1)
        got_target, data = rows[0]
        self.assertEqual(got_target, target)
        self.assertIs(data["retargeted"], True)
        self.assertEqual(data["original_target"], self.edge.target_name)
        self.assertEqual(data["file"], self.PY_FILE)
        self.assertIs(data["synced"], True)
        self.assertEqual(data["resolver_source"], "td_live")
        self.assertEqual(data["confidence"], 1.0)
        # The module phantom is pruned once nothing points at it.
        self.assertNotIn(self.edge.target_name, self.storage.graph)

    def _assert_phantom_target(self):
        rows = self._file_edges()
        self.assertEqual(len(rows), 1)
        got_target, data = rows[0]
        self.assertEqual(got_target, self.edge.target_name)
        self.assertNotIn("retargeted", data)
        self.assertTrue(is_phantom_node(self.storage.graph.nodes[got_target]))

    # -- regression: production ordering ----------------------------------

    def test_production_order_resolve_then_post_pass(self):
        """The index pass writes the edge (and its phantom module node) with
        ``add_chunk``, resolves the calls, then runs the post-pass."""
        chunks = [self._td(), self._py_setup(), self._py_onstart()]
        for r in chunks:
            self._add_chunk(r)
        _resolve(self.graph, chunks)
        self._assert_phantom_target()

        self.assertEqual(self.graph.retarget_scripted_by_edges(), 1)

        self._assert_retargeted()

    def test_bare_indexer_add_chunk_then_post_pass(self):
        """``CodeIndexManager``-only path: ``add_chunk`` for every chunk, then
        the write stage's post-pass."""
        for r in (self._td(), self._py_onstart(), self._py_setup()):
            self._add_chunk(r)

        self.assertEqual(self.graph.retarget_scripted_by_edges(), 1)
        self._assert_retargeted()

    def test_bare_indexer_python_first(self):
        for r in (self._py_setup(), self._py_onstart(), self._td()):
            self._add_chunk(r)

        self.assertEqual(self.graph.retarget_scripted_by_edges(), 1)
        self._assert_retargeted()

    def test_post_pass_is_idempotent(self):
        for r in (self._td(), self._py_setup()):
            self._add_chunk(r)
        self.assertEqual(self.graph.retarget_scripted_by_edges(), 1)
        before = dict(self._file_edges()[0][1])

        self.assertEqual(self.graph.retarget_scripted_by_edges(), 0)

        self.assertEqual(self._file_edges()[0][1], before)
        self._assert_retargeted()

    def test_script_indexed_in_a_later_pass(self):
        """The ``.py`` arriving in a later pass than the operator must still be
        joined: the write stage runs the post-pass after every pass
        (``IndexWriteStage.retarget_td_script_edges``)."""
        self._add_chunk(self._td())
        self.assertEqual(self.graph.retarget_scripted_by_edges(), 0)
        self._assert_phantom_target()

        self._add_chunk(self._py_setup())

        self.assertEqual(self.graph.retarget_scripted_by_edges(), 1)
        self._assert_retargeted()

    # -- guards -------------------------------------------------------------

    def test_no_chunks_for_file_keeps_phantom_target(self):
        self._add_chunk(self._td())
        self._add_chunk(self._result("Scripts/Other.py:1-3:function:f", "f"))

        self.assertEqual(self.graph.retarget_scripted_by_edges(), 0)
        self._assert_phantom_target()

    def test_pseudo_language_chunks_never_serve_as_retarget_candidates(self):
        """A td_network chunk that happens to share the .py path key must not
        be picked as the file's entry chunk."""
        self._add_chunk(self._td())
        self._add_chunk(
            self._result(
                "Scripts/X__td.py:1-2:operator:weird",
                "weird",
                language="td_network",
                chunk_type="operator",
            )
        )

        self.assertEqual(self.graph.retarget_scripted_by_edges(), 0)
        self._assert_phantom_target()

    def test_other_scripted_by_edges_pass_through(self):
        host = "Graph/net.tdgraph.json:1-5:operator:comp1"
        callbacks_edge = RelationshipEdge(
            source_id=host,
            target_name=self.OP,
            relationship_type=RelationshipType.SCRIPTED_BY,
            line_number=0,
            confidence=1.0,
            metadata={
                "td_edge_type": "scripted_by",
                "par": "callbacks",
                "via": "callbacks",
            },
        )
        self._add_chunk(
            self._result(
                host,
                "comp1",
                language="td_network",
                chunk_type="operator",
                relationships=[callbacks_edge],
            )
        )
        self._add_chunk(
            self._result(self.OP, "info1", language="td_network", chunk_type="operator")
        )

        self.assertEqual(self.graph.retarget_scripted_by_edges(), 0)
        data = self.storage.graph.get_edge_data(host, self.OP)
        self.assertEqual(len(data), 1)
        (edge_data,) = data.values()
        self.assertEqual(edge_data["via"], "callbacks")
        self.assertNotIn("retargeted", edge_data)


class TestNameResolutionFence(TestCase):
    """Pseudo-language specs are never call-target candidates."""

    def _make_graph(self):
        storage = Mock()
        storage.__len__ = Mock(return_value=0)
        return GraphIntegration.from_storage(storage), storage

    def test_python_call_does_not_bind_to_td_operator(self):
        graph, storage = self._make_graph()
        specs = [
            _spec(
                "Graph/net.tdgraph.json:10-20:operator:view",
                "view",
                language="td_network",
                chunk_type="operator",
            ),
            _spec(
                "app.py:1-5:function:main",
                "main",
                calls=[
                    {"callee_name": "view", "line_number": 3, "is_method_call": False}
                ],
            ),
        ]
        stats = graph._two_pass_build(specs, specs)

        self.assertEqual(stats["phantom_edges"], 1)
        self.assertEqual(stats["resolved_edges"], 0)
        self.assertEqual(stats["ambiguous_edges"], 0)
        kwargs = storage.add_call_edge.call_args.kwargs
        self.assertEqual(kwargs["callee_name"], "view")
        self.assertFalse(kwargs["is_resolved"])

    def test_python_definition_still_wins(self):
        graph, storage = self._make_graph()
        specs = [
            _spec(
                "Graph/net.tdgraph.json:10-20:operator:view",
                "view",
                language="td_network",
                chunk_type="operator",
            ),
            _spec("views.py:1-5:function:view", "view"),
            _spec(
                "app.py:1-5:function:main",
                "main",
                calls=[
                    {"callee_name": "view", "line_number": 3, "is_method_call": False}
                ],
            ),
        ]
        stats = graph._two_pass_build(specs, specs)

        self.assertEqual(stats["resolved_edges"], 1)
        self.assertEqual(stats["phantom_edges"], 0)
        self.assertEqual(stats["ambiguous_edges"], 0)
        kwargs = storage.add_call_edge.call_args.kwargs
        self.assertEqual(kwargs["callee_name"], "views.py:1-5:function:view")


class TestLanguageGroupFence(TestCase):
    """A call edge links two chunks only inside one language group
    (CONTEXT.md "Language group"). hyprzero 2026-11-24: Python `Path(...)`
    resolved uniquely to a Rust `struct Path`; `.process()` fanned out to every
    Rust `process` (evaluation/LANGUAGE_FENCE_A1_SAMPLE_20261124.md)."""

    def _build(self, specs):
        storage = Mock()
        storage.__len__ = Mock(return_value=0)
        graph = GraphIntegration.from_storage(storage)
        stats = graph._two_pass_build(specs, specs)
        targets = [
            c.kwargs["callee_name"] for c in storage.add_call_edge.call_args_list
        ]
        return stats, targets

    @staticmethod
    def _call(name, *, method=False):
        return [{"callee_name": name, "line_number": 3, "is_method_call": method}]

    def test_python_call_does_not_resolve_to_unique_rust_item(self):
        stats, targets = self._build(
            [
                _spec(
                    "g.rs:1-4:struct:Path", "Path", language="rust", chunk_type="struct"
                ),
                _spec("tool.py:1-5:function:main", "main", calls=self._call("Path")),
            ]
        )
        self.assertEqual(targets, ["Path"])
        self.assertEqual(stats["phantom_edges"], 1)
        self.assertEqual(stats["resolved_edges"], 0)

    def test_python_call_does_not_fan_out_to_rust_methods(self):
        stats, targets = self._build(
            [
                _spec(
                    "a.rs:1-3:method:A.process",
                    "process",
                    language="rust",
                    chunk_type="method",
                ),
                _spec(
                    "b.rs:1-3:method:B.process",
                    "process",
                    language="rust",
                    chunk_type="method",
                ),
                _spec(
                    "qa.py:1-5:function:run",
                    "run",
                    calls=self._call("process", method=True),
                ),
            ]
        )
        self.assertEqual(targets, ["process"])
        self.assertEqual(stats["ambiguous_edges"], 0)

    def test_rust_call_does_not_resolve_to_python_function(self):
        _, targets = self._build(
            [
                _spec("qa.py:1-3:function:expect", "expect"),
                _spec(
                    "lib.rs:1-5:function:load",
                    "load",
                    language="rust",
                    calls=self._call("expect", method=True),
                ),
            ]
        )
        self.assertNotIn("qa.py:1-3:function:expect", targets)

    def test_same_group_still_resolves(self):
        """C and C++ share a group; TypeScript and JavaScript share a group."""
        _, targets = self._build(
            [
                _spec("u.c:1-3:function:helper", "helper", language="c"),
                _spec(
                    "m.cpp:1-5:function:main",
                    "main",
                    language="cpp",
                    calls=self._call("helper"),
                ),
                _spec("w.js:1-3:function:render", "render", language="javascript"),
                _spec(
                    "v.ts:1-5:function:draw",
                    "draw",
                    language="typescript",
                    calls=self._call("render"),
                ),
            ]
        )
        self.assertIn("u.c:1-3:function:helper", targets)
        self.assertIn("w.js:1-3:function:render", targets)

    def test_own_group_definition_wins_over_other_language(self):
        _, targets = self._build(
            [
                _spec(
                    "g.rs:1-4:struct:Path", "Path", language="rust", chunk_type="struct"
                ),
                _spec("paths.py:1-4:class:Path", "Path", chunk_type="class"),
                _spec("tool.py:1-5:function:main", "main", calls=self._call("Path")),
            ]
        )
        self.assertEqual(targets, ["paths.py:1-4:class:Path"])


class TestPseudoLanguageHelpers(TestCase):
    def test_is_pseudo_language_node_and_ordering(self):
        from search.graph_integration import (
            is_pseudo_language_node,
            prefer_real_language_nodes,
        )

        langs = {"td": "td_network", "py": "python", "ghost": ""}
        storage = Mock()
        storage.get_node_language.side_effect = lambda cid: langs.get(cid, "")

        self.assertTrue(is_pseudo_language_node(storage, "td"))
        self.assertFalse(is_pseudo_language_node(storage, "py"))
        self.assertFalse(is_pseudo_language_node(storage, "ghost"))
        self.assertFalse(is_pseudo_language_node(storage, "missing"))
        self.assertEqual(
            prefer_real_language_nodes(storage, ["td", "py", "ghost"]),
            ["py", "ghost", "td"],
        )

    def test_storage_without_accessor_is_treated_as_real_code(self):
        from search.graph_integration import is_pseudo_language_node

        self.assertFalse(is_pseudo_language_node(object(), "anything"))


class TestClassContainsMethodEdge(TestCase):
    """A method chunk's ``parent_chunk_id`` becomes a ``contains`` edge from
    the class chunk to the method chunk.

    Before this, the Python graph had no class->method containment edge at
    all: ``find_path`` from a class chunk to one of its own methods reported
    no path, and an operator -> (scripted_by) -> class join could only reach
    the class's methods by detouring through ``shares_tag``/``calls`` edges.
    Runs against a real ``CodeGraphStorage`` so phantom promotion (method
    arriving before its class) is exercised for real.
    """

    CLS = "Scripts/Logger__td.py:17-57:class:Logger"
    METH = "Scripts/Logger__td.py:23-31:method:Logger.log"
    FUNC = "Scripts/Logger__td.py:60-70:function:helper"
    DECO_METH = "Scripts/Logger__td.py:33-37:decorated_definition:Logger.cached_value"
    DECO_CLS = "Scripts/Logger__td.py:80-95:decorated_definition:CachedLogger"
    METH_OF_DECO_CLS = "Scripts/Logger__td.py:82-86:method:CachedLogger.flush"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.storage = CodeGraphStorage(
            project_id="contains", storage_dir=Path(self.temp_dir)
        )
        self.graph = GraphIntegration.from_storage(self.storage)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _meta(chunk_id, name, chunk_type, *, parent_name=None, parent_chunk_id=None):
        """Metadata dict shaped like ``Embedder._build_chunk_metadata``."""
        return {
            "chunk_type": chunk_type,
            "name": name,
            "file_path": chunk_id.split(":")[0],
            "language": "python",
            "parent_name": parent_name,
            "parent_chunk_id": parent_chunk_id,
            "calls": [],
            "relationships": [],
        }

    def _cls(self):
        return SimpleNamespace(
            chunk_id=self.CLS, metadata=self._meta(self.CLS, "Logger", "class")
        )

    def _meth(self):
        return SimpleNamespace(
            chunk_id=self.METH,
            metadata=self._meta(
                self.METH,
                "log",
                "method",
                parent_name="Logger",
                parent_chunk_id=self.CLS,
            ),
        )

    def _func(self):
        return SimpleNamespace(
            chunk_id=self.FUNC, metadata=self._meta(self.FUNC, "helper", "function")
        )

    def _deco_meth(self):
        return SimpleNamespace(
            chunk_id=self.DECO_METH,
            metadata=self._meta(
                self.DECO_METH,
                "cached_value",
                "decorated_definition",
                parent_name="Logger",
                parent_chunk_id=self.CLS,
            ),
        )

    def _deco_cls(self):
        return SimpleNamespace(
            chunk_id=self.DECO_CLS,
            metadata=self._meta(self.DECO_CLS, "CachedLogger", "decorated_definition"),
        )

    def _meth_of_deco_cls(self):
        return SimpleNamespace(
            chunk_id=self.METH_OF_DECO_CLS,
            metadata=self._meta(
                self.METH_OF_DECO_CLS,
                "flush",
                "method",
                parent_name="CachedLogger",
                parent_chunk_id=self.DECO_CLS,
            ),
        )

    def _contains_edges(self):
        return [
            (u, v, d)
            for u, v, d in self.storage.graph.edges(data=True)
            if d.get("type") == "contains"
        ]

    def _assert_class_contains_method(self):
        edges = self._contains_edges()
        self.assertEqual([(u, v) for u, v, _ in edges], [(self.CLS, self.METH)])
        (_, _, data) = edges[0]
        self.assertEqual(data["confidence"], 1.0)
        self.assertEqual(data["via"], "parent_chunk_id")
        self.assertEqual(data["resolver_source"], "chunker")
        self.assertFalse(is_phantom_node(self.storage.graph.nodes[self.CLS]))
        self.assertFalse(is_phantom_node(self.storage.graph.nodes[self.METH]))
        # The reason this exists: a class->method path now resolves.
        import networkx as nx

        self.assertEqual(
            nx.shortest_path(self.storage.graph, self.CLS, self.METH),
            [self.CLS, self.METH],
        )

    # -- per-chunk add_chunk path (CodeIndexManager.add_embeddings) ---------

    def test_add_chunk_class_first(self):
        self.graph.add_chunk(self.CLS, self._cls().metadata)
        self.graph.add_chunk(self.METH, self._meth().metadata)

        self._assert_class_contains_method()

    def test_add_chunk_method_first_promotes_class_phantom(self):
        self.graph.add_chunk(self.METH, self._meth().metadata)
        self.assertTrue(is_phantom_node(self.storage.graph.nodes[self.CLS]))

        self.graph.add_chunk(self.CLS, self._cls().metadata)

        self._assert_class_contains_method()

    def test_add_chunk_without_parent_chunk_id_adds_no_edge(self):
        self.graph.add_chunk(self.CLS, self._cls().metadata)
        self.graph.add_chunk(self.FUNC, self._func().metadata)

        self.assertEqual(self._contains_edges(), [])

    def test_add_chunk_counts_containment_edges(self):
        self.graph.add_chunk(self.CLS, self._cls().metadata)
        self.graph.add_chunk(self.METH, self._meth().metadata)
        self.graph.add_chunk(self.FUNC, self._func().metadata)

        self.assertEqual(self.graph._chunk_stats["containment_edges"], 1)

    def test_decorated_definition_gets_containment_edge(self):
        """``decorated_definition`` is in ``SEMANTIC_TYPES``, so a decorated
        method's ``parent_chunk_id`` produces the same class->member edge as
        a plain method (chunking/multi_language_chunker.py's widened gate)."""
        self.graph.add_chunk(self.CLS, self._cls().metadata)
        self.graph.add_chunk(self.DECO_METH, self._deco_meth().metadata)

        edges = self._contains_edges()
        self.assertEqual([(u, v) for u, v, _ in edges], [(self.CLS, self.DECO_METH)])
        (_, _, data) = edges[0]
        self.assertEqual(data["confidence"], 1.0)
        self.assertEqual(data["via"], "parent_chunk_id")
        self.assertEqual(data["resolver_source"], "chunker")

    def test_decorated_class_parent_gets_containment_edge(self):
        """ADR-0063: a decorated class (e.g. @dataclass) is now a container
        node, so its own methods get parent_chunk_id pointing at the
        decorated_definition chunk -- this must produce the same
        class->method containment edge as a plain "class" parent.

        test_decorated_definition_gets_containment_edge above covers the
        mirror case (a decorated *method* under a plain class parent); this
        covers a decorated_definition as the *parent*.
        """
        self.graph.add_chunk(self.DECO_CLS, self._deco_cls().metadata)
        self.graph.add_chunk(self.METH_OF_DECO_CLS, self._meth_of_deco_cls().metadata)

        edges = self._contains_edges()
        self.assertEqual(
            [(u, v) for u, v, _ in edges], [(self.DECO_CLS, self.METH_OF_DECO_CLS)]
        )
        (_, _, data) = edges[0]
        self.assertEqual(data["confidence"], 1.0)
        self.assertEqual(data["via"], "parent_chunk_id")
        self.assertEqual(data["resolver_source"], "chunker")
        self.assertFalse(is_phantom_node(self.storage.graph.nodes[self.DECO_CLS]))
        self.assertFalse(
            is_phantom_node(self.storage.graph.nodes[self.METH_OF_DECO_CLS])
        )

    def test_self_parent_is_ignored(self):
        meta = self._meta(self.CLS, "Logger", "class", parent_chunk_id=self.CLS)

        self.graph.add_chunk(self.CLS, meta)

        self.assertEqual(self._contains_edges(), [])


class TestRustUsePathsKnob(TestCase):
    """ADR-0091: the rust_use_paths knob never touches non-Rust call sites."""

    def _edges(self, enabled: bool, knob: str = "rust_use_paths") -> list:
        from search.config import SearchConfig

        config = SearchConfig()
        setattr(config.call_graph, knob, enabled)
        storage = Mock()
        storage.__len__ = Mock(return_value=0)
        graph = GraphIntegration.from_storage(storage)
        results = [
            _make_result("f.py:1-5:function:helper", name="helper"),
            _make_result("g.py:1-5:function:helper", name="helper", file_path="g.py"),
            _make_result(
                "f.py:10-20:function:main",
                name="main",
                calls=[
                    {
                        "callee_name": "helper",
                        "line_number": 12,
                        "is_method_call": False,
                    },
                    {
                        "callee_name": "Arc.new",
                        "line_number": 13,
                        "is_method_call": False,
                    },
                ],
            ),
        ]
        with patch("search.graph_integration.get_search_config", return_value=config):
            _resolve(graph, results)
        return storage.add_call_edge.call_args_list

    def test_python_build_is_identical_with_knob_on(self):
        self.assertEqual(self._edges(True), self._edges(False))

    def test_python_build_is_identical_with_scip_knob_on(self):
        """ADR-0092: rust_scip never touches non-Rust call sites either."""
        self.assertEqual(
            self._edges(True, knob="rust_scip"), self._edges(False, knob="rust_scip")
        )


_TYPE_METHOD = "src/group.rs:1-3:method:Group.leader"
_FREE = "crates/audio-io/src/lib.rs:5-6:function:leader"
_IN_MOD = "src/group.rs:9-9:function:leader"


@pytest.mark.parametrize(
    ("qualified", "is_method", "expected", "certain"),
    [
        (None, True, [_TYPE_METHOD], True),
        (None, False, [_FREE, _IN_MOD], True),
        ("Group::leader", False, [_TYPE_METHOD], True),
        ("crate::group::Group::<u8>::leader", False, [_TYPE_METHOD], True),
        ("group::leader", False, [_IN_MOD], True),
        ("audio_io::leader", False, [_FREE], True),
        ("super::leader", False, [_FREE, _IN_MOD], True),
        # a type of another crate, and a type that only the compiler knows
        ("ProcessGroup::leader", False, [_TYPE_METHOD, _FREE, _IN_MOD], False),
        ("<T as Lead>::leader", False, [_TYPE_METHOD, _FREE, _IN_MOD], False),
    ],
    ids=[
        "receiver",
        "bare",
        "type",
        "long-path",
        "module",
        "crate",
        "super",
        "other-type",
        "qualified-self",
    ],
)
def test_rust_name_match(qualified, is_method, expected, certain):
    match = _rust_name_match([_TYPE_METHOD, _FREE, _IN_MOD], qualified, is_method, {})
    assert (match.candidates, match.certain) == (expected, certain)


@pytest.mark.parametrize(
    ("qualified", "confidence"),
    [("Group::leader", "exact"), ("ProcessGroup::leader", "ambiguous")],
    ids=["its-type", "other-type"],
)
def test_rust_path_call_is_exact_only_for_its_own_type(qualified, confidence):
    """ "its-type" guards a case that was already right."""
    storage = Mock(__len__=Mock(return_value=0))
    method = _make_result(
        _TYPE_METHOD, "method", "leader", "Group", file_path="src/group.rs"
    )
    method.metadata["language"] = "rust"
    call = {"callee_name": "leader", "line_number": 2, "is_method_call": False}
    caller = _make_result(
        "src/watch.rs:1-3:function:monitor",
        name="monitor",
        calls=[{**call, "callee_qualified": qualified}],
        file_path="src/watch.rs",
        language="rust",
    )

    _resolve(GraphIntegration.from_storage(storage), [method, caller])

    (written,) = storage.add_call_edge.call_args_list
    assert written.kwargs["callee_name"] == _TYPE_METHOD
    assert written.kwargs["confidence"] == confidence
