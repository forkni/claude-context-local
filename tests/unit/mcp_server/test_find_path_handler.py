"""Unit tests for handle_find_path handler.

Self-contained: does not rely on autouse fixtures from test_tool_handlers.py.
"""

from unittest.mock import Mock, patch

import pytest

from mcp_server.tools.search_handlers import handle_find_path


@pytest.fixture
def dec_state():
    """Mock state with current_project set — satisfies @require_indexed_project."""
    state = Mock()
    state.current_project = "/test/project"
    return state


@pytest.fixture
def passthrough_metadata():
    """MetadataStore mock whose normalize_chunk_id is a no-op pass-through."""
    ms = Mock()
    ms.normalize_chunk_id.side_effect = lambda x: x
    return ms


@pytest.mark.asyncio
async def test_missing_source_returns_error(dec_state):
    """Returns error dict when neither source nor source_chunk_id is supplied."""
    with patch("mcp_server.tools.decorators.get_state", return_value=dec_state):
        result = await handle_find_path(
            {"target_chunk_id": "file.py:20-30:function:target_fn"}
        )

    assert result.get("error") == "Missing source"


@pytest.mark.asyncio
async def test_missing_target_returns_error(dec_state, passthrough_metadata):
    """Returns error dict when neither target nor target_chunk_id is supplied."""
    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.MetadataStore", passthrough_metadata),
        patch("mcp_server.tools.search_handlers.get_searcher"),
    ):
        result = await handle_find_path(
            {"source_chunk_id": "file.py:1-10:function:source_fn"}
        )

    assert result.get("error") == "Missing target"


@pytest.mark.asyncio
async def test_graph_not_available_returns_error(dec_state, passthrough_metadata):
    """Returns error when graph_storage is absent from the searcher."""
    mock_searcher = Mock()
    mock_searcher.graph_storage = None  # falsy → triggers the guard

    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.MetadataStore", passthrough_metadata),
        patch(
            "mcp_server.tools.search_handlers.get_searcher", return_value=mock_searcher
        ),
    ):
        result = await handle_find_path(
            {
                "source_chunk_id": "file.py:1-10:function:source_fn",
                "target_chunk_id": "file.py:20-30:function:target_fn",
            }
        )

    assert result.get("error") == "Graph not available"


@pytest.mark.asyncio
@pytest.mark.parametrize("guesses", [0, 1], ids=["certain", "ambiguous"])
async def test_path_found_attaches_endpoints_and_system_message(
    dec_state, passthrough_metadata, guesses
):
    """When find_path returns a result, handler attaches source/target and system_message."""
    source_node = {"name": "source_fn", "file": "file.py"}
    target_node = {"name": "target_fn", "file": "file.py"}
    path_result = {
        "path_found": True,
        "path_length": 2,
        "path": [{"node": source_node}, {"node": target_node}],
        "edge_types_traversed": ["calls"],
        **({"ambiguous_calls": guesses} if guesses else {}),
    }

    mock_gs = Mock()
    mock_gs.get_node_data.return_value = None
    # Both supplied chunk_ids are already graph members — skip H5 recovery.
    mock_gs.graph.__contains__ = Mock(return_value=True)
    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs

    mock_engine = Mock()
    mock_engine.find_path.return_value = path_result

    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.MetadataStore", passthrough_metadata),
        patch(
            "mcp_server.tools.search_handlers.get_searcher", return_value=mock_searcher
        ),
        patch("graph.graph_queries.GraphQueryEngine", return_value=mock_engine),
    ):
        result = await handle_find_path(
            {
                "source_chunk_id": "file.py:1-10:function:source_fn",
                "target_chunk_id": "file.py:20-30:function:target_fn",
            }
        )

    assert result["path_found"] is True
    assert result["source"] == source_node
    assert result["target"] == target_node
    assert "Found path of length 2" in result["system_message"]
    assert "calls" in result["system_message"]
    assert ("within max_hops" in result["system_message"]) == bool(guesses)


