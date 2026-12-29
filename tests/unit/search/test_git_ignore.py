"""Files that Git ignores stay out of the index (ADR-0097).

Real Git repositories in temp folders: the point is that Git's own answer
reaches the tree walk, so a mocked Git would test nothing.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

import search.git_ignore as git_ignore
from merkle.merkle_dag import MerkleDAG
from search.filters import PathFilter


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "protocol.file.allow=always",
            "-C",
            str(repo),
            *args,
        ],
        check=True,
        capture_output=True,
    )


def _write(path: Path, text: str = "x = 1\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _repo(path: Path, ignore: str) -> Path:
    _write(path / "main.py")
    _write(path / ".gitignore", ignore)
    _git(path, "init", "-q")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "first")
    return path


def _code(root: Path, include=None, exclude=None) -> set[str]:
    dag = MerkleDAG(str(root), include, exclude)
    dag.build()
    return {p.replace("\\", "/") for p in dag.get_all_files() if p.endswith(".py")}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _repo(tmp_path / "repo", "runs/\n*_gen.py\n!keep_gen.py\nvenv/\n")


def test_ignored_folder_and_file_stay_out(repo: Path) -> None:
    _write(repo / "tests" / "runs" / "r1" / "copy.py")
    _write(repo / "a_gen.py")
    _write(repo / "keep_gen.py")
    _write(repo / "untracked.py")

    assert _code(repo) == {"main.py", "keep_gen.py", "untracked.py"}


def test_tracked_file_is_kept_when_a_pattern_matches_it(repo: Path) -> None:
    _write(repo / "runs" / "tracked.py")
    _write(repo / "runs" / "other.py")
    _git(repo, "add", "-f", "runs/tracked.py")

    assert _code(repo) == {"main.py", "runs/tracked.py"}


def test_submodule_uses_its_own_rules(repo: Path, tmp_path: Path) -> None:
    source = _repo(tmp_path / "source", "out_here/\n")
    _git(repo, "submodule", "add", "-q", str(source), "external/sub")
    _write(repo / "external" / "sub" / "out_here" / "x.py")
    _write(repo / "out_here" / "y.py")

    assert _code(repo) == {"main.py", "external/sub/main.py", "out_here/y.py"}


def test_new_worktree_in_an_ignored_folder_stays_out(repo: Path) -> None:
    _git(repo, "worktree", "add", "-q", str(repo / "runs" / "review-99"))

    assert _code(repo) == {"main.py"}


def test_include_pattern_wins_over_git(repo: Path) -> None:
    _write(repo / "venv" / "Lib" / "site-packages" / "lib" / "a.py")
    _write(repo / "venv" / "Lib" / "site-packages" / "other" / "b.py")
    _write(repo / "runs" / "c.py")

    additive = _code(repo, include=["venv/Lib/site-packages/lib"])
    assert additive == {"main.py", "venv/Lib/site-packages/lib/a.py"}
    assert _code(repo, include=["runs"]) == {"runs/c.py"}


@pytest.mark.parametrize(
    ("exclude", "expected"),
    [
        (["!runs/keep"], {"main.py", "runs/keep/a.py"}),
        (["!runs"], {"main.py", "runs/keep/a.py", "runs/b.py"}),
        (["!*"], {"main.py", "runs/keep/a.py", "runs/b.py"}),
        (["!runs", "runs/keep"], {"main.py", "runs/b.py"}),
    ],
    ids=["subfolder", "folder", "everything", "exclude-wins"],
)
def test_keep_entry(repo: Path, exclude: list[str], expected: set[str]) -> None:
    _write(repo / "runs" / "keep" / "a.py")
    _write(repo / "runs" / "b.py")
    _write(repo / "venv" / "c.py")  # a default name: "!" does not re-admit it

    assert _code(repo, exclude=exclude) == expected


@pytest.mark.parametrize(
    "rule", ["td/Graph/", "Graph/*.json"], ids=["folder-rule", "file-rule"]
)
def test_touchdesigner_export_is_kept(tmp_path: Path, rule: str) -> None:
    repo = _repo(tmp_path / "repo", f"{rule}\nruns/\n")
    folder = "td/Graph" if rule.startswith("td") else "Graph"
    _write(repo / "td" / "tracked.py")
    _git(repo, "add", "td/tracked.py")
    for name in ("net.tdgraph.json", "other.json"):
        _write(repo / folder / name, "{}")
        _write(repo / "runs" / "r1" / "Graph" / name, "{}")
    dag = MerkleDAG(str(repo))
    dag.build()

    found = {p.replace("\\", "/") for p in dag.get_all_files() if "Graph" in p}
    assert found == {f"{folder}/net.tdgraph.json"}


def test_keep_entry_that_matches_nothing_is_reported(repo: Path) -> None:
    path_filter = PathFilter(None, ["!typo"], repo)
    path_filter.should_index_file("main.py")
    assert path_filter.unmatched_patterns() == ["!typo"]


def test_project_in_a_subfolder_of_the_repository(repo: Path) -> None:
    _write(repo / "pkg" / "a.py")
    _write(repo / "pkg" / "runs" / "b.py")

    assert _code(repo / "pkg") == {"a.py"}


@pytest.mark.parametrize("project", ["runs", "runs/deep"], ids=["itself", "parent"])
def test_project_that_an_outer_repository_ignores_is_indexed(
    repo: Path, project: str
) -> None:
    _write(repo / project / "a.py")

    assert _code(repo / project) == {"a.py"}


def test_folder_without_git_never_calls_git(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path / "plain" / "runs" / "a.py")
    _write(tmp_path / "plain" / ".gitignore", "runs/\n")
    monkeypatch.setattr(git_ignore, "_repo_top", lambda _path: None)
    monkeypatch.setattr(git_ignore, "_git", lambda *_a: pytest.fail("called git"))

    assert _code(tmp_path / "plain") == {"runs/a.py"}


def test_git_not_installed_works_as_before(repo: Path, monkeypatch) -> None:
    _write(repo / "runs" / "a.py")

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(git_ignore.subprocess, "run", missing)
    assert _code(repo) == {"main.py", "runs/a.py"}


def test_git_error_works_as_before(repo: Path, monkeypatch) -> None:
    _write(repo / "runs" / "a.py")
    failed = subprocess.CompletedProcess([], 128, b"runs/\0", b"fatal")
    monkeypatch.setattr(git_ignore.subprocess, "run", lambda *_a, **_k: failed)

    assert _code(repo) == {"main.py", "runs/a.py"}


def test_keep_entry_by_name_does_not_walk_other_ignored_folders(repo: Path) -> None:
    _write(repo / "runs" / "a.py")
    path_filter = PathFilter(None, ["!scripts"], repo)

    assert not path_filter.should_traverse_dir("runs")


def test_git_hook_environment_does_not_redirect(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    other = _repo(tmp_path / "other", "nothing/\n")
    _write(repo / "runs" / "a.py")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    assert git_ignore.git_ignored_paths(repo) == {"runs"}
