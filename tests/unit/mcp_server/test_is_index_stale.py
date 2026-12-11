"""Regression tests for the search_code staleness gate (``_is_index_stale``).

The gate decides staleness by file content only (ADR-0058). It once also
treated a snapshot older than ``max_age_minutes`` as stale with no diff, which
sent every first search after 30 idle minutes down the full auto-reindex path
(searcher + embedder build, three tree walks, a snapshot rewrite) to learn that
nothing had changed: 1-8 s per call in the 2026-12-10 server-log study.

Real ChangeDetector/SnapshotManager/MerkleDAG against real temp files; only the
storage location is redirected (same pattern as test_index_freshness.py).
Each stale case is also checked against ``compute_index_freshness``: the two
freshness answers must never disagree.
"""

import os
from unittest.mock import patch

import pytest

from mcp_server.index_freshness import build_change_detector, compute_index_freshness
from mcp_server.tools.search_handlers import _is_index_stale
from merkle.snapshot_manager import SnapshotManager


TWO_HOURS = 2 * 60 * 60


@pytest.fixture
def project(tmp_path):
    """A real project: two code files, one non-code file, one subdirectory."""
    project_dir = tmp_path / "project"
    (project_dir / "pkg").mkdir(parents=True)
    (project_dir / "main.py").write_text("def main():\n    return 1\n")
    (project_dir / "pkg" / "util.py").write_text("X = 1\n")
    (project_dir / "README.md").write_text("# readme\n")
    return project_dir


@pytest.fixture
def snapshot_mgr(tmp_path):
    return SnapshotManager(tmp_path / "merkle_storage")


@pytest.fixture(autouse=True)
def _redirect_storage(snapshot_mgr, tmp_path):
    with (
        patch("mcp_server.index_freshness.SnapshotManager", return_value=snapshot_mgr),
        patch(
            "mcp_server.index_freshness.find_project_storage_dir",
            return_value=tmp_path / "project_storage",
        ),
    ):
        yield


def _index(project) -> None:
    """Save a snapshot of the project's current tree, as the indexer does."""
    detector, mgr = build_change_detector(str(project))
    _changes, dag = detector.detect_changes_from_snapshot(str(project))
    mgr.save_snapshot(dag)


def _backdate(snapshot_mgr, project, seconds: float) -> None:
    path = snapshot_mgr.get_snapshot_path(str(project))
    t = path.stat().st_mtime - seconds
    os.utime(path, (t, t))


def _assert_agrees(project, stale: bool) -> None:
    verdict = compute_index_freshness(str(project))
    assert verdict is not None
    assert verdict["index_is_current"] is (not stale)


def test_no_snapshot_is_stale(project):
    assert _is_index_stale(str(project), 30) is True


def test_fresh_unchanged_is_current(project):
    _index(project)
    assert _is_index_stale(str(project), 30) is False


@pytest.mark.parametrize("max_age_minutes", [30, 1, 0], ids=["max30m", "max1m", "max0"])
def test_old_unchanged_snapshot_is_current(project, snapshot_mgr, max_age_minutes):
    """The fix: age alone never makes an unchanged index stale."""
    _index(project)
    _backdate(snapshot_mgr, project, TWO_HOURS)

    assert _is_index_stale(str(project), max_age_minutes) is False
    _assert_agrees(project, stale=False)


def _modify_code(project):
    (project / "main.py").write_text("def main():\n    return 2\n")


def _modify_code_same_size(project):
    # Same byte count: only a content hash can see this edit.
    (project / "main.py").write_text("def main():\n    return 9\n")


def _modify_non_code(project):
    (project / "README.md").write_text("# readme, longer now\n")


def _add_file(project):
    (project / "pkg" / "new.py").write_text("Y = 2\n")


def _remove_file(project):
    (project / "pkg" / "util.py").unlink()


MUTATIONS = [
    _modify_code,
    _modify_code_same_size,
    _modify_non_code,
    _add_file,
    _remove_file,
]


@pytest.mark.parametrize("mutate", MUTATIONS, ids=lambda f: f.__name__)
@pytest.mark.parametrize("age_seconds", [0, TWO_HOURS], ids=["young", "old"])
def test_any_change_is_stale_at_any_age(project, snapshot_mgr, mutate, age_seconds):
    """Recall guard: a real change reads stale however young or old the index."""
    _index(project)
    if age_seconds:
        _backdate(snapshot_mgr, project, age_seconds)
    mutate(project)

    assert _is_index_stale(str(project), 10_000) is True
    _assert_agrees(project, stale=True)
