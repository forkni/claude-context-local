"""tests/helpers/bash.py: the shell-script tests start Git's bash, not the one of WSL."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers.bash import find_bash


TESTS = Path(__file__).resolve().parents[1]
BARE_BASH = re.compile(r"""\[\s*["']bash["']\s*,""")


@pytest.mark.parametrize(
    "git",
    [
        "cmd/git.exe",
        "bin/git.exe",
        "mingw64/bin/git.exe",
        "ucrt64/bin/git.exe",
        "mingw64/libexec/git-core/git.exe",
    ],
    ids=["cmd", "bin", "mingw64", "ucrt64", "git-core"],
)
def test_windows_takes_the_bash_of_git(tmp_path, monkeypatch, git):
    names = ["System32/bash.exe", "Git/bin/bash.exe", "Git/cmd/git.exe", f"Git/{git}"]
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    found = {
        "bash": str(tmp_path / "System32/bash.exe"),
        "git": str(tmp_path / "Git" / git),
    }
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", found.get)

    assert find_bash() == str(tmp_path / "Git/bin/bash.exe")


@pytest.mark.skipif(os.environ.get("CI") != "true", reason="a PC can have no bash")
def test_ci_has_a_bash_that_runs():
    """Without one, the shell-script tests skip, and the job is green with no check."""
    bash = find_bash()
    assert bash is not None
    done = subprocess.run([bash, "-c", "echo ok"], capture_output=True, timeout=60)
    assert done.stdout.split() == [b"ok"]


def test_windows_without_git_has_no_bash(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", {"bash": "C:/Windows/System32/bash.exe"}.get)

    assert find_bash() is None


@pytest.mark.parametrize(
    ("git", "other"),
    [
        ("MinGit/cmd/git.exe", "bin/bash.exe"),
        ("Other/ucrt64/bin/git.exe", "Other/bin/bash.exe"),
    ],
    ids=["mingit", "no-cmd-folder"],
)
def test_windows_git_without_its_own_bash_has_no_bash(
    tmp_path, monkeypatch, git, other
):
    """A bash in reach does not count when its folder is not Git for Windows."""
    git, other = tmp_path / "apps" / git, tmp_path / "apps" / other
    for path in (git, other):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", {"git": str(git)}.get)

    assert find_bash() is None


@pytest.mark.parametrize(
    ("code", "flagged"),
    [
        ('run(["bash", script])', True),
        ("run([\n    'bash',\n    script])", True),
        ("run([BASH, script])", False),
        ('which("bash")', False),
        ('["bash.exe", script]', False),
    ],
    ids=["list", "list-over-lines", "helper", "which", "other-name"],
)
def test_bare_bash_pattern(code, flagged):
    assert bool(BARE_BASH.search(code)) is flagged


def test_no_test_starts_bash_by_its_bare_name():
    """The list form only: ``["bash", ...]``, as all the shell-script tests have it.

    Only the monthly Windows job would see it: there it is the bash of WSL.
    """
    bare = [
        path.relative_to(TESTS).as_posix()
        for path in sorted(TESTS.rglob("*.py"))
        if path.name != Path(__file__).name  # the samples above
        and BARE_BASH.search(path.read_text(encoding="utf-8"))
    ]
    assert bare == [], "use tests.helpers.bash.find_bash()"