@pytest.mark.asyncio
async def test_no_path_returns_path_found_false_and_hint(
    dec_state, passthrough_metadata
):
    """When find_path returns None for two endpoints that DO exist in the
    graph, handler returns path_found=False with a hint message and
    exists_in_graph=True for both -- a genuine "not connected" answer.

    Post-H5-fix, a chunk_id that is *not* a graph member never reaches this
    branch: it is either recovered via derive_symbol_hint() beforehand or
    the handler returns a structured error, so exists_in_graph is always
    True by the time find_path has actually run. See
    test_handle_find_path_unresolvable_chunk_id_returns_structured_error in
    test_tool_handlers.py for the "doesn't exist" case this replaces.
    """
    source_id = "file.py:1-10:function:source_fn"
    target_id = "file.py:20-30:function:target_fn"

    mock_gs = Mock()
    mock_gs.get_node_data.return_value = None
    mock_gs.graph.__contains__ = Mock(
        side_effect=lambda cid: cid in {source_id, target_id}
    )
    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs

    mock_engine = Mock()
    mock_engine.find_path.return_value = None  # no path found

    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.MetadataStore", passthrough_metadata),
        patch(
            "mcp_server.tools.search_handlers.get_searcher", return_value=mock_searcher
        ),
        patch("graph.graph_queries.GraphQueryEngine", return_value=mock_engine),
    ):
        result = await handle_find_path(
            {
                "source_chunk_id": source_id,
                "target_chunk_id": target_id,
            }
        )

    assert result["path_found"] is False
    assert "No path found" in result["system_message"]
    assert result["source"]["exists_in_graph"] is True
    assert result["target"]["exists_in_graph"] is True


@pytest.mark.asyncio
async def test_source_symbol_unresolved_returns_error(dec_state, passthrough_metadata):
    """Unresolvable source symbol returns a responses.error() envelope with
    path_found=False preserved (P3-B: was a hand-rolled dict)."""
    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = []

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs
    mock_searcher.search.return_value = []  # all resolution tiers miss

    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.MetadataStore", passthrough_metadata),
        patch(
            "mcp_server.tools.search_handlers.get_searcher", return_value=mock_searcher
        ),
    ):
        result = await handle_find_path(
            {
                "source": "nonexistent",
                "target_chunk_id": "file.py:20-30:function:target_fn",
            }
        )

    assert result == {
        "error": "Could not resolve source symbol: nonexistent",
        "path_found": False,
    }


@pytest.mark.asyncio
async def test_target_symbol_unresolved_returns_error(dec_state, passthrough_metadata):
    """Unresolvable target symbol returns a responses.error() envelope with
    path_found=False preserved (P3-B: was a hand-rolled dict)."""
    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = []
    # source_chunk_id is already a graph member — skip H5 recovery so the
    # target-symbol failure below is what's under test.
    mock_gs.graph.__contains__ = Mock(return_value=True)

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs
    mock_searcher.search.return_value = []  # all resolution tiers miss

    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.MetadataStore", passthrough_metadata),
        patch(
            "mcp_server.tools.search_handlers.get_searcher", return_value=mock_searcher
        ),
    ):
        result = await handle_find_path(
            {
                "source_chunk_id": "file.py:1-10:function:source_fn",
                "target": "nonexistent",
            }
        )

    assert result == {
        "error": "Could not resolve target symbol: nonexistent",
        "path_found": False,
    }


