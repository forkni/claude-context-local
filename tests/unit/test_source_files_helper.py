"""The file list behind the ownership gates follows .gitignore."""

import subprocess
from pathlib import Path

import pytest

from tests.helpers.source_files import production_py_files


def test_lists_new_files_but_not_ignored_or_test_files(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("tmp/\n", encoding="utf-8")
    for name in (
        "search/tracked.py",
        "search/new.py",
        "search/deleted.py",
        "tmp/head_src/search/copy.py",
        "tests/test_x.py",
        ".hooks/h.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "search/tracked.py", "search/deleted.py"],
        cwd=tmp_path,
        check=True,
    )
    (tmp_path / "search/deleted.py").unlink()

    assert production_py_files(tmp_path) == ["search/new.py", "search/tracked.py"]


def test_fails_outside_a_git_work_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(subprocess.CalledProcessError):
        production_py_files(tmp_path)


def test_repo_list_holds_the_owner_modules() -> None:
    files = production_py_files()
    assert {
        "search/index_sync.py",
        "search/reranker.py",
        "search/tokenization.py",
        "utils/path_utils.py",
    } <= set(files)
