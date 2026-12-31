"""Unit tests for GraphQueryEngine.find_path() method."""

import tempfile
from pathlib import Path

import pytest

from graph.graph_queries import GraphQueryEngine
from graph.graph_storage import CodeGraphStorage


@pytest.fixture
def temp_storage():
    """Create temporary storage directory for tests."""
    with tempfile.TemporaryDirectory() as temp_dir:
        yield Path(temp_dir)


@pytest.fixture
def graph_storage(temp_storage):
    """Create a graph storage instance."""
    storage = CodeGraphStorage(project_id="test_project", storage_dir=temp_storage)
    return storage


@pytest.fixture
def query_engine(graph_storage):
    """Create a query engine instance."""
    return GraphQueryEngine(graph_storage)


@pytest.fixture
def simple_chain_graph(graph_storage):
    """Create a simple chain: A -> B -> C."""
    # Add nodes
    graph_storage.add_node(
        "test.py:1-10:function:function_a",
        name="function_a",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )
    graph_storage.add_node(
        "test.py:20-30:function:function_b",
        name="function_b",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )
    graph_storage.add_node(
        "test.py:40-50:function:function_c",
        name="function_c",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )

    # Add edges with relationship type
    graph_storage.graph.add_edge(
        "test.py:1-10:function:function_a",
        "test.py:20-30:function:function_b",
        relationship_type="calls",
        line=5,
    )
    graph_storage.graph.add_edge(
        "test.py:20-30:function:function_b",
        "test.py:40-50:function:function_c",
        relationship_type="calls",
        line=25,
    )

    return graph_storage


@pytest.fixture
def multi_edge_graph(graph_storage):
    """Create a graph with multiple edge types: A -calls-> B -inherits-> C."""
    # Add nodes
    graph_storage.add_node(
        "test.py:1-10:function:function_a",
        name="function_a",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )
    graph_storage.add_node(
        "test.py:20-30:class:ClassB",
        name="ClassB",
        chunk_type="class",
        file_path="test.py",
        language="python",
    )
    graph_storage.add_node(
        "test.py:40-50:class:ClassC",
        name="ClassC",
        chunk_type="class",
        file_path="test.py",
        language="python",
    )

    # Add edges with different relationship types
    graph_storage.graph.add_edge(
        "test.py:1-10:function:function_a",
        "test.py:20-30:class:ClassB",
        relationship_type="calls",
        line=5,
    )
    graph_storage.graph.add_edge(
        "test.py:20-30:class:ClassB",
        "test.py:40-50:class:ClassC",
        relationship_type="inherits",
        line=20,
    )

    return graph_storage


def test_find_path_basic(query_engine, simple_chain_graph):
    """Test basic path finding between two connected nodes."""
    result = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:40-50:function:function_c",
    )

    assert result is not None
    assert result["path_found"] is True
    assert result["path_length"] == 2
    assert len(result["path"]) == 3

    # Check nodes in path
    assert result["path"][0]["node"]["name"] == "function_a"
    assert result["path"][1]["node"]["name"] == "function_b"
    assert result["path"][2]["node"]["name"] == "function_c"

    # Check edges
    assert result["path"][0]["edge_to_next"]["relationship_type"] == "calls"
    assert result["path"][1]["edge_to_next"]["relationship_type"] == "calls"
    assert result["path"][2]["edge_to_next"] is None

    # Check edge types traversed
    assert "calls" in result["edge_types_traversed"]


def test_find_path_no_path(query_engine, graph_storage):
    """Test when no path exists between nodes."""
    # Add two disconnected nodes
    graph_storage.add_node(
        "test.py:1-10:function:function_a",
        name="function_a",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )
    graph_storage.add_node(
        "test.py:20-30:function:function_b",
        name="function_b",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )

    result = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:20-30:function:function_b",
    )

    assert result is None


def test_find_path_with_edge_types_filter(query_engine, multi_edge_graph):
    """Test filtering by relationship type."""
    # Path exists with both "calls" and "inherits" edges
    result_no_filter = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:40-50:class:ClassC",
    )
    assert result_no_filter is not None
    assert result_no_filter["path_length"] == 2

    # Filter to only "calls" edges - should fail because ClassB -> ClassC is "inherits"
    result_calls_only = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:40-50:class:ClassC",
        edge_types=["calls"],
    )
    assert result_calls_only is None

    # Filter to both "calls" and "inherits" - should succeed
    result_both = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:40-50:class:ClassC",
        edge_types=["calls", "inherits"],
    )
    assert result_both is not None
    assert result_both["path_length"] == 2


