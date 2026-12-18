"""Status lines for the launcher's project lists: SCIP table and search index.

Used by ``list_projects_parseable.py`` (project pickers in ``start_mcp_server.cmd``)
and ``list_projects_display.py`` (Project Management > List Indexed Projects).

The SCIP part is stdlib only: it loads ``search/scip_refs.py`` and
``search/config_paths.py`` by file path, so ``search/__init__.py`` (which imports
torch) never runs. The index part (:func:`index_statuses`) imports
``mcp_server.index_freshness`` lazily (about 0.3 s, torch-free), so only the
``--freshness`` flag pays for it.
"""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, TextIO


REPO_ROOT = Path(__file__).resolve().parent.parent
# Fallback parse of <project>_<hash8>_<model slug>_<dim>d: the greedy prefix
# takes the last 8-hex segment that still leaves a "<slug>_<dim>d" tail.
_MODEL_DIR = re.compile(r"\A.*_([0-9a-f]{8})_(.+?_\d+d)\Z")
INDEX_WORKERS = 4


@functools.cache
def _load(name: str, relative: str) -> ModuleType | None:
    """Import ``REPO_ROOT/relative`` as ``name`` without its package; None on failure."""
    try:
        spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relative)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    except (ImportError, OSError, SyntaxError):
        sys.modules.pop(name, None)
        return None
    return module


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(
        os.path.normpath(b)
    )


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _use_repo_modules() -> None:
    """Make the repo's own packages (``search``, ``merkle``) importable."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))


def rust_scip_enabled(model_dir: Path) -> bool:
    """``call_graph.rust_scip`` as the server would see it for this project.

    Asks ``SearchConfigManager.load_for_storage`` for the config of the project
    stored in *model_dir*: the base config file, then the folder's
    ``search_overrides.json`` (the same gates as the server). Any failure gives
    False, the dataclass default.
    """
    try:
        _use_repo_modules()
        from search.config import SearchConfigManager

        return bool(
            SearchConfigManager().load_for_storage(model_dir).call_graph.rust_scip
        )
    except Exception:  # noqa: BLE001 - optional display: any config failure -> default
        return False


def _hash_and_model_tail(model_dir: Path) -> tuple[str, str] | None:
    """``(hash8, "<model slug>_<dim>d")`` from a ``<project>_<hash8>_<slug>_<dim>d`` folder.

    The hash comes from the folder's ``project_info.json``, so neither an 8-hex
    segment in the project name nor an ``_`` in the model slug can mislead the
    split. Without a readable hash (file missing or caught mid-rewrite), the
    folder name is parsed alone, taking the last ``_<8 hex>_`` segment.
    """
    info = _read_json(model_dir / "project_info.json") or {}
    short_hash = str(info.get("project_hash", ""))
    marker = f"_{short_hash}_"
    if short_hash and marker in model_dir.name:
        return short_hash, model_dir.name.rsplit(marker, 1)[1]
    match = _MODEL_DIR.match(model_dir.name)
    return (match.group(1), match.group(2)) if match else None


def _snapshot_source(storage: Path, model_dir: Path) -> tuple[Any, str, int] | None:
    """``(SnapshotManager, model slug, dimension)`` for a model folder, or None.

    None when the folder name has no ``<slug>_<dim>d`` tail, or there is no
    ``merkle`` folder (``SnapshotManager`` would create one).
    """
    parts = _hash_and_model_tail(model_dir)
    if parts is None or not (storage / "merkle").is_dir():
        return None
    slug, _, dim = parts[1].rpartition("_")
    try:
        _use_repo_modules()
        from merkle.snapshot_manager import SnapshotManager

        return SnapshotManager(storage / "merkle"), slug, int(dim.removesuffix("d"))
    except (ImportError, OSError, ValueError):
        return None


def last_indexed(storage: Path, model_dir: Path, project_path: str) -> datetime | None:
    """``last_snapshot`` from the project's Merkle metadata (naive local time), or None."""
    source = _snapshot_source(storage, model_dir)
    if source is None:
        return None
    manager, slug, dim = source
    try:
        meta = manager.load_metadata(project_path, dim, slug)
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(meta, dict) or not _same_path(
        str(meta.get("project_path", "")), project_path
    ):
        return None
    try:
        return datetime.fromisoformat(meta["last_snapshot"])
    except (KeyError, TypeError, ValueError):
        return None


