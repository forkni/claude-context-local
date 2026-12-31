"""Resolver protocol, ResolvedEdge, and shared helpers for the call-graph pipeline.

Architecture — two namespaces
------------------------------
The resolver pipeline chains multiple static-analysis backends at increasing accuracy.
There are **two distinct confidence namespaces** that must not be conflated:

``confidence`` (tag attribute on graph edges)
    Qualitative label produced by the AST chunking pass: ``"exact"``,
    ``"recovered"``, or ``"ambiguous"``.  Written via
    ``graph_storage.add_call_edge`` during chunking.  These are *not* numeric
    scores and are *not* compared against :class:`ResolverConfidence` thresholds.

``resolver_confidence`` (numeric score on graph edges)
    Numeric precedence written by the resolver pipeline (Stage 1–3 below).
    Edges without this attribute default to ``0.0``, so *every* resolver reliably
    upgrades them via the keep-max merge in :func:`run_resolvers`.

Resolver ladder (``resolver_confidence`` values; see :class:`ResolverConfidence`)::

    pyan wildcard (0.60)  →  pyan (0.75)  →  libcst (0.90)  →  lsp (0.98)

*AST edges* ride a separate ``add_call_edge`` / ``extract_calls`` rail and are
written during chunking — they are not :class:`CallEdgeResolver` instances and
do not participate in the keep-max merge.  The pipeline only manages the
*additional* resolvers that run at full-index time:

- **PyanResolver** (Stage 1)  — whole-project name resolution; GPL-2.0 optional extra.
  Wildcard fan-out edges (``expand_unknowns``) get :attr:`ResolverConfidence.PYAN_WILDCARD`.
- **LibCSTResolver** (Stage 2) — ``FullyQualifiedNameProvider``; MIT, permissive.
- **LSPResolver** (Stage 3)   — basedpyright JSON-RPC call hierarchy; requested by default
  (``lsp_enabled=True``), no-ops unless the ``[lsp]`` extra is installed.

Each resolver emits :class:`ResolvedEdge` instances.  :func:`run_resolvers` merges all
edges from all available resolvers by ``(caller_id, callee_id)`` key, keeping the
highest-confidence version of each edge.

Shared file-collection helpers (previously duplicated in ``external_call_graph.py``)
are also here so that Stage 2/3 resolvers can reuse them without import cycles.
"""

from __future__ import annotations

import ast
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable


if TYPE_CHECKING:  # pragma: no mutate — always False at runtime; AddNot equivalent
    pass  # mypy/pyright stubs only


# ---------------------------------------------------------------------------
# Core data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedEdge:
    """A call-graph edge with provenance metadata.

    Attributes:
        caller_id: Raw store-key chunk_id of the caller
            (e.g. ``"pkg/mod.py:10-20:function:fn"``).
        callee_id: Raw store-key chunk_id of the callee.
        line: Line number of the callee's *definition* (0 if unknown).
        is_method: True if the caller is a method variant
            (METHOD / STATICMETHOD / CLASSMETHOD).
        source: Resolver that produced this edge:
            ``"ast"`` | ``"pyan"`` | ``"libcst"`` | ``"lsp"``.
        confidence: Numeric precedence for this resolver (higher = more trusted).
            Used by :func:`run_resolvers` to pick the authoritative version when
            multiple resolvers produce an edge for the same (caller, callee) pair.
        called: False when the caller only names the callee, as in
            ``Thread(target=self._run)``. Such an edge is stored as ``"ambiguous"``.
    """

    caller_id: str
    callee_id: str
    line: int
    is_method: bool
    source: str
    confidence: float
    called: bool = True


# ---------------------------------------------------------------------------
# Confidence constants — single source of truth for all resolvers
# ---------------------------------------------------------------------------


class ResolverConfidence:
    """Numeric ``resolver_confidence`` values for each resolver stage.

    These are the authoritative constants; each resolver imports the
    appropriate value rather than hard-coding a float literal.

    Ladder (ascending precision)::

        PYAN_WILDCARD (0.60) — pyan ``expand_unknowns`` fan-out edges
        PYAN          (0.75) — pyan whole-project name resolution
        LIBCST        (0.90) — LibCST ``FullyQualifiedNameProvider``
        LSP           (0.98) — basedpyright type-inference call hierarchy
    """

    PYAN_WILDCARD: float = (
        0.60  # pragma: no mutate — numeric constant, consumed by external resolvers
    )
    """pyan ``expand_unknowns`` wildcard fan-out: lower-confidence speculative edges."""

    PYAN: float = (
        0.75  # pragma: no mutate — numeric constant, consumed by external resolvers
    )
    """pyan whole-project name resolution."""

    LIBCST: float = (
        0.90  # pragma: no mutate — numeric constant, consumed by external resolvers
    )
    """LibCST ``FullyQualifiedNameProvider`` cross-module resolution."""

    LSP: float = (
        0.98  # pragma: no mutate — numeric constant, consumed by external resolvers
    )
    """basedpyright type-inference–level call hierarchy."""


