"""Neural cross-encoder reranker for semantic scoring."""

import abc
import contextlib
import inspect
import logging
import math
import os
import threading
from typing import TYPE_CHECKING

import torch

from utils.activity import get_activity


if TYPE_CHECKING:
    from sentence_transformers import CrossEncoder
    from transformers import AutoModel, PreTrainedModel

    from .config import RerankerConfig


# Reranker model registry
# Maps reranker type to model name for environment/menu configuration
RERANKER_MODELS = {
    "full": "BAAI/bge-reranker-v2-m3",  # ~1.5GB VRAM, discriminative cross-encoder
    "lightweight": "Alibaba-NLP/gte-reranker-modernbert-base",  # ~0.3GB VRAM, efficient
    "generative": "Qwen/Qwen3-Reranker-0.6B",  # ~1.5GB VRAM, +8.7 pts over BGE (generative)
    "jina-v3": "jinaai/jina-reranker-v3",  # ~1.5GB VRAM, code-optimized listwise (CoIR 70.64)
    "jina-v3.5": "jinaai/jina-reranker-v3.5",  # ~1.5GB VRAM, hybrid sliding-window listwise
    # (BEIR 63.20, MIRACL 74.11, RTEB 70.95, Struct-IR 48.3 vs v3's 62.10/72.20/68.01/38.7;
    # no CoIR/code-retrieval number published — unmeasured for this workload, see SSCG A/B)
}

# Generative rerankers (auto-detected by model name)
GENERATIVE_RERANKERS = {"Qwen/Qwen3-Reranker-0.6B"}

# Jina listwise rerankers (shared class: JinaRerankerV3). Membership here selects
# the CLASS, not the API contract — v3 and v3.5 have different rerank() signatures
# (see _PINNED_RERANK_LENGTH_KWARGS / _resolve_length_kwargs below), resolved by
# introspecting the loaded checkpoint rather than branching on the model name.
JINA_LISTWISE_RERANKERS = frozenset(
    {"jinaai/jina-reranker-v3", "jinaai/jina-reranker-v3.5"}
)

# rerank() kwargs pinned on checkpoints that declare them (currently v3 only).
# These values are IDENTICAL to v3's own declared defaults (verified against its
# modeling.py: max_doc_length=2048, max_query_length=512) — the pin is anti-drift
# insurance against a future upstream default change, not a behaviour change.
# v3.5 removed both parameters and hardcodes 8192/1024 internally; passing them
# raises TypeError, which is why they are applied conditionally
# (see JinaRerankerV3._resolve_length_kwargs).
_PINNED_RERANK_LENGTH_KWARGS: dict[str, int] = {
    "max_doc_length": 2048,
    "max_query_length": 512,
}

# --- Bound the packed listwise window by tokens (reranker CUDA OOM fix) -----
# See docs/adr/0076-bound-the-listwise-packed-window-by-tokens.md. v3's own
# rerank() packs the whole window into one flat prompt whose peak attention
# VRAM scales ~64 bytes/element x L^2 (16 heads, bfloat16, two live buffers).
# We never hand-build that prompt (JinaRerankerV3 forbids it, see class
# docstring) -- instead we engage v3's OWN multi-block flush loop (vendor
# modeling.py: block_size=125 at :228, length_capacity = max_length -
# 2*query_length at :232, flush when len(block_docs) >= block_size or
# length_capacity <= max_doc_length at :243) by lowering the tokenizer's
# model_max_length below its shipped 131072. v3.5 has no such mechanism
# (different, hardcoded lengths and sliding-window attention) -- gated on
# _resolve_length_kwargs(model) being non-empty, the same v3-vs-v3.5 probe
# used for the length pins above.

# Vendor block_size (modeling.py:228) -- mirrored here, not read from the
# checkpoint, since the simulation must match the real loop's constant.
_LISTWISE_BLOCK_SIZE = 125

# Fixed/per-document token overhead of one packed listwise block (system
# preamble, per-passage numbering markers, embed/rerank special tokens --
# see the sandwich-template note on JinaRerankerV3's class docstring) --
# calibrated once against the jina-reranker-v3 tokenizer (checkpoint
# 10fb694fc21f...) and pinned here as constants rather than measured live,
# since a mis-calibration only costs an extra, unnecessary block split (safe
# direction) rather than an under-split that could still OOM.
_LISTWISE_PACKING_FIXED_OVERHEAD_TOKENS = 128
_LISTWISE_PACKING_PER_DOC_OVERHEAD_TOKENS = 24

# --- Single-block invariant (ADR-0077) ---------------------------------------
# See docs/adr/0077-single-block-listwise-invariant.md. Below this per-document
# token allowance, adaptive truncation (derive_listwise_doc_budget) would trim
# a document to a sliver too thin to carry ranking signal -- at that point
# JinaRerankerV3 rebuilds the request's documents with
# mode="signature_head" instead of truncating "full" text further. Sized
# against _SIGNATURE_HEAD_LINES/_SIGNATURE_HEAD_DOCSTRING_CAP below: a
# signature_head rendering (path/parent line + capped docstring + 12 source
# lines) typically lands in the 100-250 token range at code's ~3.2
# chars/token measured density (evaluation/RERANKER_TD_TOKEN_DENSITY_20260919.md)
# -- 150 sits just under that, so the swap triggers before "full" truncation
# would have cut deeper than signature_head already goes.
_LISTWISE_MIN_DOC_TOKEN_ALLOWANCE = 150


def _simulate_listwise_blocks(
    doc_lengths: list[int],
    query_length: int,
    model_max_length: int,
    max_doc_length: int,
    block_size: int = _LISTWISE_BLOCK_SIZE,
) -> list[list[int]]:
    """Simulate Jina v3's own block-flush loop (vendor modeling.py:239-252).

    Mirrors ``length_capacity = model_max_length - 2 * query_length`` and the
    flush condition ``len(block_docs) >= block_size or length_capacity <=
    max_doc_length`` exactly (a document is appended before the flush check,
    so a block can hold one more document than ``length_capacity`` alone
    would suggest -- this is why the packed length of a block cannot be
    derived in closed form and must be simulated).

    Returns the list of blocks, each a list of that block's document token
    lengths.
    """
    blocks: list[list[int]] = []
    current: list[int] = []
    capacity = model_max_length - 2 * query_length
    for length in doc_lengths:
        current.append(length)
        capacity -= length
        if len(current) >= block_size or capacity <= max_doc_length:
            blocks.append(current)
            current = []
            capacity = model_max_length - 2 * query_length
    if current:
        blocks.append(current)
    return blocks


def _packed_block_length(block: list[int], query_length: int) -> int:
    """Estimate one block's packed prompt length in tokens."""
    return (
        _LISTWISE_PACKING_FIXED_OVERHEAD_TOKENS
        + _LISTWISE_PACKING_PER_DOC_OVERHEAD_TOKENS * len(block)
        + sum(block)
        + 2 * query_length
    )


def derive_listwise_doc_budget(
    doc_lengths: list[int],
    query_length: int,
    budget: int,
) -> int:
    """Largest uniform per-document token cap ``T`` such that packing every
    document (each first clipped to ``T``) still fits one listwise block
    within ``budget`` tokens.

    Pure water-filling: short documents are left untouched, only documents
    longer than ``T`` are trimmed -- this is the ADR-0077 single-block
    invariant's solver. ``packed(cap) = sum(min(length, cap) for length in
    doc_lengths)`` is monotonically non-decreasing in ``cap`` (unlike
    ``_simulate_listwise_blocks``, whose block boundaries shift
    non-monotonically with ``model_max_length``), so a plain binary search is
    valid here -- no coarse-then-fine scan needed.

    No tokenizer/model dependency; same pure-function contract as
    ``_packed_block_length``/``_simulate_listwise_blocks``.

    Returns 0 when even every document clipped to nothing still can't fit
    the fixed/per-document/query overhead within ``budget`` -- the caller
    must fall back to a lighter document representation or the
    ADR-0076 split backstop.
    """
    n = len(doc_lengths)
    if n == 0:
        return 0
    overhead = (
        _LISTWISE_PACKING_FIXED_OVERHEAD_TOKENS
        + _LISTWISE_PACKING_PER_DOC_OVERHEAD_TOKENS * n
        + 2 * query_length
    )
    doc_token_budget = budget - overhead
    if doc_token_budget <= 0:
        return 0

    def _packed(cap: int) -> int:
        return sum(min(length, cap) for length in doc_lengths)

    lo, hi = 0, max(doc_lengths)
    if _packed(hi) <= doc_token_budget:
        return hi
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _packed(mid) <= doc_token_budget:
            lo = mid
        else:
            hi = mid - 1
    return lo


