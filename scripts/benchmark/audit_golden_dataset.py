#!/usr/bin/env python
"""Audit golden-dataset chunk IDs against the live index (read-only).

Every golden ID (``expected``, ``expected_primary``, ``relevance_grades``) is
normalized with :func:`evaluation.metrics.normalize_chunk_id` and checked for
membership in the normalized live-index ID set. Unresolvable golds silently cap
recall (the denominator counts them but no retrieved chunk can ever match), so
this audit should be re-run after any refactor or chunker change that reshapes
the index — it exists to keep the dataset from drifting silently again.

CLEAN (every gold ID resolves) says nothing about whether a gold's *content*
is still accurate — a gold can resolve to a real symbol whose file has since
been rewritten around it (new co-equal siblings added, body changed) without
the ID itself going stale. As a second, non-blocking signal, the audit also
warns when a gold's source file has changed since the dataset's own last
commit — a hint that the gold list for that file may deserve a re-read, not
proof that it's wrong.

A third, non-blocking signal compares the connection questions ("what calls X")
with the call graph: a direct answer that has no label, and a grade 3 label that
has no link at all. The graph can be wrong too, so read the code before you
change a label.

Note on ``split_block`` golds: ``dedup_key`` rewrites ``split_block`` → the
parent-kind (``method``/``function``) only for 4-part IDs carrying a line
range. Live index IDs always carry line ranges, golden IDs never do — so a
3-part golden ``split_block:X`` can never match, even when the live index
still chunks that symbol as a split_block. Store golds in parent-kind form.

Usage:
    .venv/Scripts/python.exe scripts/benchmark/audit_golden_dataset.py \
        [--dataset evaluation/golden_dataset.json ...] [--metadata-db PATH]

Exit code 0 when every gold resolves in every dataset, 1 otherwise. The
churned-file warning and the graph comparison never affect the exit code.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import networkx as nx


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evaluation.index_locator import (  # noqa: E402
    find_index,
    load_call_graph,
    paths_for,
)
from evaluation.metrics import normalize_chunk_id  # noqa: E402
from search.metadata import MetadataStore  # noqa: E402


DEFAULT_DATASETS = [
    "evaluation/golden_dataset.json",
    "evaluation/golden_dataset_expanded.json",
]


# A question about a widely used helper has a sample of its callers as labels.
_MAX_SHOWN = 5
_QUESTIONS = (
    ("callees", re.compile(r"what does (\S+) call\b")),
    ("subclasses", re.compile(r"what classes inherit from (\S+)")),
    ("callers", re.compile(r"what (?:\w+ )?calls? (\S+)")),
)


def connection_question(text: str) -> tuple[str, str] | None:
    """The kind of connection that a question asks for, and its symbol."""
    for kind, pattern in _QUESTIONS:
        match = pattern.match(text)
        if match:
            return kind, match.group(1)
    return None


def _name(node: str) -> str:
    return node.rsplit(":", 1)[-1]


def _is_guess(data: dict) -> bool:
    # A link that only pyan found is often an attribute, not a call.
    return (
        data.get("confidence") == "ambiguous" or data.get("resolver_source") == "pyan"
    )


def _subclasses(graph: nx.MultiDiGraph, symbol: str) -> set[str]:
    """Subclasses of *symbol*, and their subclasses."""
    found: set[str] = set()
    parents = {symbol}
    while parents:
        children = {
            source
            for source, target, edge in graph.edges(data="type")
            if edge == "inherits" and _name(target) in parents
        } - found
        found |= children
        parents = {_name(child) for child in children}
    return found


def graph_answers(
    graph: nx.MultiDiGraph, kind: str, symbol: str
) -> tuple[set[str], set[str]]:
    """Normalized ids that the graph links to *symbol*: the sure ones, and all."""
    if kind == "subclasses":
        found = {normalize_chunk_id(node) for node in _subclasses(graph, symbol)}
        return found, found
    sure: set[str] = set()
    every: set[str] = set()
    for source, target, data in graph.edges(data=True):
        edge = data.get("type")
        nodes: list[str] = []
        # A call to a bare name is one that the graph could not bind to a function.
        if edge == "calls" and ":" in target:
            if kind == "callers" and _name(target) == symbol:
                nodes = [source]
            elif kind == "callees" and _name(source) == symbol:
                nodes = [target]
        elif edge == "instantiates" and kind == "callees" and _name(source) == symbol:
            nodes = [n for n in graph if ":" in n and _name(n) == _name(target)]
        ids = {normalize_chunk_id(node) for node in nodes}
        every |= ids
        if not _is_guess(data):
            sure |= ids
    return sure, every


def label_differences(
    query: dict, sure: set[str], every: set[str]
) -> tuple[list[str], list[str]]:
    """Sure answers without a label, and grade 3 labels that the graph does not have."""
    grades = {
        normalize_chunk_id(gid): grade
        for gid, grade in (query.get("relevance_grades") or {}).items()
    }
    top = {gid for gid, grade in grades.items() if grade == 3}
    return sorted(sure - grades.keys()), sorted(top - every)


def report_connections(queries: list[dict], graph: nx.MultiDiGraph) -> None:
    """Print where the labels of the connection questions and the graph differ."""
    for query in queries:
        if query.get("category") != "D":
            continue
        question = connection_question(query["query"])
        if question is None:
            print(f"  {query['id']}: question form not known, not compared")
            continue
        unlabelled, no_edge = label_differences(query, *graph_answers(graph, *question))
        if unlabelled or no_edge:
            print(
                f"  WARN: {query['id']} differs from the call graph: {query['query']}"
            )
        for gid in unlabelled[:_MAX_SHOWN]:
            print(f"    direct answer without a label: {gid}")
        if len(unlabelled) > _MAX_SHOWN:
            print(f"    ... and {len(unlabelled) - _MAX_SHOWN} more without a label")
        for gid in no_edge:
            print(f"    grade 3 label without a direct link: {gid}")


def gold_ids(query: dict) -> set[str]:
    """All golden chunk IDs referenced by a query entry (incl. F-anchor)."""
    ids: set[str] = set(query.get("expected", []))
    ids.update(query.get("expected_primary", []))
    ids.update((query.get("relevance_grades") or {}).keys())
    anchor = query.get("anchor_chunk_id")
    if anchor:
        ids.add(anchor)
    return ids


def dataset_last_commit(dataset_path: Path, project_root: Path) -> str | None:
    """SHA of the dataset file's own last commit, or None (not tracked / no git)."""
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%H", "--", str(dataset_path)],
            cwd=project_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    sha = result.stdout.strip()
    return sha or None


