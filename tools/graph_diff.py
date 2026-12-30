#!/usr/bin/env python3
"""Compare the chunks and call graph that two versions of the code make of a project.

Use it to see what a change in chunking or call resolution does on real code,
before any reindex. ``build`` chunks the files that Git tracks and links their
calls in memory. It reads no index and writes only the file it is given. ``diff``
compares two such files.

Only the tiers that read the source take part: pyan, LibCST, the Python language
server and SCIP run in an index pass, not here. The figures are therefore for
comparison, not the figures of an index.

``build --code`` imports and runs the code of that checkout.

Usage::

    # old code: a second checkout, for example a Git worktree of the base branch
    python tools/graph_diff.py build D:/code/project old.json --code ../base
    python tools/graph_diff.py build D:/code/project new.json
    python tools/graph_diff.py diff old.json new.json --samples 8
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: (source, relation, target) -> the confidences of the edges between them.
_Edges = dict[tuple[str, str, str], list[str]]


def _tracked_files(project: Path, exclude: list[str]) -> list[str]:
    """Paths of the files that Git tracks in *project*, without *exclude* folders."""
    listed = subprocess.run(
        ["git", "-C", str(project), "ls-files", "-z"], capture_output=True, check=True
    )
    skip = tuple(folder.replace("\\", "/").strip("/") + "/" for folder in exclude)
    paths = listed.stdout.decode("utf-8").split("\0")
    return [p for p in paths if p and not p.startswith(skip)]


def _head(project: Path) -> str | None:
    """The commit that *project* is at, or None before its first commit."""
    found = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "--verify", "-q", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return found.stdout.strip() or None


def build(
    project: Path, code: Path, config: Path, exclude: list[str]
) -> dict[str, Any]:
    """Chunks and edges that the checkout *code* makes of *project*.

    *config* is the ``search_config.json`` to use. Each checkout has its own or
    none, and its settings change the chunks (``enable_td_network_indexing``).
    """
    sys.path.insert(0, str(code))
    from search import config_paths

    config_paths.CONFIG_PATH_CANDIDATES[:] = [str(config)]
    from chunking.multi_language_chunker import MultiLanguageChunker
    from embeddings.embedder import CodeEmbedder
    from graph.graph_storage import CodeGraphStorage
    from search.graph_integration import GraphIntegration

    chunker = MultiLanguageChunker(root_path=str(project))
    rows: dict[str, Any] = {}
    for path in _tracked_files(project, exclude):
        if not chunker.is_supported(path) or not (project / path).is_file():
            continue
        for chunk in chunker.chunk_file(str(project / path)):
            chunk_id = (chunk.chunk_id or "").replace("\\", "/")
            rows[chunk_id] = CodeEmbedder._build_chunk_metadata(chunk)
    with tempfile.TemporaryDirectory() as folder:
        storage = CodeGraphStorage("graph_diff", storage_dir=Path(folder))
        graph = GraphIntegration.from_storage(storage)
        for chunk_id, metadata in rows.items():
            graph.add_chunk(chunk_id, metadata)
        graph.resolve_call_edges(SimpleNamespace(get_chunk_metadata=rows.get))
        edges = [
            [u, str(data.get("type")), v, str(data.get("confidence", ""))]
            for u, v, data in storage.graph.edges(data=True)
        ]
    chunks = {
        chunk_id: [
            row["name"],
            row.get("has_body"),
            row.get("split_part"),
            hashlib.sha256(row["content"].encode("utf-8")).hexdigest()[:12],
        ]
        for chunk_id, row in rows.items()
    }
    settings = config.read_bytes() if config.is_file() else b""
    return {
        "code": str(code),
        "project": str(project),
        "commit": _head(project),
        "config": hashlib.sha256(settings).hexdigest()[:12] if settings else None,
        "chunks": chunks,
        "edges": edges,
    }


def symbol_key(node: str) -> str:
    """*node* without its lines and kind, which a change in chunking can move.

    A node that is no chunk (``startswith``) is its own key.
    """
    parts = node.split(":", 3)
    if len(parts) < 3 or not parts[1].replace("-", "").isdigit():
        return node
    return f"{parts[0]}:{parts[3]}" if len(parts) == 4 else f"{parts[0]}:({parts[2]})"


def _by_symbol(result: dict[str, Any]) -> _Edges:
    edges: _Edges = defaultdict(list)
    for source, relation, target, confidence in result["edges"]:
        edges[symbol_key(source), relation, symbol_key(target)].append(confidence)
    return {key: sorted(found) for key, found in edges.items()}


def _print_rows(sign: str, rows: list[str], samples: int) -> None:
    step = max(1, len(rows) // samples) if samples else 1
    for row in sorted(rows)[::step][:samples]:
        print(f"      {sign} {row}")


def diff(old: dict[str, Any], new: dict[str, Any], samples: int) -> None:
    """Print which chunks and edges differ between two results of :func:`build`."""
    for what in ("project", "commit", "config"):
        if old[what] != new[what]:
            print(f"[WARN] different {what}: {old[what]} and {new[what]}")
    a, b = old["chunks"], new["chunks"]
    print(f"chunks: {len(a)} -> {len(b)}")
    for sign, ids, other in (("-", a, b), ("+", b, a)):
        only = [i for i in ids if i not in other]
        kinds = Counter(i.split(":")[2] for i in only)
        print(f"   {sign} {len(only)} {dict(kinds.most_common(8))}")
        _print_rows(sign, only, samples)
    altered = [f"{i}: {a[i]} -> {b[i]}" for i in a if i in b and a[i] != b[i]]
    print(f"   same id, other name, has_body, split_part or text: {len(altered)}")
    _print_rows("~", altered, samples)

    # An edge to a chunk means more than one to a bare name.
    chunk_keys = {symbol_key(i) for i in a.keys() | b.keys()}
    olds, news = _by_symbol(old), _by_symbol(new)
    for relation in sorted({key[1] for key in olds.keys() | news.keys()}):
        x = {k: v for k, v in olds.items() if k[1] == relation}
        y = {k: v for k, v in news.items() if k[1] == relation}
        groups = {
            "-": [k for k in x if k not in y],
            "+": [k for k in y if k not in x],
            "~": [k for k in x if k in y and x[k] != y[k]],
        }
        if not any(groups.values()):
            print(f"{relation}: {len(x)}, no difference")
            continue
        print(f"{relation}: {len(x)} -> {len(y)}")
        for sign, keys in groups.items():
            to_chunk = [k for k in keys if k[2] in chunk_keys]
            print(f"   {sign} {len(keys)}, {len(to_chunk)} of them to a chunk")
            _print_rows(
                sign,
                [
                    f"{k[0]} -> {k[2]} {x.get(k, '')} {y.get(k, '')}"
                    for k in to_chunk or keys
                ],
                samples,
            )


def main(argv: list[str] | None = None) -> int:
    """Run ``build`` or ``diff``."""
    parser = argparse.ArgumentParser(
        description="Compare the chunks and call graph of two versions of the code."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("build", help="chunk a project and link its calls")
    make.add_argument("project", type=Path, help="Git checkout to chunk")
    make.add_argument("out", type=Path, help="JSON file to write")
    make.add_argument(
        "--code",
        type=Path,
        default=PROJECT_ROOT,
        help="checkout of this repository whose code does it (default: this one)",
    )
    make.add_argument(
        "--config",
        type=Path,
        default=PROJECT_ROOT / "search_config.json",
        help="settings to chunk with (default: search_config.json of this checkout, "
        "which can differ from the file that the server uses)",
    )
    make.add_argument(
        "--exclude", action="append", default=[], help="folder to leave out, repeatable"
    )
    compare = commands.add_parser("diff", help="compare two results")
    compare.add_argument("old", type=Path)
    compare.add_argument("new", type=Path)
    compare.add_argument("--samples", type=int, default=5, help="examples per group")
    args = parser.parse_args(argv)

    if args.command == "build":
        logging.disable(logging.WARNING)
        code = args.code.resolve()
        if not (code / "chunking").is_dir():
            parser.error(f"--code {code} is no checkout of this repository")
        config = args.config.resolve()
        if not config.is_file():
            print(f"[INFO] no {config}: the default settings are used")
        result = build(args.project.resolve(), code, config, args.exclude)
        args.out.write_text(json.dumps(result), encoding="utf-8")
        print(
            f"{len(result['chunks'])} chunks, {len(result['edges'])} edges: {args.out}"
        )
    else:
        old, new = (
            json.loads(path.read_text(encoding="utf-8"))
            for path in (args.old, args.new)
        )
        diff(old, new, args.samples)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