def indexed_rust_files(
    storage: Path, model_dir: Path, project_path: str
) -> frozenset[str] | None:
    """The ``.rs`` files the next reindex will hold (relative, ``/``), from the Merkle snapshot.

    Only these files reach the call graph, so only they can make the SCIP table
    stale: a git worktree or another excluded folder inside the project holds
    ``.rs`` files that the index (and so the graph) never sees. The set is the
    snapshot's ``.rs`` files plus any ``.rs`` file now on disk directly in a
    folder the snapshot holds, so a file added after the last index counts as
    new. A file in a folder the snapshot does not hold (a new folder) is left
    out until the next reindex. None when there is no snapshot (never indexed,
    or a reindex is running).
    """
    source = _snapshot_source(storage, model_dir)
    if source is None:
        return None
    manager, slug, dim = source
    try:
        dag = manager.load_snapshot(project_path, dim, slug)
        if dag is None or not _same_path(
            str(dag.root_path), str(Path(project_path).resolve())
        ):
            return None
        found: set[str] = set()
        folders: list[str] = []
        for node in dag.nodes.values():
            path = node.path.replace("\\", "/")
            if not node.is_file:
                folders.append(path)
            elif path.endswith(".rs"):
                found.add(path)
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    root = Path(project_path)
    for folder in folders:
        prefix = "" if folder in ("", ".") else folder + "/"
        try:
            with os.scandir(root / folder) as entries:
                found.update(
                    prefix + e.name
                    for e in entries
                    if e.name.endswith(".rs") and e.is_file()
                )
        except OSError:
            continue
    return frozenset(found)


def _manifest_created(model_dir: Path, scip_refs: ModuleType) -> str:
    manifest = _read_json(model_dir / scip_refs.SCIP_DIRNAME / scip_refs.MANIFEST_NAME)
    return str((manifest or {}).get("created", ""))


def scip_text(
    storage: Path, project_path: str, model_dirs: Iterable[Path]
) -> str | None:
    """SCIP status for a project (no ``SCIP:`` label), or None for a non-Rust project.

    With several model folders, the one holding the latest manifest wins.
    """
    dirs = list(model_dirs)
    if not dirs or not os.path.isdir(project_path):
        return None
    scip_refs = _load("_launcher_scip_refs", "search/scip_refs.py")
    if scip_refs is None:
        return None
    chosen = max(dirs, key=lambda d: _manifest_created(d, scip_refs))
    try:
        return scip_refs.scip_status(
            chosen / scip_refs.SCIP_DIRNAME,
            Path(project_path),
            last_indexed=last_indexed(storage, chosen, project_path),
            rust_scip=rust_scip_enabled(chosen),
            indexed=indexed_rust_files(storage, chosen, project_path),
        )
    except (OSError, ValueError, sqlite3.Error):
        return "UNREADABLE - run Make SCIP Index"


def _index_text(result: dict, path: str) -> str:
    """Status text for one ``freshness_batch`` result."""
    state = result.get("state")
    if state == "missing":
        return "PATH NOT FOUND"
    if state != "ok":
        print(
            f"[WARN] Index check failed for {path}: {result.get('message')}",
            file=sys.stderr,
        )
        return "UNKNOWN"
    verdict = result.get("verdict")
    if verdict is None:
        return "UNKNOWN"
    if verdict["index_is_current"]:
        return "CURRENT"
    pending = verdict["pending_changes"]
    return (
        f"STALE - {pending['added']} added, {pending['modified']} modified, "
        f"{pending['removed']} removed"
    )


