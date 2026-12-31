"""Unit tests for RelationshipAnalyzer — Phase 1 & Phase 4 changes.

Tests cover:
  * _resolve_by_symbol: returns None on all-tier miss; resolves via graph lookup (Tier 1)
  * _enrich_callers: exact hit, stale-ID recovery, ambiguous-confidence passthrough
  * ImpactReport.to_dict: caller_confidence breakdown only emitted when non-zero
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import MagicMock

from graph.graph_storage import CodeGraphStorage


# ---------------------------------------------------------------------------
# Tiny stubs — keep tests self-contained and import-free
# ---------------------------------------------------------------------------


@dataclass
class _FakeResult:
    """Minimal stub that mimics a search result object."""

    chunk_id: str
    metadata: dict[str, Any] = field(default_factory=dict)
    content: str = "# stub"
    score: float = 1.0
    file_path: str = ""
    chunk_type: str = "function"
    relative_path: str = ""

    def __post_init__(self) -> None:
        if not self.metadata:
            self.metadata = {
                "chunk_type": self.chunk_type,
                "file": self.file_path or self.chunk_id.split(":")[0],
            }


def _make_entry(chunk_id: str, confidence: str | None = None, depth: int = 1) -> Any:
    """Build a mock RelationshipEntry with optional edge_data confidence."""
    entry = MagicMock()
    entry.chunk_id = chunk_id
    entry.depth = depth
    entry.relationship_type = "calls"
    entry.edge_data = {}
    entry.uncertain = False
    if confidence:
        entry.edge_data["confidence"] = confidence
    return entry


# ---------------------------------------------------------------------------
# Helpers to build a RelationshipAnalyzer under test
# ---------------------------------------------------------------------------


def _make_analyzer(
    *,
    get_by_chunk_id_side_effect=None,
    search_side_effect=None,
    graph_nodes_map: dict[str, list[str]] | None = None,
    chunk_ids: tuple[str, ...] = (),
):
    """Return (analyzer, mock_searcher) with the given side-effects pre-wired.

    ``graph_nodes_map`` simulates the Tier 1 graph exact-name lookup
    (``graph_storage.get_nodes_by_name``) used by ``_resolve_by_symbol``.
    """
    from search.relationship_analyzer import RelationshipAnalyzer

    mock_searcher = MagicMock()
    mock_searcher.get_by_chunk_id.side_effect = get_by_chunk_id_side_effect or (
        lambda cid, **kwargs: None
    )
    mock_searcher.search.side_effect = search_side_effect or (lambda *a, **kw: [])
    mock_searcher.chunk_ids = list(chunk_ids)

    analyzer = RelationshipAnalyzer.__new__(RelationshipAnalyzer)
    analyzer.searcher = mock_searcher
    analyzer.graph_engine = None

    if graph_nodes_map is not None:
        storage = MagicMock()
        storage.get_nodes_by_name.side_effect = lambda name, **kw: graph_nodes_map.get(
            name, []
        )
        storage.graph.nodes.return_value = []
        storage.graph.nodes.get.return_value = {}  # no placeholder nodes
        graph_engine = MagicMock()
        graph_engine.storage = storage
        analyzer.graph_engine = graph_engine

    # Lightweight stub for _result_to_dict so we don't pull in the full stack
    def _result_to_dict(result, cid):
        return {
            "chunk_id": cid,
            "file": cid.split(":")[0] if ":" in cid else "",
            "name": cid.split(":")[-1],
            "content": getattr(result, "content", ""),
        }

    analyzer._result_to_dict = _result_to_dict
    return analyzer, mock_searcher


# ---------------------------------------------------------------------------
# Tests: _resolve_by_symbol
# ---------------------------------------------------------------------------


class TestResolveBySymbol(TestCase):
    """_resolve_by_symbol: Tier 1→2 cascade with None-on-miss contract."""

    def test_returns_none_when_all_tiers_miss(self):
        """No graph, empty search → None."""
        analyzer, _ = _make_analyzer(search_side_effect=lambda *a, **kw: [])
        result = analyzer._resolve_by_symbol("missing_fn", None)
        self.assertIsNone(result)

    def test_tier1_graph_lookup_hit(self):
        """Graph exact-name match → returns (result, cid) immediately."""
        cid = "src/foo.py:function:normalize_chunk_id"
        fake_result = _FakeResult(chunk_id=cid)

        analyzer, mock_searcher = _make_analyzer(
            graph_nodes_map={"normalize_chunk_id": [cid]},
            get_by_chunk_id_side_effect=lambda c, **kw: (
                fake_result if c == cid else None
            ),
        )

        resolved = analyzer._resolve_by_symbol("normalize_chunk_id", None)
        self.assertIsNotNone(resolved)
        result, resolved_cid = resolved
        self.assertEqual(resolved_cid, cid)
        self.assertIs(result, fake_result)

    def test_tier1_graph_miss_falls_through_to_tier2(self):
        """Graph lookup miss → falls through to semantic search (Tier 2)."""
        cid = "src/bar.py:function:bar_fn"
        fake_result = _FakeResult(chunk_id=cid)

        # Mock: search returns one result matching the symbol name
        def _search(query, k=30, filters=None):
            return [fake_result] if query == "bar_fn" else []

        analyzer, _ = _make_analyzer(
            graph_nodes_map={"other_fn": ["src/other.py:function:other_fn"]},
            search_side_effect=_search,
        )
        resolved = analyzer._resolve_by_symbol("bar_fn", None)
        self.assertIsNotNone(resolved)
        _, resolved_cid = resolved
        self.assertEqual(resolved_cid, cid)

    def test_search_exception_returns_none(self):
        """If Tier 2 search raises, _resolve_by_symbol returns None (not raised)."""

        def _bad_search(*a, **kw):
            raise RuntimeError("index unavailable")

        analyzer, _ = _make_analyzer(search_side_effect=_bad_search)
        # Must not propagate; failure must be logged at DEBUG level
        with self.assertLogs("search.relationship_analyzer", level="DEBUG") as cm:
            result = analyzer._resolve_by_symbol("anything", None)
        self.assertIsNone(result)
        self.assertTrue(
            any("Tier 2 semantic search failed" in msg for msg in cm.output),
            f"Expected Tier 2 failure log, got: {cm.output}",
        )

    def test_user_lookup_returns_none_when_no_name_match(self):
        """A user lookup (strict_name_match=False) never takes the nearest search
        hit: a name that matches nothing is not found, not some other symbol."""
        fake_result = _FakeResult(chunk_id="src/wrong.py:function:unrelated_fn")

        analyzer, _ = _make_analyzer(search_side_effect=lambda *a, **kw: [fake_result])

        self.assertIsNone(analyzer._resolve_by_symbol("len", None))

    def test_strict_name_match_returns_none_when_no_name_match(self):
        """strict_name_match=True (used by the edge-recovery paths): when no chunk
        of the index has the name, return None instead of guessing.

        Regression test for the false-bind bug where an unresolved call-graph
        symbol (e.g. 'len') was recovered to an unrelated top semantic hit
        (e.g. 'estimate_tokens') purely because nothing matched by name."""
        analyzer, _ = _make_analyzer(
            chunk_ids=("src/wrong.py:1-2:function:unrelated_fn",),
            get_by_chunk_id_side_effect=lambda cid, **kw: _FakeResult(chunk_id=cid),
        )

        resolved = analyzer._resolve_by_symbol("len", None, strict_name_match=True)
        self.assertIsNone(resolved)

    def test_strict_name_match_leaves_out_files_and_excluded_folders(self):
        """A call means no file, and no chunk in an excluded folder."""
        for cid, exclude_dirs in [
            ("src/exchange.cuh:0-0:module:exchange", None),
            ("tests/a.py:1-2:function:exchange", ["tests/"]),
        ]:
            with self.subTest(cid):
                analyzer, _ = _make_analyzer(
                    chunk_ids=(cid,),
                    graph_nodes_map={},
                    get_by_chunk_id_side_effect=lambda c, **kw: _FakeResult(chunk_id=c),
                )
                self.assertIsNone(
                    analyzer._resolve_by_symbol(
                        "exchange", exclude_dirs, strict_name_match=True
                    )
                )

    def test_strict_name_match_still_resolves_real_match(self):
        """strict_name_match=True must not block genuine name matches."""
        cid = "src/util.py:1-2:function:frobnicate"
        analyzer, _ = _make_analyzer(
            chunk_ids=("src/util.py:0-0:module:frobnicate", cid),
            graph_nodes_map={},
            get_by_chunk_id_side_effect=lambda cid, **kw: _FakeResult(chunk_id=cid),
        )

        resolved = analyzer._resolve_by_symbol(
            "frobnicate", None, strict_name_match=True
        )
        self.assertIsNotNone(resolved)
        _, resolved_cid = resolved
        self.assertEqual(resolved_cid, cid)


# ---------------------------------------------------------------------------
# Tests: name-resolution fence (ADR-0062) in _resolve_by_symbol
# ---------------------------------------------------------------------------


def _make_fenced_analyzer(
    languages: dict[str, str], name_map: dict[str, list[str]], search_side_effect=None
):
    """Analyzer whose graph storage honours ``exclude_languages`` and exposes
    ``get_node_language``, so the fence can be exercised end to end."""
    analyzer, mock_searcher = _make_analyzer(
        get_by_chunk_id_side_effect=lambda cid, **kw: _FakeResult(chunk_id=cid),
        search_side_effect=search_side_effect,
    )
    storage = MagicMock()

    def _by_name(name, exclude_languages=None):
        ids = name_map.get(name, [])
        if exclude_languages:
            ids = [c for c in ids if languages.get(c, "") not in exclude_languages]
        return ids

    storage.get_nodes_by_name.side_effect = _by_name
    storage.get_node_language.side_effect = lambda cid: languages.get(cid, "")
    storage.graph.nodes.return_value = list(languages)
    storage.graph.nodes.get.return_value = {}  # no placeholder nodes
    graph_engine = MagicMock()
    graph_engine.storage = storage
    analyzer.graph_engine = graph_engine
    return analyzer, mock_searcher


class TestResolveBySymbolPseudoLanguageFence(TestCase):
    PY = "views.py:1-5:function:view"
    TD = "Graph/net.tdgraph.json:10-20:operator:view"
    LANGS = {PY: "python", TD: "td_network"}

    def test_strict_never_returns_td_network_node(self):
        analyzer, _ = _make_fenced_analyzer(
            {self.TD: "td_network"}, {"view": [self.TD]}
        )
        self.assertIsNone(
            analyzer._resolve_by_symbol("view", None, strict_name_match=True)
        )

    def test_strict_suffix_scan_is_fenced_too(self):
        # Name index empty -> suffix scan over graph.nodes() would find the TD id.
        analyzer, _ = _make_fenced_analyzer({self.TD: "td_network"}, {})
        self.assertIsNone(
            analyzer._resolve_by_symbol("view", None, strict_name_match=True)
        )
        analyzer, _ = _make_fenced_analyzer({self.TD: "td_network"}, {})
        _, cid = analyzer._resolve_by_symbol("view", None)
        self.assertEqual(cid, self.TD)

    def test_strict_resolves_python_when_both_exist(self):
        analyzer, _ = _make_fenced_analyzer(self.LANGS, {"view": [self.TD, self.PY]})
        resolved = analyzer._resolve_by_symbol("view", None, strict_name_match=True)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved[1], self.PY)

    def test_lenient_prefers_python_but_keeps_td_reachable(self):
        analyzer, _ = _make_fenced_analyzer(self.LANGS, {"view": [self.TD, self.PY]})
        _, cid = analyzer._resolve_by_symbol("view", None)
        self.assertEqual(cid, self.PY)

        analyzer, _ = _make_fenced_analyzer(self.LANGS, {"view": [self.TD]})
        _, cid = analyzer._resolve_by_symbol("view", None)
        self.assertEqual(cid, self.TD)


# ---------------------------------------------------------------------------
# Tests: _enrich_callers
# ---------------------------------------------------------------------------


class TestEnrichCallers(TestCase):
    """_enrich_callers: exact, recovered, ambiguous, stale paths."""

    def test_exact_hit_tagged_exact(self):
        """When get_by_chunk_id succeeds, caller gets confidence='exact'."""
        cid = "src/a.py:function:a_fn"
        fake_result = _FakeResult(chunk_id=cid)
        entry = _make_entry(cid)

        analyzer, _ = _make_analyzer(
            get_by_chunk_id_side_effect=lambda c, **kw: (
                fake_result if c == cid else None
            )
        )

        callers, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callers([entry], None)
        )
        self.assertEqual(len(callers), 1)
        self.assertEqual(callers[0]["confidence"], "exact")
        self.assertEqual(exact, 1)
        self.assertEqual(recovered, 0)
        self.assertEqual(ambiguous, 0)
        self.assertEqual(stale, 0)

    def test_ambiguous_edge_confidence_preserved(self):
        """When edge carries confidence='ambiguous', that tag is preserved."""
        cid = "src/b.py:function:b_fn"
        fake_result = _FakeResult(chunk_id=cid)
        entry = _make_entry(cid, confidence="ambiguous")

        analyzer, _ = _make_analyzer(
            get_by_chunk_id_side_effect=lambda c, **kw: (
                fake_result if c == cid else None
            )
        )

        callers, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callers([entry], None)
        )
        self.assertEqual(len(callers), 1)
        self.assertEqual(callers[0]["confidence"], "ambiguous")
        self.assertEqual(exact, 0)
        self.assertEqual(ambiguous, 1)
        self.assertEqual(stale, 0)

    def test_stale_id_recovery_via_resolve_by_symbol(self):
        """When exact lookup misses, _resolve_by_symbol is called.
        If it succeeds, caller is tagged 'recovered' and stale count is 0."""
        stale_id = "src/c.py:100-150:function:c_fn"  # drifted line range
        current_id = "src/c.py:110-160:function:c_fn"  # current position
        fake_result = _FakeResult(chunk_id=current_id)

        # Exact lookup fails for stale_id; symbol resolution succeeds
        def _get_by_chunk_id(cid):
            return fake_result if cid == current_id else None

        graph_nodes_map = {"c_fn": [current_id]}

        entry = _make_entry(stale_id)
        analyzer, _ = _make_analyzer(
            get_by_chunk_id_side_effect=_get_by_chunk_id,
            graph_nodes_map=graph_nodes_map,
        )

        callers, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callers([entry], None)
        )
        self.assertEqual(len(callers), 1)
        self.assertEqual(callers[0]["confidence"], "recovered")
        self.assertEqual(callers[0]["original_chunk_id"], stale_id)
        self.assertEqual(recovered, 1)
        self.assertEqual(stale, 0)
        self.assertEqual(exact, 0)

    def test_unrecoverable_id_increments_stale(self):
        """When both exact lookup and _resolve_by_symbol fail, stale increments."""
        bad_id = "src/d.py:1-5:function:ghost_fn"
        entry = _make_entry(bad_id)

        # Exact lookup: always None; graph: no engine; search: empty
        analyzer, _ = _make_analyzer()

        callers, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callers([entry], None)
        )
        self.assertEqual(len(callers), 0)
        self.assertEqual(stale, 1)
        self.assertEqual(exact, 0)
        self.assertEqual(recovered, 0)

    def test_mixed_entries_counted_correctly(self):
        """Multiple entries: one exact, one recovered, one stale."""
        cid_exact = "src/e.py:function:exact_fn"
        cid_stale = "src/e.py:100-110:function:stale_fn"
        cid_current = "src/e.py:200-210:function:stale_fn"
        cid_ghost = "src/e.py:function:ghost_fn"

        result_exact = _FakeResult(chunk_id=cid_exact)
        result_current = _FakeResult(chunk_id=cid_current)

        def _get_by_chunk_id(cid):
            if cid == cid_exact:
                return result_exact
            if cid == cid_current:
                return result_current
            return None

        graph_nodes_map = {"stale_fn": [cid_current]}

        entries = [
            _make_entry(cid_exact),
            _make_entry(cid_stale),
            _make_entry(cid_ghost),
        ]
        analyzer, _ = _make_analyzer(
            get_by_chunk_id_side_effect=_get_by_chunk_id,
            graph_nodes_map=graph_nodes_map,
        )

        callers, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callers(entries, None)
        )
        self.assertEqual(len(callers), 2)  # exact + recovered
        self.assertEqual(exact, 1)
        self.assertEqual(recovered, 1)
        self.assertEqual(stale, 1)


# ---------------------------------------------------------------------------
# Tests: _enrich_callees — builtin/common-method guard + strict Tier-3 match
# (Part B regression: the len()->estimate_tokens style false-bind)
# ---------------------------------------------------------------------------


class TestEnrichCallees(TestCase):
    """_enrich_callees: exact, guarded-builtin, guarded-common-method,
    no-name-match, and legitimate-recovery paths."""

    def test_exact_hit_tagged_exact(self):
        """When get_by_chunk_id succeeds, callee gets confidence='exact'."""
        cid = "src/a.py:function:a_fn"
        fake_result = _FakeResult(chunk_id=cid)
        entry = _make_entry(cid)

        analyzer, _ = _make_analyzer(
            get_by_chunk_id_side_effect=lambda c, **kw: (
                fake_result if c == cid else None
            )
        )

        callees, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callees([entry], None)
        )
        self.assertEqual(len(callees), 1)
        self.assertEqual(callees[0]["confidence"], "exact")
        self.assertEqual(exact, 1)
        self.assertEqual(recovered, 0)
        self.assertEqual(stale, 0)

    def test_initial_probe_passes_warn_on_miss_false(self):
        """Log-hygiene item G: the initial get_by_chunk_id probe (callee_id may be
        a bare symbol name, not a real chunk_id) must opt out of the miss WARNING
        -- a miss here is expected control flow the recovery ladder handles, not
        a defect. Uses an exact-hit scenario so there is exactly one call to
        assert on, with no Tier 1/Tier 2 recovery cascade in play."""
        cid = "src/a.py:function:a_fn"
        fake_result = _FakeResult(chunk_id=cid)
        entry = _make_entry(cid)

        analyzer, mock_searcher = _make_analyzer(
            get_by_chunk_id_side_effect=lambda c, **kw: (
                fake_result if c == cid else None
            )
        )

        analyzer._enrich_callees([entry], None)

        mock_searcher.get_by_chunk_id.assert_called_once_with(cid, warn_on_miss=False)

    def _recovered_callee(
        self,
        kind: str,
        is_method: bool,
        callee: str = "shutdown",
        refused: bool = False,
    ) -> list[str]:
        """What a call of *callee*, which is no chunk, is recovered to."""
        cid = f"src/a.py:1-5:{kind}:Session.shutdown"
        analyzer, _ = _make_analyzer(
            get_by_chunk_id_side_effect=lambda c, **kw: (
                _FakeResult(chunk_id=cid) if c == cid else None
            ),
            graph_nodes_map={"shutdown": [cid], "Session.shutdown": [cid]},
        )
        analyzer.graph_engine.storage.graph.nodes.get.return_value = {
            "type": kind,
            "language": "python",
        }
        entry = _make_entry(callee)
        entry.edge_data["is_method"] = is_method
        if refused:
            entry.edge_data["refused"] = True
        callees, *_ = analyzer._enrich_callees([entry], None)
        return [c["confidence"] for c in callees]

    def test_bare_call_is_not_recovered_to_a_method(self):
        self.assertEqual(self._recovered_callee("method", False), [])

    def test_moved_method_is_recovered(self):
        """pyan's ``is_method`` is about the caller, here a plain function."""
        moved = "src/a.py:3-7:method:Session.shutdown"
        self.assertEqual(self._recovered_callee("method", False, moved), ["recovered"])

    def test_method_call_is_recovered_to_a_method(self):
        """Guards the rule, as do the tests beside it."""
        self.assertEqual(self._recovered_callee("method", True), ["recovered"])

    def test_call_known_to_mean_something_else_is_not_recovered(self):
        self.assertEqual(self._recovered_callee("method", True, refused=True), [])

    def test_bare_call_is_recovered_to_a_function(self):
        self.assertEqual(self._recovered_callee("function", False), ["recovered"])

    def test_builtin_callee_name_not_recovered(self):
        """A phantom callee node named 'len' (a Python builtin) must never be
        Tier-3 guessed — it should stay unresolved (stale), and Tier 3 search
        must not even be invoked."""
        entry = _make_entry("len")
        search_calls: list[str] = []

        def _search(query, k=30, filters=None):
            search_calls.append(query)
            return [_FakeResult(chunk_id="src/util.py:function:estimate_tokens")]

        analyzer, _ = _make_analyzer(search_side_effect=_search)

        callees, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callees([entry], None)
        )
        self.assertEqual(len(callees), 0)
        self.assertEqual(stale, 1)
        self.assertEqual(recovered, 0)
        self.assertEqual(search_calls, [], "builtin guard must short-circuit Tier 3")

    def test_common_method_callee_name_not_recovered(self):
        """A phantom callee node named 'append' (blocklisted common method) must
        stay unresolved rather than binding to an unrelated project function."""
        entry = _make_entry("append")

        def _search(query, k=30, filters=None):
            return [_FakeResult(chunk_id="src/other.py:function:build_stuff")]

        analyzer, _ = _make_analyzer(search_side_effect=_search)

        callees, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callees([entry], None)
        )
        self.assertEqual(len(callees), 0)
        self.assertEqual(stale, 1)
        self.assertEqual(recovered, 0)

    def test_unmatched_name_semantic_result_not_recovered(self):
        """Regression for the len()->estimate_tokens false-bind: a non-builtin,
        non-blocklisted symbol with no true name match among Tier 3 results must
        stay unresolved, not bind to the top semantic neighbor."""
        entry = _make_entry("frobnicate")  # not a builtin, not in _COMMON_METHODS

        def _search(query, k=30, filters=None):
            return [_FakeResult(chunk_id="src/other.py:function:unrelated_fn")]

        analyzer, mock_searcher = _make_analyzer(search_side_effect=_search)

        callees, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callees([entry], None)
        )
        self.assertEqual(len(callees), 0)
        self.assertEqual(stale, 1)
        self.assertEqual(recovered, 0)

        # A full search for each such name made a large function take 37 s.
        mock_searcher.search.assert_not_called()

    def test_callee_behind_a_placeholder_is_recovered_without_a_search(self):
        """In a graph loaded from disk, the name index can hold only the
        placeholder of an unresolved self call."""
        cid = "dev/tests/test_hub.py:358-361:method:UploadTests.upload"
        folder = Path(self.enterContext(TemporaryDirectory()))
        storage = CodeGraphStorage("t", storage_dir=folder)
        storage.add_call_edge(
            "dev/tests/test_hub.py:1-9:function:f", "UploadTests.upload"
        )
        storage.save()
        storage = CodeGraphStorage("t", storage_dir=folder)
        analyzer, mock_searcher = _make_analyzer(
            chunk_ids=(cid,),
            get_by_chunk_id_side_effect=lambda c, **kw: (
                _FakeResult(chunk_id=c) if c == cid else None
            ),
        )
        analyzer.graph_engine = MagicMock(storage=storage)
        self.assertEqual(
            storage.get_nodes_by_name("UploadTests.upload"), ["UploadTests.upload"]
        )

        callees, *_ = analyzer._enrich_callees(
            [_make_entry("UploadTests.upload")], None
        )

        self.assertEqual([c["chunk_id"] for c in callees], [cid])
        mock_searcher.search.assert_not_called()

    def test_a_moved_specialization_is_not_its_template(self):
        """The template arguments were cut off first, so `grow` was the answer."""
        template = "a.cpp:1-2:template:grow"
        moved = "a.cpp:13-14:template:grow<std::string>"
        member = "a.cpp:20-21:template:Foo<T>::set"
        folder = Path(self.enterContext(TemporaryDirectory()))
        engine = MagicMock(storage=CodeGraphStorage("t", storage_dir=folder))
        for index, stale, found in (
            ((template, moved), "a.cpp:3-4:template:grow<std::string>", [moved]),
            ((template,), "a.cpp:3-4:template:grow<std::string>", []),
            ((template, member), "a.cpp:8-9:template:Foo<T>::set", [member]),
        ):
            with self.subTest(index=index, stale=stale):
                analyzer, _ = _make_analyzer(
                    chunk_ids=index,
                    get_by_chunk_id_side_effect=lambda c, index=index, **kw: (
                        _FakeResult(chunk_id=c) if c in index else None
                    ),
                )

                analyzer.graph_engine = engine
                callees, *_ = analyzer._enrich_callees([_make_entry(stale)], None)

                self.assertEqual([c["chunk_id"] for c in callees], found)

    def test_real_name_match_still_recovered(self):
        """A phantom callee that legitimately name-matches a project symbol must
        still be recovered — the guard only blocks false binds, not real ones."""
        target_cid = "src/util.py:function:frobnicate"
        entry = _make_entry("frobnicate")
        fake_result = _FakeResult(chunk_id=target_cid)

        analyzer, _ = _make_analyzer(
            graph_nodes_map={"frobnicate": [target_cid]},
            get_by_chunk_id_side_effect=lambda c, **kw: (
                fake_result if c == target_cid else None
            ),
        )

        callees, stale, exact, recovered, ambiguous, _unresolved = (
            analyzer._enrich_callees([entry], None)
        )
        self.assertEqual(len(callees), 1)
        self.assertEqual(callees[0]["confidence"], "recovered")
        self.assertEqual(recovered, 1)
        self.assertEqual(stale, 0)


