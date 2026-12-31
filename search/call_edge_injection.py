"""Pure resolver-to-graph transform: inject cross-module call edges into the code graph.

Extracted from ``IndexWriteStage.inject_call_edges`` — the only part of that
class that passes the deletion test outright. Callers no longer need to know
about ``run_resolvers``, the three resolver constructors, the ``min_confidence``
floor, the confidence-precedence merge, or the ``resolver_source``-not-``source``
NetworkX trap (an edge attribute literally named ``source`` is silently
destroyed on save/load round-trip, since NetworkX node-link format reserves
``source``/``target`` as endpoint keys). They get one :class:`InjectionStats`
value back.

The config read that used to be inlined here (``get_search_config().call_graph``)
is now the ``cg_cfg`` parameter, so this function is pure with respect to
config and testable without the config singleton.
"""

from __future__ import annotations

import logging
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chunking.relationships.call_edge_resolver import CallEdgeResolver, run_resolvers
from chunking.relationships.external_call_graph import PyanResolver
from evaluation.chunk_mapping import build_line_to_chunk_map
from search.graph_view import GraphView


if TYPE_CHECKING:
    from graph.graph_storage import CodeGraphStorage
    from search.config import CallGraphConfig
    from search.metadata import MetadataStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InjectionStats:
    """Outcome of one call-edge injection pass.

    ``error`` is set (and the rest left at zero) on the two failure modes
    that used to be indistinguishable from "legitimately found nothing":
    an empty graph, or a resolver-pipeline exception.

    ``resolvers_run`` names the resolvers that ran to completion, not the
    configured ones.
    """

    injected: int = 0
    added: int = 0
    upgraded: int = 0
    skipped: int = 0
    resolvers_run: tuple[str, ...] = ()
    error: str | None = None