def test_find_path_max_hops_exceeded(query_engine, simple_chain_graph):
    """Test max_hops limit."""
    # Path from A to C is 2 hops
    result = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:40-50:function:function_c",
        max_hops=1,  # Too short
    )

    assert result is None


def test_find_path_self(query_engine, graph_storage):
    """Test path from node to itself."""
    graph_storage.add_node(
        "test.py:1-10:function:function_a",
        name="function_a",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )

    result = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:1-10:function:function_a",
    )

    assert result is not None
    assert result["path_found"] is True
    assert result["path_length"] == 0
    assert len(result["path"]) == 1
    assert result["path"][0]["node"]["name"] == "function_a"
    assert result["path"][0]["edge_to_next"] is None


def test_find_path_nonexistent_source(query_engine, simple_chain_graph):
    """Test with nonexistent source node."""
    result = query_engine.find_path(
        source_id="nonexistent.py:1-10:function:foo",
        target_id="test.py:40-50:function:function_c",
    )

    assert result is None


def test_find_path_nonexistent_target(query_engine, simple_chain_graph):
    """Test with nonexistent target node."""
    result = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="nonexistent.py:1-10:function:foo",
    )

    assert result is None


def test_find_path_direct_connection(query_engine, simple_chain_graph):
    """Test direct connection (1 hop)."""
    result = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:20-30:function:function_b",
    )

    assert result is not None
    assert result["path_found"] is True
    assert result["path_length"] == 1
    assert len(result["path"]) == 2


def test_find_path_legacy_edge_type(query_engine, graph_storage):
    """Test with legacy 'type' field instead of 'relationship_type'."""
    # Add nodes
    graph_storage.add_node(
        "test.py:1-10:function:function_a",
        name="function_a",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )
    graph_storage.add_node(
        "test.py:20-30:function:function_b",
        name="function_b",
        chunk_type="function",
        file_path="test.py",
        language="python",
    )

    # Add edge with legacy 'type' field
    graph_storage.graph.add_edge(
        "test.py:1-10:function:function_a",
        "test.py:20-30:function:function_b",
        type="calls",  # Legacy field
        line=5,
    )

    # Should work with edge_types filter
    result = query_engine.find_path(
        source_id="test.py:1-10:function:function_a",
        target_id="test.py:20-30:function:function_b",
        edge_types=["calls"],
    )

    assert result is not None
    assert result["path_found"] is True


def test_find_path_multiple_edge_types_traversed(query_engine, graph_storage):
    """Test path that traverses multiple relationship types."""
    # Create path: A -calls-> B -imports-> C -inherits-> D
    nodes = [
        ("test.py:1-10:function:function_a", "function_a", "function"),
        ("test.py:20-30:module:module_b", "module_b", "module"),
        ("test.py:40-50:class:ClassC", "ClassC", "class"),
        ("test.py:60-70:class:ClassD", "ClassD", "class"),
    ]

    for chunk_id, name, chunk_type in nodes:
        graph_storage.add_node(
            chunk_id,
            name=name,
            chunk_type=chunk_type,
            file_path="test.py",
            language="python",
        )

    edges = [
        (nodes[0][0], nodes[1][0], "calls", 5),
        (nodes[1][0], nodes[2][0], "imports", 25),
        (nodes[2][0], nodes[3][0], "inherits", 45),
    ]

    for source, target, rel_type, line in edges:
        graph_storage.graph.add_edge(
            source, target, relationship_type=rel_type, line=line
        )

    result = query_engine.find_path(source_id=nodes[0][0], target_id=nodes[3][0])

    assert result is not None
    assert result["path_length"] == 3
    assert set(result["edge_types_traversed"]) == {"calls", "imports", "inherits"}


# ---------------------------------------------------------------------------
# A call that holds only a name: it proves a path to one definition only
# ---------------------------------------------------------------------------

_MAIN = "main.py:1-9:function:main"
_A_RUN = "a.py:1-9:method:A.run"
_B_RUN = "b.py:1-9:method:B.run"


def _calls_by_name(storage, callers, targets, name="run"):
    """Real nodes for *callers* and *targets*; each caller has ``x.name()``."""
    for chunk_id, language in [*callers, *targets]:
        path, _, kind, qualified = chunk_id.split(":")
        bare = qualified.split(".")[-1]
        storage.add_node(chunk_id, bare, kind, path, language=language)
    for chunk_id, _ in callers:
        storage.add_call_edge(chunk_id, name, is_method_call=True)


