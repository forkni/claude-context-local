"""The audit compares the answers of connection questions with the call graph."""

import networkx as nx
import pytest

from scripts.benchmark.audit_golden_dataset import (
    connection_question,
    graph_answers,
    label_differences,
)


@pytest.fixture
def graph() -> nx.MultiDiGraph:
    g = nx.MultiDiGraph()
    g.add_nodes_from(
        [
            "a.py:1-5:function:caller",
            "a.py:7-9:function:maybe",
            "b.py:1-90:split_block:Store.load",
            "b.py:91-200:split_block:Store.load",
            "c.py:1-3:function:helper",
            "c.py:5-9:class:Reader",
        ]
    )
    load = "b.py:1-90:split_block:Store.load"
    g.add_edge("a.py:1-5:function:caller", load, type="calls", confidence="exact")
    g.add_edge("a.py:7-9:function:maybe", load, type="calls", confidence="ambiguous")
    g.add_edge("c.py:1-3:function:helper", load, type="calls", resolver_source="pyan")
    g.add_edge(load, "c.py:1-3:function:helper", type="calls", confidence="exact")
    g.add_edge(load, "helper", type="calls")
    g.add_edge(load, "Reader", type="instantiates", confidence=0.8)
    g.add_edge("c.py:5-9:class:Reader", "Base", type="inherits", confidence=1.0)
    g.add_edge("d.py:1-3:class:Fast", "Reader", type="inherits", confidence=1.0)
    return g


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("what calls MerkleDAG.build", ("callers", "MerkleDAG.build")),
        ("what code calls normalize_path in utils", ("callers", "normalize_path")),
        ("what functions call CodeEmbedder.embed", ("callers", "CodeEmbedder.embed")),
        ("what does Store.load call internally", ("callees", "Store.load")),
        ("what classes inherit from Base", ("subclasses", "Base")),
        ("find the index loader", None),
    ],
    ids=["calls", "in-module", "functions-call", "callees", "inherit", "other"],
)
def test_question_forms(text, expected):
    assert connection_question(text) == expected


@pytest.mark.parametrize(
    ("kind", "symbol", "expected"),
    [
        ("callers", "Store.load", {"a.py:function:caller"}),
        ("callees", "Store.load", {"c.py:function:helper", "c.py:class:Reader"}),
        ("subclasses", "Base", {"c.py:class:Reader", "d.py:class:Fast"}),
    ],
    ids=["callers", "callees", "subclasses"],
)
def test_sure_answers_leave_out_guesses(graph, kind, symbol, expected):
    assert graph_answers(graph, kind, symbol)[0] == expected


def test_all_answers_have_the_guesses(graph):
    _sure, every = graph_answers(graph, "callers", "Store.load")

    assert every == {
        "a.py:function:caller",
        "a.py:function:maybe",
        "c.py:function:helper",
    }


def test_only_grade_three_needs_a_link_and_a_guess_is_enough():
    query = {
        "relevance_grades": {
            "a.py:function:caller": 3,
            "a.py:function:gone": 3,
            "a.py:function:guessed": 3,
            "a.py:function:indirect": 2,
        }
    }
    sure = {"a.py:function:caller", "a.py:function:new"}

    assert label_differences(query, sure, sure | {"a.py:function:guessed"}) == (
        ["a.py:function:new"],
        ["a.py:function:gone"],
    )