def churned_files_since(
    commit: str, file_paths: set[str], project_root: Path
) -> set[str]:
    """Subset of *file_paths* with commits after *commit* (working tree included)."""
    if not file_paths:
        return set()
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", commit, "--", *sorted(file_paths)],
            cwd=project_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return set()
    changed = {line.strip().replace("\\", "/") for line in result.stdout.splitlines()}
    return {fp for fp in file_paths if fp.replace("\\", "/") in changed}


def audit_dataset(
    dataset_path: Path,
    index_ids: set[str],
    raw_ids: list[str],
    project_root: Path,
    graph: nx.MultiDiGraph | None,
) -> int:
    """Report unresolvable golds for one dataset file; return their count."""
    data = json.loads(dataset_path.read_text(encoding="utf-8"))
    queries = data["queries"]
    stale_total = 0
    stale_queries = 0
    gold_files_by_query: dict[str, set[str]] = {}
    for query in queries:
        missing = sorted(
            gid for gid in gold_ids(query) if normalize_chunk_id(gid) not in index_ids
        )
        gold_files_by_query[query["id"]] = {
            gid.split(":")[0] for gid in gold_ids(query)
        }
        if not missing:
            continue
        stale_queries += 1
        stale_total += len(missing)
        grades = query.get("relevance_grades") or {}
        print(f"  {query['id']} [{query.get('category', '?')}] {query['query'][:70]}")
        for gid in missing:
            primary = " PRIMARY" if gid in query.get("expected_primary", []) else ""
            anchor = " ANCHOR" if gid == query.get("anchor_chunk_id") else ""
            print(f"    STALE grade={grades.get(gid)}{primary}{anchor}  {gid}")
            for candidate in suggest_candidates(gid, raw_ids):
                print(f"      -> candidate: {candidate}")
    status = (
        "CLEAN"
        if stale_total == 0
        else f"{stale_total} stale golds in {stale_queries} queries"
    )
    print(f"{dataset_path}: {len(queries)} queries — {status}")

    last_commit = dataset_last_commit(dataset_path, project_root)
    if last_commit is not None:
        all_gold_files = set().union(*gold_files_by_query.values())
        churned = churned_files_since(last_commit, all_gold_files, project_root)
        if churned:
            affected = sorted(
                qid for qid, files in gold_files_by_query.items() if files & churned
            )
            print(
                f"  WARN: {len(churned)} gold-referenced file(s) changed since "
                f"this dataset's last commit ({last_commit[:8]}) — "
                f"{len(affected)} quer(y/ies) may need a re-read: "
                f"{', '.join(affected)}"
            )
            for path in sorted(churned):
                print(f"    -> {path}")

    if graph is not None:
        report_connections(queries, graph)
    return stale_total


