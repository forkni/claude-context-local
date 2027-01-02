"""The bash that the shell-script tests start."""

import shutil
import sys
from pathlib import Path


def find_bash() -> str | None:
    """Return the full path of a bash that can run the repo's scripts, or None.

    On Windows, ``subprocess`` looks for a bare ``"bash"`` in System32 before PATH. The
    ``bash.exe`` there starts WSL, which has no Linux on the CI runner and does not know
    ``D:/...`` paths. So take the bash of Git for Windows, next to the ``git`` on PATH.
    """
    if sys.platform != "win32":
        return shutil.which("bash")
    git = shutil.which("git")
    if git is None:
        return None
    # cmd/, bin/ or mingw64/bin/ in the Git folder. Higher up, a bin/bash.exe is not Git's.
    for folder in Path(git).parents[:3]:
        bash = folder / "bin" / "bash.exe"
        if bash.is_file():
            return str(bash)
    return None