@pytest.mark.asyncio
async def test_symbol_resolution_via_semantic_search(dec_state):
    """handler resolves bare symbol names through semantic search as last resort."""
    source_result = Mock()
    source_result.metadata = {"name": "source_fn"}
    source_result.chunk_id = "file.py:1-10:function:source_fn"

    target_result = Mock()
    target_result.metadata = {"name": "target_fn"}
    target_result.chunk_id = "file.py:20-30:function:target_fn"

    mock_gs = Mock()
    # Graph name lookup returns nothing → forces semantic search fallback
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = []
    mock_gs.get_node_data.return_value = None
    mock_gs.graph.__contains__ = Mock(return_value=False)

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs
    # Return different results for source vs target resolution calls
    mock_searcher.search.side_effect = [[source_result], [target_result]]

    mock_engine = Mock()
    mock_engine.find_path.return_value = None

    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch(
            "mcp_server.tools.search_handlers.get_searcher", return_value=mock_searcher
        ),
        patch("graph.graph_queries.GraphQueryEngine", return_value=mock_engine),
    ):
        result = await handle_find_path({"source": "source_fn", "target": "target_fn"})

    assert result["source_resolved"]["resolution_method"] == "semantic_search"
    assert result["target_resolved"]["resolution_method"] == "semantic_search"
    assert result["source_resolved"]["chunk_id"] == "file.py:1-10:function:source_fn"


# ---------------------------------------------------------------------------
# Direct unit tests for _resolve_symbol_to_chunk_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_tier1_graph_name_exact():
    """Tier-1: get_nodes_by_name hit returns first match with graph_lookup method."""
    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = ["file.py:1-10:function:my_func"]
    mock_gs.graph.nodes.return_value = []
    mock_gs.graph.nodes.get.return_value = {}  # not a placeholder

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs

    chunk_id, info = await _resolve_symbol_to_chunk_id("my_func", mock_searcher)

    assert chunk_id == "file.py:1-10:function:my_func"
    assert info["resolution_method"] == "graph_lookup"


@pytest.mark.asyncio
async def test_resolve_tier1_suffix_colon():
    """Tier-1: suffix scan matches ':name' pattern when name index returns nothing."""
    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = [
        "file.py:1-10:function:other",
        "file.py:11-20:function:my_func",  # ends with ":my_func"
    ]

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs

    chunk_id, info = await _resolve_symbol_to_chunk_id("my_func", mock_searcher)

    assert chunk_id == "file.py:11-20:function:my_func"
    assert info["resolution_method"] == "graph_lookup"


@pytest.mark.asyncio
async def test_resolve_tier1_suffix_dot():
    """Tier-1: suffix scan matches '.name' pattern for class-qualified chunk_ids.

    Regression guard: the old inline code only checked ':{name}', missing
    class-qualified IDs like 'ClassName.method_name'.
    """
    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = [
        "other_node",
        "MyClass.my_method",  # ends with ".my_method"
    ]

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs

    chunk_id, info = await _resolve_symbol_to_chunk_id("my_method", mock_searcher)

    assert chunk_id == "MyClass.my_method"
    assert info["resolution_method"] == "graph_lookup"


@pytest.mark.asyncio
async def test_resolve_tier2_finds_a_name_below_the_first_hits():
    """find_path looks as deep as find_connections, so both find the symbol."""
    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    ids = [f"file.py:{i}-{i}:function:other{i}" for i in range(1, 21)]
    ids.append("file.py:90-99:function:my_func")
    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = []
    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs
    mock_searcher.search.side_effect = lambda _q, k: [Mock(chunk_id=c) for c in ids[:k]]

    chunk_id, _ = await _resolve_symbol_to_chunk_id("my_func", mock_searcher)

    assert chunk_id == ids[-1]


@pytest.mark.asyncio
async def test_resolve_tier2_semantic_name_match_preferred():
    """Tier-2: semantic result whose name matches the symbol is preferred over first."""
    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    first_result = Mock()
    first_result.metadata = {"name": "other"}
    first_result.chunk_id = "file.py:1-5:function:other"

    exact_match = Mock()
    exact_match.metadata = {"name": "my_func"}
    exact_match.chunk_id = "file.py:10-20:function:my_func"

    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = []

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs
    mock_searcher.search.return_value = [first_result, exact_match]

    chunk_id, info = await _resolve_symbol_to_chunk_id("my_func", mock_searcher)

    assert chunk_id == "file.py:10-20:function:my_func"
    assert info["resolution_method"] == "semantic_search"