def derive_listwise_model_max_length(
    doc_lengths: list[int],
    query_length: int,
    budget: int,
    max_doc_length: int,
    block_size: int = _LISTWISE_BLOCK_SIZE,
) -> int:
    """Derive the tokenizer ``model_max_length`` that keeps every simulated
    block's packed length within ``budget`` tokens.

    ADR-0076 splitting backstop, demoted by ADR-0077: with the single-block
    invariant enforced by adaptive truncation
    (``derive_listwise_doc_budget``), this function only runs when that
    truncation estimate under-shoots (decode/re-encode drift, or document
    starvation with no lighter fallback representation available) -- multi-
    block splitting past this point is an accepted, logged consequence, not
    an error.

    Not closed-form: a block can overshoot ``model_max_length`` by up to one
    document (``_simulate_listwise_blocks`` appends before checking
    capacity), so this seeds from the closed-form upper bound assuming a
    single block, then verifies by simulation and steps down until every
    block validates. Block boundaries shift with ``model_max_length``, so
    validity is not strictly monotone in it -- this does a bounded
    coarse-then-fine linear scan (never eliminating a region on an assumed
    trend) rather than a binary search, and always re-verifies the final
    answer by direct simulation.
    """
    floor = 2 * query_length + max_doc_length + 1
    n = len(doc_lengths)
    seed = max(
        floor,
        budget
        + max_doc_length
        - _LISTWISE_PACKING_FIXED_OVERHEAD_TOKENS
        - _LISTWISE_PACKING_PER_DOC_OVERHEAD_TOKENS * n,
    )

    def _valid(m: int) -> bool:
        blocks = _simulate_listwise_blocks(
            doc_lengths, query_length, m, max_doc_length, block_size
        )
        return all(_packed_block_length(b, query_length) <= budget for b in blocks)

    span = max(0, seed - floor)
    coarse_step = max(1, span // 64)

    largest_valid: int | None = None

    m = seed
    while m >= floor:
        if _valid(m):
            largest_valid = m
            break
        m -= coarse_step

    # Refine: the coarse grid can step past the true largest-valid boundary
    # (invalid at m, valid at m - 1, ..., valid at m - coarse_step + 1) --
    # recover it with a fine-grained scan of just that gap.
    if largest_valid is not None and coarse_step > 1:
        m = min(seed, largest_valid + coarse_step - 1)
        while m > largest_valid:
            if _valid(m):
                largest_valid = m
                break
            m -= 1

    if largest_valid is not None:
        return largest_valid
    # No M in [floor, seed] validated by simulation -- floor is the absolute
    # safety floor (one document per block); a pathologically small budget
    # relative to max_doc_length can still exceed it, but there is nothing
    # smaller left to try.
    return floor


def _resolve_single_token_id(tokenizer: "AutoModel", text: str) -> int:
    """Resolve a text string to a single token ID, trying variants.

    Args:
        tokenizer: HuggingFace tokenizer instance
        text: Token text to resolve (e.g., "Yes", "No")

    Returns:
        Single token ID

    Raises:
        RuntimeError: If text cannot be resolved to a single token
    """
    # Official Qwen3-Reranker recipe resolves yes/no via a direct vocabulary
    # lookup (convert_tokens_to_ids), not encode(); prefer that exact lookup
    # and fall back to encode()-based variants for tokenizers whose raw vocab
    # entry differs (e.g. a leading-space or sentencepiece marker form).
    direct_id = tokenizer.convert_tokens_to_ids(text)
    if direct_id is not None and direct_id != tokenizer.unk_token_id:
        return direct_id
    for variant in [text, f" {text}"]:
        ids = tokenizer.encode(variant, add_special_tokens=False)
        if len(ids) == 1:
            return ids[0]
    raise RuntimeError(
        f"Cannot resolve '{text}' to a single token via convert_tokens_to_ids "
        f"or encode() variants ('{text}', ' {text}'). "
        f"Tokenizer: {type(tokenizer).__name__}. "
        f"Verify the model supports single-token Yes/No classification."
    )


# signature_head mode caps (see _build_rerank_document): head-line count is
# roughly "signature + decorators + first statements"; the docstring cap keeps
# a long module docstring from consuming the whole body budget.
_SIGNATURE_HEAD_LINES = 12
_SIGNATURE_HEAD_DOCSTRING_CAP = 300


def _scores_finite(jina_results: list) -> bool:
    """True when every ``relevance_score`` in a vendor result list is finite."""
    for item in jina_results:
        try:
            if not math.isfinite(float(item["relevance_score"])):
                return False
        except (KeyError, TypeError, ValueError):
            continue
    return True


def _build_rerank_document(candidate, max_chars: int, mode: str = "full") -> str:
    """Chunk text with structural context, capped to the reranker's budget.

    Fallback chain, highest fidelity first: ``bm25_text`` (full raw chunk
    source, persisted per-chunk so ``resync_bm25_from_dense`` can rebuild BM25
    from dense authority — see ``hybrid_searcher.py``) -> ``content_preview``
    (legacy ≤200-char snippet) -> ``chunk_id`` (last resort when metadata is
    entirely empty). Deliberately skips ``metadata["content"]``: on BM25-won
    candidates that key holds the path/symbol-*augmented* BM25 document (see
    ``search/tokenization.py:augment_bm25_document``), not clean source, and
    it is absent on dense-won and expansion candidates.

    Prepends ``ID: {chunk_id}\\n`` so both reranker classes see the same
    structural context (file path + symbol name) that helps distinguish
    methods from their containing classes.

    Args:
        candidate: SearchResult with ``.chunk_id`` and ``.metadata``
        max_chars: Maximum length of the document body (header excluded)
        mode: Document representation (``RerankerConfig.doc_representation_mode``).
            ``"full"`` — the full source body (behaviour unchanged, byte-identical
            to the pre-A4 builder). ``"signature_head"`` — body-light A4 pilot:
            ``path: .. | parent: ..`` line + capped docstring + first
            ``_SIGNATURE_HEAD_LINES`` source lines, all sharing ``max_chars``.

    Returns:
        ``"ID: {chunk_id}\\n{body}"``, body truncated to ``max_chars``

    Raises:
        ValueError: On an unrecognized ``mode`` (RerankerConfig's ``choices``
            validation normally catches this upstream).

    Note: the ``ID:`` header is prepended *after* truncation, so it is never
    counted against ``max_chars`` in EITHER mode — the real per-document
    payload handed to the reranker is ``max_chars`` plus header length.
    Harmless at today's values, but any future packed-sequence budget
    arithmetic (see ``JinaRerankerV3.__init__`` and ADR-0011) should account
    for it.
    """
    if mode not in ("full", "signature_head"):
        raise ValueError(
            f"Unsupported doc_representation_mode {mode!r}; "
            "expected 'full' or 'signature_head'"
        )

    source = candidate.metadata.get("bm25_text") or candidate.metadata.get(
        "content_preview", ""
    )

    if mode == "signature_head":
        parts: list[str] = []
        context_bits: list[str] = []
        path = candidate.metadata.get("relative_path", "")
        parent = candidate.metadata.get("parent_name", "")
        if path:
            context_bits.append(f"path: {path}")
        if parent:
            context_bits.append(f"parent: {parent}")
        if context_bits:
            parts.append(" | ".join(context_bits))
        docstring = candidate.metadata.get("docstring", "")
        if docstring:
            parts.append(docstring[:_SIGNATURE_HEAD_DOCSTRING_CAP])
        if source:
            parts.append("\n".join(source.splitlines()[:_SIGNATURE_HEAD_LINES]))
        body = "\n".join(parts)
    else:
        body = source

    if not body:
        body = candidate.chunk_id
    if len(body) > max_chars:
        body = body[:max_chars]
    return f"ID: {candidate.chunk_id}\n{body}"


class BaseReranker(abc.ABC):
    """Abstract base owning shared lifecycle for all reranker implementations.

    Three methods — ``is_loaded``, ``get_vram_usage``, and ``cleanup`` — are
    byte-identical across ``NeuralReranker``, ``GenerativeReranker``, and
    ``JinaRerankerV3``.  This class is the single owner; concrete classes
    inherit them rather than copying them.

    Concrete classes must:

    * Set ``self._model = None`` and ``self._logger`` in ``__init__``.
    * Declare ``self.device`` in ``__init__``.
    * Override ``_CLEANUP_LOG_MSG`` with the class-specific log string.
    * Override ``_cleanup_extra()`` to release resources beyond ``self._model``
      (e.g. ``GenerativeReranker`` also deletes its tokenizer).
    * Implement ``rerank()``.
    """

    # Subclasses override this string for the cleanup log message.
    _CLEANUP_LOG_MSG: str = "Cleaning up reranker model"

    # Declared here so type checkers know the base methods can access these;
    # concrete __init__ methods set the actual values.
    _model: object | None
    _logger: logging.Logger

    @abc.abstractmethod
    def rerank(self, query: str, candidates: list, top_k: int = 10) -> list:
        """Rerank candidates by relevance to *query* and return the top *top_k*."""

    # ------------------------------------------------------------------
    # Shared lifecycle — single implementation, all three classes inherit
    # ------------------------------------------------------------------

    def is_loaded(self) -> bool:
        """Return ``True`` if model weights are loaded in memory."""
        return self._model is not None

    def get_vram_usage(self) -> float:
        """Return current VRAM usage in MB, or 0.0 if unloaded or no GPU."""
        if not self.is_loaded() or not torch.cuda.is_available():
            return 0.0
        return torch.cuda.memory_allocated() / (1024 * 1024)

    def _cleanup_extra(self) -> None:
        """Release resources beyond ``self._model``.

        Default is a no-op.  ``GenerativeReranker`` overrides this to also
        delete ``self._tokenizer``.
        """
        return  # No-op default; override in subclasses that hold extra resources.

    def cleanup(self) -> None:
        """Release GPU memory and model resources."""
        if self._model is not None:
            self._logger.info(self._CLEANUP_LOG_MSG)
            del self._model
            self._model = None
            self._cleanup_extra()
            import gc

            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()


class NeuralReranker(BaseReranker):
    """Cross-encoder neural reranker using BAAI/bge-reranker-v2-m3.

    This reranker provides semantic relevance scoring on top of RRF fusion results,
    improving search quality by 15-25% for complex queries. It uses a cross-encoder
    architecture that jointly processes query-document pairs for accurate ranking.

    Performance:
        - VRAM: ~1.5GB
        - Latency: +150-300ms per search
        - Batch processing for efficiency
        - Lazy loading to minimize startup overhead

    Example:
        >>> reranker = NeuralReranker()
        >>> results = reranker.rerank("authentication functions", candidates, top_k=10)
    """

    def __init__(
        self,
        model_name: str = "BAAI/bge-reranker-v2-m3",
        device: str | None = None,
        batch_size: int = 16,
    ):
        """Initialize NeuralReranker with lazy loading.

        Args:
            model_name: HuggingFace model ID for cross-encoder
            device: Device to run on ('cuda', 'cpu', or None for auto-detect)
            batch_size: Batch size for inference
        """
        self.model_name = model_name
        self.batch_size = batch_size
        self._model = None  # Lazy loading
        self._load_lock = threading.Lock()
        # Serializes inference calls (predict()) — separate from _load_lock, which
        # only guards the one-time model load. CrossEncoder.predict is not documented
        # as thread-safe under concurrent calls; this mirrors CodeEmbedder's
        # _lifecycle_lock pattern (embeddings/embedder.py). Lock ordering is always
        # _infer_lock -> _load_lock (resolve self.model before acquiring _infer_lock),
        # never the reverse.
        self._infer_lock = threading.Lock()
        self._logger = logging.getLogger(__name__)

        # Auto-detect device
        if device is None:
            self.device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self.device = device

    @property
    def model(self) -> "CrossEncoder":
        """Lazy load cross-encoder model on first access.

        Returns:
            CrossEncoder: Loaded model instance
        """
        if self._model is None:
            with self._load_lock:
                if self._model is None:
                    # Re-apply VRAM cap before loading reranker weights — embedder and
                    # other processes may have changed free VRAM since server startup.
                    try:
                        from embeddings.vram_budget import VramBudget
                    except ImportError as e:
                        self._logger.debug(
                            "VRAM cap re-apply skipped (non-fatal): %s", e
                        )
                    else:
                        VramBudget.reapply_cap(self._logger)
                    self._logger.info(f"Loading reranker model: {self.model_name}")
                    from sentence_transformers import CrossEncoder

                    from embeddings.model_loader import guard_stream_capture_query

                    guard_stream_capture_query()

                    with get_activity().model_load(self.model_name):
                        self._model = CrossEncoder(
                            self.model_name,
                            device=self.device,
                            max_length=512,
                        )
                    self._logger.info(f"Reranker loaded on {self.device}")
        return self._model

    def _apply_rerank_score(self, candidate, score: float) -> None:
        candidate.metadata["original_score"] = candidate.score
        candidate.metadata["reranker_score"] = float(score)
        candidate.score = float(score)

    def rerank(
        self,
        query: str,
        candidates: list,  # List[SearchResult]
        top_k: int = 10,
    ) -> list:
        """Rerank candidates using cross-encoder semantic scoring.

        Args:
            query: The search query
            candidates: List of SearchResult objects from RRF
            top_k: Unused for scoring — kept for BaseReranker signature parity
                (see JinaRerankerV3.rerank's docstring for why). ``model.predict``
                already scores every candidate in one call (batch_size only
                controls internal batching, not an early exit), so truncating
                to top_k here first would only starve rerank_by_query's
                dedupe_split_blocks backfill for free.

        Returns:
            Full ranked list of SearchResult objects with reranker_score in metadata
        """
        if not candidates:
            return []

        pairs = []
        for candidate in candidates:
            content = (
                candidate.metadata.get("content_preview", "") or candidate.chunk_id
            )
            pairs.append((query, content))

        model = self.model  # resolve (lazy load under _load_lock) before _infer_lock
        try:
            with self._infer_lock:
                scores = model.predict(
                    pairs,
                    batch_size=self.batch_size,
                    show_progress_bar=False,
                )
        finally:
            # Pool-wide policy: release cached-but-unused CUDA allocator blocks after
            # every rerank() call, on both success and failure. Originally added only to
            # JinaRerankerV3 (whose variable-length listwise context caused torch_reserved
            # to grow monotonically 8.3GB->13.5GB across searches on an RTX 4090 while
            # torch_allocated stayed flat); applied here too for pool-wide consistency.
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

        scored_candidates = list(zip(candidates, scores, strict=True))
        scored_candidates.sort(key=lambda x: x[1], reverse=True)

        results = []
        for candidate, score in scored_candidates:
            self._apply_rerank_score(candidate, score)
            results.append(candidate)

        self._logger.debug(
            f"Reranked {len(candidates)} candidates → {len(results)} results"
        )
        return results

    def rerank_batch(
        self,
        batch: list[tuple[str, list]],  # list of (query, candidates)
        top_k: int = 10,
    ) -> list[list]:
        """Rerank multiple (query, candidates) pairs in a single forward pass.

        Flattens all (query, doc) pairs across all queries into one
        CrossEncoder.predict call, then splits results back by original offsets.
        Under concurrent load this is significantly cheaper than N separate
        rerank() calls because the GPU sees one large batch instead of N small ones.

        Warning:
            Scoring mutates each candidate in-place (``metadata["original_score"]``,
            ``metadata["reranker_score"]``, ``score``). Callers must not share a
            single candidate object across multiple batch entries — the second
            mutation would overwrite ``original_score`` with the first entry's
            reranker score rather than the true pre-rerank score.

        Args:
            batch: List of (query_str, candidates_list) tuples.
            top_k: Number of results to return per query.

        Returns:
            List of reranked candidate lists, one per input query.
        """
        if not batch:
            return []

        all_pairs: list[tuple[str, str]] = []
        offsets: list[int] = []

        for query, candidates in batch:
            offsets.append(len(all_pairs))
            for candidate in candidates:
                content = (
                    candidate.metadata.get("content_preview", "") or candidate.chunk_id
                )
                all_pairs.append((query, content))

        if not all_pairs:
            return [[] for _ in batch]

        model = self.model  # resolve (lazy load under _load_lock) before _infer_lock
        try:
            with self._infer_lock:
                all_scores = model.predict(
                    all_pairs,
                    batch_size=self.batch_size,
                    show_progress_bar=False,
                )
        finally:
            # See rerank() above: pool-wide policy, release after every call.
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

        results = []
        for i, (_, candidates) in enumerate(batch):
            start = offsets[i]
            end = offsets[i + 1] if i + 1 < len(offsets) else len(all_pairs)
            scores = all_scores[start:end]
            scored = sorted(
                zip(candidates, scores, strict=True), key=lambda x: x[1], reverse=True
            )
            query_results = []
            for candidate, score in scored[:top_k]:
                self._apply_rerank_score(candidate, score)
                query_results.append(candidate)
            results.append(query_results)

        return results

    # Lifecycle methods (is_loaded, get_vram_usage, cleanup) are owned by BaseReranker.


# Qwen3-Reranker official prompt template (arXiv:2506.05176, "Qwen3 Embedding" tech
# report, §2 "Reranking Models"). Qwen3-Reranker models are fine-tuned specifically on
# this chat-wrapped <Instruct>/<Query>/<Document> format with lowercase "yes"/"no"
# target tokens. An ad-hoc prompt (no chat wrapper, capitalized Yes/No) is off-distribution
# for the model and produces poorly-calibrated, sometimes inverted relevance scores —
# verified empirically: on a real query the official template restored the correct top
# candidates that the ad-hoc prompt had buried below unrelated results.
_QWEN_RERANK_DEFAULT_INSTRUCTION = (
    "Given a code search query, retrieve relevant code that answers the query"
)
_QWEN_RERANK_SYSTEM_PREFIX = (
    "<|im_start|>system\n"
    "Judge whether the Document meets the requirements based on the Query and the "
    'Instruct provided. Note that the answer can only be "yes" or "no".<|im_end|>\n'
    "<|im_start|>user\n"
)
_QWEN_RERANK_ASSISTANT_SUFFIX = (
    "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
)


class GenerativeReranker(BaseReranker):
    """Qwen3-style generative reranker using yes/no token probability.

    Uses the official Qwen3-Reranker instruct template (chat-wrapped
    <Instruct>/<Query>/<Document> fields, lowercase yes/no target tokens; see
    arXiv:2506.05176 §2). This reranker leverages the full LLM "world knowledge" for
    relevance scoring, achieving +8.7 points over discriminative cross-encoders on the
    MTEB-R benchmark.

    Performance:
        - VRAM: ~1.5GB
        - Latency: +200-400ms per search (slower than cross-encoder)
        - Batch processing with autocast for efficiency
        - Lazy loading to minimize startup overhead

    Example:
        >>> reranker = GenerativeReranker()
        >>> results = reranker.rerank("authentication functions", candidates, top_k=10)
    """

    def __init__(
        self,
        model_name: str = "Qwen/Qwen3-Reranker-0.6B",
        device: str | None = None,
        instruction: str | None = None,
        batch_size: int = 16,
        doc_max_chars: int = 4000,
        doc_representation_mode: str = "full",
    ):
        """Initialize GenerativeReranker with lazy loading.

        Args:
            model_name: HuggingFace model ID for generative reranker
            device: Device to run on ('cuda', 'cpu', or None for auto-detect)
            instruction: Task instruction inserted into the official Qwen3-Reranker
                <Instruct> field (Qwen3-Reranker is "Instruction Aware" per the model's
                technical report). ``None`` uses the default code-retrieval instruction;
                pass ``""`` explicitly to send an empty instruction.
            batch_size: Number of prompts per forward pass. Chunking keeps the
                logits tensor bounded regardless of candidate-pool size (see rerank()).
            doc_max_chars: Maximum document body length fed to the prompt (see
                ``_build_rerank_document``). Pointwise architecture — cost scales
                with ``batch_size * doc_max_chars`` per forward pass, so this can
                afford a larger budget than the listwise ``JinaRerankerV3``.
            doc_representation_mode: How ``_build_rerank_document`` renders each
                candidate ("full" or "signature_head"); see
                ``RerankerConfig.doc_representation_mode``. Construction-baked.
        """
        self.model_name = model_name
        self.instruction = (
            instruction if instruction is not None else _QWEN_RERANK_DEFAULT_INSTRUCTION
        )
        self.batch_size = batch_size
        self.doc_max_chars = doc_max_chars
        self.doc_representation_mode = doc_representation_mode
        self._model = None
        self._tokenizer = None
        # Resolved once in _ensure_loaded() and reused by rerank()'s autocast call so
        # the weight dtype and the autocast compute dtype never disagree (autocast's
        # CUDA default is float16, which would silently undo a bf16 weight load).
        self._autocast_dtype: torch.dtype | None = None
        # Incremented on every fallback-to-original-order path (OOM/RuntimeError/
        # ValueError during inference, or unresolvable yes/no token). A benchmark run
        # with fallback_count > 0 produced RRF-order results for at least one batch and
        # must be discarded — see rerank()'s except block.
        self.fallback_count = 0
        # Serializes the tokenize+forward inference region — this class has no
        # _load_lock (its lazy load via _ensure_loaded() is unguarded, a pre-existing
        # gap out of scope here); _infer_lock still prevents concurrent callers from
        # borrowing the shared HF fast tokenizer at the same time (see rerank()).
        self._infer_lock = threading.Lock()
        self._logger = logging.getLogger(__name__)

        # Auto-detect device
        if device is None:
            self.device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self.device = device

    def _ensure_loaded(self) -> None:
        """Lazy load model and tokenizer on first access."""
        if self._model is None:
            # Re-apply VRAM cap before loading generative reranker weights.
            try:
                from embeddings.vram_budget import VramBudget
            except ImportError as e:
                self._logger.debug("VRAM cap re-apply skipped (non-fatal): %s", e)
            else:
                VramBudget.reapply_cap(self._logger)
            self._logger.info(f"Loading generative reranker: {self.model_name}")
            from transformers import AutoModelForCausalLM, AutoTokenizer

            from embeddings.model_loader import guard_stream_capture_query

            guard_stream_capture_query()

            # bfloat16 is Qwen3's native training dtype; fp16 can overflow at 4B.
            # Resolved once and reused by rerank()'s autocast call (see __init__).
            if self.device == "cuda":
                self._autocast_dtype = (
                    torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
                )
            else:
                self._autocast_dtype = torch.float32

            self._tokenizer = AutoTokenizer.from_pretrained(
                self.model_name, trust_remote_code=True
            )
            # Qwen's own reference implementation left-pads so the last sequence
            # position is the last real token for every row (see rerank()'s
            # logits_to_keep=1 read of logits[:, -1, :]).
            self._tokenizer.padding_side = "left"
            # Truncate from the left (start) of the tokenized prompt so the
            # assistant suffix (<|im_end|>...<think>...) that logits[:, -1, :]
            # reads always survives — right truncation would eat it whenever a
            # prompt exceeds max_length.
            self._tokenizer.truncation_side = "left"

            load_kwargs = {
                "torch_dtype": self._autocast_dtype,
                "trust_remote_code": True,
            }
            with get_activity().model_load(self.model_name):
                self._model = AutoModelForCausalLM.from_pretrained(
                    self.model_name, **load_kwargs
                ).to(self.device)
            self._logger.info(
                f"Generative reranker loaded on {self.device} "
                f"(dtype={self._autocast_dtype})"
            )

    @property
    def model(self) -> "AutoModel":
        """Get the generative reranker model (lazy loaded)."""
        self._ensure_loaded()
        return self._model

    @property
    def tokenizer(self) -> "AutoModel":
        """Get the tokenizer (lazy loaded)."""
        self._ensure_loaded()
        return self._tokenizer

    def rerank(
        self,
        query: str,
        candidates: list,  # List[SearchResult]
        top_k: int = 10,
    ) -> list:
        """Rerank candidates using generative Yes/No probability scoring.

        Uses batched inference for O(1) forward passes instead of O(N).
        Falls back to returning candidates in original order on failure.

        Args:
            query: The search query
            candidates: List of SearchResult objects from RRF
            top_k: Number of results to return after reranking

        Returns:
            Reranked list of SearchResult objects with reranker_score in metadata
        """
        if not candidates:
            return []

        model = self.model
        tokenizer = self.tokenizer

        # Resolve token IDs with validation and graceful fallback.
        # Lowercase "yes"/"no" per the official Qwen3-Reranker template (arXiv:2506.05176)
        # — the model was fine-tuned on these exact target tokens.
        try:
            yes_token_id = _resolve_single_token_id(tokenizer, "yes")
            no_token_id = _resolve_single_token_id(tokenizer, "no")
        except RuntimeError as e:
            self.fallback_count += 1
            self._logger.error(
                f"Token resolution failed: {e}. Returning candidates in original order."
            )
            results = []
            for candidate in candidates[:top_k]:
                candidate.metadata["original_score"] = candidate.score
                candidate.metadata["reranker_score"] = candidate.score
                results.append(candidate)
            return results

        # Build all prompts using the official Qwen3-Reranker instruct template
        # (chat-wrapped <Instruct>/<Query>/<Document> fields; see module-level constants).
        prompts = []
        for candidate in candidates:
            content = _build_rerank_document(
                candidate, self.doc_max_chars, mode=self.doc_representation_mode
            )
            prompt = (
                f"{_QWEN_RERANK_SYSTEM_PREFIX}"
                f"<Instruct>: {self.instruction}\n<Query>: {query}\n<Document>: {content}"
                f"{_QWEN_RERANK_ASSISTANT_SUFFIX}"
            )
            prompts.append(prompt)

        # Batched inference with graceful fallback. _infer_lock covers the whole
        # tokenize->forward region: the fast-tokenizer borrow happens in the
        # tokenizer(...) call itself, not just the model forward pass. Chunked into
        # self.batch_size-sized groups so the logits tensor stays bounded regardless
        # of candidate-pool size or max_length (top_k_candidates=30 at 4B would
        # otherwise produce a single [30, max_length, vocab] multi-GiB forward pass
        # on top of ~8 GB of weights).
        scores: list[float] = []
        try:
            with self._infer_lock:
                for start in range(0, len(prompts), self.batch_size):
                    batch_prompts = prompts[start : start + self.batch_size]
                    inputs = tokenizer(
                        batch_prompts,
                        return_tensors="pt",
                        padding=True,
                        truncation=True,
                        max_length=2048,
                    ).to(self.device)

                    with torch.no_grad():
                        autocast_kwargs = {"device_type": "cuda"}
                        if self._autocast_dtype is not None:
                            autocast_kwargs["dtype"] = self._autocast_dtype
                        if self.device == "cuda":
                            with torch.autocast(**autocast_kwargs):
                                outputs = model(**inputs, logits_to_keep=1)
                        else:
                            outputs = model(**inputs, logits_to_keep=1)

                        # With left padding + logits_to_keep=1, position -1 is the last
                        # real token for every row (Qwen's own reference implementation
                        # relies on the same invariant). Shrinks the logits tensor from
                        # [B, seq, vocab] to [B, 1, vocab] — arithmetically identical to
                        # the attention_mask-indexed lookup this replaces, just bounded.
                        last_logits = outputs.logits[:, -1, :]

                        # Softmax over [yes, no] token logits to get P(Yes)
                        yn_logits = last_logits[:, [yes_token_id, no_token_id]]
                        probs = torch.softmax(yn_logits, dim=1)
                        scores.extend(
                            probs[:, 0].cpu().tolist()
                        )  # P(Yes) per candidate

        except (torch.cuda.OutOfMemoryError, RuntimeError, ValueError) as e:
            self.fallback_count += 1
            self._logger.error(
                f"Batched inference failed ({type(e).__name__}): {e}. "
                "Returning candidates in original order."
            )
            # Graceful fallback: return top_k candidates with original scores preserved
            results = []
            for candidate in candidates[:top_k]:
                candidate.metadata["original_score"] = candidate.score
                candidate.metadata["reranker_score"] = candidate.score
                results.append(candidate)
            return results
        finally:
            # Pool-wide policy (see NeuralReranker.rerank() above): release cached-but-
            # unused CUDA allocator blocks after every call, on both success and failure.
            # `finally` runs even though the except branch above returns early.
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

        # Pair candidates with scores and sort
        scored_candidates = list(zip(candidates, scores, strict=True))
        scored_candidates.sort(key=lambda x: x[1], reverse=True)

        # Return top_k results with updated metadata and score
        results = []
        for candidate, score in scored_candidates[:top_k]:
            candidate.metadata["original_score"] = candidate.score
            candidate.metadata["reranker_score"] = float(score)
            candidate.score = float(score)
            results.append(candidate)

        self._logger.debug(
            f"Reranked {len(candidates)} candidates → {len(results)} results"
        )
        return results

    _CLEANUP_LOG_MSG = "Cleaning up generative reranker model"

    def _cleanup_extra(self) -> None:
        """Also release the tokenizer held by GenerativeReranker."""
        del self._tokenizer
        self._tokenizer = None

    # is_loaded, get_vram_usage, cleanup are owned by BaseReranker.


class JinaRerankerV3(BaseReranker):
    """Jina listwise reranker (v3 / v3.5) with 'last but not late' interaction.

    This class serves both ``jinaai/jina-reranker-v3`` and
    ``jinaai/jina-reranker-v3.5`` (see ``JINA_LISTWISE_RERANKERS``) — same
    class, loader, output shape and license; the ``rerank()`` API differs
    per checkpoint and is resolved by introspection (see
    ``_resolve_length_kwargs``), never by branching on ``model_name`` here.

    This reranker processes ALL candidates together in one shared context
    window (a single forward pass with full cross-document attention), scoring
    each document's embedding-marker position against the query's own
    embedding-marker position via cosine similarity of projected embeddings
    (arXiv 2509.25085v4 sec 3.1-3.2). The underlying model builds the prompt
    itself (``format_docs_prompts_func``, incl. its special embedding-marker
    tokens); this class must never construct that sandwich prompt by hand.

    Performance (measured on ``jinaai/jina-reranker-v3`` at doc_max_chars=1000,
    SSCG gate run, 30-candidate pool, RTX 4090 — v3.5 numbers are unmeasured
    pending its own SSCG A/B, see docs/adr/0039):
        - VRAM: ~13.2GB peak (reserved-memory ratchet across a session —
          see the ``empty_cache()`` policy note in ``_attempt_rerank``'s
          ``finally``, run once per attempt from ``rerank()``)
        - Latency: ~4000ms/query at 30 candidates x ~1000-char documents
        - Listwise: released code uses ``block_size=125`` docs/forward pass;
          our 30-candidate pool fits in a single block/forward pass. Context-
          window occupancy is not the binding constraint though — raising
          doc_max_chars to 4000 measured peak_vram_reserved_gb 27.66 on this
          24GB card (WDDM spill to host RAM, no OOM) and ~3x latency with
          42-45/96 queries stalling past 8s. See
          docs/adr/0011-listwise-reranker-doc-cap.md.

    v3.5 architecture note: 28-layer hybrid 3L2G attention schedule
    (``sliding_window=1024`` on most layers, a few global). On this stack
    (transformers, sdpa, no flash-attn) the window is enforced via
    ``create_sliding_window_causal_mask`` — correctness engages, but the
    published FlashAttention-2 speedup does not transfer to sdpa. Per-doc
    token ceiling is 8192 (vs v3's 2048); ``listwise_doc_max_chars`` is the
    binding truncation on this corpus either way (see ``__init__``).

    Example:
        >>> reranker = JinaRerankerV3()
        >>> results = reranker.rerank("authentication functions", candidates, top_k=10)
    """

    #: Accepted ``dtype`` values -> torch dtype ("auto" = checkpoint default, bf16).
    DTYPE_MAP: dict[str, "str | torch.dtype"] = {
        "auto": "auto",
        "fp32": torch.float32,
        "bf16": torch.bfloat16,
        "fp16": torch.float16,
    }

    #: Pinned Hub revision for the ``trust_remote_code`` load (full commit
    #: hash, never a branch). The checkpoint ships its own ``modeling.py``,
    #: so an unpinned load would silently pick up a vendor republish and
    #: invalidate every published canon. ``d7d7e73b`` is the Hub tip since
    #: 2026-08-10 and the snapshot every canon from then on was measured on;
    #: bumping it is a new canon check. Applied to the config and model
    #: loads in ``_load_or_fetch``; the vendor tokenizer load has no revision
    #: hook (see ``_tokenizer_snapshot_revision``).
    REVISION = "d7d7e73b6ea138ced340b83865931b5dfb6c97aa"

    #: model_name -> pinned revision. This class also serves
    #: ``jinaai/jina-reranker-v3.5`` (``JINA_LISTWISE_RERANKERS``), whose repo
    #: does not contain the v3 commit, so only v3 is pinned; a model absent
    #: here loads the Hub ``main`` ref exactly as before the pin.
    REVISIONS: dict[str, str] = {"jinaai/jina-reranker-v3": REVISION}

    #: attention_backend -> SDPBackend names handed to torch.nn.attention.sdpa_kernel.
    #: "default" is absent on purpose: it means "no context manager at all".
    SDPA_BACKENDS: dict[str, tuple[str, ...]] = {
        "cudnn": ("CUDNN_ATTENTION", "MATH"),
        "efficient": ("EFFICIENT_ATTENTION", "MATH"),
        "math": ("MATH",),
    }
    #: Arms whose first-choice kernel exists only on CUDA. Off CUDA they leave
    #: the sdpa_kernel context out entirely (torch's own dispatch, same as
    #: "default") instead of pinning a list that would degrade to MATH.
    CUDA_ONLY_BACKENDS: frozenset[str] = frozenset({"cudnn", "efficient"})

    def __init__(
        self,
        model_name: str = "jinaai/jina-reranker-v3",
        device: str | None = None,
        doc_max_chars: int = 1000,
        dtype: str = "auto",
        doc_representation_mode: str = "full",
        listwise_packed_token_budget: int = 8192,
        listwise_window_fit: str = "truncate",
        attention_backend: str = "cudnn",
    ):
        """Initialize JinaRerankerV3 with lazy loading.

        Args:
            model_name: HuggingFace model ID for Jina reranker
            device: Device to run on ('cuda', 'cpu', or None for auto-detect)
            listwise_packed_token_budget: Ceiling, in tokens, on one packed
                listwise block's prompt length (query + preamble + all
                documents in that block). ``rerank()`` engages this by
                lowering the tokenizer's ``model_max_length``, which makes
                v3's own block-flush loop (vendor ``modeling.py``) sub-divide
                the window instead of packing every candidate into one flat
                prompt — see ``RerankerConfig.listwise_packed_token_budget``
                and docs/adr/0076-bound-the-listwise-packed-window-by-tokens.md.
                v3.5-only: a no-op when ``_resolve_length_kwargs`` is empty.
            dtype: Weight dtype — "auto" (checkpoint default, bf16), "fp32",
                "bf16", or "fp16". bf16 listwise scoring is run-to-run
                non-deterministic at ranking boundaries (context-dependent
                scores + reduced mantissa); "fp32" doubles reranker VRAM
                (~2.4 GB for the 0.6B model) in exchange for reproducible
                scores.
            doc_max_chars: Maximum document body length per candidate (see
                ``_build_rerank_document``). Listwise architecture — ALL
                candidates share one context window, so cost does scale with
                ``top_k_candidates * doc_max_chars``. Context-window
                occupancy alone looks safe raising this to 4000 — the
                30-doc shared context only grows ~5.4K -> ~8.8K tokens of
                the 131K window, and 0% of docs hit the model's own
                per-doc token ceiling at either cap (2048 on v3, 8192 on
                v3.5) — but that is not the binding resource: attention
                activation memory scales
                O(n^2) in the packed sequence length, and the paper's own
                Table 5 lists an "Effective Sequence Length" of 8,192 as a
                figure distinct from the 131K Context Length — the ~8.8K
                estimate at 4000 already crosses that tighter, governing
                budget while looking safe against the window alone. A
                4-run SSCG sweep at
                4000 measured peak_vram_reserved_gb 27.66 on a 24GB card (a
                WDDM shared-memory spill to host RAM — no OOM raised) with
                42-45/96 queries stalling past 8s (max 354.9s) and every
                quality metric flat-to-negative within the noise floor. See
                docs/adr/0011-listwise-reranker-doc-cap.md. 1000 chars
                truncates 45.7% of chunks in this index (40.3% of
                characters retained); 4000 truncates only 6.3% but is not
                worth the cost above. Aligned with
                ``GenerativeReranker.doc_max_chars`` in neither value nor
                rationale — that budget is pointwise and stays at 4000.
            doc_representation_mode: How ``_build_rerank_document`` renders each
                candidate ("full" or "signature_head"); see
                ``RerankerConfig.doc_representation_mode``. Construction-baked.
            listwise_window_fit: How ``rerank()`` keeps a packed listwise
                window within ``listwise_packed_token_budget`` — "truncate"
                (default, ADR-0077): adaptively lower a uniform per-document
                token cap (``derive_listwise_doc_budget``) until the whole
                window packs into ONE listwise block, falling back to
                ``signature_head`` rendering and then to the "split"
                mechanism below if even that starves. "split" (ADR-0076's
                original mechanism, kept as an escape hatch): let v3's own
                multi-block flush loop sub-divide the window instead. See
                ``RerankerConfig.listwise_window_fit``.
            attention_backend: Which SDPA kernel the listwise forward runs
                on -- "cudnn" (the default since 2026-10-19, ADR-0088; the
                value bit-identical with the published canon), "default"
                (no ``sdpa_kernel`` context, torch's own dispatch, which is
                the math kernel every pre-10-19 canon ran on), "efficient"
                or "math" (see ``SDPA_BACKENDS``; MATH stays in every list
                as the fallback). "cudnn" and "efficient" are CUDA-only:
                on any other device they behave as "default". See
                ``RerankerConfig.listwise_attention_backend``.
        """
        if dtype not in self.DTYPE_MAP:
            raise ValueError(
                f"Unsupported reranker dtype {dtype!r}; "
                f"expected one of {sorted(self.DTYPE_MAP)}"
            )
        self.model_name = model_name
        self.doc_max_chars = doc_max_chars
        self.dtype = dtype
        self.doc_representation_mode = doc_representation_mode
        self.listwise_packed_token_budget = listwise_packed_token_budget
        self.listwise_window_fit = listwise_window_fit
        if (
            attention_backend != "default"
            and attention_backend not in self.SDPA_BACKENDS
        ):
            raise ValueError(
                f"Unsupported attention_backend {attention_backend!r}; "
                f"expected 'default' or one of {sorted(self.SDPA_BACKENDS)}"
            )
        self.attention_backend = attention_backend
        self._model = None
        # Memoizes _resolve_length_kwargs(); reset by _cleanup_extra() so a
        # cleanup() -> reload cycle re-introspects (e.g. after a model_name swap).
        self._length_kwargs: dict[str, int] | None = None
        # Set by rerank() on every call (success or graceful-degradation
        # fallback) so RerankingEngine._run_rerank can record it alongside
        # last_window_ids — "last pass wins" semantics, same as that field.
        # None means the packed-window mechanism did not engage (v3.5, or no
        # candidates). See docs/adr/0076-bound-the-listwise-packed-window-by-tokens.md.
        self.last_block_count: int | None = None
        # ADR-0077 single-block invariant: the uniform per-document token cap
        # ``_fit_single_block`` solved for the most recent attempt (the value
        # derive_listwise_doc_budget() returned, after the floor->
        # signature_head swap if that engaged). Unlike last_block_count, this
        # is set as a side effect INSIDE _fit_single_block — which runs and
        # completes (CPU-only, cannot OOM) before the GPU model.rerank() call
        # that can fail — so it can be non-None even when the surrounding
        # rerank() call ultimately raises: it reflects the last *attempted*
        # solve, not only the last successful one. That is deliberately more
        # useful here (whether an OOM'd attempt still tried an aggressive cap
        # is itself diagnostic). None when _fit_single_block never ran this
        # call: v3.5/no-candidates (can_bound_window False, same as
        # last_block_count) or the "split" escape hatch
        # (listwise_window_fit="split" never calls _fit_single_block, even
        # though last_block_count is populated on that path). Exists purely
        # for offline observability (see
        # scripts/benchmark/probe_rerank_window.py) — nothing reads it as a
        # control input.
        self.last_doc_token_cap: int | None = None
        self._logger = logging.getLogger(__name__)
        self._load_lock = threading.Lock()
        # Serializes model.rerank() calls — the underlying HF Rust fast tokenizer
        # panics with "Already borrowed" if two threads call it concurrently.
        # _load_lock guards the one-time load only; this is the separate inference
        # mutex (see NeuralReranker._infer_lock above for the general rationale).
        self._infer_lock = threading.Lock()

        # Auto-detect device
        if device is None:
            self.device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            self.device = device
        # Resolved once per instance: the SDPBackend list _sdpa_context() pins
        # on every attempt, or None when torch's own dispatch runs ("default",
        # or a CUDA-only arm on a non-CUDA device -- see _resolve_sdpa_backends).
        self._sdpa_backend_list = self._resolve_sdpa_backends()

    @property
    def model(self) -> "AutoModel":
        """Lazy load Jina v3 model on first access.

        Thread-safe via double-checked locking: the fast-path check avoids
        lock contention once the model is loaded; the lock prevents two threads
        from both entering the slow init path simultaneously.

        Returns:
            AutoModel: Loaded Jina reranker model
        """
        if self._model is None:
            with self._load_lock:
                if self._model is None:  # re-check under lock
                    with get_activity().model_load(self.model_name):
                        self._load_or_fetch()
        return self._model

    def _load_or_fetch(self) -> None:
        """Internal: load model from cache or HuggingFace. Called under _load_lock."""
        # Re-apply VRAM cap before loading Jina reranker weights.
        try:
            from embeddings.vram_budget import VramBudget
        except ImportError as e:
            self._logger.debug("VRAM cap re-apply skipped (non-fatal): %s", e)
        else:
            VramBudget.reapply_cap(self._logger)
        import transformers as _tf
        from huggingface_hub import try_to_load_from_cache
        from transformers import AutoConfig, AutoModel

        from embeddings.model_loader import guard_stream_capture_query

        guard_stream_capture_query()
        self._logger.info(f"Loading Jina reranker: {self.model_name}")

        # Pinned for v3 (REVISIONS), None (Hub "main") for any other model
        # this class serves. The same value goes to the cache probe and every
        # from_pretrained call so the probe looks at the snapshot that is
        # actually loaded, not at refs/main.
        revision = self._revision()

        # Use local_files_only when model is cached to skip HuggingFace HEAD
        # requests (eliminates ~3-4s of network latency per from_pretrained call)
        cached = try_to_load_from_cache(
            self.model_name, "config.json", revision=revision
        )
        local_only = isinstance(cached, str) and os.path.exists(cached)

        # Enable offline mode when cache is validated — prevents transformers from
        # making HTTP HEAD requests to huggingface.co on every from_pretrained call
        # (mirrors the pattern in embeddings/model_loader.py:358-363)
        if local_only:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
            self._logger.debug(
                "[VALIDATED CACHE] Enabling offline mode for Jina reranker load."
            )

        def _load_config(local_files_only: bool) -> AutoConfig:
            # Checkpoint ships no lm_head tensor (verified: 312 safetensors keys,
            # zero lm_head.*) — leave tie_word_embeddings at its config default
            # (True) so transformers satisfies lm_head from the tied embedding
            # instead of allocating+randomly-initializing an untied 151936x1024
            # Linear (152M params ~= 311MB bf16, wasted since forward() replaces
            # lm_head with nn.Identity() anyway and never reads it). Untying was
            # previously believed to suppress the "lm_head.weight | MISSING" LOAD
            # REPORT; it does not — that report is a stdout print, silenced by
            # _load_model()'s redirect_stdout below regardless of tying.
            return AutoConfig.from_pretrained(
                self.model_name,
                revision=revision,
                trust_remote_code=True,
                local_files_only=local_files_only,
            )

        try:
            config = _load_config(local_only)
        except (OSError, ValueError):
            os.environ.pop("HF_HUB_OFFLINE", None)
            os.environ.pop("TRANSFORMERS_OFFLINE", None)
            config = _load_config(False)
            local_only = False  # cache miss — fall through to network for model too

        def _load_model(cfg: AutoConfig, local_files_only: bool) -> "PreTrainedModel":
            # Suppress Jina's lm_head MISSING LOAD REPORT printed to stdout
            # (cosmetic: lm_head is replaced by nn.Identity() and is never
            # used during reranking; scoring uses the projector head instead).
            # Called under _load_lock already; redirect_stdout alone is sufficient.
            import io as _io

            with contextlib.redirect_stdout(_io.StringIO()):
                try:
                    return AutoModel.from_pretrained(
                        self.model_name,
                        config=cfg,
                        revision=revision,
                        dtype=self.DTYPE_MAP[self.dtype],  # Jina's custom parameter
                        trust_remote_code=True,
                        local_files_only=local_files_only,
                    )
                except TypeError:
                    # dtype is Jina-specific; retry without it on older
                    # transformers (a non-"auto" request is re-applied via the
                    # explicit .to(dtype) cast after loading).
                    self._logger.warning(
                        f"dtype={self.dtype!r} not supported "
                        f"(transformers {_tf.__version__}), retrying without it"
                    )
                    return AutoModel.from_pretrained(
                        self.model_name,
                        config=cfg,
                        revision=revision,
                        trust_remote_code=True,
                        local_files_only=local_files_only,
                    )

        try:
            self._model = _load_model(config, local_only)
        except (OSError, ValueError):
            # Cache stale/corrupt — retry over network
            os.environ.pop("HF_HUB_OFFLINE", None)
            os.environ.pop("TRANSFORMERS_OFFLINE", None)
            self._logger.warning(
                "Local cache miss for Jina reranker, fetching from HuggingFace Hub"
            )
            config = _load_config(False)
            self._model = _load_model(config, False)

        if self.dtype != "auto":
            # Cast on CPU before the device move so the requested dtype holds
            # even when the TypeError fallback above dropped the load-time
            # dtype kwarg (no-op when from_pretrained already honored it).
            self._model = self._model.to(self.DTYPE_MAP[self.dtype])
        self._model = self._model.to(self.device)  # Move to GPU if available
        self._model.eval()

        if not hasattr(self._model, "rerank"):
            # Clean up invalid model before resetting
            del self._model
            self._model = None  # Reset so next access retries loading
            raise RuntimeError(
                f"Model {self.model_name} does not support rerank(). "
                "Ensure you have the correct model with trust_remote_code=True. "
                f"(transformers=={_tf.__version__}). "
                "If this persists, verify model compatibility with your transformers version."
            )

        self._preload_tokenizer(revision)

        self._logger.info(f"Jina reranker loaded on {self.device}")
        self._log_attention_backend_verdict()
        # Clean up offline env vars after load to avoid side effects on other code
        os.environ.pop("HF_HUB_OFFLINE", None)
        os.environ.pop("TRANSFORMERS_OFFLINE", None)

    def _preload_tokenizer(self, revision: str | None) -> None:
        """Load the vendor tokenizer now, and warn if it diverges from the model pin."""
        # Pre-load tokenizer now to consolidate all HuggingFace Hub API calls
        # into this init window. Jina loads the tokenizer lazily on the first
        # rerank() call via _ensure_tokenizer(), which triggers a second round
        # of network requests (config.json, tokenizer_config.json, model tree)
        # after the model is already on GPU, adding ~1s to first-query latency.
        if not hasattr(self._model, "_ensure_tokenizer"):
            return
        try:
            self._model._ensure_tokenizer()
        except Exception as e:  # noqa: BLE001 - resilience: tokenizer pre-load optional, retried on first rerank
            self._logger.warning(
                f"Tokenizer pre-load failed (will retry on first rerank): {e}"
            )
            return
        # The vendor _ensure_tokenizer loads from name_or_path with no
        # revision argument, so it resolves the Hub's "main" ref, not
        # the pin. Warn (do not fail) when the two diverge: tokenizer
        # files have been byte-identical across every published
        # snapshot so far, but a future republish could change them.
        # An unpinned model has nothing to diverge from.
        if revision is not None:
            tok_rev = self._tokenizer_snapshot_revision()
            if tok_rev is not None and tok_rev != revision:
                self._logger.warning(
                    "Jina tokenizer resolved snapshot %s but the model "
                    "is pinned to %s (vendor tokenizer load is "
                    "unpinnable); verify tokenizer files match before "
                    "trusting scores.",
                    tok_rev[:8],
                    revision[:8],
                )

    def _revision(self) -> str | None:
        """Pinned Hub revision for ``model_name``, or None to load ``main``."""
        return self.REVISIONS.get(self.model_name)

    def _tokenizer_snapshot_revision(self) -> str | None:
        """Return the cached snapshot hash the unpinned tokenizer load resolves to.

        Mirrors what the vendor ``_ensure_tokenizer`` does (``main`` ref, no
        revision) by asking the Hub cache where ``tokenizer_config.json``
        lives for that ref and reading the ``snapshots/<hash>`` segment.
        ``None`` when the file is not cached or the path has no snapshot
        segment (nothing to compare against).
        """
        try:
            from huggingface_hub import try_to_load_from_cache
        except ImportError:
            return None
        cached = try_to_load_from_cache(self.model_name, "tokenizer_config.json")
        if not isinstance(cached, str):
            return None
        parts = cached.replace("\\", "/").split("/")
        try:
            return parts[parts.index("snapshots") + 1]
        except (ValueError, IndexError):
            return None

    def _cleanup_extra(self) -> None:
        """Reset the memoized length-kwargs so a reload re-introspects."""
        self._length_kwargs = None

    def _resolve_length_kwargs(self, model) -> dict[str, int]:
        """Return the subset of ``_PINNED_RERANK_LENGTH_KWARGS`` this checkpoint's
        ``rerank()`` actually declares, memoized on ``self._length_kwargs``.

        v3 declares both ``max_doc_length``/``max_query_length`` (defaults
        identical to our pins — see the module-level comment on
        ``_PINNED_RERANK_LENGTH_KWARGS``). v3.5 removed both parameters and
        hardcodes 8192/1024 internally; passing them raises ``TypeError``.
        Introspecting the loaded model rather than branching on
        ``self.model_name`` means a future v3 republish that drops them, or a
        v3.5.x that restores them, is handled without a code change.

        A parameter only counts if it is explicit and not a ``*args``/``**kwargs``
        catch-all — ``inspect.signature(MagicMock().rerank)`` resolves to
        ``(*args, **kwargs)``, which would otherwise look like "supports everything".
        """
        if self._length_kwargs is not None:
            return self._length_kwargs
        try:
            params = inspect.signature(model.rerank).parameters
        except (TypeError, ValueError) as e:
            # Some C-extension/functools.partial callables refuse introspection;
            # omitting the pins is the safe default (see module-level comment).
            self._logger.debug(
                f"rerank() signature unavailable, omitting length pins: {e}"
            )
            self._length_kwargs = {}
            return self._length_kwargs
        non_var_kinds = (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        )
        resolved = {
            name: value
            for name, value in _PINNED_RERANK_LENGTH_KWARGS.items()
            if name in params and params[name].kind not in non_var_kinds
        }
        self._logger.info(
            f"Jina {self.model_name} rerank() accepts length pins: "
            f"{sorted(resolved) or 'none'}"
        )
        self._length_kwargs = resolved
        return self._length_kwargs

    def rerank(
        self,
        query: str,
        candidates: list,  # List[SearchResult]
        top_k: int = 10,
    ) -> list:
        """Rerank candidates using Jina v3 listwise scoring.

        Args:
            query: The search query
            candidates: List of SearchResult objects
            top_k: Not used to truncate the model call — Jina scores every
                candidate in the same forward pass regardless (listwise), so
                the full ranked list is returned; callers already slice to the
                final k downstream (search_executor._run_rerank's own callers,
                rerank_by_query's ``[:k]``) and rerank_by_query's
                dedupe_split_blocks needs the full ranked list to backfill
                collapsed split_block fragments — truncating here first would
                starve that backfill. Plumbed through to ``_attempt_rerank``
                for call-signature stability only — ADR-0077's single-block
                invariant (``_fit_single_block``) replaced the old soft
                top-k invariant that used to consume it here.

        Returns:
            Full ranked list of SearchResult objects with reranker_score

        Raises:
            RuntimeError: If model inference fails (OOM, or other error —
                including a CUDA OOM that persists after one halved-budget
                retry; see ``_attempt_rerank``)
        """
        if not candidates:
            self.last_block_count = None
            self.last_doc_token_cap = None
            return []

        # Extract document texts for Jina API
        documents = [
            _build_rerank_document(
                candidate, self.doc_max_chars, mode=self.doc_representation_mode
            )
            for candidate in candidates
        ]

        # Call Jina's native rerank method (listwise) with error handling.
        # top_n=None returns every candidate ranked (see docstring above).
        #
        # max_doc_length/max_query_length are applied ONLY when the loaded
        # checkpoint's rerank() actually declares them (_resolve_length_kwargs).
        # v3 declares both, with defaults identical to our pins (2048/512) — so
        # the pin is anti-drift insurance against an upstream default change,
        # not a behaviour change. v3.5 removed both parameters and hardcodes
        # 8192/1024 internally; passing them raises TypeError. Neither ceiling
        # binds on this corpus: our char-level doc_max_chars is the truncation
        # that bites (~3.4 chars/token measured; 0% of docs hit even the 2048
        # ceiling at any cap tested). That only rules out the per-doc TOKEN
        # ceiling — it does NOT make a larger cap safe: attention activation
        # memory scales O(n^2) in the packed sequence on v3's full attention
        # and empirically spills VRAM well before this ceiling
        # (docs/adr/0011-listwise-reranker-doc-cap.md, measured on v3; v3.5's
        # sliding-window layers change that scaling and the cap is re-open
        # for it — see the class docstring).
        model = self.model  # resolve (lazy load under _load_lock) before _infer_lock
        length_kwargs = self._resolve_length_kwargs(model)

        # Bound the packed listwise window by tokens (reranker CUDA OOM fix —
        # see docs/adr/0076-bound-the-listwise-packed-window-by-tokens.md).
        # v3-only: gated on length_kwargs being non-empty, the same
        # v3-vs-v3.5 capability probe _resolve_length_kwargs already performs
        # (v3.5 has no model_max_length lever worth pulling here — see
        # __init__'s listwise_packed_token_budget docstring). When it can
        # engage, up to two attempts run through _attempt_rerank: the
        # configured budget, then half of it once on a CUDA OOM (Tier 2)
        # before giving up. When it cannot engage, there is nothing a retry
        # could change, so only one attempt runs (today's behaviour).
        can_bound_window = bool(length_kwargs) and hasattr(model, "_ensure_tokenizer")

        # ADR-0077: below _LISTWISE_MIN_DOC_TOKEN_ALLOWANCE, _fit_single_block
        # swaps to this lighter rendering instead of truncating "full" text
        # further. Built once per rerank() call (not per attempt) since the
        # candidates/doc_representation_mode don't change across the OOM
        # retry. Only relevant to the "truncate" path -- signature_head
        # documents are already the lightest representation, and the
        # "split" escape hatch never consults it.
        fallback_documents = None
        if (
            can_bound_window
            and self.listwise_window_fit == "truncate"
            and self.doc_representation_mode != "signature_head"
        ):
            fallback_documents = [
                _build_rerank_document(
                    candidate, self.doc_max_chars, mode="signature_head"
                )
                for candidate in candidates
            ]

        budgets = (
            [
                self.listwise_packed_token_budget,
                max(1, self.listwise_packed_token_budget // 2),
            ]
            if can_bound_window
            else [self.listwise_packed_token_budget]
        )

        self.last_block_count = None
        self.last_doc_token_cap = None
        jina_results = None
        for attempt, budget in enumerate(budgets):
            try:
                jina_results, block_count = self._attempt_rerank(
                    model,
                    query,
                    documents,
                    length_kwargs,
                    budget,
                    top_k,
                    can_bound_window=can_bound_window,
                    fallback_documents=fallback_documents,
                )
                self.last_block_count = block_count
                break
            except torch.cuda.OutOfMemoryError as e:
                if attempt < len(budgets) - 1:
                    self._logger.warning(
                        f"CUDA OOM reranking at listwise_packed_token_budget="
                        f"{budget}; retrying once at half before giving up: {e}"
                    )
                    continue
                self._logger.error(f"CUDA OOM during reranking: {e}")
                raise RuntimeError(f"Insufficient GPU memory for reranking: {e}") from e
            except Exception as e:
                self._logger.error(f"Jina reranker inference failed: {e}")
                raise RuntimeError(f"Reranking failed: {e}") from e

        # Map back to SearchResult objects with index validation
        if jina_results is None:
            # Unreachable in practice: budgets always has >=1 entry, and every
            # loop iteration either assigns jina_results and breaks, or raises
            # (OOM on the final attempt, or any other exception). Guard kept
            # for pyrefly's benefit (it can't prove the loop always runs) and
            # as a defensive backstop if that invariant ever changes.
            raise RuntimeError("Reranking failed: no results produced")
        n = len(candidates)
        results = []
        for jina_result in jina_results:
            # Coerce index to int (Jina returns numpy.int64, which isn't an int subclass in NumPy 2.x)
            try:
                idx = int(jina_result["index"])
            except (TypeError, ValueError):
                self._logger.warning(
                    f"Skipping non-numeric rerank index: {jina_result.get('index')}"
                )
                continue

            # Validate bounds
            if not (0 <= idx < n):
                self._logger.warning(
                    f"Skipping out-of-bounds rerank index {idx} for {n} candidates"
                )
                continue

            score = jina_result["relevance_score"]
            candidate = candidates[idx]
            candidate.metadata["original_score"] = candidate.score
            candidate.metadata["reranker_score"] = float(score)
            candidate.score = float(score)
            results.append(candidate)

        self._logger.debug(
            f"Reranked {len(candidates)} candidates → {len(results)} results"
        )
        return results

    def _fit_single_block(
        self,
        tokenizer: "AutoModel",
        documents: list[str],
        fallback_documents: list[str] | None,
        query_length: int,
        budget: int,
        max_doc_length: int,
    ) -> tuple[list[str], int, int]:
        """ADR-0077 single-block invariant solver.

        Adaptively truncates ``documents`` (uniform per-document token cap,
        see ``derive_listwise_doc_budget``) so the whole packed window fits
        ONE listwise block within ``budget`` tokens — ``top_k_candidates``
        is never reduced, only document bodies are trimmed. Below
        ``_LISTWISE_MIN_DOC_TOKEN_ALLOWANCE``, switches to
        ``fallback_documents`` (a lighter ``signature_head`` rendering, built
        by the caller) rather than truncating "full" text further. If even
        that can't fit one block (decode/re-encode drift, or starvation with
        no ``fallback_documents``), degrades to the ADR-0076 split backstop.

        Returns ``(documents, model_max_length, block_count)`` — the
        returned ``documents`` list is new; the input is never mutated.
        ``block_count`` is 1 unless the split backstop engaged.
        """

        def _tokenize(docs: list[str]) -> tuple[list[list[int]], list[int]]:
            ids = [
                tokenizer(doc, truncation=True, max_length=max_doc_length)["input_ids"]
                for doc in docs
            ]
            return ids, [len(x) for x in ids]

        doc_ids, doc_lengths = _tokenize(documents)
        cap = derive_listwise_doc_budget(doc_lengths, query_length, budget)

        if cap < _LISTWISE_MIN_DOC_TOKEN_ALLOWANCE and fallback_documents is not None:
            documents = fallback_documents
            doc_ids, doc_lengths = _tokenize(documents)
            cap = derive_listwise_doc_budget(doc_lengths, query_length, budget)

        # Offline observability only (see scripts/benchmark/probe_rerank_window.py)
        # — records the final solved cap even on the split-backstop
        # degradation path below, since that value is what was attempted
        # before the degradation, not a control input either way.
        self.last_doc_token_cap = cap

        truncated_documents = [
            tokenizer.decode(ids[:cap], skip_special_tokens=True)
            if length > cap
            else doc
            for doc, ids, length in zip(documents, doc_ids, doc_lengths, strict=True)
        ]

        final_lengths = [
            len(tokenizer(doc, truncation=True, max_length=max_doc_length)["input_ids"])
            for doc in truncated_documents
        ]
        if _packed_block_length(final_lengths, query_length) <= budget:
            model_max_length = (
                2 * query_length + sum(final_lengths) + max_doc_length + 1
            )
            return truncated_documents, model_max_length, 1

        # Truncation estimate under-shot (decode/re-encode drift, or
        # starvation with no fallback_documents) -- degrade to the ADR-0076
        # split backstop rather than risk an OOM.
        self._logger.warning(
            f"listwise_window_fit='truncate' could not fit "
            f"listwise_packed_token_budget={budget} into a single block "
            f"after per-document truncation (cap={cap}); falling back to "
            f"the ADR-0076 split backstop."
        )
        model_max_length = derive_listwise_model_max_length(
            final_lengths, query_length, budget, max_doc_length
        )
        block_count = max(
            1,
            len(
                _simulate_listwise_blocks(
                    final_lengths, query_length, model_max_length, max_doc_length
                )
            ),
        )
        return truncated_documents, model_max_length, block_count

    def _on_cuda(self) -> bool:
        """True for ``"cuda"`` and any indexed ``"cuda:N"`` device string."""
        return str(self.device).startswith("cuda")

    def _resolve_sdpa_backends(self) -> list | None:
        """Compute the SDPBackend list once (cached by ``__init__``).

        None for ``"default"``, and for a ``CUDA_ONLY_BACKENDS`` arm on a
        non-CUDA device: torch's CPU dispatch already picks its flash kernel
        for the Jina GQA shape, and pinning ``[CUDNN_ATTENTION, MATH]`` there
        would force MATH instead (measured on torch 2.11, 2026-10-19).
        """
        names = self.SDPA_BACKENDS.get(self.attention_backend)
        if names is None:
            return None
        if self.attention_backend in self.CUDA_ONLY_BACKENDS and not self._on_cuda():
            return None
        from torch.nn.attention import SDPBackend

        return [getattr(SDPBackend, name) for name in names]

    def _sdpa_backends(self) -> list | None:
        """SDPBackend list for ``sdpa_kernel``, or None when torch dispatches."""
        return self._sdpa_backend_list

    def _sdpa_context(self, backends: list | None = None):
        """Context manager that pins the SDPA kernel for one ``model.rerank``.

        ``nullcontext()`` for ``"default"`` (and for a CUDA-only arm off CUDA)
        so the canon path stays byte-for-byte the same code torch ran before
        the knob existed.

        ``set_priority=True`` is load-bearing: ``sdpa_kernel(backends)`` alone
        only *filters* torch's fixed priority order ``[flash, efficient, math,
        cudnn]``, so ``[CUDNN_ATTENTION, MATH]`` would still run MATH (measured
        2026-10-18: the knob was bit-identical with the control until this
        flag). With it, the list order is the dispatch order, so the requested
        kernel is tried first and MATH only catches an ineligible shape.
        """
        if backends is None:
            backends = self._sdpa_backends()
        if backends is None:
            return contextlib.nullcontext()
        from torch.nn.attention import sdpa_kernel

        return sdpa_kernel(backends, set_priority=True)

    def _probe_dtype(self) -> "torch.dtype":
        """dtype the forward actually runs in: the configured one, else the
        loaded model's, else bf16 (what the v3 checkpoint ships). cuDNN SDPA
        rejects fp32, so a bf16 probe under ``listwise_dtype="fp32"`` would
        report a kernel the forward never gets."""
        configured = self.DTYPE_MAP[self.dtype]
        if isinstance(configured, torch.dtype):
            return configured
        loaded = getattr(self._model, "dtype", None)
        return loaded if isinstance(loaded, torch.dtype) else torch.bfloat16

    def _log_attention_backend_verdict(self) -> None:
        """Once per load: say whether the requested kernel is actually usable.

        Probes ``torch.backends.cuda.can_use_cudnn_attention`` with a
        Jina-shaped (16 Q / 8 KV heads, head_dim 128, causal) batch in the
        model's dtype so a silent MATH fallback is visible in the log, and
        warns when ``torch.use_deterministic_algorithms(True)`` is on --
        cuDNN SDPA is refused under it ("No available kernel") whatever the
        probe says, so with MATH in the list the treatment would quietly
        become the control; the probe is skipped in that case.
        """
        if self.attention_backend == "default":
            return
        if self.attention_backend in self.CUDA_ONLY_BACKENDS and not self._on_cuda():
            self._logger.info(
                f"Jina listwise_attention_backend={self.attention_backend!r} is "
                f"CUDA-only; device {self.device!r} keeps torch's default SDPA "
                "dispatch."
            )
            return
        if (
            self.attention_backend == "cudnn"
            and torch.are_deterministic_algorithms_enabled()
        ):
            self._logger.warning(
                "listwise_attention_backend='cudnn' but torch deterministic "
                "algorithms are enabled; the cuDNN SDPA kernel is refused in "
                "that mode and MATH will run instead."
            )
            return
        if self.attention_backend != "cudnn":
            self._logger.info(
                f"Jina listwise_attention_backend={self.attention_backend!r}"
            )
            return
        try:
            from torch.backends.cuda import SDPAParams, can_use_cudnn_attention

            dtype = self._probe_dtype()
            q = torch.empty(1, 16, 64, 128, dtype=dtype, device=self.device)
            kv = torch.empty(1, 8, 64, 128, dtype=dtype, device=self.device)
            usable = can_use_cudnn_attention(
                SDPAParams(q, kv, kv, None, 0.0, True, True), False
            )
        except (RuntimeError, ImportError, AttributeError, TypeError) as e:
            # Diagnostic only, never load-bearing: an older torch without
            # SDPAParams, or a CUDA context that is not up yet, just skips it.
            self._logger.info(f"cuDNN attention probe skipped: {e}")
            return
        level = logging.INFO if usable else logging.WARNING
        self._logger.log(
            level,
            f"cuDNN SDPA usable for the Jina shape: {usable} "
            f"(cudnn={torch.backends.cudnn.version()}); "
            + ("cudnn kernel active" if usable else "MATH fallback will run"),
        )

    def _attempt_rerank(
        self,
        model: "AutoModel",
        query: str,
        documents: list[str],
        length_kwargs: dict[str, int],
        budget: int,
        top_k: int,
        can_bound_window: bool,
        fallback_documents: list[str] | None = None,
    ) -> tuple[list, int | None]:
        """Run one ``model.rerank()`` call at the given packed-token budget.

        Called by ``rerank()`` once per attempt (up to two: the configured
        budget, then a halved retry on CUDA OOM — Tier 2 of
        docs/adr/0076-bound-the-listwise-packed-window-by-tokens.md).
        ``torch.cuda.OutOfMemoryError`` is deliberately left to propagate
        uncaught — ``rerank()`` is what decides whether to retry at half the
        budget or wrap it into the load-bearing ``RuntimeError`` that
        ``RerankingEngine._run_rerank`` string-matches for session-sticky
        disable. Any other exception is also left uncaught for the same
        reason (``rerank()`` wraps it into a plain ``RuntimeError``).

        ``top_k`` is retained for call-signature stability (mirrored by
        ``rerank()``'s call site) but is unused now that the single-block
        invariant (ADR-0077) replaces the old soft top-k invariant —
        ``derive_listwise_model_max_length`` no longer takes it either.

        Returns ``(jina_results, block_count)`` — ``block_count`` is ``None``
        when ``can_bound_window`` is false (v3.5, or a checkpoint whose
        ``rerank()`` declares neither length pin).
        """
        original_model_max_length = None
        block_count = None
        try:
            if can_bound_window:
                model._ensure_tokenizer()
                tokenizer = model._tokenizer
                original_model_max_length = tokenizer.model_max_length
                max_doc_length = length_kwargs["max_doc_length"]
                max_query_length = length_kwargs["max_query_length"]
                query_length = len(
                    tokenizer(query, truncation=True, max_length=max_query_length)[
                        "input_ids"
                    ]
                )
                if self.listwise_window_fit == "truncate":
                    documents, model_max_length, block_count = self._fit_single_block(
                        tokenizer,
                        documents,
                        fallback_documents,
                        query_length,
                        budget,
                        max_doc_length,
                    )
                else:
                    # ADR-0076 split backstop / escape hatch. Mirror the
                    # vendor's own tokenization exactly (modeling.py's
                    # _truncate_texts) so the simulated block boundaries
                    # agree with what the real forward pass will see.
                    doc_lengths = [
                        len(
                            tokenizer(doc, truncation=True, max_length=max_doc_length)[
                                "input_ids"
                            ]
                        )
                        for doc in documents
                    ]
                    model_max_length = derive_listwise_model_max_length(
                        doc_lengths, query_length, budget, max_doc_length
                    )
                    block_count = max(
                        1,
                        len(
                            _simulate_listwise_blocks(
                                doc_lengths,
                                query_length,
                                model_max_length,
                                max_doc_length,
                            )
                        ),
                    )
                tokenizer.model_max_length = model_max_length

            def run_forward(backends: list | None) -> list:
                with self._infer_lock, torch.no_grad(), self._sdpa_context(backends):
                    return model.rerank(query, documents, top_n=None, **length_kwargs)

            backends = self._sdpa_backends()
            jina_results = run_forward(backends)
            if (
                backends is not None
                and self.attention_backend != "math"
                and not _scores_finite(jina_results)
            ):
                # cuDNN 9.15-9.19 known issue: decode-shaped causal GQA can
                # emit NaN. Never our shape (no decode), but guard anyway: one
                # retry on the canon kernel, then let the result through.
                # Skipped when the pinned kernel already is MATH (nothing to
                # fall back to) and when torch dispatches on its own.
                self._logger.warning(
                    f"Non-finite reranker scores under "
                    f"listwise_attention_backend={self.attention_backend!r}; "
                    "re-running this attempt on the MATH kernel."
                )
                from torch.nn.attention import SDPBackend

                jina_results = run_forward([SDPBackend.MATH])
            return jina_results, block_count
        finally:
            if original_model_max_length is not None:
                # The tokenizer is shared, cached state on a long-lived
                # model — never leave a lowered model_max_length in place
                # for callers outside this attempt.
                model._tokenizer.model_max_length = original_model_max_length
            # Pool-wide policy: release cached-but-unused allocator blocks after every
            # rerank() attempt, on success, OOM, or any other failure — NeuralReranker
            # and GenerativeReranker do the same (see their rerank()/rerank_batch()
            # methods). This class is where the policy was discovered: Jina's listwise
            # architecture concatenates ALL candidate documents into one shared context
            # per forward pass, so sequence length — and therefore the CUDA allocator's
            # block sizes — varies with every query. Differently-sized blocks are
            # rarely reused call-to-call, so torch_reserved (cached-but-unallocated
            # memory) ratchets upward monotonically across searches even though
            # torch_allocated (live tensors) stays flat — confirmed via
            # get_memory_status(): reserved grew ~8.3GB -> 13.5GB over 4 searches on an
            # RTX 4090 while allocated stayed pinned at 2.25GB. Left unchecked this
            # eventually exhausts VRAM and triggers Windows WDDM's shared-memory
            # (sysmem) fallback ("VRAM spillover"). GTE/BGE's uniform,
            # fixed-max_length=512 pairwise batches are far less likely to hit this in
            # practice, but release uniformly across the pool rather than
            # special-casing by measured risk. Running this per attempt (rather than
            # once per rerank() call) means a Tier-2 retry starts from a clean cache
            # too.
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    _CLEANUP_LOG_MSG = "Cleaning up Jina reranker model"

    # is_loaded, get_vram_usage, cleanup are owned by BaseReranker.


def create_reranker(
    config: "RerankerConfig",
    device: str | None = None,
) -> "NeuralReranker | GenerativeReranker | JinaRerankerV3":
    """Build the reranker that ``config.model_name`` names.

    Auto-detects whether to use a discriminative cross-encoder (NeuralReranker),
    a generative LLM reranker (GenerativeReranker), or a listwise reranker
    (JinaRerankerV3) from the model name. The ``RerankerConfig`` object is the
    only source of constructor parameters: each branch reads the fields it
    needs and ignores the rest, so a new reranker field is a config-field plus
    a read here, never a new factory parameter. ``device`` is the one override
    because it is a runtime choice, not a config field.

    Which fields each branch reads (all ``construction_baked``, so a change
    needs a reranker rebuild, see ``RerankerConfig``):

    - GenerativeReranker: ``instruction`` (``""`` means "use the model's
      built-in code-retrieval default", so it is mapped to ``None`` here),
      ``batch_size``, ``doc_max_chars``, ``doc_representation_mode``.
    - JinaRerankerV3: ``listwise_doc_max_chars`` (independent of
      ``doc_max_chars`` on purpose; the listwise cost model is O(n^2) in the
      packed sequence, see docs/adr/0011-listwise-reranker-doc-cap.md),
      ``listwise_dtype``, ``doc_representation_mode``,
      ``listwise_packed_token_budget``, ``listwise_window_fit``,
      ``listwise_attention_backend``.
    - NeuralReranker: ``batch_size`` only; it builds pairs from
      ``content_preview`` and never calls the document builder.

    Args:
        config: The ``RerankerConfig`` to build from (``search.config``).
        device: Device to run on ('cuda', 'cpu', or None for auto-detect).

    Returns:
        NeuralReranker, GenerativeReranker, or JinaRerankerV3 instance

    Example:
        >>> from search.config import RerankerConfig
        >>> create_reranker(RerankerConfig(model_name="Qwen/Qwen3-Reranker-0.6B"))  # GenerativeReranker
        >>> create_reranker(RerankerConfig(model_name="jinaai/jina-reranker-v3"))   # JinaRerankerV3
        >>> create_reranker(RerankerConfig(model_name="BAAI/bge-reranker-v2-m3"))   # NeuralReranker
    """
    model_name = config.model_name
    if model_name in GENERATIVE_RERANKERS:
        return GenerativeReranker(
            model_name,
            device,
            instruction=config.instruction or None,
            batch_size=config.batch_size,
            doc_max_chars=config.doc_max_chars,
            doc_representation_mode=config.doc_representation_mode,
        )
    if model_name in JINA_LISTWISE_RERANKERS:
        return JinaRerankerV3(
            model_name,
            device,
            doc_max_chars=config.listwise_doc_max_chars,
            dtype=config.listwise_dtype,
            doc_representation_mode=config.doc_representation_mode,
            listwise_packed_token_budget=config.listwise_packed_token_budget,
            listwise_window_fit=config.listwise_window_fit,
            attention_backend=config.listwise_attention_backend,
        )  # Listwise reranker
    if model_name.startswith("jinaai/"):
        # RerankerConfig.model_name has no `choices` constraint, and
        # JINA_LISTWISE_RERANKERS now holds two near-identical ids — an id
        # typo (e.g. "jina-reranker-v3-5") would otherwise fall through
        # silently to NeuralReranker, which tries to load a Jina checkpoint
        # as a sentence-transformers CrossEncoder and fails confusingly.
        logging.getLogger(__name__).warning(
            f"Reranker model {model_name!r} starts with 'jinaai/' but is not "
            f"in JINA_LISTWISE_RERANKERS ({sorted(JINA_LISTWISE_RERANKERS)}); "
            "falling back to NeuralReranker (CrossEncoder) — check for a typo."
        )
    return NeuralReranker(model_name, device, config.batch_size)
