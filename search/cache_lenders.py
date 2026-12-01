"""Find the cache lenders of a project: its checkout family's embedding caches.

A git worktree of an indexed repository is a project of its own, with its own
model directory, yet almost all of its embedding documents equal the main
checkout's (hyprzero, 2026-11-29: 99% of the cache keys). The chunk-embedding
cache of every other member of the checkout family is a **cache lender**: the
project copies vectors out of it and never writes to it (ADR-0094).

The family comes from git's own records, read as files (no ``git`` process):

- ``<checkout>/.git`` is a directory: the main checkout.
- ``<checkout>/.git`` is a file ``gitdir: <main>/.git/worktrees/<name>``: a
  linked worktree. ``<that dir>/commondir`` names the shared ``.git``.
- ``<shared .git>/worktrees/<name>/gitdir`` names each worktree's ``.git``.

Each member maps to a model directory through ``project_info.json``, among the
directories next to the project's own that end in the same model slug and
dimension. Everything here is read-only and fail-soft: a cache problem must
never fail an index, so any error means "no lenders".
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from embeddings.chunk_cache import CACHE_FILE_NAME


logger = logging.getLogger(__name__)

_GITDIR_PREFIX = "gitdir:"


def _same_path(path: Path) -> str:
    """A comparable form of *path*: absolute, no symlinks, case-folded on Windows."""
    return os.path.normcase(os.path.realpath(path))


def _read_gitdir(git_file: Path) -> Path | None:
    """The directory a ``.git`` file points at, or None if it is not one."""
    try:
        text = git_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith(_GITDIR_PREFIX):
        return None
    target = Path(text[len(_GITDIR_PREFIX) :].strip())
    return target if target.is_absolute() else git_file.parent / target


def _common_git_dir(checkout: Path) -> Path | None:
    """The shared ``.git`` directory of *checkout*'s repository, or None."""
    dot_git = checkout / ".git"
    if dot_git.is_dir():
        return dot_git
    gitdir = _read_gitdir(dot_git)
    if gitdir is None:
        return None
    try:
        common = (gitdir / "commondir").read_text(encoding="utf-8").strip()
    except OSError:
        # A submodule's gitdir has no commondir: it is a repository of its own,
        # stored inside its parent's .git, and no member of the parent's family.
        return None
    common_dir = Path(common)
    if not common_dir.is_absolute():
        # git writes "../..": normalise it, or ``.parent`` is not the checkout.
        common_dir = Path(os.path.normpath(gitdir / common_dir))
    return common_dir


def checkout_family(checkout: Path) -> list[Path]:
    """The other checkouts of *checkout*'s git repository: main first, then worktrees.

    Empty when *checkout* is not the root of a git checkout or has no siblings.
    A recorded worktree whose directory is gone stays in the list: its cache
    can outlive it and still holds valid vectors.
    """
    common = _common_git_dir(checkout)
    if common is None:
        return []
    members = [common.parent]
    worktrees = common / "worktrees"
    try:
        names = sorted(p.name for p in worktrees.iterdir() if p.is_dir())
    except OSError:
        names = []
    for name in names:
        dot_git = _read_gitdir_record(worktrees / name / "gitdir")
        if dot_git is not None:
            members.append(dot_git.parent)
    own = _same_path(checkout)
    seen = {own}
    family = []
    for member in members:
        key = _same_path(member)
        if key not in seen:
            seen.add(key)
            family.append(member)
    return family


def _read_gitdir_record(record: Path) -> Path | None:
    """The ``<worktree>/.git`` path stored in ``worktrees/<name>/gitdir``.

    With git's ``worktree.useRelativePaths`` the stored path is relative to the
    record's directory.
    """
    try:
        text = record.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text:
        return None
    target = Path(text)
    if not target.is_absolute():
        target = Path(os.path.normpath(record.parent / target))
    return target


def _model_suffix(model_dir_name: str) -> str | None:
    """``_{model_slug}_{dimension}d`` of a model directory name, or None.

    The name is ``{project_name}_{project_hash}_{model_slug}_{dimension}d``
    (``search.storage_layout.MODEL_DIR_TEMPLATE``). Neither a model slug nor
    a dimension holds ``_``, so the last two fields are the suffix.
    """
    parts = model_dir_name.rsplit("_", 2)
    if len(parts) != 3 or not parts[2].endswith("d"):
        return None
    return f"_{parts[1]}_{parts[2]}"


def _project_path(model_dir: Path) -> Path | None:
    try:
        info = json.loads((model_dir / "project_info.json").read_text(encoding="utf-8"))
        return Path(info["project_path"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def find_cache_lenders(index_dir: Path) -> list[Path]:
    """The cache lenders of the project whose index directory is *index_dir*.

    Args:
        index_dir: ``<model directory>/index`` of the project being indexed.

    Returns:
        Existing ``chunk_embeddings.bin`` files of the other members of the
        project's checkout family that are indexed with the same model and
        dimension: the main checkout's first, then the worktrees' by name.
        Empty on any problem.
    """
    try:
        model_dir = Path(index_dir).parent
        suffix = _model_suffix(model_dir.name)
        project = _project_path(model_dir)
        if suffix is None or project is None:
            return []
        family = checkout_family(project)
        if not family:
            return []
        order = {_same_path(member): rank for rank, member in enumerate(family)}
        ranked: list[tuple[int, Path]] = []
        for candidate in model_dir.parent.iterdir():
            if candidate == model_dir or not candidate.name.endswith(suffix):
                continue
            candidate_project = _project_path(candidate)
            if candidate_project is None:
                continue
            rank = order.get(_same_path(candidate_project))
            cache_file = candidate / "index" / CACHE_FILE_NAME
            if rank is not None and cache_file.is_file():
                ranked.append((rank, cache_file))
        return [cache_file for _, cache_file in sorted(ranked)]
    except Exception:  # noqa: BLE001 - fail-soft: a cache problem must never fail an index
        logger.info("[CHUNK_CACHE] Cache lender lookup failed", exc_info=True)
        return []