def index_statuses(
    projects: list[tuple[str, list[tuple[str, int]]]],
) -> list[list[tuple[str, str]]]:
    """Index freshness per model, for each ``(project_path, [(model, dim), ...])``.

    Returns, in the same order, ``[(model short name, status text), ...]`` per
    project. Runs the server's Merkle check (``compute_index_freshness``,
    ADR-0058) through ``mcp_server.freshness_batch.check_many``: a process pool
    of up to ``INDEX_WORKERS``, one by one if the pool fails. Anything the
    import or the check prints goes to stderr, so stdout keeps only the
    caller's lines.
    """
    with contextlib.redirect_stdout(sys.stderr):
        try:
            if str(REPO_ROOT) not in sys.path:
                sys.path.insert(0, str(REPO_ROOT))
            import mcp_server.index_freshness  # noqa: F401 - fail fast, before any worker starts
            from mcp_server import freshness_batch
            from search.config import get_model_slug
        except Exception as exc:  # noqa: BLE001 - optional display: any import failure -> "UNKNOWN"
            print(f"[WARN] Index freshness unavailable: {exc}", file=sys.stderr)
            return [
                [(model.split("/")[-1], "UNKNOWN") for model, _dim in models]
                for _path, models in projects
            ]

        jobs = [
            (path, get_model_slug(model), dim)
            for path, models in projects
            for model, dim in models
        ]
        results = freshness_batch.check_many(jobs, workers=INDEX_WORKERS)
        texts = iter(
            [
                _index_text(result, job[0])
                for job, result in zip(jobs, results, strict=True)
            ]
        )
        return [
            [(model.split("/")[-1], next(texts)) for model, _dim in models]
            for _path, models in projects
        ]


INDEX_ROW_SEPARATOR = ";;"


def index_field(statuses: list[tuple[str, str]], *, colour: bool = False) -> str:
    """One picker field: the text after ``Index`` for each model's row.

    One model gives ``": CURRENT"``; several give ``" (A): CURRENT;; (B): STALE - ..."``,
    and the launcher prints one ``Index`` row per item (``INDEX_ROW_SEPARATOR``).
    """
    paint = colourize if colour else str
    if len(statuses) == 1:
        return f": {paint(statuses[0][1])}"
    return INDEX_ROW_SEPARATOR.join(
        f" ({name}): {paint(text)}" for name, text in statuses
    )


# Leading state word -> ANSI colour: STALE red, CURRENT blue, the rest yellow.
STATE_COLOURS = {
    "PATH NOT FOUND": "93",
    "INCOMPLETE": "93",
    "UNREADABLE": "93",
    "UNKNOWN": "93",
    "CURRENT": "94",
    "STALE": "91",
    "NONE": "93",
}


def colourize(text: str) -> str:
    """Colour the leading state word of a status text; the rest stays plain."""
    for word, code in STATE_COLOURS.items():
        if text == word or text.startswith(word + " "):
            return f"\x1b[{code}m{word}\x1b[0m{text[len(word) :]}"
    return text


def enable_ansi(stream: TextIO | None = None) -> bool:
    """True when ``stream`` (default stdout) is a console that shows ANSI colour.

    On Windows this turns on the console's virtual-terminal mode. False when
    ``NO_COLOR`` is set, the stream is not a console, or the mode cannot be set.
    """
    stream = sys.stdout if stream is None else stream
    if os.environ.get("NO_COLOR") or not getattr(stream, "isatty", lambda: False)():
        return False
    if os.name != "nt":
        return True
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
    mode = wintypes.DWORD()
    if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    vt_processing = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    if mode.value & vt_processing:
        return True
    return bool(kernel32.SetConsoleMode(handle, mode.value | vt_processing))
