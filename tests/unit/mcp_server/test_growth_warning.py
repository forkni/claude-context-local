"""A sudden mass of new files is named, and a search does not index it (ADR-0097)."""

from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

import mcp_server.index_freshness as index_freshness
from mcp_server.index_freshness import (
    build_change_detector,
    compute_index_freshness,
    growth_warning,
)
from mcp_server.tools.search_orchestrator import SearchOrchestrator
from merkle.snapshot_manager import SnapshotManager


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    """Ten indexed code files; the limits are lowered to keep the test small."""
    monkeypatch.setattr(index_freshness, "GROWTH_MIN_CODE_FILES", 4)
    monkeypatch.setattr(index_freshness, "ADDED_DETAIL_MIN", 4)
    manager = SnapshotManager(tmp_path / "merkle")
    monkeypatch.setattr(index_freshness, "SnapshotManager", lambda: manager)
    monkeypatch.setattr(
        index_freshness, "find_project_storage_dir", lambda *_a, **_k: None
    )
    root = tmp_path / "project"
    _add(root / "src", 10)
    return root


def _add(folder: Path, count: int, suffix: str = ".py") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (folder / f"f{i}{suffix}").write_text(f"x = {i}\n")


def _index(project: Path) -> None:
    detector, manager = build_change_detector(str(project))
    _changes, dag = detector.detect_changes_from_snapshot(str(project))
    manager.save_snapshot(dag)


def test_first_index_is_never_held_back(project: Path) -> None:
    assert growth_warning(str(project)) is None


@pytest.mark.parametrize(
    ("added", "held"), [(4, False), (5, True)], ids=["below-half", "half"]
)
def test_limit_is_half_of_the_indexed_code_files(
    project: Path, added: int, held: bool
) -> None:
    _index(project)
    _add(project / "copy" / "deep", added)

    assert (growth_warning(str(project)) is not None) is held


def test_small_project_needs_the_minimum(project: Path, monkeypatch) -> None:
    monkeypatch.setattr(index_freshness, "GROWTH_MIN_CODE_FILES", 200)
    _index(project)
    _add(project / "copy", 50)

    assert growth_warning(str(project)) is None


def test_files_that_are_not_code_do_not_hold_back(project: Path) -> None:
    _index(project)
    _add(project / "media", 50, ".bin")

    assert growth_warning(str(project)) is None


def test_renamed_folder_is_not_growth(project: Path) -> None:
    _index(project)
    (project / "src").rename(project / "lib")

    assert growth_warning(str(project)) is None


def test_warning_names_only_folders_with_code(project: Path) -> None:
    _index(project)
    _add(project / "media", 50, ".bin")
    _add(project / "copy", 7)

    warning = growth_warning(str(project)) or ""
    assert "copy (7)" in warning
    assert "media" not in warning


def test_warning_and_verdict_name_the_topmost_new_folder(project: Path) -> None:
    _index(project)
    _add(project / "copy" / "a", 3)
    _add(project / "copy" / "b", 4)
    _add(project / "src" / "gen", 2, ".bin")

    warning = growth_warning(str(project)) or ""
    assert "7 new code files" in warning
    assert "copy (7)" in warning
    verdict = compute_index_freshness(str(project)) or {}
    assert verdict["added_detail"] == {
        "code": 7,
        "folders": [["copy", 7], ["src/gen", 2]],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "warning", [None, "NOT refreshed: copy (7)"], ids=["normal", "held-back"]
)
async def test_search_starts_no_reindex_when_held_back(warning) -> None:
    module = "mcp_server.tools.search_orchestrator"
    state = Mock(current_project="/p")
    state.get_reindex_rwlock.return_value.writer_active = False
    run = Mock(wait=AsyncMock(return_value=(True, None)))
    with (
        patch(f"{module}.get_state", return_value=state),
        patch(f"{module}.get_project_storage_dir", return_value=Path("/s")),
        patch(f"{module}.is_index_write_locked", return_value=False),
        patch(f"{module}.growth_warning", return_value=warning),
        patch(f"{module}.auto_reindex.is_stale", return_value=True),
        patch(f"{module}.auto_reindex.running", return_value=None),
        patch(f"{module}.auto_reindex.start", AsyncMock(return_value=run)) as start,
    ):
        plan = Mock(auto_reindex=True, max_age_minutes=5)
        result = await SearchOrchestrator()._maybe_reindex(plan)

    assert result == (warning is None, "/p", warning)
    assert start.await_count == (1 if warning is None else 0)


@pytest.mark.asyncio
async def test_reply_says_that_the_refresh_was_held_back() -> None:
    module = "mcp_server.tools.search_orchestrator"
    state = Mock(current_project="/p")
    state.get_reindex_rwlock.return_value.read = lambda timeout: nullcontext()
    plan = Mock(redirect=None, query="q", k=5, search_mode="hybrid")
    orchestrator = SearchOrchestrator()
    with (
        patch(f"{module}.get_state", return_value=state),
        patch(f"{module}.SearchPlanner") as planner,
        patch(f"{module}.take_finished_write", return_value=False),
        patch.object(
            orchestrator,
            "_maybe_reindex",
            AsyncMock(return_value=(False, "/p", "HELD")),
        ),
        patch.object(
            orchestrator, "_wait_external_writer", AsyncMock(return_value=None)
        ),
        patch.object(orchestrator, "_search", AsyncMock(return_value=Mock())),
        patch.object(orchestrator, "_assemble", return_value={"system_message": "tip"}),
    ):
        planner.return_value.plan.return_value = plan
        reply = await orchestrator.run({"query": "q"})

    assert reply == {"index_refresh_held_back": True, "system_message": "HELD tip"}
