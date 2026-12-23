#!/usr/bin/env python
"""Exact dense search: faiss-cpu flat against a torch CUDA matmul, read-only.

Question (BM25 postings plan, Part C): once BM25 scoring is fast, the flat
FAISS scan is the slower retrieval leg on a large index. Is an exact search on
the GPU worth a follow-up plan? The bar was set before the first measurement.
While the listwise reranker is loaded and running, at the largest index, an arm
must be at least ``MIN_SPEEDUP`` times faster than the control (p50, one
query), use under ``MAX_EXTRA_VRAM_GB`` of extra VRAM, and return the same
top-``DEPTH`` set as the control for every query.

Stored indexes are only read. No product code changes.

Usage:
    .venv/Scripts/python.exe -m scripts.benchmark.probe_gpu_dense \
        --project claude-context-local --project hyprzero
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import faiss
import numpy as np
import torch

from evaluation.index_locator import storage_root
from scripts.benchmark.probe_faiss_index_params import (
    _project_index_paths,
    _timeit,
    load_project_vectors,
)
from search.config import get_search_config
from search.neural_reranker import create_reranker
from search.reranker import SearchResult


_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


DEPTH = 210  # dense leg depth at the default k
BATCHES = (1, 35)  # single query, multi-hop batch
EQUALITY_QUERIES = 200
MIN_SPEEDUP = 5.0
MAX_EXTRA_VRAM_GB = 1.0
RERANK_CANDIDATES = 50

SearchFn = Callable[[np.ndarray], tuple[np.ndarray, np.ndarray]]


def _gpu_search(matrix: torch.Tensor) -> SearchFn:
    """Build an exact inner-product search over ``matrix`` (on the GPU)."""

    def search(queries: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        with torch.inference_mode():
            batch = torch.from_numpy(queries).to(matrix.device, matrix.dtype)
            scores, ids = torch.topk(batch @ matrix.T, DEPTH, dim=1)
            return scores.float().cpu().numpy(), ids.cpu().numpy()

    return search


def _latency(search: SearchFn, queries: np.ndarray, reps: int) -> dict[str, Any]:
    return {
        f"nq{n}": _timeit(partial(search, queries[:n].copy()), reps) for n in BATCHES
    }


def _agreement(
    control: tuple[np.ndarray, np.ndarray], arm: tuple[np.ndarray, np.ndarray]
) -> dict[str, Any]:
    """Compare one arm's top-``DEPTH`` with the control's, query by query."""
    control_scores, control_ids = control
    arm_scores, arm_ids = arm
    overlaps = []
    moved = 0
    largest_diff = 0.0
    for c_scores, c_ids, a_scores, a_ids in zip(
        control_scores, control_ids, arm_scores, arm_ids, strict=True
    ):
        overlaps.append(len(set(c_ids.tolist()) & set(a_ids.tolist())) / DEPTH)
        moved += int(np.sum(c_ids != a_ids))
        by_id = dict(zip(c_ids.tolist(), c_scores.tolist(), strict=True))
        for doc, score in zip(a_ids.tolist(), a_scores.tolist(), strict=True):
            if doc in by_id:
                largest_diff = max(largest_diff, abs(by_id[doc] - score))
    return {
        "queries_with_same_set": int(sum(o == 1.0 for o in overlaps)),
        "queries": len(overlaps),
        "min_set_overlap": round(min(overlaps), 4),
        "mean_positions_moved": round(moved / len(overlaps), 2),
        "largest_score_diff": float(f"{largest_diff:.2e}"),
    }


class _RerankLoad:
    """Run the listwise reranker in a loop on a second thread."""

    def __init__(self, reranker: Any, candidates: list[SearchResult]) -> None:
        self._reranker = reranker
        self._candidates = candidates
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.calls = 0

    def _run(self) -> None:
        while not self._stop.is_set():
            self._reranker.rerank("where is the search index loaded", self._candidates)
            self.calls += 1

    def __enter__(self) -> _RerankLoad:
        self._thread.start()
        while self.calls == 0 and self._thread.is_alive():
            time.sleep(0.05)
        if not self._thread.is_alive():
            raise RuntimeError("reranker thread died before the first call")
        return self

    def __exit__(self, exc_type: object, *_exc: object) -> None:
        # The thread stops only on the event or on an error, so a dead thread
        # here means that some timings ran without the load.
        died = not self._thread.is_alive()
        self._stop.set()
        self._thread.join(timeout=60)
        if died and exc_type is None:
            raise RuntimeError("reranker thread died during the measurement")


def _rerank_candidates(index_path: Path) -> list[SearchResult]:
    """Real chunk texts from the index next to ``index_path``."""
    docs_path = index_path.parent / "bm25" / "bm25_docs.json"
    with open(docs_path, encoding="utf-8") as handle:
        data = json.load(handle)
    step = max(1, len(data["documents"]) // RERANK_CANDIDATES)
    return [
        SearchResult(chunk_id=chunk_id, score=0.0, metadata={"bm25_text": text})
        for chunk_id, text in zip(
            data["doc_ids"][::step][:RERANK_CANDIDATES],
            data["documents"][::step][:RERANK_CANDIDATES],
            strict=True,
        )
    ]


def probe_project(
    name: str, path: Path, reps: int, reranker: Any, candidates: list[SearchResult]
) -> dict[str, Any]:
    """Measure every arm on one stored index, alone and under rerank load."""
    vectors, info = load_project_vectors(path)
    rng = np.random.default_rng(0)
    picks = rng.choice(len(vectors), size=EQUALITY_QUERIES, replace=False)
    queries = vectors[picks].copy()

    flat = faiss.IndexFlatIP(vectors.shape[1])
    flat.add(vectors)

    def control(batch: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return flat.search(batch, DEPTH)

    truth = control(queries)
    arms: dict[str, dict[str, Any]] = {
        "faiss_cpu": {"alone": _latency(control, queries, reps)}
    }
    matrices: dict[str, torch.Tensor] = {}
    for label, dtype in (("fp32", torch.float32), ("fp16", torch.float16)):
        torch.cuda.empty_cache()
        base = torch.cuda.memory_allocated()
        torch.cuda.reset_peak_memory_stats()
        start = time.perf_counter()
        matrix = torch.from_numpy(vectors).to("cuda", dtype)
        torch.cuda.synchronize()
        upload_s = time.perf_counter() - start
        search = _gpu_search(matrix)
        search(queries[: max(BATCHES)])
        peak = torch.cuda.max_memory_allocated() - base
        arms[label] = {
            "upload_s": round(upload_s, 3),
            "extra_vram_gb": round(peak / 1024**3, 3),
            "alone": _latency(search, queries, reps),
            "agreement": _agreement(truth, search(queries)),
        }
        matrices[label] = matrix

    with _RerankLoad(reranker, candidates) as load:
        arms["faiss_cpu"]["under_rerank"] = _latency(control, queries, reps)
        for label, matrix in matrices.items():
            arms[label]["under_rerank"] = _latency(_gpu_search(matrix), queries, reps)
    rerank_calls = load.calls
    matrices.clear()
    torch.cuda.empty_cache()

    cpu_p50 = arms["faiss_cpu"]["under_rerank"]["nq1"]["p50_ms"]
    for label in ("fp32", "fp16"):
        arm = arms[label]
        speedup = cpu_p50 / arm["under_rerank"]["nq1"]["p50_ms"]
        agreement = arm["agreement"]
        arm["speedup_under_rerank_nq1"] = round(speedup, 1)
        arm["meets_bar"] = bool(
            speedup >= MIN_SPEEDUP
            and arm["extra_vram_gb"] < MAX_EXTRA_VRAM_GB
            and agreement["queries_with_same_set"] == agreement["queries"]
        )
    return {
        "project": name,
        "vectors": info["ntotal"],
        "dim": info["d"],
        "rerank_calls_during_load": rerank_calls,
        "arms": arms,
    }


def _report(results: list[dict[str, Any]]) -> str:
    lines = [
        "# GPU dense probe: faiss-cpu flat against torch CUDA matmul",
        "",
        f"Date: {datetime.now():%Y-%m-%d}. GPU: {torch.cuda.get_device_name(0)}. "
        f"torch {torch.__version__}. faiss {faiss.__version__}, "
        f"{faiss.omp_get_max_threads()} threads. Depth {DEPTH}.",
        "",
        "| Project (vectors) | Arm | nq=1 alone p50/p95 ms | nq=1 under rerank "
        "p50/p95 ms | nq=35 under rerank p50/p95 ms | extra VRAM GB | same set | "
        "positions moved | max score diff | meets bar |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for result in results:
        for label, arm in result["arms"].items():
            alone = arm["alone"]["nq1"]
            one = arm["under_rerank"]["nq1"]
            many = arm["under_rerank"]["nq35"]
            agreement = arm.get("agreement")
            same = (
                f"{agreement['queries_with_same_set']}/{agreement['queries']} "
                f"(min {agreement['min_set_overlap']})"
                if agreement
                else "control"
            )
            lines.append(
                f"| {result['project']} ({result['vectors']:,}) | {label} "
                f"| {alone['p50_ms']}/{alone['p95_ms']} "
                f"| {one['p50_ms']}/{one['p95_ms']} "
                f"| {many['p50_ms']}/{many['p95_ms']} "
                f"| {arm.get('extra_vram_gb', '-')} | {same} "
                f"| {agreement['mean_positions_moved'] if agreement else '-'} "
                f"| {agreement['largest_score_diff'] if agreement else '-'} "
                f"| {arm.get('meets_bar', '-')} |"
            )
    lines += [
        "",
        f"Bar, set before the run: at the largest index, under rerank load, at "
        f"least {MIN_SPEEDUP:g}x faster than faiss_cpu (p50, nq=1), under "
        f"{MAX_EXTRA_VRAM_GB:g} GB extra VRAM, and the same top-{DEPTH} set for "
        "every query. The embedder was not loaded during the run.",
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    """Run the probe and write the JSON and Markdown results."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--project",
        action="append",
        required=True,
        help="Substring of a stored project directory name. Repeatable.",
    )
    parser.add_argument("--reps", type=int, default=100)
    parser.add_argument(
        "--report",
        default=str(
            _PROJECT_ROOT / "evaluation" / f"GPU_DENSE_PROBE_{datetime.now():%Y%m%d}.md"
        ),
    )
    args = parser.parse_args()

    stored = _project_index_paths(storage_root())
    selected: list[tuple[str, Path]] = []
    for wanted in args.project:
        matches = [name for name in stored if name.startswith(wanted)]
        if len(matches) != 1:
            parser.error(
                f"{len(matches)} stored indexes start with {wanted!r}, need one: "
                f"{matches}"
            )
        selected.append((wanted, stored[matches[0]]))

    reranker = create_reranker(get_search_config().reranker)
    candidates = _rerank_candidates(selected[0][1])
    results = [
        probe_project(name, path, args.reps, reranker, candidates)
        for name, path in selected
    ]

    report = _report(results)
    Path(args.report).write_text(report, encoding="utf-8")
    raw = (
        _PROJECT_ROOT
        / "benchmark_results"
        / f"gpu_dense_probe_{datetime.now():%Y%m%d_%H%M%S}.json"
    )
    raw.parent.mkdir(exist_ok=True)
    raw.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(report)
    print(f"raw: {raw}")


if __name__ == "__main__":
    main()
