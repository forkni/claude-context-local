"""The paths Git ignores under a project root, asked from Git itself.

``PathFilter`` (search/filters.py) uses this so that build output, test runs
and local copies that a project already lists in ``.gitignore`` stay out of the
index (ADR-0097). Git does the matching, so nested ``.gitignore`` files,
negations, ``.git/info/exclude`` and the user's global excludes all count, and
a tracked file is never reported, even when a pattern matches it.

Every failure (no Git, no repository, an error, a timeout) gives an empty set:
the project is then filtered as if this module did not exist.
"""

import logging
import os
import subprocess
from pathlib import Path


logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 30
# Set by Git for its hooks; they would point the calls below at another repository.
_REPO_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
)


def _git(repo: Path, *args: str) -> list[str] | None:
    """NUL-separated output of a read-only Git command, or None when it fails."""
    env = {k: v for k, v in os.environ.items() if k not in _REPO_ENV}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        # core.fsmonitor can name a program: never run one from an indexed repo.
        completed = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=_TIMEOUT_SECONDS,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("[GIT_IGNORE] git failed in %s: %s", repo, exc)
        return None
    if completed.returncode != 0:
        logger.warning(
            "[GIT_IGNORE] git failed in %s (exit %d): %s",
            repo,
            completed.returncode,
            completed.stderr.decode("utf-8", "replace").strip()[:200],
        )
        return None
    return [p for p in os.fsdecode(completed.stdout).split("\0") if p]


def _repo_top(path: Path) -> Path | None:
    """The nearest folder at or above *path* that holds a ``.git`` entry."""
    return next((p for p in (path, *path.parents) if (p / ".git").exists()), None)


def git_ignored_paths(root: Path) -> frozenset[str]:
    """Ignored paths under *root*, relative to it, with forward slashes.

    A folder that is ignored as a whole is one entry, without its contents.
    Checked-out submodules are included, each with its own rules.
    """
    top = _repo_top(root)
    if top is None:
        return frozenset()
    listed = _git(
        root,
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--directory",
        "-z",
    )
    # "./": an outer repository ignores the project folder itself. The user
    # chose to index it, so that rule does not apply.
    if listed is None or "./" in listed:
        return frozenset()

    ignored = {p.rstrip("/") for p in listed}
    if (top / ".gitmodules").exists():
        for entry in _git(root, "ls-files", "--stage", "-z") or []:
            meta, _, sub = entry.partition("\t")
            # 160000 = gitlink. Not checked out -> no .git -> nothing to ask.
            if meta.startswith("160000 ") and (root / sub / ".git").exists():
                ignored |= {f"{sub}/{p}" for p in git_ignored_paths(root / sub)}
    return frozenset(ignored)
