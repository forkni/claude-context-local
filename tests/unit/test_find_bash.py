"""tests/helpers/bash.py: the shell-script tests start Git's bash, not the one of WSL."""

import re
import shutil
import sys
from pathlib import Path

import pytest

from tests.helpers.bash import find_bash


TESTS = Path(__file__).resolve().parents[1]
BARE_BASH = re.compile(r"""\[\s*["']bash["']\s*,""")


@pytest.mark.parametrize(
    "git",
    ["cmd/git.exe", "bin/git.exe", "mingw64/bin/git.exe"],
    ids=["cmd", "bin", "mingw64"],
)
def test_windows_takes_the_bash_of_git(tmp_path, monkeypatch, git):
    for name in ("System32/bash.exe", "Git/bin/bash.exe", f"Git/{git}"):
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


def test_windows_without_git_has_no_bash(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", {"bash": "C:/Windows/System32/bash.exe"}.get)

    assert find_bash() is None


def test_no_test_starts_bash_by_its_bare_name():
    """Only the monthly Windows job would see it: there it is the bash of WSL."""
    bare = [
        path.relative_to(TESTS).as_posix()
        for path in sorted(TESTS.rglob("*.py"))
        if BARE_BASH.search(path.read_text(encoding="utf-8"))
    ]
    assert bare == [], "use tests.helpers.bash.find_bash()"