# Maps each resolver's ``name`` to the PyPI extra that installs its optional
# dependency, so the unavailability message below tells the user the right
# thing to install instead of a hardcoded "[callgraph]" for every resolver
# (pyan/libcst live in the ``callgraph`` extra; lsp is its own ``lsp`` extra).
RESOLVER_INSTALL_EXTRAS: dict[str, str] = {
    "pyan": "callgraph",
    "libcst": "callgraph",
    "lsp": "lsp",
}


# ---------------------------------------------------------------------------
# Resolver protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class CallEdgeResolver(Protocol):
    """Protocol that all call-edge resolvers must satisfy.

    The injection seam (:class:`~search.index_write_stage.IndexWriteStage`)
    only depends on this protocol — it never imports resolver internals.
    Concrete implementations: ``PyanResolver``, ``LibCSTResolver``,
    ``LSPResolver``.
    """

    name: str
    """Short resolver name: ``"ast"`` | ``"pyan"`` | ``"libcst"`` | ``"lsp"``."""

    base_confidence: float
    """Default precedence weight for edges produced by this resolver."""

    def available(self) -> bool:
        """Return True if the resolver's optional dependency is present.

        Must not raise — on import error or missing binary, return False
        and log once at INFO level.
        """
        ...

    def resolve(
        self,
        project_root: Path,
        raw_line_map: dict[str, list[tuple[int, int, str]]],
        logger: logging.Logger,
        # Annotation only: PEP 563 postpones it, so it is never evaluated.
        py_files: list[str] | None = None,  # pragma: no mutate
    ) -> list[ResolvedEdge]:
        """Run the resolver and return call edges.

        Args:
            project_root: Absolute path to the project root.
            raw_line_map: Per-file sorted ``(start, end, raw_chunk_id)`` list,
                built with ``normalize=False`` so ids match graph node keys.
            logger: Logger for progress and warning messages.
            py_files: Pre-gathered/scoped/validated absolute ``.py`` paths (see
                :func:`prepare_scoped_files`). When supplied, the resolver must
                use these directly instead of recomputing its own scope —
                :func:`run_resolvers` hoists this computation once for all
                resolvers. When ``None`` (the default), the resolver computes
                its own scope exactly as before, so direct callers (e.g.
                ``build_call_edges``) are unaffected.

        Returns:
            List of :class:`ResolvedEdge`.  The injection seam filters edges
            whose endpoints are not in the graph; this method need not do so.

        Contract:
            Must never raise — catch all resolver errors and log them.
            Return an empty list on failure.
        """
        ...


# ---------------------------------------------------------------------------
# Shared file-collection helpers (reused by all resolvers)
# ---------------------------------------------------------------------------


def gather_py_files(project_root: Path) -> list[str]:
    """Collect .py files under *project_root*, excluding noise directories.

    Excluded: virtualenv (``.venv``), test directories (``tests/``, ``test/``),
    hidden directories (starting with ``"."``), and ``__pycache__``.

    Args:
        project_root: Absolute path to the project root.

    Returns:
        Sorted list of absolute path strings.
    """
    files: list[str] = []
    for p in project_root.rglob("*.py"):
        if not _in_noise_dir(p.relative_to(project_root)):
            files.append(str(p))
    return sorted(files)


def _in_noise_dir(relpath: Path) -> bool:
    """Return True if a directory of *relpath* is excluded from resolver scope."""
    excluded_segments = {".venv", "tests", "test", "__pycache__"}
    return any(
        part in excluded_segments or part.startswith(".")
        for part in relpath.parts[:-1]  # skip file name itself
    )


def scope_to_indexed_files(
    py_files: list[str],
    indexed_relpaths: set[str],
    project_root: Path,
) -> list[str]:
    """Filter *py_files* to those that appear in *indexed_relpaths*.

    Prevents injection of edges for files outside the index (install trees,
    ``Scripts/``, ``site-packages/``).

    Args:
        py_files: Absolute .py file paths to filter.
        indexed_relpaths: Relative paths (forward-slash, project-relative) of
            files present in the metadata index.
        project_root: Project root for computing relative paths.

    Returns:
        Filtered list of absolute paths — same relative order as *py_files*.
    """
    scoped: list[str] = []
    for fn in py_files:
        try:
            rel = str(Path(fn).resolve().relative_to(project_root)).replace("\\", "/")
            if rel in indexed_relpaths:
                scoped.append(fn)
        except ValueError:
            pass  # outside project_root — skip silently
    return scoped