# ---------------------------------------------------------------------------
# Tests: ImpactReport.to_dict — caller_confidence emission
# ---------------------------------------------------------------------------


class TestImpactReportCallerConfidence(TestCase):
    """ImpactReport.to_dict emits caller_confidence only when non-zero."""

    def _make_report(self, **kwargs):
        from search.types import ImpactReport

        defaults = {
            "symbol": {"name": "test"},
            "chunk_id": "src/test.py:function:test",
            "direct_callers": [],
            "indirect_callers": [],
            "similar_code": [],
            "total_impacted": 0,
            "unique_files": set(),
            "dependency_graph": {},
        }
        defaults.update(kwargs)
        return ImpactReport(**defaults)

    def test_no_confidence_counts_no_caller_confidence_key(self):
        """All counters at 0 → no 'caller_confidence' key in to_dict()."""
        report = self._make_report()
        d = report.to_dict()
        self.assertNotIn("caller_confidence", d)

    def test_exact_count_emits_caller_confidence(self):
        """Non-zero exact_d → caller_confidence present."""
        report = self._make_report(direct_callers_exact=3)
        d = report.to_dict()
        self.assertIn("caller_confidence", d)
        self.assertEqual(d["caller_confidence"]["exact"], 3)
        self.assertEqual(d["caller_confidence"]["recovered"], 0)
        self.assertEqual(d["caller_confidence"]["ambiguous"], 0)

    def test_recovered_count_emits_caller_confidence(self):
        """Non-zero recovered → caller_confidence present."""
        report = self._make_report(direct_callers_recovered=2)
        d = report.to_dict()
        self.assertIn("caller_confidence", d)
        self.assertEqual(d["caller_confidence"]["recovered"], 2)

    def test_all_confidence_counts_combined(self):
        """All three counters non-zero → emitted together."""
        report = self._make_report(
            direct_callers_exact=5,
            direct_callers_recovered=2,
            direct_callers_ambiguous=1,
        )
        d = report.to_dict()
        cc = d["caller_confidence"]
        self.assertEqual(cc["exact"], 5)
        self.assertEqual(cc["recovered"], 2)
        self.assertEqual(cc["ambiguous"], 1)

    def test_stale_chunk_count_still_emitted(self):
        """Existing stale_chunk_count behavior preserved."""
        report = self._make_report(stale_chunk_count=3)
        d = report.to_dict()
        self.assertEqual(d["stale_chunk_count"], 3)


