"""Turn the number(s) typed at a launcher project picker into project rows.

STANDALONE - stdlib only, like ``list_projects_parseable.py``.

``start_mcp_server.cmd`` writes the picker list (``list_projects_parseable.py``
output, ``index|name|path|models|scip|index_status``) to a temp file, shows it,
and passes that same file and the user's raw answer here, so the numbers always
match what the user saw.

The answer may hold several numbers separated by commas and/or whitespace
(``1,3,5``, ``1 3 5``, ``1, 3 5``). Duplicates are dropped; the typed order is
kept. Output is one ``name|path|models`` line per chosen project, plus a fourth
field ``on``/``off`` with ``--rust-scip``: ``call_graph.rust_scip`` for the
project's storage folder of the configured embedding model (the folder
``tools/scip_index.py`` writes the SCIP table into).

Exit codes: 0 = rows printed; 1 = invalid answer (``[ERROR]`` on stderr);
2 = cancelled (empty answer or ``0``).
"""

from __future__ import annotations

import argparse
import locale
import os
import re
import sys
from pathlib import Path

import list_projects_parseable
import project_status


EXIT_OK = 0
EXIT_INVALID = 1
EXIT_CANCEL = 2
# EmbeddingConfig.model_name's dataclass default (search/config.py); used when
# neither CLAUDE_EMBEDDING_MODEL nor the config file names a model.
DEFAULT_MODEL = "BAAI/bge-m3"
_SEPARATORS = re.compile(r"[,\s]+")


class SelectionError(ValueError):
    """The answer names no valid project selection."""


def read_rows(list_file: Path) -> dict[str, list[str]]:
    """Picker rows by their number, fields split on ``|``.

    The file is redirected Python stdout: UTF-8 in UTF-8 mode, else the locale
    encoding, so try UTF-8 first.
    """
    raw = list_file.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode(locale.getpreferredencoding(False), errors="replace")
    rows: dict[str, list[str]] = {}
    for line in text.splitlines():
        fields = line.rstrip("\r").split("|")
        if len(fields) >= 4 and fields[0].strip():
            rows[fields[0].strip()] = fields
    return rows


def parse_choice(raw: str, rows: dict[str, list[str]], *, single: bool) -> list[str]:
    """Row numbers named by ``raw``, deduplicated, in typed order.

    Raises:
        SelectionError: a token is not a listed number, ``0`` is mixed with
            other numbers, or ``single`` is set and more than one is named.
    """
    tokens = [t for t in _SEPARATORS.split(raw.strip()) if t]
    if tokens == ["0"]:
        return []
    chosen: list[str] = []
    for token in tokens:
        if token == "0":
            raise SelectionError("0 cancels; do not mix it with project numbers")
        if not token.isdigit():
            raise SelectionError(f"'{token}' is not a project number")
        number = str(int(token))
        if number not in rows:
            raise SelectionError(f"there is no project number {token}")
        if number not in chosen:
            chosen.append(number)
    if single and len(chosen) > 1:
        raise SelectionError("this action takes one project; type one number")
    return chosen


def configured_model() -> str:
    """The embedding model the server would load, without importing ``search``."""
    env = os.environ.get("CLAUDE_EMBEDDING_MODEL")
    if env:
        return env
    paths = project_status._load("_launcher_config_paths", "search/config_paths.py")
    if paths is None:
        return DEFAULT_MODEL
    config = project_status._read_json(Path(paths.resolve_config_path())) or {}
    return str((config.get("embedding") or {}).get("model_name") or DEFAULT_MODEL)


def rust_scip_for(project_path: str, projects: dict[str, dict], model: str) -> bool:
    """``call_graph.rust_scip`` for the project's ``model`` storage folder; False if none."""
    for path, info in projects.items():
        if not project_status._same_path(path, project_path):
            continue
        for model_dir in info["dirs"]:
            data = project_status._read_json(model_dir / "project_info.json") or {}
            if data.get("embedding_model") == model:
                return project_status.rust_scip_enabled(model_dir)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--list", required=True, help="picker list file")
    parser.add_argument("--choice", default="", help="the user's raw answer")
    parser.add_argument(
        "--single", action="store_true", help="refuse more than one project"
    )
    parser.add_argument(
        "--rust-scip",
        action="store_true",
        help="add call_graph.rust_scip (on/off) as a fourth field",
    )
    args = parser.parse_args(argv)

    rows = read_rows(Path(args.list))
    try:
        chosen = parse_choice(args.choice, rows, single=args.single)
    except SelectionError as exc:
        print(f"[ERROR] Invalid selection: {exc}.", file=sys.stderr)
        return EXIT_INVALID
    if not chosen:
        return EXIT_CANCEL

    projects: dict[str, dict] = {}
    model = ""
    if args.rust_scip:
        projects = list_projects_parseable.collect_projects(
            list_projects_parseable.get_storage_dir()
        )
        model = configured_model()
    for number in chosen:
        _, name, path, models = rows[number][:4]
        line = f"{name}|{path}|{models}"
        if args.rust_scip:
            line += "|on" if rust_scip_for(path, projects, model) else "|off"
        print(line)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