def validate_py_files(
    py_files: list[str],
    logger: logging.Logger,
    source_name: str = "RESOLVER",
) -> list[str]:
    """Filter *py_files* to those that pass ``ast.parse``.

    One unparseable file (e.g. a TouchDesigner YAML-in-``.py`` config) must
    not abort edge injection for the whole project.

    Args:
        py_files: Absolute .py file paths to validate.
        logger: Logger for warning messages about skipped files.
        source_name: Upper-cased resolver name used in log prefixes.

    Returns:
        Subset of *py_files* that are syntactically valid Python.
    """
    parseable: list[str] = []
    for fn in py_files:
        try:
            # utf-8-sig strips a leading BOM if present and is byte-identical
            # to plain utf-8 decoding for BOM-less files — without it, a BOM
            # left at position 0 makes ast.parse raise SyntaxError, silently
            # dropping the file from every resolver's scoped file list.
            source = Path(fn).read_text(encoding="utf-8-sig", errors="replace")
            ast.parse(source, filename=fn)
            parseable.append(fn)
        except SyntaxError as exc:
            logger.warning(
                "[%s] Skipping unparseable file %s: %s", source_name, fn, exc
            )
        except (OSError, ValueError) as exc:
            logger.warning("[%s] Skipping unreadable file %s: %s", source_name, fn, exc)
    return parseable


# ---------------------------------------------------------------------------
# Shared resolver preamble
# ---------------------------------------------------------------------------


def prepare_scoped_files(
    project_root: Path,
    raw_line_map: dict[str, list[tuple[int, int, str]]],
    logger: logging.Logger,
    source_name: str,
    # Annotation only: PEP 563 postpones it, so it is never evaluated.
) -> list[str] | None:  # pragma: no mutate
    """Gather, scope, and validate .py files for a call-edge resolver pass.

    This is the identical 5-step preamble shared by PyanResolver, LibCSTResolver,
    and LSPResolver: gather all .py files → scope to indexed files → early-return
    on empty → validate with ast.parse → early-return on empty again.

    Args:
        project_root: Absolute path to the project root.
        raw_line_map: Per-file sorted ``(start, end, raw_chunk_id)`` list; used to
            scope files to those present in the index.  Pass an empty dict to skip
            scoping (all gathered files are kept).
        logger: Logger for progress and warning messages.
        source_name: Resolver tag used in log prefixes (e.g. ``"PYAN"``).

    Returns:
        Validated list of absolute ``.py`` paths ready for analysis, or ``None``
        if the resolver pass should be skipped (no files gathered or no parseable
        files after validation).
    """
    py_files = gather_py_files(project_root)
    if raw_line_map:
        py_files = scope_to_indexed_files(
            py_files, set(raw_line_map.keys()), project_root
        )
    if not py_files:
        # Quiet for a project with no Python. An indexed .py file that is in
        # scope yet matched nothing on disk is a fault, so that one warns.
        lost = any(
            rel.endswith(".py") and not _in_noise_dir(Path(rel)) for rel in raw_line_map
        )
        log = logger.warning if lost else logger.info
        log("[%s] No indexed .py files under %s — skipping", source_name, project_root)
        return None
    py_files = validate_py_files(py_files, logger, source_name=source_name)
    if not py_files:
        logger.warning(
            "[%s] No parseable .py files remain — skipping edge injection", source_name
        )
        return None
    return py_files


# ---------------------------------------------------------------------------
# Merge / orchestration
# ---------------------------------------------------------------------------