# The 23 relationship-bucket names ImpactReport.to_dict() emits today, in
# today's order. This is the byte-identity gate for the ImpactReport
# consolidation refactor: step 1 (23 fields -> one `relationships` dict) must
# not change this list or its order; step 2 (populate the dropped buckets)
# appends to it rather than reordering it.
_RELATIONSHIP_FIELDS_TODAY = [
    "parent_classes",
    "child_classes",
    "uses_types",
    "used_as_type_in",
    "imports",
    "imported_by",
    "decorates",
    "decorated_by",
    "exceptions_raised",
    "exception_handlers",
    "exceptions_caught",
    "instantiates",
    "instantiated_by",
    "defines_constants",
    "uses_constants",
    "defines_enum_members",
    "uses_defaults",
    "defines_class_attrs",
    "class_attr_definitions",
    "defines_fields",
    "field_definitions",
    "uses_context_managers",
    "context_manager_usages",
]


class TestDedupAndSortEdges(TestCase):
    """RelationshipAnalyzer._dedup_and_sort_edges — used identically by
    direct_callers, direct_callees, and (since this defect fix) indirect_callers.
    """

    def test_dedups_by_chunk_id_keeping_highest_resolver_confidence(self):
        from search.relationship_analyzer import RelationshipAnalyzer

        entries = [
            {"chunk_id": "a.py:1:function:a", "resolver_confidence": 0.5},
            {"chunk_id": "a.py:1:function:a", "resolver_confidence": 0.98},
            {"chunk_id": "a.py:1:function:a", "resolver_confidence": 0.7},
        ]
        result = RelationshipAnalyzer._dedup_and_sort_edges(entries)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["resolver_confidence"], 0.98)

    def test_sorts_by_confidence_desc_then_chunk_id_asc(self):
        from search.relationship_analyzer import RelationshipAnalyzer

        entries = [
            {"chunk_id": "z.py:1:function:z", "resolver_confidence": 0.9},
            {"chunk_id": "b.py:1:function:b", "resolver_confidence": 0.9},
            {"chunk_id": "a.py:1:function:a", "resolver_confidence": 0.5},
        ]
        result = RelationshipAnalyzer._dedup_and_sort_edges(entries)
        self.assertEqual(
            [e["chunk_id"] for e in result],
            ["b.py:1:function:b", "z.py:1:function:z", "a.py:1:function:a"],
        )

    def test_deterministic_across_repeated_calls_regardless_of_input_order(self):
        """Same entries, different input order -> identical output order --
        this is the property that was missing from indirect_callers before it
        was routed through this helper."""
        from search.relationship_analyzer import RelationshipAnalyzer

        entries = [
            {"chunk_id": "c.py:1:function:c", "resolver_confidence": 0.6},
            {"chunk_id": "a.py:1:function:a", "resolver_confidence": 0.6},
            {"chunk_id": "b.py:1:function:b", "resolver_confidence": 0.9},
        ]
        reversed_entries = list(reversed(entries))

        result_a = RelationshipAnalyzer._dedup_and_sort_edges(entries)
        result_b = RelationshipAnalyzer._dedup_and_sort_edges(reversed_entries)

        self.assertEqual(result_a, result_b)

    def test_missing_resolver_confidence_uses_half_default_for_comparison(self):
        """0.5 is only a comparison/sort default -- an entry missing the key
        outright is neither mutated nor dropped."""
        from search.relationship_analyzer import RelationshipAnalyzer

        entries = [{"chunk_id": "a.py:1:function:a"}]
        result = RelationshipAnalyzer._dedup_and_sort_edges(entries)
        self.assertEqual(len(result), 1)
        self.assertNotIn("resolver_confidence", result[0])

    def test_empty_list_returns_empty_list(self):
        from search.relationship_analyzer import RelationshipAnalyzer

        self.assertEqual(RelationshipAnalyzer._dedup_and_sort_edges([]), [])


