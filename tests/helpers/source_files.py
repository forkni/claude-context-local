"""The repo's own non-test Python files, for ownership gates that scan source."""

import subprocess
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[2]


def production_py_files(root: Path = _REPO_ROOT) -> list[str]:
    """List ``root``'s non-test ``.py`` files as sorted posix paths.

    Asks git for tracked plus untracked-but-not-ignored files, so a new file is
    scanned before its first commit while ignored scratch (``.venv/``, source
    copies under ``tmp/``) never is.

    Args:
        root: Top directory of a git work tree.

    Returns:
        Paths relative to ``root``, without ``tests/``, ``_archive/`` and
        dot-directories.

    Raises:
        subprocess.CalledProcessError: ``root`` is not in a git work tree. A
            gate must fail then, not pass on an empty list.
    """
    listed = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            "*.py",
        ],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return sorted(
        path
        for path in set(listed.split("\0"))
        if path
        and not path.startswith((".", "tests/", "_archive/"))
        and (root / path).is_file()
    )