@pytest.mark.asyncio
async def test_resolve_not_found_returns_none_none():
    """All tiers exhausted → returns (None, None)."""
    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = []

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs
    mock_searcher.search.return_value = []

    chunk_id, info = await _resolve_symbol_to_chunk_id("nonexistent", mock_searcher)

    assert chunk_id is None
    assert info is None


@pytest.mark.asyncio
async def test_resolve_tier1_prefers_real_language_over_td_operator():
    """ADR-0062 fence: a TD operator sharing the name stays reachable but a
    Python definition wins when both exist."""
    from unittest.mock import MagicMock

    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    td = "Graph/net.tdgraph.json:10-20:operator:view"
    py = "views.py:1-5:function:view"
    langs = {td: "td_network", py: "python"}

    mock_gs = MagicMock()
    mock_gs.get_nodes_by_name.return_value = [td, py]
    mock_gs.get_node_language.side_effect = lambda cid: langs.get(cid, "")

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs

    chunk_id, info = await _resolve_symbol_to_chunk_id("view", mock_searcher)
    assert chunk_id == py
    assert info["resolution_method"] == "graph_lookup"

    mock_gs.get_nodes_by_name.return_value = [td]
    chunk_id, _ = await _resolve_symbol_to_chunk_id("view", mock_searcher)
    assert chunk_id == td


@pytest.mark.asyncio
async def test_resolve_tier1_path_hint_drive_letter_safe():
    """Tier-1: same-file preference matches a Windows absolute path_hint.

    Regression guard: ``chunk_id.split(":")[0]`` truncates
    ``"F:/proj/a.py:30-45:function:my_func"`` to ``"F"`` at the drive-letter
    colon, so the same-file candidate would lose to the cross-file one
    without the drive-letter-safe ``_chunk_id_path_for_hint`` helper.
    """
    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    other_file = "F:/proj/b.py:1-10:function:my_func"
    same_file = "F:/proj/a.py:30-45:function:my_func"

    mock_gs = Mock()
    # Same-file match is NOT first in raw graph-index order.
    mock_gs.get_nodes_by_name.return_value = [other_file, same_file]
    mock_gs.graph.nodes.return_value = []
    mock_gs.graph.nodes.get.return_value = {}  # not a placeholder

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs

    chunk_id, info = await _resolve_symbol_to_chunk_id(
        "my_func", mock_searcher, path_hint="F:/proj/a.py"
    )

    assert chunk_id == same_file
    assert info["resolution_method"] == "graph_lookup"


@pytest.mark.asyncio
async def test_resolve_tier2_path_hint_drive_letter_safe():
    """Tier-2: same-file preference matches a Windows absolute path_hint
    even when the cross-file result ranks higher in raw search order."""
    from mcp_server.tools.search_handlers import _resolve_symbol_to_chunk_id

    other_file_result = Mock()
    other_file_result.metadata = {"name": "my_func"}
    other_file_result.chunk_id = "F:/proj/b.py:1-10:function:my_func"

    same_file_result = Mock()
    same_file_result.metadata = {"name": "my_func"}
    same_file_result.chunk_id = "F:/proj/a.py:30-45:function:my_func"

    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = []

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs
    # Semantic search ranks the cross-file match first — would win without
    # a drive-letter-safe path_hint comparison.
    mock_searcher.search.return_value = [other_file_result, same_file_result]

    chunk_id, info = await _resolve_symbol_to_chunk_id(
        "my_func", mock_searcher, path_hint="F:/proj/a.py"
    )

    assert chunk_id == "F:/proj/a.py:30-45:function:my_func"
    assert info["resolution_method"] == "semantic_search"