class TestImpactReportToDictKeyOrder(TestCase):
    """Characterization test for ImpactReport.to_dict()'s wire shape.

    mcp_server/output_formatter.py serializes to_dict()'s result to JSON
    text, so key insertion order is observable in the MCP wire output even
    though dict equality is not. This pins today's exact key set and order
    so the ImpactReport consolidation refactor (23 fields -> one
    `relationships` dict) can be verified byte-identical.
    """

    def _make_report(self, **kwargs):
        from search.types import ImpactReport

        defaults = {
            "symbol": {"name": "test"},
            "chunk_id": "src/test.py:function:test",
            "direct_callers": [],
            "indirect_callers": [],
            "similar_code": [],
            "total_impacted": 0,
            "unique_files": set(),
            "dependency_graph": {},
        }
        defaults.update(kwargs)
        return ImpactReport(**defaults)

    def test_all_relationship_fields_populated_key_order(self):
        """Every relationship bucket non-empty -> to_dict() emits them in
        this exact order, after the fixed symbol/chunk_id prefix and around
        the total_impacted/file_count block. direct_callers/direct_callees
        bracket the rest of the payload (right after chunk_id and last,
        respectively) because to_dict() emits them unconditionally (D13,
        NEVER_DROP_EMPTY_KEYS) -- unlike every other key here, they appear
        even though this report has no actual callers/callees.
        """
        relationships = {
            name: [{"chunk_id": "x"}] for name in _RELATIONSHIP_FIELDS_TODAY
        }
        report = self._make_report(relationships=relationships)
        d = report.to_dict()

        expected_order = [
            "symbol",
            "chunk_id",
            "direct_callers",
            "total_impacted",
            "file_count",
            *_RELATIONSHIP_FIELDS_TODAY,
            "direct_callees",
        ]
        self.assertEqual(list(d.keys()), expected_order)

    def test_empty_relationship_fields_omitted(self):
        """omit-empty: none of the 23 relationship keys appear when none of
        the buckets have data. direct_callers/direct_callees are NOT part of
        this set -- they emit unconditionally (D13) and are asserted present
        (as []) by TestZeroResultContract / test_direct_callers_and_callees_*
        elsewhere, not by this omit-empty test.
        """
        report = self._make_report()
        d = report.to_dict()
        self.assertFalse(set(_RELATIONSHIP_FIELDS_TODAY) & d.keys())
        self.assertEqual(d["direct_callers"], [])
        self.assertEqual(d["direct_callees"], [])


