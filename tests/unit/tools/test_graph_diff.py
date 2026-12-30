"""tools/graph_diff.py: chunks and links of a project, without an index."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools.graph_diff import PROJECT_ROOT, build, diff, main, symbol_key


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


def _build(project: Path, exclude: list[str]) -> dict:
    return build(project, PROJECT_ROOT, project.parent / "no_config.json", exclude)


def test_build_reads_the_tracked_files_and_links_their_calls(project):
    result = _build(project, [])

    assert sorted(result["chunks"]) == [
        "a.py:1-2:function:run",
        "b.py:1-2:function:helper",
    ]
    assert ["a.py:1-2:function:run", "calls"] in [e[:2] for e in result["edges"]]


def test_build_leaves_out_a_folder(project):
    (project / "vendor").mkdir()
    (project / "vendor" / "c.py").write_text("def c():\n    pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=project, check=True)

    assert any(i.startswith("vendor/") for i in _build(project, [])["chunks"])
    assert not any(
        i.startswith("vendor/") for i in _build(project, ["vendor"])["chunks"]
    )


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


def _result(chunks: dict, edges: list, config: str | None = "c1") -> dict:
    return {"project": "p", "config": config, "chunks": chunks, "edges": edges}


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


def test_diff_warns_when_the_settings_differ(capsys):
    """One checkout had no settings file, and every TouchDesigner chunk looked lost."""
    diff(_result({}, [], "c1"), _result({}, [], None), samples=0)

    assert "[WARN] different config: c1 and None" in capsys.readouterr().out


def test_main_writes_a_result_that_diff_can_read(project, tmp_path, capsys):
    out = tmp_path / "out.json"

    assert main(["build", str(project), str(out)]) == 0
    assert main(["diff", str(out), str(out)]) == 0

    assert len(json.loads(out.read_text(encoding="utf-8"))["chunks"]) == 2
    # The call has two edges: to the name `helper` and to the function it means.
    assert "calls: 2, no difference" in capsys.readouterr().out