def _resolve_in_subprocess(
    resolver: CallEdgeResolver,
    project_root: Path,
    raw_line_map: dict[str, list[tuple[int, int, str]]],
    # Annotation only: PEP 563 postpones it, so it is never evaluated.
    py_files: list[str] | None,  # pragma: no mutate
    log_level: int,
) -> list[ResolvedEdge]:
    """Process-pool entry point for CPU-bound resolvers (pyan, LibCST).

    Must stay a module-level function — Windows' spawn-only multiprocessing
    pickles callables by import path, so a closure or bound-method-of-a-local
    object would fail to submit. The parent's ``logging.Logger`` is never
    passed across the process boundary either: its ancestor loggers can carry
    ``Handler`` objects holding a ``threading.RLock``, which pickle rejects,
    so the child builds its own logger by name instead — and, since the child
    otherwise has no handlers at all (logging is configured once, as an
    import side effect in ``mcp_server/server.py``, which this worker never
    imports), :func:`utils.progress.configure_child_logging` gives it one so
    its progress lines actually reach the console instead of being dropped.
    ``log_level`` is a plain int (unlike a ``Logger``) so it survives the
    pickling that submitting this function to the pool requires.
    """
    import logging

    from utils.progress import configure_child_logging, silence_torch_dynamo_logs

    configure_child_logging(log_level)
    child_logger = logging.getLogger(f"{__name__}.subprocess.{resolver.name}")
    try:
        return resolver.resolve(project_root, raw_line_map, child_logger, py_files)
    finally:
        # After the work: torch (if the worker imported it) is loaded by now,
        # so the level sticks until the worker's atexit hooks run.
        silence_torch_dynamo_logs()


