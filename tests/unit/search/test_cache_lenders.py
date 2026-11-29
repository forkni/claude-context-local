"""Unit tests for search/cache_lenders.py (cache lenders of a checkout family, ADR-0094)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from search.cache_lenders import checkout_family, find_cache_lenders


SUFFIX = "f2llm-v2-0.6b_1024d"


def _main_checkout(root: Path) -> Path:
    main = root / "repo"
    (main / ".git" / "worktrees").mkdir(parents=True)
    return main


def _worktree(main: Path, name: str, *, relative: bool = False) -> Path:
    """A linked worktree as ``git worktree add`` records it."""
    tree = main / ".claude" / "worktrees" / name
    tree.mkdir(parents=True)
    record = main / ".git" / "worktrees" / name
    record.mkdir(parents=True)
    # worktree.useRelativePaths makes both links relative, each to its own folder.
    back = (
        f"../../../.claude/worktrees/{name}/.git"
        if relative
        else (tree / ".git").as_posix()
    )
    (record / "gitdir").write_text(f"{back}\n", encoding="utf-8")
    (record / "commondir").write_text("../..\n", encoding="utf-8")
    target = "../../../.git/worktrees/" + name if relative else record.as_posix()
    (tree / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
    return tree


def _model_dir(
    storage: Path, project: Path, digest: str, *, suffix: str = SUFFIX, cache=True
) -> Path:
    """A model directory with ``project_info.json`` and, if asked, a cache file."""
    model_dir = storage / "projects" / f"{project.name}_{digest}_{suffix}"
    (model_dir / "index").mkdir(parents=True)
    (model_dir / "project_info.json").write_text(
        json.dumps({"project_path": str(project)}), encoding="utf-8"
    )
    if cache:
        (model_dir / "index" / "chunk_embeddings.bin").write_bytes(b"CHNK")
    return model_dir


@pytest.fixture
def family(tmp_path: Path) -> dict[str, Path]:
    main = _main_checkout(tmp_path)
    return {
        "storage": tmp_path / "storage",
        "main": main,
        "a": _worktree(main, "fix-a"),
        "b": _worktree(main, "fix-b", relative=True),
    }


def _names(paths: list[Path]) -> list[str]:
    return [p.parent.parent.name.split("_")[0] for p in paths]


def test_family_of_the_main_checkout_is_its_worktrees(family) -> None:
    assert checkout_family(family["main"]) == [family["a"], family["b"]]


def test_family_of_a_worktree_puts_the_main_checkout_first(family) -> None:
    found = [p.resolve() for p in checkout_family(family["b"])]
    assert found == [family["main"].resolve(), family["a"].resolve()]


def test_a_folder_that_is_not_a_checkout_has_no_family(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert checkout_family(plain) == []


def test_a_main_checkout_without_worktrees_has_no_family(tmp_path: Path) -> None:
    assert checkout_family(_main_checkout(tmp_path)) == []


def test_a_submodule_is_not_in_its_parents_family(family) -> None:
    sub = family["main"] / "vendor" / "dep"
    sub.mkdir(parents=True)
    modules = family["main"] / ".git" / "modules" / "dep"
    modules.mkdir(parents=True)
    (sub / ".git").write_text(f"gitdir: {modules.as_posix()}\n", encoding="utf-8")
    assert checkout_family(sub) == []


def test_worktree_borrows_from_main_first_then_other_worktrees(family) -> None:
    storage = family["storage"]
    _model_dir(storage, family["a"], "aaaa1111")
    _model_dir(storage, family["main"], "mmmm0000")
    own = _model_dir(storage, family["b"], "bbbb2222")

    assert _names(find_cache_lenders(own / "index")) == ["repo", "fix-a"]


def test_main_checkout_borrows_from_its_worktrees(family) -> None:
    storage = family["storage"]
    own = _model_dir(storage, family["main"], "mmmm0000")
    _model_dir(storage, family["b"], "bbbb2222")
    _model_dir(storage, family["a"], "aaaa1111")

    assert _names(find_cache_lenders(own / "index")) == ["fix-a", "fix-b"]


def test_only_the_same_model_and_dimension_lend(family) -> None:
    storage = family["storage"]
    own = _model_dir(storage, family["a"], "aaaa1111")
    _model_dir(storage, family["main"], "mmmm0000", suffix="bge-m3_1024d")
    _model_dir(storage, family["b"], "bbbb2222", suffix="f2llm-v2-0.6b_512d")

    assert find_cache_lenders(own / "index") == []


def test_projects_outside_the_family_do_not_lend(family, tmp_path: Path) -> None:
    storage = family["storage"]
    own = _model_dir(storage, family["a"], "aaaa1111")
    other = tmp_path / "other"
    other.mkdir()
    _model_dir(storage, other, "oooo9999")

    assert find_cache_lenders(own / "index") == []


def test_a_member_without_a_cache_file_is_left_out(family) -> None:
    storage = family["storage"]
    own = _model_dir(storage, family["a"], "aaaa1111")
    _model_dir(storage, family["main"], "mmmm0000", cache=False)
    _model_dir(storage, family["b"], "bbbb2222")

    assert _names(find_cache_lenders(own / "index")) == ["fix-b"]


@pytest.mark.parametrize(
    "content",
    ["", "not json", '{"project_name": "x"}', "[1, 2]"],
    ids=["empty", "not-json", "no-path", "not-an-object"],
)
def test_bad_project_info_means_no_lenders(family, content: str) -> None:
    storage = family["storage"]
    own = _model_dir(storage, family["a"], "aaaa1111")
    _model_dir(storage, family["main"], "mmmm0000")
    (own / "project_info.json").write_text(content, encoding="utf-8")

    assert find_cache_lenders(own / "index") == []


def test_nothing_is_created(family) -> None:
    storage = family["storage"]
    own = _model_dir(storage, family["a"], "aaaa1111")
    _model_dir(storage, family["main"], "mmmm0000")
    before = sorted(p.as_posix() for p in storage.rglob("*"))

    find_cache_lenders(own / "index")

    assert sorted(p.as_posix() for p in storage.rglob("*")) == before
