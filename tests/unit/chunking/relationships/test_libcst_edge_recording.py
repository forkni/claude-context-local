"""LibCSTResolver._record_edges: how one file's FQN call edges become chunk-id edges.

Pure data in, data out: a small line map stands in for the indexed chunks, and the
mapping from FQN to chunk id is the real ``chunk_id_from_fqn``.
"""

from __future__ import annotations

from pathlib import Path

from chunking.relationships.libcst_call_graph import LibCSTResolver


HELPER = "mod.py:1-3:function:helper"
CALLER = "mod.py:5-9:function:caller"
METHOD = "mod.py:11-20:method:Svc.run"

LINE_MAP = {
    "mod.py": [(1, 3, HELPER), (5, 9, CALLER), (11, 20, METHOD)],
}


def _record(edges):
    raw_edges: dict[tuple[str, str, bool], int] = {}
    skipped = LibCSTResolver._record_edges(edges, LINE_MAP, Path("."), raw_edges)
    return raw_edges, skipped


class TestMappedEdges:
    def test_a_module_function_caller_is_not_a_method(self):
        raw, skipped = _record([("mod.caller", "mod.helper", 7)])

        assert raw == {(CALLER, HELPER, False): 7}
        assert skipped == 0

    def test_a_method_caller_is_a_method(self):
        raw, skipped = _record([("mod.Svc.run", "mod.helper", 14)])

        assert raw == {(METHOD, HELPER, True): 14}
        assert skipped == 0

    def test_one_edge_per_pair_keeps_the_first_call_site(self):
        later_first, _ = _record(
            [("mod.caller", "mod.helper", 9), ("mod.caller", "mod.helper", 7)]
        )
        earlier_first, _ = _record(
            [("mod.caller", "mod.helper", 7), ("mod.caller", "mod.helper", 9)]
        )

        assert later_first == {(CALLER, HELPER, False): 7}
        assert earlier_first == {(CALLER, HELPER, False): 7}

    def test_an_unknown_line_does_not_replace_a_real_call_site(self):
        raw, _ = _record(
            [("mod.caller", "mod.helper", 7), ("mod.caller", "mod.helper", 0)]
        )

        assert raw == {(CALLER, HELPER, False): 7}

    def test_a_real_call_site_replaces_an_unknown_line_seen_first(self):
        raw, _ = _record(
            [("mod.caller", "mod.helper", 0), ("mod.caller", "mod.helper", 7)]
        )

        assert raw == {(CALLER, HELPER, False): 7}

    def test_an_unknown_line_alone_is_kept_as_unknown(self):
        raw, _ = _record([("mod.caller", "mod.helper", 0)])

        assert raw == {(CALLER, HELPER, False): 0}

    def test_the_earliest_real_call_site_wins_after_an_unknown_line(self):
        raw, _ = _record(
            [
                ("mod.caller", "mod.helper", 12),
                ("mod.caller", "mod.helper", 0),
                ("mod.caller", "mod.helper", 7),
            ]
        )

        assert raw == {(CALLER, HELPER, False): 7}

    def test_the_same_pair_from_a_function_and_a_method_stays_separate(self):
        raw, _ = _record(
            [("mod.caller", "mod.helper", 7), ("mod.Svc.run", "mod.helper", 14)]
        )

        assert raw == {(CALLER, HELPER, False): 7, (METHOD, HELPER, True): 14}


class TestSkippedEdges:
    def test_a_caller_with_no_chunk_is_skipped(self):
        raw, skipped = _record([("elsewhere.caller", "mod.helper", 7)])

        assert raw == {}
        assert skipped == 1

    def test_a_callee_with_no_chunk_is_skipped(self):
        raw, skipped = _record([("mod.caller", "elsewhere.helper", 7)])

        assert raw == {}
        assert skipped == 1

    def test_a_self_loop_is_skipped(self):
        raw, skipped = _record([("mod.caller", "mod.caller", 7)])

        assert raw == {}
        assert skipped == 1

    def test_the_skipped_count_covers_every_kind_and_good_edges_still_land(self):
        raw, skipped = _record(
            [
                ("elsewhere.caller", "mod.helper", 1),
                ("mod.caller", "elsewhere.helper", 2),
                ("mod.caller", "mod.caller", 3),
                ("mod.caller", "mod.helper", 7),
            ]
        )

        assert raw == {(CALLER, HELPER, False): 7}
        assert skipped == 3

    def test_no_edges_is_an_empty_result(self):
        assert _record([]) == ({}, 0)