# ---------------------------------------------------------------------------
# Tests: filter_ambiguous_edges — hide_ambiguous display filter (B1)
# ---------------------------------------------------------------------------


def _edge(cid: str, confidence: str) -> dict[str, Any]:
    return {"chunk_id": cid, "confidence": confidence, "resolver_confidence": 0.5}


class TestFilterAmbiguousEdges(TestCase):
    """filter_ambiguous_edges drops string-tagged ambiguous call edges only."""

    def _make_report_dict(self, **kwargs) -> dict[str, Any]:
        from search.types import ImpactReport

        defaults = {
            "symbol": {"name": "t"},
            "chunk_id": "src/t.py:function:t",
            "direct_callers": [],
            "indirect_callers": [],
            "similar_code": [],
            "total_impacted": 0,
            "unique_files": set(),
            "dependency_graph": {},
        }
        defaults.update(kwargs)
        return ImpactReport(**defaults).to_dict()

    def test_drops_ambiguous_from_all_three_call_lists(self):
        """Ambiguous entries removed from direct_callers, direct_callees, AND
        indirect_callers. All three are routed through _dedup_and_sort_edges
        upstream in analyze_impact, but this filter must still cover all three
        independently since it also runs standalone on hand-built dicts like
        this one that never went through that dedup/sort step."""
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            direct_callers=[
                _edge("a.py:1-2:function:a", "exact"),
                _edge("b.py:1-2:function:b", "ambiguous"),
            ],
            indirect_callers=[
                _edge("c.py:1-2:function:c", "ambiguous"),
                _edge("d.py:1-2:function:d", "recovered"),
            ],
            direct_callees=[_edge("e.py:1-2:function:e", "exact")],
        )
        out = filter_ambiguous_edges(d)
        self.assertEqual(
            [e["chunk_id"] for e in out["direct_callers"]], ["a.py:1-2:function:a"]
        )
        self.assertEqual(
            [e["chunk_id"] for e in out["indirect_callers"]], ["d.py:1-2:function:d"]
        )
        self.assertEqual(
            [e["chunk_id"] for e in out["direct_callees"]], ["e.py:1-2:function:e"]
        )
        self.assertEqual(out["hidden_indirect_callers"], 1)

    def test_no_hidden_count_when_all_indirect_callers_are_shown(self):
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            direct_callers=[_edge("a.py:1-2:function:a", "ambiguous")],
            indirect_callers=[_edge("d.py:1-2:function:d", "exact")],
        )
        self.assertNotIn("hidden_indirect_callers", filter_ambiguous_edges(d))

    def test_indirect_callers_emptied_list_key_is_removed(self):
        """indirect_callers is NOT a NEVER_DROP_EMPTY_KEYS key -- to_dict()
        still omits it when empty (ordinary absence-of-data), so a list that
        becomes empty here is dropped entirely too, matching that contract.
        """
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            indirect_callers=[_edge("f.py:1-2:function:f", "ambiguous")],
        )
        out = filter_ambiguous_edges(d)
        self.assertNotIn("indirect_callers", out)
        self.assertEqual(out["hidden_indirect_callers"], 1)

    def test_direct_callees_emptied_list_key_stays_present_as_empty(self):
        """direct_callers/direct_callees are NEVER_DROP_EMPTY_KEYS keys --
        to_dict() emits them unconditionally (D13). Filtering every entry
        down to nothing must leave the key present as [], not delete it;
        deleting it would silently reopen the exact hole D13 closed, one
        layer downstream of the producer.
        """
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            direct_callees=[_edge("f.py:1-2:function:f", "ambiguous")],
        )
        out = filter_ambiguous_edges(d)
        self.assertIn("direct_callees", out)
        self.assertEqual(out["direct_callees"], [])

    def test_direct_callers_emptied_list_key_stays_present_as_empty(self):
        """Same guarantee as direct_callees, for direct_callers."""
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            direct_callers=[_edge("g.py:1-2:function:g", "ambiguous")],
        )
        out = filter_ambiguous_edges(d)
        self.assertIn("direct_callers", out)
        self.assertEqual(out["direct_callers"], [])

    def test_hidden_callers_leave_the_dependency_graph(self):
        """A hidden caller, and what is linked only through it, is not drawn. A
        caller hidden as a direct one stays as the indirect one that it also is."""
        from search.relationship_analyzer import filter_ambiguous_edges

        target, sure, guess, both, above = (
            f"{n}.rs:1-2:function:{n}" for n in ("t", "sure", "guess", "both", "above")
        )
        alone = "alone.rs:1-2:function:alone"
        d = self._make_report_dict(
            chunk_id=target,
            direct_callers=[
                _edge(sure, "exact"),
                _edge(guess, "ambiguous"),
                _edge(both, "ambiguous"),
                _edge(alone, "exact"),
            ],
            indirect_callers=[_edge(both, "exact"), _edge(above, "ambiguous")],
            dependency_graph={
                target: [sure, guess, both, alone],
                sure: [both],
                guess: [above],
                alone: [above],
            },
        )

        out = filter_ambiguous_edges(d)

        self.assertEqual(out["dependency_graph"], {target: [sure, alone], sure: [both]})
        self.assertEqual(d["dependency_graph"][target], [sure, guess, both, alone])

    def test_totals_and_confidence_counters_untouched(self):
        """total_impacted / file_count / caller+callee confidence breakdowns
        stay pre-filter — the breakdown is the 'N were hidden' signal."""
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            direct_callers=[
                _edge("a.py:1-2:function:a", "exact"),
                _edge("b.py:1-2:function:b", "ambiguous"),
            ],
            total_impacted=2,
            unique_files={"a.py", "b.py"},
            direct_callers_exact=1,
            direct_callers_ambiguous=1,
        )
        out = filter_ambiguous_edges(d)
        self.assertEqual(out["total_impacted"], 2)
        self.assertEqual(out["file_count"], 2)
        self.assertEqual(out["caller_confidence"]["ambiguous"], 1)
        self.assertEqual(out["caller_confidence"]["exact"], 1)

    def test_float_confidence_relationship_buckets_untouched(self):
        """The 'confidence' key is polymorphic — float on non-call buckets.
        Those lists must pass through unfiltered."""
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            relationships={
                "parent_classes": [{"chunk_id": "g.py:1-2:class:G", "confidence": 0.9}],
                "imports": [{"chunk_id": "h.py:1-2:module:h", "confidence": 0.5}],
            },
        )
        out = filter_ambiguous_edges(d)
        self.assertEqual(len(out["parent_classes"]), 1)
        self.assertEqual(len(out["imports"]), 1)

    def test_no_ambiguous_entries_is_identity(self):
        """A report with no ambiguous edges comes back equal to the input."""
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            direct_callers=[_edge("a.py:1-2:function:a", "exact")],
        )
        self.assertEqual(filter_ambiguous_edges(d), d)

    def test_input_dict_not_mutated(self):
        """Pure function: the caller's dict and its lists are unchanged."""
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict(
            direct_callers=[
                _edge("a.py:1-2:function:a", "exact"),
                _edge("b.py:1-2:function:b", "ambiguous"),
            ],
        )
        before = [e["chunk_id"] for e in d["direct_callers"]]
        filter_ambiguous_edges(d)
        self.assertEqual([e["chunk_id"] for e in d["direct_callers"]], before)

    def test_missing_call_lists_tolerated(self):
        """Reports with no caller/callee keys at all pass through unchanged."""
        from search.relationship_analyzer import filter_ambiguous_edges

        d = self._make_report_dict()
        self.assertEqual(filter_ambiguous_edges(d), d)


