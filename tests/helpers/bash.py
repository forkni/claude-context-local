"""The bash that the shell-script tests start."""

import shutil
import sys
from pathlib import Path


def find_bash() -> str | None:
    """Return the full path of a bash that can run the repo's scripts, or None.

    On Windows, ``subprocess`` looks for a bare ``"bash"`` in System32 before PATH. The
    ``bash.exe`` there starts WSL, which has no Linux on the CI runner and does not know
    ``D:/...`` paths. So take the bash of Git for Windows, next to the ``git`` on PATH.
    The ``git`` of MSYS2 or Cygwin gives None, and the tests skip.
    """
    if sys.platform != "win32":
        return shutil.which("bash")
    git = shutil.which("git")
    if git is None:
        return None
    # git is in cmd/, bin/, <architecture>/bin/ or, in a git hook or alias,
    # <architecture>/libexec/git-core/ of the Git folder. The architecture was mingw64 up to
    # Git 2.55 and is ucrt64 now, so do not go by its name. cmd/git.exe marks the folder.
    for folder in Path(git).parents[1:4]:
        bash = folder / "bin" / "bash.exe"
        if bash.is_file() and (folder / "cmd" / "git.exe").is_file():
            return str(bash)
    return None