@pytest.mark.asyncio
async def test_unmatched_source_name_returns_candidates_not_a_path(
    dec_state, passthrough_metadata
):
    """A source name that matches nothing is not replaced by the nearest hit."""
    near = "file.py:1-10:function:analyze_impact"
    hit = Mock()
    hit.chunk_id = near
    hit.metadata = {"name": "analyze_impact"}

    mock_gs = Mock()
    mock_gs.get_nodes_by_name.return_value = []
    mock_gs.graph.nodes.return_value = []
    mock_gs.graph.__contains__ = Mock(return_value=True)

    mock_searcher = Mock()
    mock_searcher.graph_storage = mock_gs
    mock_searcher.search.return_value = [hit]

    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.MetadataStore", passthrough_metadata),
        patch(
            "mcp_server.tools.search_handlers.get_searcher", return_value=mock_searcher
        ),
    ):
        result = await handle_find_path(
            {
                "source": "analyze_everything",
                "target_chunk_id": "file.py:20-30:function:target_fn",
            }
        )

    assert result == {
        "error": "Could not resolve source symbol: analyze_everything",
        "path_found": False,
        "candidates": [near],
    }


# ---------------------------------------------------------------------------
# Placeholder nodes (unresolved call targets) over a real graph
# ---------------------------------------------------------------------------

_CALLER = "a.py:1-9:function:run"
_REAL = "b.py:1-9:method:Timer.start"


async def _find_path_to(target, dec_state, tmp_path, *, linked):
    """find_path from _CALLER to *target*. The call is stored under the bare
    name; with *linked* there is also an edge to the real chunk."""
    from graph.graph_storage import CodeGraphStorage

    storage = CodeGraphStorage("t", storage_dir=tmp_path)
    storage.add_node(_CALLER, "run", "function", "a.py", "python")
    storage.add_call_edge(_CALLER, target, is_method_call=True)
    storage.add_node(_REAL, "start", "method", "b.py", "python")
    if linked:
        storage.add_call_edge(_CALLER, _REAL, is_resolved=True)
    # The server reads a saved graph, and load() indexes placeholders by name.
    storage.save()
    storage.load()

    searcher = Mock()
    searcher.graph_storage = storage
    searcher.search.return_value = []
    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.get_searcher", return_value=searcher),
    ):
        return await handle_find_path({"source": "run", "target": target})


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["start", "Timer.start"], ids=["bare", "qualified"])
async def test_path_ends_on_the_real_symbol(dec_state, tmp_path, target):
    result = await _find_path_to(target, dec_state, tmp_path, linked=True)

    assert result["path_found"] is True
    assert result["target_resolved"]["chunk_id"] == _REAL
    assert "unresolved" not in result["target_resolved"]


@pytest.mark.asyncio
async def test_path_to_a_placeholder_is_kept_and_marked(dec_state, tmp_path):
    """No edge reaches the real chunk: the path to the bare name still counts."""
    result = await _find_path_to("start", dec_state, tmp_path, linked=False)

    assert result["path_found"] is True
    assert result["via_symbol_name"] == "start"
    assert result["target_resolved"]["chunk_id"] == _REAL
    assert result["target_resolved"]["unresolved"] is True


@pytest.mark.asyncio
async def test_no_path_names_the_real_symbol(dec_state, tmp_path):
    """Neither node is reachable from Timer.start, so the reply is about run."""
    from graph.graph_storage import CodeGraphStorage

    storage = CodeGraphStorage("t", storage_dir=tmp_path)
    storage.add_node(_CALLER, "run", "function", "a.py", "python")
    storage.add_node(_REAL, "start", "method", "b.py", "python")
    storage.add_call_edge(_CALLER, "run")
    storage.save()
    storage.load()
    searcher = Mock()
    searcher.graph_storage = storage
    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.get_searcher", return_value=searcher),
    ):
        result = await handle_find_path({"source": "Timer.start", "target": "run"})

    assert result["path_found"] is False
    assert result["target"]["chunk_id"] == _CALLER
    assert "unresolved" not in result["target_resolved"]


