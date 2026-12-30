"""tools/graph_diff.py: chunks and links of a project, without an index."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.graph_diff import PROJECT_ROOT, diff, main, symbol_key


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "a.py").write_text("def run():\n    return helper()\n", encoding="utf-8")
    (root / "b.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    (root / "untracked.py").write_text("def extra():\n    return 2\n", encoding="utf-8")
    return root


def _build(project: Path, *options: str) -> Path:
    """Run ``build`` in its own process: it changes the settings and the log level."""
    out = project.parent / "out.json"
    subprocess.run(
        [
            sys.executable,
            str(PROJECT_ROOT / "tools" / "graph_diff.py"),
            "build",
            str(project),
            str(out),
            "--config",
            str(project.parent / "no_config.json"),
            *options,
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    return out


def _chunks(result: Path) -> list[str]:
    return sorted(json.loads(result.read_text(encoding="utf-8"))["chunks"])


def test_build_reads_the_tracked_files_and_diff_reads_the_result(project, capsys):
    out = _build(project)

    assert _chunks(out) == ["a.py:1-2:function:run", "b.py:1-2:function:helper"]
    assert main(["diff", str(out), str(out), "--samples", "0"]) == 0
    # The call has two edges: to the name `helper` and to the function it means.
    assert "calls: 2, no difference" in capsys.readouterr().out


def test_build_leaves_out_a_folder(project):
    (project / "vendor" / "lib").mkdir(parents=True)
    (project / "vendor" / "lib" / "c.py").write_text(
        "def c():\n    pass\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "vendor"], cwd=project, check=True)

    chunks = _chunks(_build(project, "--exclude", "vendor\\lib\\"))

    assert chunks == ["a.py:1-2:function:run", "b.py:1-2:function:helper"]


@pytest.mark.parametrize(
    ("node", "key"),
    [
        ("a.py:1-2:function:A.run", "a.py:A.run"),
        ("a.py:1-2:module_preamble", "a.py:(module_preamble)"),
        ("std::string", "std::string"),
        ("startswith", "startswith"),
    ],
    ids=["symbol", "nameless", "qualified-name", "bare-name"],
)
def test_symbol_key_drops_only_the_lines_and_kind_of_a_chunk(node, key):
    assert symbol_key(node) == key


def _result(chunks: dict, edges: list, **facts: str | None) -> dict:
    facts = {"project": "p", "commit": "1", "config": "c1", **facts}
    return {**facts, "chunks": chunks, "edges": edges}


def test_diff_ignores_a_moved_function_and_shows_a_lost_link(capsys):
    helper = "b.py:1-2:function:helper"
    old = _result(
        {"a.py:1-2:function:run": ["run", True, None, "x"], helper: ["helper"]},
        [
            ["a.py:1-2:function:run", "calls", helper, "exact"],
            ["a.py:1-2:function:run", "calls", "print", ""],
        ],
    )
    new = _result(
        {"a.py:5-6:function:run": ["run", True, None, "x"], helper: ["helper"]},
        [["a.py:5-6:function:run", "calls", "print", ""]],
    )

    diff(old, new, samples=5)

    out = capsys.readouterr().out
    assert "calls: 2 -> 1" in out
    assert "- a.py:run -> b.py:helper" in out
    assert "a.py:run -> print" not in out


@pytest.mark.parametrize("fact", ["project", "commit", "config"], ids=str)
def test_diff_warns_when_the_two_builds_do_not_compare(capsys, fact):
    """One checkout had no settings file, and every TouchDesigner chunk looked lost."""
    diff(_result({}, [], **{fact: "x"}), _result({}, [], **{fact: None}), samples=0)

    assert f"[WARN] different {fact}: x and None" in capsys.readouterr().out