def test_call_by_name_is_no_path_to_a_shared_name(query_engine, graph_storage):
    _calls_by_name(
        graph_storage, [(_MAIN, "python")], [(_A_RUN, "python"), (_B_RUN, "python")]
    )

    assert query_engine.find_path(_MAIN, _A_RUN) is None


def test_bare_call_is_no_path_to_a_method(query_engine, graph_storage):
    _calls_by_name(graph_storage, [], [(_MAIN, "python"), (_A_RUN, "python")])
    graph_storage.add_call_edge(_MAIN, "run", is_method_call=False)

    assert query_engine.find_path(_MAIN, _A_RUN) is None


def test_call_by_name_reaches_the_only_definition(query_engine, graph_storage):
    _calls_by_name(graph_storage, [(_MAIN, "python")], [(_A_RUN, "python")])

    result = query_engine.find_path(_MAIN, _A_RUN)

    assert result["via_symbol_name"] == "run"
    assert result["path"][-1]["node"]["chunk_id"] == _A_RUN


@pytest.mark.parametrize(
    ("caller", "caller_language", "target", "target_language"),
    [
        ("main.c:1-9:function:main", "c", "lib.cpp:1-9:function:run", "cpp"),
        ("main.js:1-9:function:main", "javascript", "lib.ts:1-9:function:run", "tsx"),
    ],
    ids=["c-calls-cpp", "js-calls-tsx"],
)
def test_call_by_name_crosses_one_language_group(
    query_engine, graph_storage, caller, caller_language, target, target_language
):
    _calls_by_name(
        graph_storage, [(caller, caller_language)], [(target, target_language)]
    )

    assert query_engine.find_path(caller, target)["via_symbol_name"] == "run"


def test_namesake_in_another_language_does_not_block(query_engine, graph_storage):
    """A Python call of ``run`` cannot mean the Rust function."""
    rust = "lib.rs:1-9:function:run"
    _calls_by_name(
        graph_storage, [(_MAIN, "python")], [(_A_RUN, "python"), (rust, "rust")]
    )

    assert query_engine.find_path(_MAIN, _A_RUN)["via_symbol_name"] == "run"


def test_call_by_name_does_not_cross_languages(query_engine, graph_storage):
    target = "lib.rs:1-9:function:run"
    _calls_by_name(graph_storage, [(_MAIN, "python")], [(target, "rust")])

    assert query_engine.find_path(_MAIN, target) is None


def test_call_by_name_takes_a_caller_of_the_same_language(query_engine, graph_storage):
    """The shortest path ends on a Python caller; the longer Rust one counts."""
    start = "start.rs:1-9:function:start"
    helper = "main.rs:1-9:function:helper"
    target = "lib.rs:1-9:function:run"
    _calls_by_name(
        graph_storage, [(_MAIN, "python"), (helper, "rust")], [(target, "rust")]
    )
    graph_storage.add_node(start, "start", "function", "start.rs", language="rust")
    graph_storage.add_call_edge(start, _MAIN, is_resolved=True)
    graph_storage.add_call_edge(start, "middle")
    graph_storage.add_call_edge("middle", helper, is_resolved=True)

    result = query_engine.find_path(start, target)

    ids = [step["node"]["chunk_id"] for step in result["path"]]
    assert ids == [start, "middle", helper, target]


# ---------------------------------------------------------------------------
# Ambiguous calls: a call that can mean several functions proves no path
# ---------------------------------------------------------------------------


def _function(storage, name):
    chunk_id = f"lib.rs:1-9:function:{name}"
    storage.add_node(chunk_id, name, "function", "lib.rs", language="rust")
    return chunk_id


def _call(storage, caller, callee, confidence):
    storage.add_call_edge(caller, callee, is_resolved=True, confidence=confidence)


def test_longer_certain_path_wins_over_ambiguous_shortcut(query_engine, graph_storage):
    start, guess, one, two, end = (
        _function(graph_storage, n) for n in ("start", "guess", "one", "two", "end")
    )
    _call(graph_storage, start, guess, "ambiguous")
    _call(graph_storage, guess, end, "exact")
    for caller, callee in ((start, one), (one, two), (two, end)):
        _call(graph_storage, caller, callee, "exact")

    result = query_engine.find_path(start, end)

    assert [p["node"]["name"] for p in result["path"]] == ["start", "one", "two", "end"]
    assert "ambiguous_calls" not in result
    assert "confidence" not in result["path"][0]["edge_to_next"]