# ---------------------------------------------------------------------------
# Tests: D1+D2 phantom-shadow fix, end-to-end through _enrich_callers and
# filter_ambiguous_edges (not just get_edge_data in isolation -- see
# tests/unit/graph/test_graph_queries_relationships.py and
# tests/unit/graph/test_graph_storage.py for the lower-level seams)
# ---------------------------------------------------------------------------


class TestPhantomShadowEndToEndFiltering(TestCase):
    """A caller reached through a shadowing phantom edge must come out the far
    end of the real pipeline -- GraphQueryEngine -> _enrich_callers ->
    filter_ambiguous_edges -- tagged 'ambiguous' and actually hidden.

    Pre-fix, the phantom edge (no confidence key) wins the traversal race,
    get_edge_data defaults it to float 1.0, _enrich_callers'
    ``assigned_confidence = edge_confidence if edge_confidence else "exact"``
    buckets it as 'exact', and filter_ambiguous_edges -- which only ever
    looks for the literal string 'ambiguous' -- has nothing to filter.
    """

    def _build_phantom_shadow_engine(self):
        import tempfile
        from pathlib import Path

        from graph.graph_queries import GraphQueryEngine
        from graph.graph_storage import CodeGraphStorage
        from graph.schema import (
            NODE_ATTR_IS_TARGET_NAME,
            NODE_ATTR_TYPE,
            NODE_TYPE_SYMBOL_NAME,
        )

        temp_dir = tempfile.mkdtemp()
        storage = CodeGraphStorage(
            project_id="test_project", storage_dir=Path(temp_dir)
        )
        caller = "caller.py:1-10:function:do_thing"
        real_callee = "undo.py:1-20:method:UndoStack.push"
        phantom = "push"
        storage.add_node(caller, "do_thing", "function", "caller.py", language="python")
        storage.add_node(real_callee, "push", "method", "undo.py", language="python")
        storage.graph.add_node(
            phantom,
            **{
                "name": phantom,
                NODE_ATTR_TYPE: NODE_TYPE_SYMBOL_NAME,
                NODE_ATTR_IS_TARGET_NAME: True,
                "file": "",
                "language": "",
            },
        )
        storage.graph.add_edge(
            caller,
            real_callee,
            key="calls",
            type="calls",
            line=3,
            is_method=True,
            is_resolved=True,
            confidence="ambiguous",
        )
        storage.graph.add_edge(
            caller,
            phantom,
            key="calls",
            type="calls",
            line=3,
            is_method=True,
            is_resolved=False,
        )
        return GraphQueryEngine(storage), caller, real_callee

    def test_shadowed_ambiguous_caller_is_hidden_after_enrich_and_filter(self):
        """End-to-end repro of the plan's blast-radius claim: a caller that
        should be ambiguous must not survive filter_ambiguous_edges as a
        visible 'exact' entry."""
        from search.relationship_analyzer import filter_ambiguous_edges
        from search.types import ImpactReport

        engine, caller, real_callee = self._build_phantom_shadow_engine()
        entries = engine.get_relationships(
            real_callee, direction="inbound", relation_types=["calls"], max_depth=1
        )
        self.assertEqual(len(entries), 1)

        analyzer, _mock_searcher = _make_analyzer(
            get_by_chunk_id_side_effect=lambda cid, **kw: (
                _FakeResult(chunk_id=cid) if cid == caller else None
            ),
        )
        (
            direct_callers,
            _stale,
            exact_count,
            _recovered_count,
            ambiguous_count,
            _unresolved,
        ) = analyzer._enrich_callers(entries, exclude_dirs=None)
        self.assertEqual(len(direct_callers), 1)
        self.assertEqual(
            direct_callers[0]["confidence"],
            "ambiguous",
            "_enrich_callers must tag the shadowed caller 'ambiguous', not 'exact'",
        )
        self.assertEqual(ambiguous_count, 1)
        self.assertEqual(exact_count, 0)

        report = ImpactReport(
            symbol={"name": "push"},
            chunk_id=real_callee,
            direct_callers=direct_callers,
            indirect_callers=[],
            similar_code=[],
            total_impacted=1,
            unique_files={"caller.py"},
            dependency_graph={},
            direct_callers_ambiguous=ambiguous_count,
            direct_callers_exact=exact_count,
        ).to_dict()

        filtered = filter_ambiguous_edges(report)
        self.assertEqual(
            filtered["direct_callers"],
            [],
            "The phantom-shadowed caller must be hidden by filter_ambiguous_edges "
            "(hide_ambiguous_edges_default=True's actual production path) once "
            "D1+D2 restore its true confidence tag",
        )


# ---------------------------------------------------------------------------
# Tests: analyze_impact caller lists are `calls`-edge only
# ---------------------------------------------------------------------------


class _RecordingEngine:
    """Fake GraphQueryEngine: records every get_relationships call and returns
    canned RelationshipEntry lists keyed on (direction, relation_types)."""

    def __init__(self, inbound: list[Any], outbound: list[Any] | None = None):
        self._inbound = inbound
        self._outbound = outbound or []
        self.calls: list[dict[str, Any]] = []
        self.storage = MagicMock()
        self.storage.get_nodes_by_name.return_value = []

    def get_stats(self) -> dict[str, Any]:
        return {}

    def get_direct_successors(self, chunk_id: str) -> list[str]:
        return []

    def get_relationships(
        self,
        chunk_id: str,
        direction: str = "both",
        relation_types: list[str] | None = None,
        max_depth: int = 1,
        budget: Any = None,
    ) -> list[Any]:
        self.calls.append(
            {
                "chunk_id": chunk_id,
                "direction": direction,
                "relation_types": relation_types,
                "max_depth": max_depth,
            }
        )
        pool = self._inbound if direction == "inbound" else self._outbound
        return [
            e
            for e in pool
            if e.depth <= max_depth
            and (relation_types is None or e.relationship_type in relation_types)
        ]


def _entry(chunk_id: str, rtype: str, depth: int = 1, confidence: str = "exact"):
    from graph.graph_queries import RelationshipEntry

    return RelationshipEntry(
        chunk_id=chunk_id,
        relationship_type=rtype,
        direction="inbound",
        depth=depth,
        edge_data={"confidence": confidence, "relationship_type": rtype},
    )