def run_resolvers(
    resolvers: list[CallEdgeResolver],
    project_root: Path,
    raw_line_map: dict[str, list[tuple[int, int, str]]],
    logger: logging.Logger,
    *,
    # Annotation only: PEP 563 postpones it, so it is never evaluated.
    ran: list[str] | None = None,  # pragma: no mutate
) -> dict[tuple[str, str], ResolvedEdge]:
    """Run each available resolver and merge edges by maximum confidence.

    Available resolvers are dispatched *concurrently* — ``PyanResolver`` and
    ``LibCSTResolver`` (pure Python, CPU-bound) each get their own child
    process so they no longer serialize against each other on the GIL; the
    I/O-bound LSP resolver (waiting on the ``basedpyright-langserver``
    subprocess) stays on a thread, where it already overlapped with them
    without needing process isolation. Dispatch is keyed on the *concrete*
    resolver class (not ``resolver.name``, which test doubles can set freely)
    so only the real pyan/libcst implementations pay the process-spawn cost.
    Results are then merged **serially**, iterating resolvers in *ascending*
    ``base_confidence`` order, so higher-confidence resolvers overwrite
    lower-confidence entries for the same ``(caller_id, callee_id)`` pair —
    this preserves the exact tie-break semantics of the old strictly-serial
    implementation regardless of which future finishes first.

    The shared ``gather → scope → validate`` file-list preamble
    (:func:`prepare_scoped_files`) is computed **once here** instead of once
    per resolver, and passed to each resolver's ``resolve(..., py_files=...)``.
    When it comes back empty, no resolver is dispatched.

    Args:
        resolvers: Resolver instances in any order; sorted internally by
            ``base_confidence`` before execution.
        project_root: Passed through to each resolver's ``resolve()`` call.
        raw_line_map: Passed through to each resolver's ``resolve()`` call.
        logger: Logger for per-resolver progress messages.
        ran: When given, receives the name of each resolver that was dispatched
            and returned, in merge order.  Unavailable, skipped and failed
            resolvers are left out.

    Returns:
        Dict keyed by ``(caller_id, callee_id)`` → highest-confidence
        :class:`ResolvedEdge`.  When two resolvers produce equal confidence for
        the same pair, the first (lower-precedence) value is kept.
    """
    import traceback
    from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor

    from utils.observability import wrap_in_context

    # Deferred import: both modules import FROM this one at their top level,
    # so importing them at this module's top level would cycle.
    from .external_call_graph import PyanResolver
    from .libcst_call_graph import LibCSTResolver

    process_isolated_classes = (PyanResolver, LibCSTResolver)

    merged: dict[tuple[str, str], ResolvedEdge] = {}

    # Sort ascending so higher-confidence resolvers overwrite lower-confidence
    # ones; filter to available() up-front so the preamble below is skipped
    # entirely when every resolver is unavailable.
    available_resolvers: list[CallEdgeResolver] = []
    for resolver in sorted(resolvers, key=lambda r: r.base_confidence):
        if resolver.available():
            available_resolvers.append(resolver)
        else:
            extra = RESOLVER_INSTALL_EXTRAS.get(resolver.name, "callgraph")
            logger.info(
                "[RESOLVERS] %s resolver unavailable (optional dep missing) — "
                "install '[%s]' extra for higher-recall cross-module edges",
                resolver.name,
                extra,
            )

    if not available_resolvers:
        return merged

    # Hoisted once for all resolvers (was previously recomputed identically by
    # each of pyan/libcst/lsp). None must end the call here: a resolver given
    # py_files=None recomputes its own scope, and pyan/libcst would first pay
    # for a child process. prepare_scoped_files has already logged why.
    py_files = prepare_scoped_files(project_root, raw_line_map, logger, "RESOLVERS")
    if py_files is None:
        return merged
    logger.info(
        "[RESOLVERS] Dispatching %d resolver(s) over %d file(s)...",
        len(available_resolvers),
        len(py_files),
    )

    process_resolvers = [
        r for r in available_resolvers if isinstance(r, process_isolated_classes)
    ]
    thread_resolvers = [
        r for r in available_resolvers if not isinstance(r, process_isolated_classes)
    ]

    process_executor: ProcessPoolExecutor | None = None
    thread_executor: ThreadPoolExecutor | None = None
    try:
        futures_by_resolver: dict[CallEdgeResolver, Future] = {}

        if process_resolvers:
            process_executor = ProcessPoolExecutor(max_workers=len(process_resolvers))
            log_level = logger.getEffectiveLevel()
            for resolver in process_resolvers:
                try:
                    futures_by_resolver[resolver] = process_executor.submit(
                        _resolve_in_subprocess,
                        resolver,
                        project_root,
                        raw_line_map,
                        py_files,
                        log_level,
                    )
                except Exception:  # noqa: BLE001 - resilience: a submit failure (e.g. a broken process pool) must not take down thread-pool resolvers submitted below
                    logger.warning(
                        "[RESOLVERS] %s resolver failed to submit (non-fatal):\n%s",
                        resolver.name,
                        traceback.format_exc(),
                    )

        if thread_resolvers:
            thread_executor = ThreadPoolExecutor(max_workers=len(thread_resolvers))
            for resolver in thread_resolvers:
                futures_by_resolver[resolver] = thread_executor.submit(
                    wrap_in_context(resolver.resolve),
                    project_root,
                    raw_line_map,
                    logger,
                    py_files,
                )

        # Collected in the same ascending-confidence order the resolvers were
        # submitted in, so merge precedence is unaffected by which finishes
        # first or which pool (thread vs process) ran it.
        for resolver in available_resolvers:
            future = futures_by_resolver.get(resolver)
            if future is None:
                # Already logged above — submit() itself failed for this resolver.
                continue
            try:
                edges = future.result()
            except Exception:  # noqa: BLE001 - resilience: an optional resolver failing must not break the overall call-graph build
                logger.warning(
                    "[RESOLVERS] %s resolver failed (non-fatal):\n%s",
                    resolver.name,
                    traceback.format_exc(),
                )
                continue

            if ran is not None:
                ran.append(resolver.name)

            added = upgraded = dropped_equal = dropped_lower = (
                0  # pragma: no mutate — logging counters only; value doesn't affect logic
            )
            for edge in edges:
                key = (edge.caller_id, edge.callee_id)
                existing = merged.get(key)
                if existing is None:
                    merged[key] = edge
                    added += 1  # pragma: no mutate — logging counter
                elif edge.confidence > existing.confidence:
                    merged[key] = edge
                    upgraded += 1  # pragma: no mutate — logging counter
                elif edge.confidence == existing.confidence:
                    # Different signature than dropped_lower: two resolvers
                    # agreeing on precedence for the same pair may indicate a
                    # resolver-ordering issue worth investigating, whereas the
                    # first (lower-precedence) value is deliberately kept.
                    dropped_equal += 1  # pragma: no mutate — logging counter
                else:
                    # Correct behaviour — a lower-confidence resolver's edge
                    # for a pair a higher-confidence resolver already covered.
                    dropped_lower += 1  # pragma: no mutate — logging counter

            logger.info(
                "[RESOLVERS] %s: %d edges → added=%d, upgraded=%d, "
                "dropped_equal=%d, dropped_lower=%d (total merged so far: %d)",
                resolver.name,
                len(edges),
                added,
                upgraded,
                dropped_equal,
                dropped_lower,
                len(merged),
            )
    finally:
        # Do not use the bare `with ThreadPoolExecutor(...)` / `with
        # ProcessPoolExecutor(...)` form — __exit__ calls shutdown(wait=True),
        # which can deadlock against uninterruptible pure-Python resolver
        # loops (see VERSION_HISTORY). cancel_futures=True is a no-op for
        # already-running/finished futures; every future above is already
        # resolved (or logged as failed) by this point.
        if process_executor is not None:
            process_executor.shutdown(wait=False, cancel_futures=True)
        if thread_executor is not None:
            thread_executor.shutdown(wait=False, cancel_futures=True)

    return merged