@pytest.mark.parametrize("edge_types", [None, ["calls"]], ids=["all", "calls"])
def test_path_that_needs_an_ambiguous_call_says_so(
    query_engine, graph_storage, edge_types
):
    start, guess, end = (_function(graph_storage, n) for n in ("start", "guess", "end"))
    _call(graph_storage, start, guess, "ambiguous")
    _call(graph_storage, guess, end, "exact")

    result = query_engine.find_path(start, end, edge_types=edge_types)

    assert result["ambiguous_calls"] == 1
    assert result["path"][0]["edge_to_next"]["confidence"] == "ambiguous"
    assert "confidence" not in result["path"][1]["edge_to_next"]


def test_certain_path_over_max_hops_leaves_the_ambiguous_one(
    query_engine, graph_storage
):
    start, mid, end = (_function(graph_storage, n) for n in ("start", "mid", "end"))
    _call(graph_storage, start, end, "ambiguous")
    _call(graph_storage, start, mid, "exact")
    _call(graph_storage, mid, end, "exact")

    assert query_engine.find_path(start, end)["path_length"] == 2
    short = query_engine.find_path(start, end, max_hops=1)
    assert (short["path_length"], short["ambiguous_calls"]) == (1, 1)


def test_other_relation_of_an_ambiguously_called_pair_is_shown(
    query_engine, graph_storage
):
    """The pair's certain edge carries the path, so the guessed call is not shown."""
    start, end = (_function(graph_storage, n) for n in ("start", "end"))
    _call(graph_storage, start, end, "ambiguous")
    graph_storage.graph.add_edge(start, end, key="uses_type", type="uses_type", line=3)

    result = query_engine.find_path(start, end)

    assert result["path"][0]["edge_to_next"] == {
        "relationship_type": "uses_type",
        "line": 3,
    }
    assert "ambiguous_calls" not in result


def test_path_that_ends_on_an_unbound_name_is_ambiguous(query_engine, graph_storage):
    """The call has no confidence tag, only ``is_resolved=False``.
    ``find_connections`` calls it ambiguous, so the path does too."""
    start, end = (_function(graph_storage, n) for n in ("start", "end"))
    graph_storage.add_call_edge(start, "end", is_resolved=False)

    result = query_engine.find_path(start, end)

    assert result["via_symbol_name"] == "end"
    assert result["ambiguous_calls"] == 1
    assert result["path"][0]["edge_to_next"]["confidence"] == "ambiguous"


def test_guess_that_a_resolver_confirmed_is_certain(query_engine, graph_storage):
    """Guards: right before too, when no path was marked."""
    start, end = (_function(graph_storage, n) for n in ("start", "end"))
    _call(graph_storage, start, end, "ambiguous")
    graph_storage.upgrade_call_edge(start, end, resolver_confidence=0.9)

    result = query_engine.find_path(start, end)

    assert "ambiguous_calls" not in result


@pytest.mark.parametrize("name", ["grab", "next"], ids=["plain", "python-builtin"])
def test_guess_is_not_hidden_by_the_bare_name_of_the_same_call(
    query_engine, graph_storage, name
):
    """`x.next()` leaves a guess and an unbound name. Neither is certain, also
    when Python has a function of that name."""
    above, direct, method = (
        _function(graph_storage, n) for n in ("above", "direct", name)
    )
    _call(graph_storage, above, direct, "exact")
    _call(graph_storage, direct, method, "ambiguous")
    graph_storage.add_call_edge(direct, name, is_resolved=False)

    assert query_engine.find_path(above, method)["ambiguous_calls"] == 1
    entries = query_engine.get_relationships(method, "inbound", ["calls"], max_depth=2)
    assert [e.uncertain for e in entries] == [True, True]


def test_certain_edge_of_a_pair_is_not_counted_as_a_guess(query_engine, graph_storage):
    """The pair has a guess and a certain edge; the next pair has only a guess."""
    start, mid, end = (_function(graph_storage, n) for n in ("start", "mid", "end"))
    _call(graph_storage, start, mid, "ambiguous")
    graph_storage.graph.add_edge(start, mid, key="uses_type", type="uses_type", line=3)
    _call(graph_storage, mid, end, "ambiguous")

    result = query_engine.find_path(start, end)

    assert result["ambiguous_calls"] == 1
    assert result["path"][0]["edge_to_next"]["relationship_type"] == "uses_type"