class TestAnalyzeImpactCallsOnly(TestCase):
    """direct_callers / indirect_callers must contain only `calls` edges; every
    other inbound type stays in its typed `relationships` section.

    Regression for the first real TouchDesigner export, where an operator's
    contains/docked_to/shares_tag neighbours all showed up as exact callers.
    """

    TARGET = "src/target.py:10-20:function:target"
    CALLER = "src/caller.py:1-5:function:caller"
    CONTAINER = "src/net.py:1-99:network:Net"
    TAGGED = "src/peer.py:1-5:function:peer"
    INDIRECT = "src/far.py:1-5:function:far"

    def _analyzer(self, inbound: list[Any]):
        known = {
            cid: _FakeResult(chunk_id=cid)
            for cid in (
                self.TARGET,
                self.CALLER,
                self.CONTAINER,
                self.TAGGED,
                self.INDIRECT,
            )
        }
        analyzer, searcher = _make_analyzer(
            get_by_chunk_id_side_effect=lambda cid, **kw: known.get(cid)
        )
        searcher.find_similar_to_chunk.return_value = []
        engine = _RecordingEngine(inbound)
        analyzer.graph_engine = engine
        return analyzer, engine

    def _inbound(self) -> list[Any]:
        return [
            _entry(self.CALLER, "calls", depth=1),
            _entry(self.CONTAINER, "contains", depth=1),
            _entry(self.TAGGED, "shares_tag", depth=1),
            _entry(self.INDIRECT, "calls", depth=2),
        ]

    def test_non_calls_inbound_edges_are_not_callers(self):
        analyzer, _ = self._analyzer(self._inbound())
        report = analyzer.analyze_impact(chunk_id=self.TARGET, max_depth=3)

        self.assertEqual([c["chunk_id"] for c in report.direct_callers], [self.CALLER])
        self.assertEqual(
            [c["chunk_id"] for c in report.indirect_callers], [self.INDIRECT]
        )
        self.assertEqual(report.direct_callers_exact, 1)
        self.assertEqual(report.direct_callers_recovered, 0)
        self.assertEqual(report.direct_callers_ambiguous, 0)
        # similar_code is empty here → total = direct + indirect only
        self.assertEqual(report.total_impacted, 2)
        self.assertEqual(
            report.unique_files,
            {"src/target.py", "src/caller.py", "src/far.py"},
        )

    def test_caller_in_both_lists_counts_once(self):
        analyzer, _ = self._analyzer(
            [_entry(self.CALLER, "calls", depth=d) for d in (1, 2)]
        )
        report = analyzer.analyze_impact(chunk_id=self.TARGET, max_depth=3)

        self.assertEqual(len(report.direct_callers + report.indirect_callers), 2)
        self.assertEqual(report.total_impacted, 1)

    def test_symmetric_relationship_lists_each_peer_once(self):
        """shares_tag is stored as one edge per direction (TD chunker emits both),
        so the same peer arrives once outbound and once inbound. It must appear
        once in ``shares_tag_with``; a non-symmetric type is not touched."""
        from graph.graph_queries import RelationshipEntry

        peer_out = RelationshipEntry(
            chunk_id=self.TAGGED,
            relationship_type="shares_tag",
            direction="outbound",
            depth=1,
            edge_data={"confidence": 1.0, "relationship_type": "shares_tag"},
        )
        inbound = [
            _entry(self.TAGGED, "shares_tag", depth=1),
            _entry(self.CONTAINER, "contains", depth=1),
        ]
        known = {
            cid: _FakeResult(chunk_id=cid)
            for cid in (self.TARGET, self.CONTAINER, self.TAGGED)
        }
        analyzer, searcher = _make_analyzer(
            get_by_chunk_id_side_effect=lambda cid, **kw: known.get(cid)
        )
        searcher.find_similar_to_chunk.return_value = []
        analyzer.graph_engine = _RecordingEngine(inbound, outbound=[peer_out])

        rel = analyzer.analyze_impact(chunk_id=self.TARGET, max_depth=1).relationships

        self.assertEqual([r["chunk_id"] for r in rel["shares_tag_with"]], [self.TAGGED])
        self.assertEqual([r["chunk_id"] for r in rel["contained_by"]], [self.CONTAINER])

    def test_non_calls_edges_still_reach_their_typed_sections(self):
        analyzer, _ = self._analyzer(self._inbound())
        report = analyzer.analyze_impact(chunk_id=self.TARGET, max_depth=3)

        rel = report.relationships
        self.assertEqual([r["chunk_id"] for r in rel["contained_by"]], [self.CONTAINER])
        self.assertEqual([r["chunk_id"] for r in rel["shares_tag_with"]], [self.TAGGED])

    def test_caller_query_is_filtered_and_typed_query_is_one_hop(self):
        analyzer, engine = self._analyzer(self._inbound())
        analyzer.analyze_impact(chunk_id=self.TARGET, max_depth=3)

        inbound_calls = [c for c in engine.calls if c["direction"] == "inbound"]
        self.assertEqual(len(inbound_calls), 2)
        caller_q = next(c for c in inbound_calls if c["relation_types"] is not None)
        typed_q = next(c for c in inbound_calls if c["relation_types"] is None)
        self.assertEqual(caller_q["relation_types"], ["calls"])
        self.assertEqual(caller_q["max_depth"], 3)
        self.assertEqual(typed_q["max_depth"], 1)

    def test_only_non_calls_inbound_gives_empty_caller_lists(self):
        """The TD-operator shape: every inbound edge is structural, none are calls."""
        analyzer, _ = self._analyzer(
            [
                _entry(self.CONTAINER, "contains", depth=1),
                _entry(self.TAGGED, "shares_tag", depth=1),
            ]
        )
        report = analyzer.analyze_impact(chunk_id=self.TARGET, max_depth=3)

        self.assertEqual(report.direct_callers, [])
        self.assertEqual(report.indirect_callers, [])
        self.assertEqual(report.total_impacted, 0)
        self.assertEqual(report.direct_callers_exact, 0)
        self.assertEqual(len(report.relationships["contained_by"]), 1)

    def test_ambiguous_calls_edge_survives_and_is_counted(self):
        inbound = self._inbound() + [
            _entry(self.TAGGED, "calls", depth=1, confidence="ambiguous")
        ]
        analyzer, _ = self._analyzer(inbound)
        report = analyzer.analyze_impact(chunk_id=self.TARGET, max_depth=3)

        by_id = {c["chunk_id"]: c for c in report.direct_callers}
        self.assertEqual(set(by_id), {self.CALLER, self.TAGGED})
        self.assertEqual(by_id[self.TAGGED]["confidence"], "ambiguous")
        self.assertEqual(report.direct_callers_exact, 1)
        self.assertEqual(report.direct_callers_ambiguous, 1)


# ---------------------------------------------------------------------------
# Gate 0 (C2 architecture review): characterization tests for the three
# result -> display dict adapters, pinning their divergent behaviour BEFORE
# any unification. These call the real methods on a real RelationshipAnalyzer
# instance -- unlike _make_analyzer's _result_to_dict stub above (which pins
# nothing, as it returns a different key set entirely: chunk_id/file/name/
# content instead of chunk_id/file/lines/kind/score).
#
# The cross-adapter snapshot centerpiece (proving the normalize_path
# divergence byte-for-byte) lives separately in
# tests/unit/search/test_result_projection_snapshot.py as a plain pytest
# module, NOT here -- pytest fixtures like `snapshot` are not injected into
# unittest.TestCase methods (confirmed against this repo's own
# test_search_results_snapshot.py idiom, which is plain pytest, not
# TestCase). Putting a `snapshot` parameter on a TestCase method here would
# silently fail to receive the fixture.
# ---------------------------------------------------------------------------


def _bare_analyzer():
    """A RelationshipAnalyzer with no wired collaborators -- these three
    adapters are pure functions of (result, chunk_id) and touch nothing else.
    """
    from search.relationship_analyzer import RelationshipAnalyzer

    return RelationshipAnalyzer.__new__(RelationshipAnalyzer)


@dataclass
class _MetadataResult:
    """Object-with-metadata branch: hasattr(result, "metadata") is True."""

    metadata: dict[str, Any]
    score: float = 0.0


@dataclass
class _FallbackResult:
    """Object-without-metadata branch: no `metadata` attribute at all, so
    hasattr(result, "metadata") is False and the getattr-fallback path runs.
    """

    file_path: str = ""
    relative_path: str = ""
    start_line: int = 0
    end_line: int = 0
    chunk_type: str = "unknown"
    similarity_score: float = 0.0