# ---------------------------------------------------------------------------
# Shared names: find_path never picks one of several symbols
# ---------------------------------------------------------------------------

_HELPER_A = "a.py:1-9:function:helper"
_HELPER_B = "b.py:1-9:function:helper"


async def _ask(dec_state, tmp_path, arguments, chunks, *, hits=(), previews=None):
    """find_path over a real graph of *chunks* (chunk_id, name). _CALLER calls
    _HELPER_B, through the chunk_id and through the bare name."""
    from graph.graph_storage import CodeGraphStorage

    storage = CodeGraphStorage("t", storage_dir=tmp_path)
    storage.add_node(_CALLER, "run", "function", "a.py", "python")
    for chunk_id, name in chunks:
        path, _, kind = chunk_id.split(":")[:3]
        storage.add_node(chunk_id, name, kind, path, "python")
    if any(chunk_id == _HELPER_B for chunk_id, _ in chunks):
        storage.add_call_edge(_CALLER, _HELPER_B, is_resolved=True)
        storage.add_call_edge(_CALLER, "helper")
    storage.save()
    storage.load()

    def _result(chunk_id):
        text = (previews or {}).get(chunk_id, "def f():\n    pass")
        return Mock(chunk_id=chunk_id, metadata={"content_preview": text})

    # The caller and the search hits have chunks too: without one, no answer.
    with_chunk = [_CALLER, *[chunk_id for chunk_id, _ in chunks], *hits]
    known = {chunk_id: _result(chunk_id) for chunk_id in with_chunk}
    searcher = Mock()
    searcher.graph_storage = storage
    searcher.get_by_chunk_id.side_effect = lambda cid, **kwargs: known.get(cid)
    searcher.search.return_value = [_result(chunk_id) for chunk_id in hits]
    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.get_searcher", return_value=searcher),
    ):
        return await handle_find_path(arguments)


_TWO_HELPERS = [(_HELPER_A, "helper"), (_HELPER_B, "helper")]


@pytest.mark.asyncio
async def test_shared_target_name_returns_candidates_not_a_path(dec_state, tmp_path):
    result = await _ask(
        dec_state, tmp_path, {"source": "run", "target": "helper"}, _TWO_HELPERS
    )

    assert result["path_found"] is False
    assert result["endpoint"] == "target"
    assert result["match_count"] == 2
    assert result["candidates"] == [_HELPER_A, _HELPER_B]
    assert "target_chunk_id" in result["message"]
    assert "path" not in result


@pytest.mark.asyncio
async def test_target_chunk_id_gives_the_path(dec_state, tmp_path):
    result = await _ask(
        dec_state,
        tmp_path,
        {"source": "run", "target_chunk_id": _HELPER_B},
        _TWO_HELPERS,
    )

    assert result["path_found"] is True
    assert result["path_length"] == 1
    assert result["target"]["chunk_id"] == _HELPER_B


@pytest.mark.asyncio
async def test_shared_source_name_is_reported_first(dec_state, tmp_path):
    result = await _ask(
        dec_state, tmp_path, {"source": "helper", "target": "helper"}, _TWO_HELPERS
    )

    assert result["endpoint"] == "source"
    assert "source_chunk_id" in result["message"]


@pytest.mark.asyncio
async def test_name_shared_between_the_index_and_the_scan(dec_state, tmp_path):
    """The name index has ``helper``; only the id of the method ends in it."""
    method = "x.py:1-9:method:A.helper"

    result = await _ask(
        dec_state,
        tmp_path,
        {"source": "run", "target": "helper"},
        [(_HELPER_A, "helper"), (method, "A.helper")],
    )

    assert result["candidates"] == [_HELPER_A, method]


