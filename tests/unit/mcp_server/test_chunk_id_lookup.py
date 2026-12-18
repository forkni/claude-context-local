"""SearchOrchestrator._handle_chunk_id_lookup: the O(1) ``search_code(chunk_id=...)`` path.

The searcher is a small stand-in with the one method the lookup calls
(``get_by_chunk_id``); result formatting and the response envelope are real.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from mcp_server.tools import result_view, search_orchestrator
from mcp_server.tools.search_orchestrator import SearchOrchestrator
from search.reranker import SearchResult


CHUNK_ID = "a.py:1-2:function:foo"


def _result(chunk_id: str = CHUNK_ID) -> SearchResult:
    return SearchResult(
        chunk_id=chunk_id,
        score=1.0,
        metadata={"relative_path": "a.py", "start_line": 1, "end_line": 2},
        source="direct",
    )


def _searcher(result=None, *, graph_storage=None, raises: Exception | None = None):
    def get_by_chunk_id(chunk_id: str):
        if raises is not None:
            raise raises
        # Keyed on the id, so a lookup that asks for the wrong chunk finds nothing.
        if result is not None and chunk_id == result.chunk_id:
            return result
        return None

    return SimpleNamespace(
        get_by_chunk_id=get_by_chunk_id,
        index_manager=SimpleNamespace(graph_storage=graph_storage),
    )


@pytest.fixture
def use_searcher(monkeypatch):
    def install(searcher) -> None:
        monkeypatch.setattr(search_orchestrator, "get_searcher", lambda: searcher)

    return install


class TestFound:
    def test_returns_the_chunk_as_the_single_result(self, use_searcher):
        use_searcher(_searcher(_result()))

        response = SearchOrchestrator._handle_chunk_id_lookup(CHUNK_ID)

        assert response["chunk_id"] == CHUNK_ID
        assert response["query"] is None
        assert response["routing"] is None
        assert [r["chunk_id"] for r in response["results"]] == [CHUNK_ID]
        assert "error" not in response

    def test_carries_the_guidance_message(self, use_searcher):
        use_searcher(_searcher(_result()))

        response = SearchOrchestrator._handle_chunk_id_lookup(CHUNK_ID)

        assert response["system_message"]

    def test_attaches_graph_data_when_the_index_has_a_graph(
        self, use_searcher, monkeypatch
    ):
        searcher = _searcher(_result(), graph_storage=object())
        use_searcher(searcher)
        callers = {"callers": ["x.py:1-2:function:x"]}

        def graph_for(index_manager, chunk_id):
            # Only the searcher's own index and the requested chunk have data.
            if index_manager is searcher.index_manager and chunk_id == CHUNK_ID:
                return callers
            return {}

        monkeypatch.setattr(result_view, "_get_graph_data_for_chunk", graph_for)

        response = SearchOrchestrator._handle_chunk_id_lookup(CHUNK_ID)

        assert response["results"][0]["graph"] == callers

    def test_leaves_graph_out_when_the_chunk_has_no_graph_data(
        self, use_searcher, monkeypatch
    ):
        use_searcher(_searcher(_result(), graph_storage=object()))
        monkeypatch.setattr(
            result_view, "_get_graph_data_for_chunk", lambda index_manager, cid: {}
        )

        response = SearchOrchestrator._handle_chunk_id_lookup(CHUNK_ID)

        assert "graph" not in response["results"][0]

    def test_never_asks_for_graph_data_without_a_graph(self, use_searcher, monkeypatch):
        use_searcher(_searcher(_result(), graph_storage=None))

        def must_not_run(index_manager, chunk_id):
            raise AssertionError("graph data requested without graph storage")

        monkeypatch.setattr(result_view, "_get_graph_data_for_chunk", must_not_run)

        response = SearchOrchestrator._handle_chunk_id_lookup(CHUNK_ID)

        assert "graph" not in response["results"][0]


class TestNotFoundAndFailure:
    def test_unknown_chunk_id_is_an_error_naming_it(self, use_searcher):
        use_searcher(_searcher(None))

        response = SearchOrchestrator._handle_chunk_id_lookup("nope.py:1-2:function:z")

        assert response["error"] == "Chunk not found"
        assert response["chunk_id"] == "nope.py:1-2:function:z"
        assert "nope.py:1-2:function:z" in response["message"]
        assert "results" not in response

    def test_a_failing_searcher_becomes_an_error_envelope(self, use_searcher):
        use_searcher(_searcher(raises=RuntimeError("index offline")))

        response = SearchOrchestrator._handle_chunk_id_lookup(CHUNK_ID)

        assert response["error"] == "index offline"
        assert response["chunk_id"] == CHUNK_ID
        assert "results" not in response