def suggest_candidates(stale_id: str, raw_ids: list[str], limit: int = 4) -> list[str]:
    """Same-file, same-trailing-symbol live chunks (normalized) as retarget hints."""
    file_part = stale_id.split(":")[0]
    symbol = stale_id.split(":")[-1].split(".")[-1]
    candidates = {
        normalize_chunk_id(rid)
        for rid in raw_ids
        if rid.split(":")[0].replace("\\", "/") == file_part
        and rid.split(":")[-1].split(".")[-1] == symbol
    }
    return sorted(candidates)[:limit]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dataset",
        action="append",
        help=f"Dataset JSON to audit (repeatable; default: {DEFAULT_DATASETS})",
    )
    parser.add_argument("--project", default=".", help="Project root (default: .)")
    parser.add_argument(
        "--metadata-db",
        help="Explicit path to the live index metadata.db (overrides auto-detect)",
    )
    args = parser.parse_args()

    project_root = Path(args.project).resolve()
    if args.metadata_db:
        db_path = Path(args.metadata_db)
    else:
        config = json.loads(
            (project_root / "search_config.json").read_text(encoding="utf-8")
        )
        model_name = config["embedding"]["model_name"]
        try:
            db_path = find_index(project_root.name, model_slug=model_name).metadata_db
        except LookupError as exc:
            print(f"ERROR: metadata.db not found (looked via {project_root}): {exc}")
            return 2
    if not db_path.exists():
        print(f"ERROR: metadata.db not found: {db_path}")
        return 2

    store = MetadataStore(db_path)
    raw_ids = [chunk_id for chunk_id, _ in store.items()]
    index_ids = {normalize_chunk_id(chunk_id) for chunk_id in raw_ids}
    try:
        graph = load_call_graph(paths_for(db_path.parent.parent)).graph
    except LookupError as exc:
        graph = None
        print(f"  no call graph, connection questions not compared: {exc}")
    print(f"Live index: {db_path}")
    print(f"  {len(raw_ids)} chunks, {len(index_ids)} normalized IDs\n")

    datasets = args.dataset or DEFAULT_DATASETS
    total_stale = 0
    for dataset in datasets:
        dataset_path = project_root / dataset
        if not dataset_path.exists():
            print(f"ERROR: dataset not found: {dataset_path}")
            return 2
        total_stale += audit_dataset(
            dataset_path, index_ids, raw_ids, project_root, graph
        )
        print()

    return 0 if total_stale == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