@pytest.mark.asyncio
async def test_old_chunk_id_keeps_its_own_file(dec_state, tmp_path):
    result = await _ask(
        dec_state,
        tmp_path,
        {"source": "run", "target_chunk_id": "b.py:50-60:function:helper"},
        _TWO_HELPERS,
    )

    assert result["target_resolved"]["chunk_id"] == _HELPER_B


@pytest.mark.asyncio
async def test_short_chunk_id_with_two_methods_in_its_file(dec_state, tmp_path):
    methods = ["c.py:1-9:method:A.go", "c.py:11-19:method:B.go"]

    result = await _ask(
        dec_state,
        tmp_path,
        {"source": "run", "target_chunk_id": "c.py:go"},
        [(cid, "go") for cid in methods],
    )

    assert result["endpoint"] == "target"
    assert result["candidates"] == methods


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "answer", "previews"),
    [
        (
            [
                ("w.rs:11-40:impl:helper", "helper"),
                ("w.rs:1-9:struct:helper", "helper"),
            ],
            "w.rs:1-9:struct:helper",
            None,
        ),
        (
            [
                ("s.py:1-9:split_block:helper", "helper"),
                ("s.py:10-19:split_block:helper", "helper"),
            ],
            "s.py:1-9:split_block:helper",
            None,
        ),
        (
            [
                ("w.h:3-3:function:n.helper", "helper"),
                ("w.cpp:3-6:function:n.helper", "helper"),
            ],
            "w.cpp:3-6:function:n.helper",
            {"w.h:3-3:function:n.helper": "void helper(int slot);"},
        ),
    ],
    ids=["struct-and-impl", "split-function", "header-and-source"],
)
async def test_one_symbol_in_several_chunks_is_answered(
    dec_state, tmp_path, chunks, answer, previews
):
    result = await _ask(
        dec_state,
        tmp_path,
        {"source": "run", "target": "helper"},
        chunks,
        previews=previews,
    )

    assert "candidates" not in result
    assert result["target_resolved"]["chunk_id"] == answer


@pytest.mark.asyncio
async def test_name_shared_only_in_search_hits(dec_state, tmp_path):
    hits = ["x.sh:1-9:function:deploy", "y.sh:1-9:function:deploy"]

    result = await _ask(
        dec_state, tmp_path, {"source": "run", "target": "deploy"}, [], hits=hits
    )

    assert result["endpoint"] == "target"
    assert result["candidates"] == hits


@pytest.mark.asyncio
async def test_target_chunk_id_without_an_edge_gives_no_path(dec_state, tmp_path):
    """run calls b.py helper and a bare helper: neither is a call of a.py helper."""
    result = await _ask(
        dec_state,
        tmp_path,
        {"source": "run", "target_chunk_id": _HELPER_A},
        _TWO_HELPERS,
    )

    assert result["path_found"] is False