def inject_call_edges(
    storage: CodeGraphStorage,
    meta_store: MetadataStore,
    project_path: str,
    cg_cfg: CallGraphConfig | None,
) -> InjectionStats:
    """Inject cross-module call edges from the resolver pipeline into the code graph.

    Must run *after* the graph's nodes are populated (e.g. after
    ``add_embeddings``) and *before* the graph is persisted (e.g. before
    ``save_indices``). Multiple resolvers are merged by confidence
    precedence — a higher-confidence resolver can upgrade an edge that was
    already added by a lower-confidence one.

    Args:
        storage: Graph storage whose ``.graph`` (a NetworkX graph) holds the
            already-populated chunk nodes to connect.
        meta_store: Metadata store used to build the line-number-to-chunk map
            resolvers need to attribute calls to chunks.
        project_path: Absolute path to the project root.
        cg_cfg: Call-graph configuration (``search.config.CallGraphConfig``),
            or ``None`` to fall back to the ``pyan`` + ``libcst`` defaults.

    Returns:
        :class:`InjectionStats` describing what happened. ``injected == 0``
        does not by itself mean failure — an installation without the
        ``[callgraph]`` extra, or a project with no cross-module calls, both
        legitimately produce zero edges. Check ``error`` to distinguish a
        genuine failure from a legitimate zero.
    """
    # Loud empty-graph guard. Explicit node-count check, never truthiness —
    # CodeGraphStorage implements __len__ without __bool__, so `if not storage`
    # or `if not storage.graph` silently treats "empty" as "falsy-but-fine"
    # instead of the failure it actually is (the exact shape of a past bug).
    if GraphView(storage).node_count() == 0:
        logger.error(
            "[CALL_EDGES] Graph has zero nodes — skipping edge injection "
            "(expected populated graph nodes before injection runs)"
        )
        return InjectionStats(error="graph has zero nodes")

    try:
        total_start = time.perf_counter()

        # Build raw-id line map (normalize=False → ids match graph node keys).
        raw_line_map = build_line_to_chunk_map(meta_store, normalize=False)

        # Build the resolver list from CallGraphConfig.
        enabled_names: set[str] = (
            set(
                cg_cfg.resolvers if cg_cfg.resolvers is not None else ["pyan", "libcst"]
            )
            if cg_cfg is not None
            else {"pyan", "libcst"}
        )

        # `resolvers` governs Stages 1-2 only; Stage 3 (LSP) is governed
        # solely by the separate `lsp_enabled` bool below and is silently
        # ignored if named here (2026-08-06 config-liveness audit, D3).
        unknown_names = enabled_names - {"pyan", "libcst"}
        if unknown_names:
            if "lsp" in unknown_names:
                logger.warning(
                    "[CALL_EDGES] call_graph.resolvers contains 'lsp', which "
                    "has no effect — Stage 3 (LSP) is enabled solely via "
                    "call_graph.lsp_enabled, not the resolvers list"
                )
                unknown_names = unknown_names - {"lsp"}
            if unknown_names:
                logger.warning(
                    "[CALL_EDGES] call_graph.resolvers contains unrecognized "
                    "name(s) %s — ignored (valid: 'pyan', 'libcst')",
                    sorted(unknown_names),
                )

        resolvers: list[CallEdgeResolver] = []
        if "pyan" in enabled_names:
            resolvers.append(
                PyanResolver(
                    max_total_seconds=(
                        cg_cfg.pyan_total_timeout_seconds
                        if cg_cfg is not None
                        else 600.0
                    ),
                    seconds_per_file=(
                        cg_cfg.pyan_seconds_per_file if cg_cfg is not None else 2.5
                    ),
                    cap_seconds=(
                        cg_cfg.pyan_total_timeout_cap_seconds
                        if cg_cfg is not None
                        else 3600.0
                    ),
                )
            )
        # Stage 2 — LibCST FQN resolver (MIT, default in [callgraph] extra):
        if "libcst" in enabled_names:
            from chunking.relationships.libcst_call_graph import LibCSTResolver

            resolvers.append(
                LibCSTResolver(
                    use_pyproject_toml=(
                        cg_cfg.use_pyproject_toml if cg_cfg is not None else False
                    )
                )
            )
        # Stage 3 — basedpyright LSP resolver (requested by default; no-ops
        # unless the [lsp] extra is installed, highest accuracy):
        if cg_cfg is not None and cg_cfg.lsp_enabled:
            from chunking.relationships.lsp_call_graph import LSPResolver

            resolvers.append(
                LSPResolver(
                    timeout=cg_cfg.lsp_timeout_seconds,
                    max_total_seconds=cg_cfg.lsp_total_timeout_seconds,
                    seconds_per_chunk=cg_cfg.lsp_seconds_per_chunk,
                    cap_seconds=cg_cfg.lsp_total_timeout_cap_seconds,
                )
            )

        if not resolvers:
            logger.info("[CALL_EDGES] No resolvers configured — skipping injection")
            return InjectionStats()

        # Run all available resolvers; merge by max confidence.
        resolve_start = time.perf_counter()
        resolvers_run: list[str] = []
        merged = run_resolvers(
            resolvers,
            Path(project_path).resolve(),
            raw_line_map,
            logger,
            ran=resolvers_run,
        )
        resolve_elapsed = time.perf_counter() - resolve_start

        # Apply the resolver_confidence floor — discard edges below the
        # threshold. `resolver_confidence` is the resolver pipeline's own
        # numeric precedence value (ladder: pyan-wildcard 0.60 / pyan 0.75 /
        # libcst 0.90 / lsp 0.98 — see ResolverConfidence in
        # call_edge_resolver.py). It is a *different namespace* than the
        # qualitative `confidence` tag ("exact"/"recovered"/"ambiguous")
        # written by the AST chunking pass onto graph edges — do not conflate
        # the two when reading this log line.
        min_conf: float = cg_cfg.min_confidence if cg_cfg else 0.0
        if min_conf > 0.0:
            before = len(merged)
            merged = {k: v for k, v in merged.items() if v.confidence >= min_conf}
            dropped = before - len(merged)
            log = logger.info if dropped else logger.debug
            log(
                "[CALL_EDGES] resolver_confidence floor=%.2f: dropped %d/%d "
                "edge(s) below threshold (ladder: pyan-wildcard 0.60 / "
                "pyan 0.75 / libcst 0.90 / lsp 0.98)",
                min_conf,
                dropped,
                before,
            )

        # Inject / upgrade edges with confidence-precedence semantics.
        view = GraphView(storage)
        injected = added = upgraded = skipped = 0
        for edge in merged.values():
            caller_id = edge.caller_id
            callee_id = edge.callee_id
            if not view.contains(caller_id) or not view.contains(callee_id):
                skipped += 1
                continue

            existing_confidence = view.call_edge_confidence(caller_id, callee_id)
            if existing_confidence is None:
                storage.add_call_edge(
                    caller_id,
                    callee_name=callee_id,
                    line_number=edge.line,
                    is_method_call=edge.is_method,
                    is_resolved=True,
                    # Use "resolver_source" not "source": NetworkX node-link format
                    # reserves "source"/"target" as endpoint keys — any edge attribute
                    # named "source" is silently destroyed on save/load round-trip.
                    resolver_source=edge.source,
                    resolver_confidence=edge.confidence,
                    **({} if edge.called else {"confidence": "ambiguous"}),
                )
                added += 1
                injected += 1
            else:
                # Upgrade if this resolver has higher confidence.
                # Key on "calls" — a parallel "imports"/"uses_type" edge on the same
                # (u, v) pair must not be confused with the "calls" edge we manage.
                if edge.confidence > existing_confidence:
                    upgrade_attrs: dict[str, Any] = {
                        "resolver_source": edge.source,
                        "resolver_confidence": edge.confidence,
                        "is_resolved": True,
                    }
                    # The basic tier marks each of several candidates as
                    # ambiguous. The language server knows which one is meant;
                    # pyan can link the caller to each of them.
                    if edge.source == "lsp":
                        upgrade_attrs["confidence"] = "exact"
                    # Only overwrite the existing line if this edge actually
                    # has one — a resolver that doesn't know the call site
                    # (pyan: its uses edges carry no location) reports line=0,
                    # which must not clobber a good AST-sourced line number.
                    if edge.line > 0:
                        upgrade_attrs["line"] = edge.line
                    storage.upgrade_call_edge(caller_id, callee_id, **upgrade_attrs)
                    upgraded += 1
                    injected += 1
                else:
                    skipped += 1

        total_elapsed = time.perf_counter() - total_start
        logger.info(
            "[CALL_EDGES] Injected %d edges (added=%d, upgraded=%d, skipped=%d — "
            "node not in graph, edge already present at equal/higher confidence) "
            "resolve=%.1fs total=%.1fs",
            injected,
            added,
            upgraded,
            skipped,
            resolve_elapsed,
            total_elapsed,
        )
        return InjectionStats(
            injected=injected,
            added=added,
            upgraded=upgraded,
            skipped=skipped,
            resolvers_run=tuple(resolvers_run),
        )

    except Exception as e:  # noqa: BLE001 - resilience: optional call-edge injection non-fatal, indexing continues
        logger.warning(
            "[CALL_EDGES] Edge injection failed (non-fatal):\n%s",
            traceback.format_exc(),
        )
        return InjectionStats(error=str(e))
