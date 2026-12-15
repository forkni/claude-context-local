"""Search request planning and orchestration for handle_search_code.

SearchPlanner (Phase A): synchronous, side-effect-free decision stage.
SearchOrchestrator (Phases B–D): async execution + assembly + run driver.

Circular-import rule: never import search_handlers at module level (it imports
this module back for SearchOrchestrator). Rendering helpers now live in
mcp_server.tools.result_view (a leaf module, safe to import at top level);
only genuine indexing/redirect calls into search_handlers stay lazy.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mcp_server.config_schema import arg
from mcp_server.enricher_specs import ENRICHER_SPECS
from mcp_server.search_factory import get_searcher
from mcp_server.services import get_config, get_state
from mcp_server.storage_manager import get_project_storage_dir
from mcp_server.tools import responses, result_view
from mcp_server.tools.external_writer import (
    external_writer_activity,
    mark_external_write,
    take_finished_write,
)
from mcp_server.tools.job_registry import Job, get_job_registry
from mcp_server.tools.searcher_view import SearcherView
from search.config import (
    OutputConfig,
    SearchConfig,
    SearchMode,
    get_config_manager,
    get_search_config,
)
from search.effective_config import build_effective_config
from search.exceptions import DimensionMismatchError
from search.graph_scoring_stage import GraphScoringStage
from search.index_write_lock import is_index_write_locked
from search.intent_classifier import IntentClassifier, IntentDecision, QueryIntent
from utils.activity import get_activity


if TYPE_CHECKING:
    from embeddings.embedder import CodeEmbedder

logger = logging.getLogger(__name__)

# Chars per token of a ``json.dumps``-ed search_code result row, for the
# ``max_context_tokens`` budget. search_code returns JSON coordinates, not code,
# so the ~4 chars/token rule of thumb for prose overshoots: cl100k counted
# 1.399x the old ``len // 4`` estimate on that payload (133 queries, 4 / 1.399 ~= 2.86), and
# the budget was silently exceeded by that factor. cl100k is only a proxy for
# the caller's tokenizer, so this is a constant, not a config knob. Re-measure
# with ``scripts/benchmark/probe_context_cost.py`` (tokens_returned).
_JSON_CHARS_PER_TOKEN = 2.85


@dataclass
class SearchPlan:
    """All execution parameters decided for a search_code request.

    Produced by SearchPlanner.plan() and consumed by the execute/assemble sections
    of handle_search_code. Contains no I/O results — only decisions.
    """

    query: str
    k: int
    intent_decision: IntentDecision | None
    search_mode: str
    ego_graph_enabled: bool | None
    ego_graph_k_hops: int
    ego_graph_max_neighbors: int
    include_parent: bool
    file_pattern: str | None
    include_dirs: list[str] | None
    exclude_dirs: list[str] | None
    chunk_type: str | None
    include_context: bool
    auto_reindex: bool
    max_age_minutes: float
    max_context_tokens: int
    # One gate per request-scoped enricher, keyed by EnricherSpec.key — the
    # default factory enumerates every spec row so a bare SearchPlan still
    # carries a complete gate set (each row's declared default).
    display_params: Mapping[str, bool] = field(
        default_factory=lambda: {s.key: bool(s.default) for s in ENRICHER_SPECS}
    )
    redirect: PlanRedirect | None = None


@dataclass
class PlanRedirect:
    """Intent-based redirect to a different MCP handler.

    kind:
      "find_similar"  — redirect to handle_find_similar_code after a 1-result symbol lookup;
                        params["symbol_name"] is the target symbol.

    fallback_on_error: when True (SIMILARITY), the handler should fall through to normal
        search if the I/O lookup raises.
    k: k to forward to find_similar_code.
    """

    kind: str
    params: dict[str, Any] = field(default_factory=dict)
    fallback_on_error: bool = False
    k: int = 4


def _get_intent_embedder() -> CodeEmbedder | None:
    """Resolve the cached embedder for semantic intent anchor scoring.

    Returns the embedder from the cached searcher if it has been initialized,
    otherwise None (keyword-only intent scoring on the first request).
    """
    cached = get_state().searcher
    if cached is not None and hasattr(cached, "search_executor"):
        return getattr(cached.search_executor, "embedder", None)
    return None


class SearchPlanner:
    """Transforms raw MCP arguments into a SearchPlan.

    Synchronous and side-effect-free (reads config + cached state; writes nothing).
    All search-routing decisions live here so they can be tested without
    the MCP framework or an active index.

    The caller is responsible for:
      - Validating that arguments contains "query" (not "chunk_id").
      - Executing any PlanRedirect.redirect returned (including I/O).
      - Falling through to normal search when redirect.fallback_on_error is True
        and the redirect raises.
    """

    def plan(self, arguments: dict[str, Any]) -> SearchPlan:
        """Build a SearchPlan from raw MCP tool arguments.

        Performs model routing, intent classification, intent redirect detection,
        and all intent-driven parameter adjustments. Returns a SearchPlan whose
        .redirect field is non-None when an intent-based redirect is suggested.

        Args:
            arguments: raw MCP tool arguments dict; must contain "query".
        """
        query: str = arguments["query"]

        # k: respect per-request arg, clamp to max_k
        search_config = get_search_config()
        k = int(arguments.get("k", search_config.search_mode.default_k))
        k = min(k, search_config.search_mode.max_k)

        # Ego-graph defaults (may be overridden by CONTEXTUAL intent below).
        # Tri-state: None means "omitted" and defers to config default; True/False are
        # explicit per-request overrides. Do not collapse omitted into False here — that
        # would make an explicit ego_graph_enabled=False indistinguishable from the
        # default, which is exactly the bug build_effective_config's gate depends on
        # this field to avoid.
        _ego_graph_enabled_arg = arguments.get("ego_graph_enabled")
        ego_graph_enabled = (
            None if _ego_graph_enabled_arg is None else bool(_ego_graph_enabled_arg)
        )
        ego_graph_k_hops = int(
            arguments.get("ego_graph_k_hops", search_config.ego_graph.k_hops)
        )
        ego_graph_max_neighbors = int(
            arguments.get(
                "ego_graph_max_neighbors_per_hop",
                search_config.ego_graph.max_neighbors_per_hop,
            )
        )

        # Intent classification
        config = get_config()
        intent_decision: IntentDecision | None = None
        redirect: PlanRedirect | None = None

        if config.intent.enabled:
            _intent_embedder: CodeEmbedder | None = (
                _get_intent_embedder() if config.intent.semantic_enabled else None
            )
            intent_classifier = IntentClassifier(
                confidence_threshold=config.intent.confidence_threshold,
                enable_logging=config.intent.log_classifications,
                embedder=_intent_embedder,
                semantic_enabled=config.intent.semantic_enabled,
                semantic_weight=config.intent.semantic_weight,
                default_intent=QueryIntent(config.intent.default_intent.lower()),
            )
            intent_decision = intent_classifier.classify(query)

            logger.info(
                # pyrefly: ignore [unsupported-operation]
                f"[INTENT] query='{query[:50]}...' -> {intent_decision.intent.value} "
                f"(conf={intent_decision.confidence:.2f}, reason={intent_decision.reason})"
            )

            # Suggest SIMILARITY redirect (fallback on error — I/O lookup may fail)
            if (
                intent_decision.intent == QueryIntent.SIMILARITY
                and intent_decision.confidence >= config.intent.confidence_threshold
            ):
                symbol_name = intent_decision.suggested_params.get("symbol_name")
                if symbol_name:
                    redirect = PlanRedirect(
                        kind="find_similar",
                        params={"symbol_name": symbol_name},
                        fallback_on_error=True,
                        k=k,
                    )

            # Apply ego_graph for CONTEXTUAL queries (enhance, don't redirect)
            if (
                intent_decision.intent == QueryIntent.CONTEXTUAL
                and intent_decision.suggested_params.get("ego_graph_enabled")
            ):
                ego_graph_enabled = True
                ego_graph_k_hops = int(
                    intent_decision.suggested_params.get("ego_graph_k_hops", 2)
                )
                logger.info(
                    f"[INTENT] Enabling ego_graph for CONTEXTUAL query "
                    f"(k_hops={ego_graph_k_hops})"
                )

            # Adjust k for GLOBAL queries
            if intent_decision.intent == QueryIntent.GLOBAL:
                suggested_k = intent_decision.suggested_params.get("k", k)
                if suggested_k > k:
                    logger.info(
                        f"[INTENT] Increasing k from {k} to {suggested_k} for GLOBAL query"
                    )
                    k = int(suggested_k)

        # Search mode: apply intent suggestion when user left 'auto'
        search_mode = str(arg(arguments, "search_code.search_mode"))
        if intent_decision and search_mode == SearchMode.AUTO:
            suggested_mode = intent_decision.suggested_params.get("search_mode")
            if suggested_mode:
                logger.info(
                    f"[INTENT] Applying suggested search_mode '{suggested_mode}' "
                    f"for {intent_decision.intent.value} query"
                )
                search_mode = suggested_mode

        # Remaining argument extraction
        max_age_minutes = float(
            arguments.get("max_age_minutes", config.performance.max_index_age_minutes)
        )
        max_context_tokens = int(
            arguments.get(
                "max_context_tokens", config.search_mode.default_max_context_tokens
            )
        )

        return SearchPlan(
            query=query,
            k=k,
            intent_decision=intent_decision,
            search_mode=search_mode,
            ego_graph_enabled=ego_graph_enabled,
            ego_graph_k_hops=ego_graph_k_hops,
            ego_graph_max_neighbors=ego_graph_max_neighbors,
            include_parent=bool(arg(arguments, "search_code.include_parent")),
            display_params={
                s.key: bool(arg(arguments, f"search_code.{s.param}"))
                for s in ENRICHER_SPECS
            },
            file_pattern=arguments.get("file_pattern"),
            include_dirs=arguments.get("include_dirs"),
            exclude_dirs=arguments.get("exclude_dirs"),
            chunk_type=arguments.get("chunk_type"),
            include_context=bool(arg(arguments, "search_code.include_context")),
            auto_reindex=bool(
                arguments.get("auto_reindex", config.performance.enable_auto_reindex)
            ),
            max_age_minutes=max_age_minutes,
            max_context_tokens=max_context_tokens,
            redirect=redirect,
        )


# ---------------------------------------------------------------------------
# Phase B: Execute stage (_maybe_reindex + _search)
# ---------------------------------------------------------------------------


@dataclass
class ExecutionOutcome:
    """Result of the execute phase: raw search results + context for assembly.

    Contains no formatting decisions — only I/O results and the per-request
    config snapshot needed by _assemble.
    """

    results: list
    searcher: Any
    effective_config: SearchConfig
    reindexed: bool = False


# ---------------------------------------------------------------------------
# Bounded waits and the background auto-reindex (ADR-0008 amendment 2026-12-10)
# ---------------------------------------------------------------------------

#: Default seconds a search waits for the project's reindex lock (and for an
#: auto-reindex it started) before it returns the busy reply. Covers only that
#: wait, not search work. 5 s from the 2026-12-10 log study: p50 search 0.7 s,
#: incremental reindex p50 0.01 s; the slow tail was 15-20 s auto-reindexes.
DEFAULT_BUSY_WAIT_SECONDS = 5.0
#: How often a search re-probes another process's index write lock while it waits.
_EXTERNAL_POLL_SECONDS = 0.5
BUSY_WAIT_ENV = "MCP_SEARCH_BUSY_WAIT_SECONDS"


def _busy_wait_seconds() -> float:
    """``MCP_SEARCH_BUSY_WAIT_SECONDS``, or the default when unset or invalid."""
    raw = os.environ.get(BUSY_WAIT_ENV)
    if raw is None:
        return DEFAULT_BUSY_WAIT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning(f"[BUSY] ignoring invalid {BUSY_WAIT_ENV}={raw!r}")
        return DEFAULT_BUSY_WAIT_SECONDS
    if not math.isfinite(value) or value < 0:
        logger.warning(f"[BUSY] ignoring invalid {BUSY_WAIT_ENV}={raw!r}")
        return DEFAULT_BUSY_WAIT_SECONDS
    return value


def _remaining(deadline: float | None) -> float | None:
    """Seconds left until *deadline* (a ``loop.time()`` value); None = no limit."""
    if deadline is None:
        return None
    return max(0.0, deadline - asyncio.get_running_loop().time())


@dataclass
class _AutoReindexRun:
    """One background auto-reindex in flight for a project (D5)."""

    task: asyncio.Task | None = None
    job_id: str | None = None


#: Project -> its auto-reindex in flight. Event-loop only; an entry is added
#: and checked with no ``await`` in between, so a project has at most one.
_AUTO_REINDEX_RUNS: dict[str, _AutoReindexRun] = {}


async def _run_auto_reindex(
    auto_run: _AutoReindexRun, project: str, max_age_minutes: float, job: Job
) -> tuple[bool, BaseException | None]:
    """Body of the background ``auto_reindex`` job (*job* is already registered).

    Returns ``(reindexed, error)`` instead of raising, so a failure after the
    triggering search stopped waiting still lands on the job and never
    surfaces as an unretrieved task exception.
    """
    from mcp_server.tools.search_handlers import _check_auto_reindex

    registry = get_job_registry()
    try:
        try:
            with get_activity().operation(
                "auto_reindex", project=project, job_id=job.job_id
            ):
                # Exclusive write lock: drains readers already in _search (run
                # under the read lock in run()) before reindexing runs, and
                # blocks new readers until the index-file rewrite completes.
                # _check_auto_reindex is blocking (can run a full incremental
                # reindex + HybridSearcher construction), so offload to a thread.
                # incremental_index re-detects changes under this lock, so a
                # racing writer's reindex makes it a no-op.
                async with get_state().get_reindex_rwlock(project).write():
                    get_activity().set_phase("checking for changes")
                    reindexed, _ = await asyncio.to_thread(
                        _check_auto_reindex, project, max_age_minutes
                    )
                    # Reset inside the write lock so no reader can ever grab the
                    # stale searcher between reindex and reset.
                    if reindexed:
                        get_state().reset_searcher()
        except asyncio.CancelledError:
            # Server shutdown (JobRegistry.cancel_pending): never leave the job
            # reading "running" forever.
            await asyncio.shield(registry.mark_error(job.job_id, "cancelled"))
            raise
        except Exception as e:  # noqa: BLE001 - background job boundary: recorded on the job, re-raised by a caller still waiting
            logger.error(f"[AUTO_REINDEX] {job.job_id} failed: {e}", exc_info=True)
            await registry.mark_error(job.job_id, str(e))
            return False, e
        await registry.mark_done(
            job.job_id, {"project": project, "reindexed": bool(reindexed)}
        )
        return bool(reindexed), None
    finally:
        if _AUTO_REINDEX_RUNS.get(project) is auto_run:
            del _AUTO_REINDEX_RUNS[project]


class SearchOrchestrator:
    """Orchestrates search execution and result assembly.

    Phase B adds _maybe_reindex and _search. Phases C and D add _assemble
    and run.
    """

    def __init__(self) -> None:
        self._graph_scoring_stage = GraphScoringStage()

    async def _maybe_reindex(
        self, plan: SearchPlan, deadline: float | None = None
    ) -> tuple[bool, str] | dict:
        """Block A: auto-reindex under an exclusive write lock, if the index is stale.

        Split out from the former ``_execute`` so ``run()`` can hold a single
        read lock across ``_search`` *and* ``_assemble`` (ADR-0008 amendment) —
        ``_AsyncRWLock`` is non-reentrant, so the write lock taken here must be
        fully released before that read lock opens.

        Bounded waits (ADR-0008 amendment 2026-12-10), with *deadline* a
        ``loop.time()`` value (``None`` = no limit):

        - D4: when another writer already holds or waits for the project's lock
          (a manual ``index_directory``, or another search's auto-reindex), skip
          this search's own auto-reindex; ``run()`` then waits for the read lock
          until the deadline.
        - D5: the auto-reindex runs as a background ``auto_reindex`` job. This
          search waits for it until the deadline, then returns the busy reply
          with the ``job_id`` while the reindex goes on.

        Returns ``(reindexed, lock_project)`` on success: ``reindexed`` is
        forwarded to ``_search`` for the ``ExecutionOutcome``, and
        ``lock_project`` is the read-lock key ``run()`` uses for the search
        that follows. Returns a dict for a DimensionMismatchError or the busy
        reply.
        """
        from mcp_server.tools.search_handlers import _is_index_stale

        current_project = get_state().current_project
        reindexed_flag = False
        if plan.auto_reindex and current_project:
            # Cheap, lock-free staleness pre-check (merkle snapshot mtime + quick
            # change-detector diff) — no lock, no HybridSearcher/embedder needed.
            # Keeps a steady stream of fresh-index searches from ever contending
            # for the reindex write lock below.
            try:
                stale = await asyncio.to_thread(
                    _is_index_stale, current_project, plan.max_age_minutes
                )
            except DimensionMismatchError as e:
                return responses.dimension_mismatch(e)
            if stale:
                # Cheap cross-process pre-gate: skip building a HybridSearcher
                # (maps code_vectors.mmap, could itself contend with a
                # concurrent writer's save) when another process already
                # holds the index write lock -- e.g. a CLI force-full
                # reindex racing this auto-reindex. See the 2026-09-25
                # twozero-dev incident and search/index_write_lock.py.
                # incremental_index() below would fail the same way on its
                # own lock acquisition, but only after paying that
                # HybridSearcher/embedder cost first.
                storage_dir = get_project_storage_dir(current_project) / "index"
                rwlock = get_state().get_reindex_rwlock(current_project)
                if is_index_write_locked(storage_dir):
                    logger.info(
                        f"[AUTO_REINDEX] skipped for {current_project} — "
                        "another process holds the index write lock"
                    )
                elif current_project in _AUTO_REINDEX_RUNS or rwlock.writer_active:
                    # D4: that writer refreshes the index; wait for it in run().
                    logger.info(
                        f"[AUTO_REINDEX] skipped for {current_project} — "
                        "another reindex is already running"
                    )
                else:
                    # Check and register with no await in between, so two stale
                    # searches can never start two jobs for one project.
                    auto_run = _AutoReindexRun()
                    _AUTO_REINDEX_RUNS[current_project] = auto_run
                    # Register the job before the task starts, so even a busy
                    # reply sent before the task first runs can name it.
                    try:
                        job = await get_job_registry().create(
                            "auto_reindex", current_project
                        )
                    except BaseException:
                        del _AUTO_REINDEX_RUNS[current_project]
                        raise
                    auto_run.job_id = job.job_id
                    auto_run.task = asyncio.create_task(
                        _run_auto_reindex(
                            auto_run, current_project, plan.max_age_minutes, job
                        )
                    )
                    get_job_registry().track_background_task(auto_run.task)
                    try:
                        # shield: a timeout or a client cancel here must not
                        # stop the reindex (D5).
                        reindexed, err = await asyncio.wait_for(
                            asyncio.shield(auto_run.task), _remaining(deadline)
                        )
                    except TimeoutError:
                        return self._busy_reply(current_project)
                    if isinstance(err, DimensionMismatchError):
                        return responses.dimension_mismatch(err)
                    if err is not None:
                        raise err
                    reindexed_flag = reindexed

        # get_searcher() falls back to the server's own directory when no project
        # is active (mcp_server/search_factory.py) — mirror that resolution here
        # so the read lock's project key always matches what _search below
        # actually searches.
        from mcp_server.server import PROJECT_ROOT

        lock_project = current_project or str(PROJECT_ROOT)
        return reindexed_flag, lock_project

    @staticmethod
    async def _wait_external_writer(project: str, deadline: float) -> dict | None:
        """Wait until no other process writes *project*'s index, or the deadline.

        Returns the external writer's activity entry when it still runs at the
        deadline, else None.
        """
        loop = asyncio.get_running_loop()
        while True:
            try:
                external = await asyncio.to_thread(external_writer_activity, project)
            except Exception:  # noqa: BLE001 - the probe must never fail a search
                logger.debug("external writer probe failed", exc_info=True)
                return None
            if external is None:
                return None
            remaining = deadline - loop.time()
            if remaining <= 0:
                return external
            await asyncio.sleep(min(_EXTERNAL_POLL_SECONDS, remaining))

    @staticmethod
    def _busy_reply(project: str) -> dict:
        """Busy reply for *project*, naming the auto-reindex job if one runs."""
        activity = get_activity().snapshot(project)
        auto_run = _AUTO_REINDEX_RUNS.get(project)
        job_id = auto_run.job_id if auto_run is not None else None
        if job_id is not None and not any(
            op.get("job_id") == job_id for op in activity
        ):
            # The job's task has not run yet (busy wait of 0, or the stale
            # check used up the budget): report it as starting.
            activity.insert(
                0,
                {
                    "kind": "auto_reindex",
                    "project": project,
                    "job_id": job_id,
                    "phase": "starting",
                    "elapsed_seconds": 0.0,
                },
            )
        if job_id is None:
            # A find_connections job is not the work this search waits on.
            job_id = next(
                (
                    op["job_id"]
                    for op in activity
                    if "job_id" in op and op.get("kind") != "find_connections"
                ),
                None,
            )
        return responses.busy(project, activity, job_id=job_id)

    async def _search(
        self, plan: SearchPlan, reindexed: bool
    ) -> ExecutionOutcome | dict:
        """Blocks B-D: searcher acquisition, config assembly, search execution.

        Must be called with the caller already holding the reindex read lock
        (see ``run()``) — unlike the former ``_execute``, this method does not
        acquire the lock itself, since that scope now extends over
        ``_assemble`` too.

        Returns ExecutionOutcome on success; returns a dict (error response)
        when a DimensionMismatchError is raised or the index is not ready.
        """
        current_project = get_state().current_project

        # ===== Block B: Searcher acquisition + readiness check =====
        try:
            # get_searcher can construct a HybridSearcher on cache-miss — offload
            # to avoid blocking the event loop during model/index init.
            searcher = await asyncio.to_thread(get_searcher)
        except DimensionMismatchError as e:
            return responses.dimension_mismatch(e)

        _view = SearcherView(searcher)
        is_ready = _view.is_ready
        # Only compute total_chunks when the index is ready — avoids accessing
        # a partially-initialised index and simplifies mock setup in tests.
        total_chunks = _view.total_chunks if is_ready else 0

        if not is_ready or total_chunks == 0:
            # The cached searcher may predate the index on disk (built while
            # another process rebuilt it): reload once before giving up.
            logger.info("[SEARCH] cached searcher is empty: reloading from disk")
            get_state().reset_search_components()
            try:
                searcher = await asyncio.to_thread(get_searcher)
            except DimensionMismatchError as e:
                return responses.dimension_mismatch(e)
            _view = SearcherView(searcher)
            is_ready = _view.is_ready
            total_chunks = _view.total_chunks if is_ready else 0

        if not is_ready or total_chunks == 0:
            return responses.error(
                "No indexed project found",
                message="You must index a project before searching",
                current_project=current_project or "None",
            )

        # ===== Block C: Filter build + config assembly =====
        filters: dict = {}
        if plan.file_pattern:
            filters["file_pattern"] = [plan.file_pattern]
        if plan.include_dirs:
            filters["include_dirs"] = plan.include_dirs
        if plan.exclude_dirs:
            filters["exclude_dirs"] = plan.exclude_dirs
        if plan.chunk_type:
            filters["chunk_type"] = plan.chunk_type

        config_manager = get_config_manager()
        actual_search_mode = config_manager.get_search_mode_for_query(
            plan.query, plan.search_mode
        )

        # get_search_config() returns a process-wide cached singleton.
        # build_effective_config lazily deep-copies it only when plan overrides
        # (ego-graph / parent-retrieval / intent-edge) actually apply, so the
        # singleton is never written and concurrent requests don't race.
        effective_config = build_effective_config(
            plan, get_search_config(), _view.is_hybrid
        )

        # ===== Block D: Search execution =====
        # HybridSearcher.execute ignores context_depth; IntelligentSearcher.execute
        # ignores min_bm25_score/use_parallel/config (see ADR-0048) — one call
        # site works for both adapters via BaseSearcher.search -> execute.
        context_depth = 1 if plan.include_context else 0
        results = await asyncio.to_thread(
            searcher.search,
            query=plan.query,
            k=plan.k,
            search_mode=actual_search_mode,
            min_bm25_score=effective_config.search_mode.min_bm25_score,
            use_parallel=get_config().performance.use_parallel_search,
            filters=filters if filters else None,
            config=effective_config,
            context_depth=context_depth,
        )

        return ExecutionOutcome(
            results=results,
            searcher=searcher,
            effective_config=effective_config,
            reindexed=reindexed,
        )

    # ---------------------------------------------------------------------------
    # Phase C: Assemble stage — helpers (Blocks F–I) + orchestrating _assemble
    # ---------------------------------------------------------------------------

    @staticmethod
    def _apply_source_order_and_budget(
        plan: SearchPlan,
        outcome: ExecutionOutcome,
        formatted_results: list[dict],
    ) -> list[dict]:
        """Block H: source-position reorder (when output.source_order_output) +
        context-token-budget truncation (when plan.max_context_tokens > 0).

        ``source_order_output`` defaults to ``False`` (``OutputConfig``) so relevance
        order from the neural reranker is respected by default.
        """
        if (
            outcome.effective_config.output.source_order_output
            and len(formatted_results) > 1
        ):
            if outcome.effective_config.reranker.enabled:
                logger.warning(
                    "[SOURCE_ORDER] source_order_output=True overrides the neural "
                    "reranker's ordering (reranker.enabled=True) — DOS-RAG file/line "
                    "order takes precedence over reranker_score. Set "
                    "source_order_output=False to respect reranker results."
                )
            formatted_results = result_view._reorder_by_source_position(
                formatted_results
            )
            logger.debug(
                f"[SOURCE_ORDER] Reordered {len(formatted_results)} results by file position"
            )

        if plan.max_context_tokens > 0 and formatted_results:
            import json as _json

            budget_used = 0
            truncated = []
            for r in formatted_results:
                est_tokens = math.ceil(len(_json.dumps(r)) / _JSON_CHARS_PER_TOKEN)
                if budget_used + est_tokens <= plan.max_context_tokens:
                    truncated.append(r)
                    budget_used += est_tokens
                else:
                    logger.info(
                        f"[CONTEXT_BUDGET] Truncated {len(formatted_results)}→{len(truncated)} results (budget={plan.max_context_tokens})"
                    )
                    break
            formatted_results = truncated

        return formatted_results

    @staticmethod
    def _build_response(
        plan: SearchPlan,
        formatted_results: list[dict],
        subgraph_data: dict | None,
        reindexed: bool = False,
        rerank_block_count: int | None = None,
        rerank_skipped: bool = False,
    ) -> dict:
        """Block I: assemble the response dict (results + optional subgraph keys +
        conditional routing info), then attach the system guidance message.
        """
        from mcp_server.guidance import add_system_message

        response: dict = {"query": plan.query, "results": formatted_results}
        if subgraph_data:
            response["subgraph_nodes"] = subgraph_data["nodes"]
            response["subgraph_edges"] = subgraph_data["edges"]
            if subgraph_data.get("topology_order"):
                response["subgraph_order"] = subgraph_data["topology_order"]

        response = add_system_message(
            response, tool_name="search_code", query=plan.query, chunk_id=None
        )

        # §V-C (de-silence auto-reindex): Block A ran an inline incremental
        # reindex before this search because the index was stale. Surface that
        # here instead of leaving the caller to wonder why the call took
        # longer than expected — see SearchOrchestrator._maybe_reindex.
        if reindexed:
            response["index_refreshed"] = True
            note = (
                "Note: the index was refreshed (changed files detected) before "
                "this search ran — results reflect the latest code."
            )
            response["system_message"] = (
                f"{note} {response['system_message']}"
                if response.get("system_message")
                else note
            )

        # Reranker CUDA OOM fix (see
        # docs/adr/0076-bound-the-listwise-packed-window-by-tokens.md):
        # surface both possible degradations of the rerank pass rather than
        # leaving either silent. rerank_skipped (the pre-existing OOM
        # fallback — reranking silently disabled for the rest of the
        # session) takes precedence over reporting a block split, since a
        # skipped pass means no block-bounding ran at all.
        if rerank_skipped:
            response["rerank_skipped"] = True
            note = (
                "Neural reranking was skipped for this search (GPU memory); "
                "results are fusion-ordered."
            )
            response["system_message"] = (
                f"{note} {response['system_message']}"
                if response.get("system_message")
                else note
            )
        elif rerank_block_count is not None and rerank_block_count > 1:
            response["rerank_block_count"] = rerank_block_count
            note = (
                f"Rerank window was split into {rerank_block_count} blocks "
                "to fit GPU memory."
            )
            response["system_message"] = (
                f"{note} {response['system_message']}"
                if response.get("system_message")
                else note
            )

        return response

    @staticmethod
    def _enrichment_gates(
        plan: SearchPlan, output_cfg: OutputConfig
    ) -> dict[str, bool]:
        """Resolve each registered enricher's gate from its own scope.

        ``graph``'s gate is config-scoped (``OutputConfig.include_result_graph``);
        the request-scoped gates arrive pre-resolved as
        ``SearchPlan.display_params`` (one entry per ``EnricherSpec`` row, set
        per call from the ``search_code`` arguments). Keeping the literal
        ``include_result_graph`` name in this file (rather than passed through
        or read from a shared helper) matters: ADR-0022's field-liveness
        ratchet asserts that name appears in the declared reader file
        (``search/config.py``'s ``spec(reader=...)`` for that field), which is
        this module.
        """
        return {
            "graph": output_cfg.include_result_graph,
            **plan.display_params,
        }

    def _assemble(self, plan: SearchPlan, outcome: ExecutionOutcome) -> dict:
        """Blocks E–I: format, enrich, centrality, subgraph, reorder, build response."""
        index_manager = SearcherView(outcome.searcher).index_manager
        output_cfg = outcome.effective_config.output

        # Block E: format + enrich (gate map resolved by _enrichment_gates,
        # one row per RESULT_ENRICHERS entry — see result_view.enrich_results)
        formatted_results = result_view._format_search_results(outcome.results)
        formatted_results = result_view.enrich_results(
            formatted_results,
            index_manager,
            self._enrichment_gates(plan, output_cfg),
        )

        # Blocks F–G: centrality scoring, cap, SSCG subgraph extraction
        # Block G (subgraph extraction) is itself skipped when include_subgraph
        # is false, since _build_response would discard its output anyway.
        formatted_results, subgraph_data = self._graph_scoring_stage.run(
            plan.query,
            plan.intent_decision,
            plan.k,
            formatted_results,
            index_manager,
            outcome.searcher,
            getattr(outcome.effective_config, "graph_enhanced", None),
            include_subgraph=output_cfg.include_subgraph,
        )

        # Block H: source-position reorder + context-budget truncation
        formatted_results = self._apply_source_order_and_budget(
            plan, outcome, formatted_results
        )

        # Block I: response assembly (subgraph_data is already None here when
        # include_subgraph is false — Block G above skipped extraction).
        # reranking_engine is None for IntelligentSearcher — getattr defaults
        # keep this a no-op there, same as HybridSearcher before any rerank
        # pass has run.
        reranking_engine = SearcherView(outcome.searcher).reranking_engine
        return self._build_response(
            plan,
            formatted_results,
            subgraph_data,
            outcome.reindexed,
            rerank_block_count=getattr(reranking_engine, "last_block_count", None),
            rerank_skipped=getattr(reranking_engine, "last_rerank_skipped", False),
        )

    # ---------------------------------------------------------------------------
    # Phase D: run driver
    # ---------------------------------------------------------------------------

    @staticmethod
    def _handle_chunk_id_lookup(chunk_id: str) -> dict:
        """Handle direct O(1) chunk lookup by chunk_id.

        Args:
            chunk_id: The chunk identifier to look up directly

        Returns:
            dict: Response with single result or error
        """
        from mcp_server.guidance import add_system_message

        logger.info(f"[DIRECT_LOOKUP] chunk_id='{chunk_id}'")

        try:
            searcher = get_searcher()
            result = searcher.get_by_chunk_id(chunk_id)

            if result is None:
                return responses.error(
                    "Chunk not found",
                    message=f"No chunk found with ID: {chunk_id}",
                    chunk_id=chunk_id,
                )

            # Reuse existing formatting function for consistency
            formatted_results = result_view._format_search_results([result])
            formatted_result = formatted_results[0]

            # Add graph data if available
            index_manager = SearcherView(searcher).index_manager
            if index_manager and index_manager.graph_storage is not None:
                graph_data = result_view._get_graph_data_for_chunk(
                    index_manager, chunk_id
                )
                if graph_data:
                    formatted_result["graph"] = graph_data

            # Build response
            response = {
                "query": None,
                "chunk_id": chunk_id,
                "results": [formatted_result],
                "routing": None,
            }

            # Add AI guidance
            response = add_system_message(
                response, tool_name="search_code", query=None, chunk_id=chunk_id
            )

            return response

        except Exception as e:
            logger.error(f"Direct lookup failed: {e}", exc_info=True)
            return responses.error(str(e), chunk_id=chunk_id)

    async def run(self, arguments: dict[str, Any]) -> dict:
        """Full search_code pipeline: validate → plan → redirect? → execute → assemble."""
        query = arguments.get("query")
        chunk_id = arguments.get("chunk_id")

        if not query and not chunk_id:
            return responses.error(
                "Missing required parameter",
                message="Provide either query or chunk_id parameter",
            )
        if query and chunk_id:
            return responses.error(
                "Invalid parameters",
                message="Provide either query OR chunk_id, not both",
            )

        if chunk_id:
            return await asyncio.to_thread(self._handle_chunk_id_lookup, chunk_id)

        # SearchPlanner.plan() calls IntentClassifier.classify() which, when
        # semantic_enabled=True (the default), runs embed_query() — a GPU forward
        # pass per request.  Offload to avoid blocking the event loop. plan() stays synchronous.
        plan = await asyncio.to_thread(lambda: SearchPlanner().plan(arguments))

        if plan.redirect is not None:
            redirect = plan.redirect
            if redirect.kind == "find_similar":
                logger.info(
                    f"[INTENT] Redirecting SIMILARITY query to find_similar_code: "
                    f"{redirect.params.get('symbol_name')}"
                )
                try:
                    # get_searcher() can construct a HybridSearcher on cache-miss —
                    # same reason the call 35 lines above is wrapped in to_thread.
                    _redirect_searcher = await asyncio.to_thread(get_searcher)
                    _redirect_result = await asyncio.to_thread(
                        _redirect_searcher.search,
                        redirect.params["symbol_name"],
                        k=1,
                    )
                    if _redirect_result:
                        from mcp_server.tools.search_handlers import (
                            handle_find_similar_code,
                        )

                        return await handle_find_similar_code(
                            {"chunk_id": _redirect_result[0].chunk_id, "k": redirect.k}
                        )
                except Exception as e:  # noqa: BLE001 - resilience: optional redirect, falls back to normal search
                    logger.warning(
                        f"[INTENT] Failed to redirect SIMILARITY query: {e}. "
                        f"Falling back to normal search."
                    )

        logger.info(
            f"[SEARCH] query='{plan.query}', k={plan.k}, mode='{plan.search_mode}'"
        )

        # One wait budget for this search: the auto-reindex it may start (D5)
        # and the read lock below share it (busy reply, ADR-0008 amendment
        # 2026-12-10).
        deadline = asyncio.get_running_loop().time() + _busy_wait_seconds()

        # Block A: own write-lock scope (see _maybe_reindex) — must fully release
        # before the read lock below opens, since _AsyncRWLock is non-reentrant.
        early = await self._maybe_reindex(plan, deadline)
        if isinstance(early, dict):
            return early
        reindexed_flag, lock_project = early

        # Another process (e.g. tools/batch_index.py) rewriting this index is
        # invisible to the in-process lock below: wait for it until the same
        # deadline, then report it.
        external = await self._wait_external_writer(lock_project, deadline)
        if external is not None:
            return responses.busy(
                lock_project, [external, *get_activity().snapshot(lock_project)]
            )
        if take_finished_write(lock_project):
            # That process replaced the index files: drop the cached searcher
            # and index manager, which still map the old or half-written index.
            try:
                async with (
                    get_state()
                    .get_reindex_rwlock(lock_project)
                    .write(timeout=_remaining(deadline))
                ):
                    get_state().reset_search_components()
                logger.info(
                    f"[SEARCH] reloading {lock_project}: another process rewrote its index"
                )
            except TimeoutError:
                mark_external_write(lock_project)  # readers busy: next search retries

        # Blocks B-D + I: shared read lock now extends through _assemble (ADR-0008
        # amendment) — a concurrent reindex (writer, _maybe_reindex above or a
        # manual index_directory call) rewrites index files and could otherwise
        # mutate the graph mid-scoring (Blocks F-G read index_manager.graph_storage);
        # the read lock ensures this request's _search-through-_assemble window
        # never straddles that rewrite.
        async with contextlib.AsyncExitStack() as stack:
            # Only the acquire is bounded: a TimeoutError from the search work
            # itself must not turn into a busy reply.
            try:
                await stack.enter_async_context(
                    get_state()
                    .get_reindex_rwlock(lock_project)
                    .read(timeout=_remaining(deadline))
                )
            except TimeoutError:
                return self._busy_reply(lock_project)
            outcome = await self._search(plan, reindexed_flag)
            if isinstance(outcome, dict):
                return outcome
            return self._assemble(plan, outcome)
