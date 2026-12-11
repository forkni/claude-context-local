"""``_check_auto_reindex`` reports a reindex for every kind of file change.

A reindex that only removed files changes the index as much as one that added
or modified them: the search reply must say the index was refreshed, and the
orchestrator must reset its cached searcher.
"""

from unittest.mock import MagicMock, patch

import pytest

from search.incremental_indexer import IncrementalIndexResult


def _result(added=0, modified=0, removed=0):
    return IncrementalIndexResult(
        files_added=added,
        files_removed=removed,
        files_modified=modified,
        chunks_added=0,
        chunks_removed=0,
        time_taken=0.0,
        success=True,
    )


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_result(), False),
        (_result(added=1), True),
        (_result(modified=1), True),
        (_result(removed=1), True),
    ],
    ids=["no-change", "added", "modified", "removed-only"],
)
def test_reindexed_counts_every_change(tmp_path, result, expected):
    from mcp_server.tools import search_handlers

    cfg = MagicMock()
    cfg.search_mode.enable_hybrid = False
    indexer = MagicMock()
    indexer.auto_reindex_if_needed.return_value = result
    with (
        patch.object(search_handlers, "get_project_storage_dir", return_value=tmp_path),
        patch.object(search_handlers, "get_config", return_value=cfg),
        patch.object(search_handlers, "get_embedder"),
        patch.object(search_handlers, "get_index_manager"),
        patch.object(
            search_handlers, "build_incremental_indexer", return_value=indexer
        ),
        patch("search.dimension_validator.validate_embedder_index_compatibility"),
    ):
        reindexed, _ = search_handlers._check_auto_reindex(
            str(tmp_path / "proj"), max_age_minutes=30
        )

    assert reindexed is expected
