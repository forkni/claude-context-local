"""scripts/test/run_tests.sh --changed: which test files belong to a change."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers.bash import find_bash


SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "test" / "run_tests.sh"

BASH = find_bash()

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")

FILES = {
    "search/__init__.py": "",
    "search/ranker.py": "",
    "search/ranker_config.py": "",
    "scripts/tool.sh": "",
    "tests/unit/conftest.py": "",
    "tests/unit/test_import.py": "import search.ranker\n",
    "tests/unit/test_from_package.py": "from search import other, ranker\n",
    "tests/unit/test_lines.py": "from search import (\n    other,\n    ranker,\n)\n",
    "tests/unit/test_other_lines.py": "from search import (\n    ranker_config,\n)\n",
    "tests/unit/test_other_package.py": "import research.ranker\n",
    "tests/unit/test_patch.py": 'patch("search.ranker.score")\n',
    "tests/unit/test_tool.py": 'SCRIPT = "scripts/tool.sh"\n',
    "tests/unit/test_namesake.py": "import search.ranker_config\n",
    "tests/slow_integration/test_slow.py": "import search.ranker\n",
}


IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


def _env() -> dict[str, str]:
    """The environment without the GIT_* variables of a hook that runs the tests."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    script = root / "scripts" / "test" / "run_tests.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    for args in (
        ["init", "-q"],
        ["add", "."],
        [*IDENTITY, "commit", "-q", "--no-verify", "-m", "base"],
        ["branch", "base"],
    ):
        subprocess.run(["git", *args], cwd=root, env=_env(), check=True)
    return root


def _run(
    repo: Path, *args: str, base: str = "base"
) -> subprocess.CompletedProcess[str]:
    fake = repo.parent / "fake_pytest"
    fake.write_text('#!/usr/bin/env bash\nprintf "ARG: %s\\n" "$@"\n', newline="\n")
    fake.chmod(0o755)
    return subprocess.run(
        [
            BASH,
            (repo / "scripts/test/run_tests.sh").as_posix(),
            "--changed",
            "--no-sync-check",
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**_env(), "RUN_TESTS_PYTEST": fake.as_posix(), "RUN_TESTS_BASE": base},
        timeout=60,
        check=False,
    )


def _selected(result: subprocess.CompletedProcess[str]) -> list[str]:
    lines = result.stdout.splitlines()
    return [ln.removeprefix("ARG: ") for ln in lines if ln.startswith("ARG: ")]


@pytest.mark.parametrize(
    ("changed", "selected"),
    [
        (
            "search/ranker.py",
            [
                "tests/unit/test_from_package.py",
                "tests/unit/test_import.py",
                "tests/unit/test_lines.py",
                "tests/unit/test_patch.py",
            ],
        ),
        (
            "search/__init__.py",
            [
                "tests/unit/test_from_package.py",
                "tests/unit/test_import.py",
                "tests/unit/test_lines.py",
                "tests/unit/test_namesake.py",
                "tests/unit/test_other_lines.py",
            ],
        ),
        ("scripts/tool.sh", ["tests/unit/test_tool.py"]),
        ("tests/unit/test_tool.py", ["tests/unit/test_tool.py"]),
        ("tests/unit/test_new.py", ["tests/unit/test_new.py"]),
        (
            "tests/slow_integration/test_slow.py",
            ["tests/slow_integration/test_slow.py"],
        ),
        ("tests/unit/conftest.py", ["tests/unit"]),
        ("tests/conftest.py", ["tests/unit"]),
        ("tests/unit/test_é.py", ["tests/unit/test_é.py"]),
    ],
    ids=[
        "module",
        "top-level-package",
        "script",
        "test",
        "new-test",
        "slow-test",
        "conftest",
        "root-conftest-without-slow-tests",
        "non-ascii-name",
    ],
)
def test_changed_selects_the_tests_that_name_the_file(repo, changed, selected):
    (repo / changed).write_text("# changed\n", encoding="utf-8")

    assert _selected(_run(repo)) == selected


def test_changed_finds_a_test_with_a_non_ascii_name(repo):
    test = repo / "tests/unit/test_é.py"
    test.write_text("import search.ranker\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, env=_env(), check=True)
    subprocess.run(
        ["git", *IDENTITY, "commit", "-q", "--no-verify", "-m", "test"],
        cwd=repo,
        env=_env(),
        check=True,
    )
    (repo / "search/ranker.py").write_text("# changed\n", encoding="utf-8")

    assert "tests/unit/test_é.py" in _selected(_run(repo, base="HEAD"))


def test_changed_runs_a_path_argument_when_no_test_names_the_change(repo):
    (repo / "notes.txt").write_text("changed\n", encoding="utf-8")

    result = _run(repo, "-q", "tests/unit/test_tool.py::test_a")

    assert _selected(result) == ["-q", "tests/unit/test_tool.py::test_a"]


def test_changed_runs_nothing_when_no_test_names_the_change(repo):
    """Without this, pytest would get no path and run every test."""
    (repo / "notes.txt").write_text("changed\n", encoding="utf-8")

    result = _run(repo, "-q")

    assert result.returncode == 0
    assert _selected(result) == []
    assert "no test names a file" in result.stdout


def test_changed_stops_when_the_base_is_unknown(repo):
    result = _run(repo, base="origin/nothing")

    assert result.returncode == 1
    assert "no common commit with origin/nothing" in result.stderr