@pytest.mark.asyncio
async def test_path_by_name_to_a_chunk_id_is_marked(dec_state, tmp_path):
    from graph.graph_storage import CodeGraphStorage

    storage = CodeGraphStorage("t", storage_dir=tmp_path)
    storage.add_node(_CALLER, "run", "function", "a.py", "python")
    storage.add_node(_REAL, "start", "method", "b.py", "python")
    storage.add_call_edge(_CALLER, "start", is_method_call=True)
    searcher = Mock()
    searcher.graph_storage = storage
    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.get_searcher", return_value=searcher),
    ):
        result = await handle_find_path({"source": "run", "target_chunk_id": _REAL})

    assert result["path_found"] is True
    assert result["target_resolved"] == {
        "chunk_id": _REAL,
        "resolution_method": "chunk_id",
        "unresolved": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        ["s.py:1-9:split_block:helper", "s.py:10-19:split_block:helper"],
        ["w.rs:1-9:struct:helper", "w.rs:11-40:impl:helper"],
        ["a.py:1-9:class:helper", "a.py:3-5:method:helper.helper"],
        ["w.cpp:3-6:function:n.helper", "w.h:3-3:function:n.helper"],
    ],
    ids=["split-function", "struct-and-impl", "class-and-constructor", "prototype"],
)
async def test_call_by_name_reaches_a_symbol_in_several_chunks(
    dec_state, tmp_path, chunks
):
    """run calls the bare name only: the chunks are still one symbol."""
    from graph.graph_storage import CodeGraphStorage

    storage = CodeGraphStorage("t", storage_dir=tmp_path)
    storage.add_node(_CALLER, "run", "function", "a.py", "python")
    for chunk_id in chunks:
        path, _, kind = chunk_id.split(":")[:3]
        storage.add_node(chunk_id, "helper", kind, path, "python")
    storage.add_call_edge(_CALLER, "helper")
    searcher = Mock()
    searcher.graph_storage = storage
    searcher.get_by_chunk_id.side_effect = lambda cid, **kwargs: Mock(
        chunk_id=cid,
        metadata={
            "content_preview": "void helper();" if ".h:" in cid else "def f(): pass"
        },
    )
    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.get_searcher", return_value=searcher),
    ):
        result = await handle_find_path({"source": "run", "target_chunk_id": chunks[0]})

    assert result["path_found"] is True


@pytest.mark.asyncio
async def test_node_without_a_chunk_is_no_answer(dec_state, tmp_path):
    gone = "p.py:30-35:decorated_definition:T.x"
    getter = "p.py:10-12:decorated_definition:T.x"
    from graph.graph_storage import CodeGraphStorage

    storage = CodeGraphStorage("t", storage_dir=tmp_path)
    storage.add_node(_CALLER, "run", "function", "a.py", "python")
    for chunk_id in (getter, gone):
        storage.add_node(chunk_id, "x", "decorated_definition", "p.py", "python")
    searcher = Mock()
    searcher.graph_storage = storage
    searcher.get_by_chunk_id.side_effect = lambda cid, **kwargs: (
        Mock(chunk_id=cid, metadata={}) if cid in (_CALLER, getter) else None
    )
    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.get_searcher", return_value=searcher),
    ):
        result = await handle_find_path(
            {
                "source": "run",
                "target_chunk_id": "p.py:40-45:decorated_definition:T.x",
            }
        )

    assert result["target_resolved"]["chunk_id"] == getter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [{"target": "x"}, {"target_chunk_id": "p.py:30-35:function:x"}],
    ids=["by-name", "by-chunk-id"],
)
async def test_only_node_without_a_chunk_is_unresolved(dec_state, tmp_path, arguments):
    from graph.graph_storage import CodeGraphStorage

    storage = CodeGraphStorage("t", storage_dir=tmp_path)
    storage.add_node(_CALLER, "run", "function", "a.py", "python")
    storage.add_node("p.py:30-35:function:x", "x", "function", "p.py", "python")
    searcher = Mock()
    searcher.graph_storage = storage
    searcher.get_by_chunk_id.side_effect = lambda cid, **kwargs: (
        Mock(chunk_id=cid, metadata={}) if cid == _CALLER else None
    )
    searcher.search.return_value = []
    with (
        patch("mcp_server.tools.decorators.get_state", return_value=dec_state),
        patch("mcp_server.tools.search_handlers.get_searcher", return_value=searcher),
    ):
        result = await handle_find_path({"source": "run", **arguments})

    assert "error" in result


@pytest.mark.asyncio
async def test_old_setter_chunk_id_gives_the_setter(dec_state, tmp_path):
    getter = "p.py:10-12:decorated_definition:T.x"
    setter = "p.py:14-19:decorated_definition:T.x"

    result = await _ask(
        dec_state,
        tmp_path,
        {"source": "run", "target_chunk_id": "p.py:19-24:decorated_definition:T.x"},
        [(getter, "x"), (setter, "x")],
    )

    assert result["target_resolved"]["chunk_id"] == setter