class TestResultProjectionCharacterization(TestCase):
    """Pins each adapter's exact output for every branch, before unification."""

    def test_result_to_dict_dict_passthrough_normalizes_and_mutates_in_place(self):
        analyzer = _bare_analyzer()
        payload = {"file": "search\\module.py", "kind": "function"}
        out = analyzer._result_to_dict(payload, "search/module.py:1-2:function:f")
        self.assertIs(out, payload)  # mutates and returns the same object
        self.assertEqual(out["file"], "search/module.py")
        self.assertEqual(out["chunk_id"], "search/module.py:1-2:function:f")
        self.assertEqual(out["kind"], "function")

    def test_result_to_dict_metadata_branch_normalizes_path_and_uses_score(self):
        analyzer = _bare_analyzer()
        result = _MetadataResult(
            metadata={
                "file": "search\\relationship_analyzer.py",
                "start_line": 10,
                "end_line": 20,
                "chunk_type": "method",
            },
            score=0.875,
        )
        out = analyzer._result_to_dict(result, "cid")
        self.assertEqual(
            out,
            {
                "chunk_id": "cid",
                "file": "search/relationship_analyzer.py",
                "lines": "10-20",
                "kind": "method",
                "score": 0.875,
            },
        )

    def test_result_to_dict_metadata_branch_missing_file_defaults_empty(self):
        analyzer = _bare_analyzer()
        result = _MetadataResult(metadata={"start_line": 1, "end_line": 2})
        out = analyzer._result_to_dict(result, "cid")
        self.assertEqual(out["file"], "")
        self.assertEqual(out["kind"], "unknown")

    def test_result_to_dict_fallback_branch_normalizes_path_and_uses_similarity_score(
        self,
    ):
        analyzer = _bare_analyzer()
        result = _FallbackResult(
            file_path="chunking\\tree_sitter.py",
            start_line=5,
            end_line=15,
            chunk_type="class",
            similarity_score=0.42,
        )
        out = analyzer._result_to_dict(result, "cid")
        self.assertEqual(
            out,
            {
                "chunk_id": "cid",
                "file": "chunking/tree_sitter.py",
                "lines": "5-15",
                "kind": "class",
                "score": 0.42,
            },
        )

    def test_result_to_dict_fallback_branch_falsy_file_path_defaults_empty(self):
        analyzer = _bare_analyzer()
        result = _FallbackResult(file_path="", relative_path="")
        out = analyzer._result_to_dict(result, "cid")
        self.assertEqual(out["file"], "")

    def test_extract_result_info_metadata_branch_normalizes_but_no_score(self):
        analyzer = _bare_analyzer()
        result = _MetadataResult(
            metadata={
                "file": "search\\relationship_analyzer.py",
                "start_line": 10,
                "end_line": 20,
                "chunk_type": "method",
            }
        )
        out = analyzer._extract_result_info(result, "cid")
        self.assertEqual(
            out,
            {
                "chunk_id": "cid",
                "file": "search/relationship_analyzer.py",  # normalized (Commit 2)
                "lines": "10-20",
                "kind": "method",
            },
        )
        self.assertNotIn("score", out)

    def test_extract_result_info_fallback_branch_normalizes_but_no_score(self):
        analyzer = _bare_analyzer()
        result = _FallbackResult(
            file_path="chunking\\tree_sitter.py",
            start_line=5,
            end_line=15,
            chunk_type="class",
            similarity_score=0.99,
        )
        out = analyzer._extract_result_info(result, "cid")
        self.assertEqual(
            out["file"], "chunking/tree_sitter.py"
        )  # normalized (Commit 2)
        self.assertNotIn("score", out)

    def test_extract_symbol_info_metadata_branch_adds_name_normalizes_no_score(self):
        analyzer = _bare_analyzer()
        result = _MetadataResult(
            metadata={
                "file": "search\\relationship_analyzer.py",
                "start_line": 10,
                "end_line": 20,
                "chunk_type": "method",
            }
        )
        out = analyzer._extract_symbol_info(result, "pkg/mod.py:method:Foo.bar", "bar")
        self.assertEqual(
            out,
            {
                "chunk_id": "pkg/mod.py:method:Foo.bar",
                "file": "search/relationship_analyzer.py",  # normalized (Commit 2)
                "lines": "10-20",
                "kind": "method",
                "name": "bar",
            },
        )

    def test_extract_symbol_info_falls_back_to_target_id_suffix_when_name_none(self):
        analyzer = _bare_analyzer()
        result = _FallbackResult(file_path="a.py", chunk_type="function")
        out = analyzer._extract_symbol_info(result, "pkg/mod.py:function:baz", None)
        self.assertEqual(out["name"], "baz")

    def test_all_three_disagree_on_the_same_metadata_input(self):
        """The centerpiece characterization: one input, three different shapes.

        Since Commit 2 (normalize_path uniformity), all three now agree on
        the `file` string; they still disagree on key sets (score
        present/absent, name present/absent) -- that axis is untouched.
        The cross-adapter *snapshot* form of this same input lives in
        tests/unit/search/test_result_projection_snapshot.py.
        """
        analyzer = _bare_analyzer()
        result = _MetadataResult(
            metadata={
                "file": "search\\relationship_analyzer.py",
                "start_line": 100,
                "end_line": 200,
                "chunk_type": "method",
            },
            score=0.6,
        )
        self.assertEqual(
            analyzer._result_to_dict(result, "cid"),
            {
                "chunk_id": "cid",
                "file": "search/relationship_analyzer.py",  # normalized
                "lines": "100-200",
                "kind": "method",
                "score": 0.6,
            },
        )
        self.assertEqual(
            analyzer._extract_result_info(result, "cid"),
            {
                "chunk_id": "cid",
                "file": "search/relationship_analyzer.py",  # normalized (Commit 2)
                "lines": "100-200",
                "kind": "method",
            },
        )
        self.assertEqual(
            analyzer._extract_symbol_info(result, "pkg/mod.py:method:Foo.bar", "bar"),
            {
                "chunk_id": "pkg/mod.py:method:Foo.bar",
                "file": "search/relationship_analyzer.py",  # normalized (Commit 2)
                "lines": "100-200",
                "kind": "method",
                "name": "bar",
            },
        )

    def test_result_to_dict_dict_branch_none_file_raises_attributeerror(self):
        """Latent-bug pin (not a fix): unlike the two object branches, the
        dict passthrough has no falsy guard before normalize_path -- a dict
        with `file=None` crashes here today. Gate 0 pins this AS-IS; the
        object branches' `if file_path else ""` guard is what Commit 2's
        normalize-path uniformity fix would need to backport, not remove.
        """
        analyzer = _bare_analyzer()
        payload = {"file": None}
        with self.assertRaises(AttributeError):
            analyzer._result_to_dict(payload, "cid")

    def test_result_to_dict_metadata_branch_none_file_yields_empty_string(self):
        """Falsy-coercion axis: the metadata branch coerces a None file value
        to "" via `if file_path else ""` -- distinct from the dict branch's
        crash above, and distinct from the two non-normalizing siblings
        below, which would pass a bare None through untouched.
        """
        analyzer = _bare_analyzer()
        result = _MetadataResult(
            metadata={"file": None, "start_line": 1, "end_line": 2}
        )
        out = analyzer._result_to_dict(result, "cid")
        self.assertEqual(out["file"], "")

    def test_extract_result_info_metadata_branch_none_file_passes_through_raw(self):
        """The two non-normalizing siblings apply no falsy guard at all --
        a None file value passes straight through, unlike _result_to_dict's
        metadata branch (coerces to "") or its dict branch (raises).
        """
        analyzer = _bare_analyzer()
        result = _MetadataResult(
            metadata={"file": None, "start_line": 1, "end_line": 2}
        )
        out = analyzer._extract_result_info(result, "cid")
        self.assertIsNone(out["file"])


def test_caller_above_an_ambiguous_call_is_reported_ambiguous(tmp_path):
    """The caller's own call is exact; the next call on the way is a guess."""
    from graph.graph_queries import GraphQueryEngine
    from search.relationship_analyzer import RelationshipAnalyzer

    storage = CodeGraphStorage("chains", storage_dir=tmp_path)
    names = ("target", "guess", "above_guess", "sure", "above_sure")
    ids = {name: f"lib.rs:1-9:function:{name}" for name in names}
    for name, cid in ids.items():
        storage.add_node(cid, name, "function", "lib.rs", language="rust")
    for caller, callee, confidence in (
        ("guess", "target", "ambiguous"),
        ("above_guess", "guess", "exact"),
        ("sure", "target", "exact"),
        ("above_sure", "sure", "exact"),
    ):
        storage.add_call_edge(
            ids[caller], ids[callee], is_resolved=True, confidence=confidence
        )
    searcher = MagicMock()
    searcher.get_by_chunk_id.side_effect = lambda cid, **_: _FakeResult(cid)
    analyzer = RelationshipAnalyzer(searcher, GraphQueryEngine(storage))
    entries = analyzer.graph_engine.get_relationships(
        ids["target"], "inbound", relation_types=["calls"], max_depth=2
    )

    callers, *_ = analyzer._enrich_callers(entries, None)

    assert {c["chunk_id"].split(":")[-1]: c["confidence"] for c in callers} == {
        "guess": "ambiguous",
        "above_guess": "ambiguous",
        "sure": "exact",
        "above_sure": "exact",
    }


def test_recovered_caller_by_an_ambiguous_call_counts_as_ambiguous():
    analyzer = _bare_analyzer()
    analyzer.searcher = MagicMock()
    analyzer.searcher.get_by_chunk_id.return_value = None
    found = "a.rs:2-3:function:f"
    analyzer._recover_edge_end = lambda *_: ((_FakeResult(found), found), False)
    entry = _entry("a.rs:1-2:function:f", "calls")
    entry.uncertain = True

    callers, _, exact, recovered, ambiguous, _ = analyzer._enrich_callers([entry], None)

    assert [c["confidence"] for c in callers] == ["ambiguous"]
    assert (exact, recovered, ambiguous) == (0, 0, 1)
