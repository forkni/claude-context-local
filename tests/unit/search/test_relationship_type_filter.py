"""RelationshipAnalyzer._filter_by_types: keep only the relationship fields the caller asked for.

Pure dict filtering. The expected field names come from the documented
(forward, reverse) pairs in ``get_relationship_field_mapping``.
"""

from __future__ import annotations

import pytest

from search.relationship_analyzer import RelationshipAnalyzer


@pytest.fixture
def analyzer() -> RelationshipAnalyzer:
    return RelationshipAnalyzer(searcher=object(), graph_engine=None)


@pytest.fixture
def relationships() -> dict[str, list[dict]]:
    return {
        "parent_classes": [{"chunk_id": "p"}],
        "child_classes": [{"chunk_id": "c"}],
        "imports": [{"chunk_id": "i"}],
        "imported_by": [{"chunk_id": "ib"}],
        "direct_callers": [{"chunk_id": "d"}],
    }


class TestFilterByTypes:
    def test_keeps_both_directions_of_a_relationship(self, analyzer, relationships):
        kept = analyzer._filter_by_types(relationships, ["inherits"])

        assert set(kept) == {"parent_classes", "child_classes"}

    def test_a_forward_only_relationship_keeps_just_its_field(
        self, analyzer, relationships
    ):
        kept = analyzer._filter_by_types(relationships, ["calls"])

        assert set(kept) == {"direct_callers"}

    def test_several_types_are_a_union(self, analyzer, relationships):
        kept = analyzer._filter_by_types(relationships, ["inherits", "imports"])

        assert set(kept) == {
            "parent_classes",
            "child_classes",
            "imports",
            "imported_by",
        }

    def test_values_are_passed_through_untouched(self, analyzer, relationships):
        kept = analyzer._filter_by_types(relationships, ["imports"])

        assert kept["imports"] == [{"chunk_id": "i"}]
        assert kept["imported_by"] == [{"chunk_id": "ib"}]

    def test_an_unknown_type_keeps_nothing(self, analyzer, relationships):
        assert analyzer._filter_by_types(relationships, ["not_a_relationship"]) == {}

    def test_no_types_keeps_nothing(self, analyzer, relationships):
        assert analyzer._filter_by_types(relationships, []) == {}

    def test_fields_the_input_lacks_are_not_invented(self, analyzer):
        kept = analyzer._filter_by_types({"imports": []}, ["inherits", "imports"])

        assert kept == {"imports": []}
