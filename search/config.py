"""Configuration system for search modes and hybrid search features."""

import copy
import dataclasses
import json
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

# Import DEFAULT_EDGE_WEIGHTS for ego-graph weighted BFS
from graph.schema import DEFAULT_EDGE_WEIGHTS
from search.config_paths import resolve_config_path
from utils.atomic_io import write_json_atomic


MODEL_REGISTRY = {
    "google/embeddinggemma-300m": {
        "dimension": 768,
        "max_context": 2048,
        "passage_prefix": "Retrieval-document: ",
        "description": "Default model, fast and efficient",
        "vram_gb": "~1.2GB",  # 300M params @FP16 ≈0.6GB weights + buffers; original "4-8GB" was stale estimate
        "fallback_batch_size": 128,  # Used when dynamic sizing disabled
    },
    "BAAI/bge-m3": {
        "dimension": 1024,
        "max_context": 8192,
        "description": "Recommended upgrade, hybrid search support",
        "vram_gb": "1-1.5GB",  # Updated from "3-4GB" (actual measured: 1.07GB)
        "fallback_batch_size": 256,  # Used when dynamic sizing disabled
    },
    "Qwen/Qwen3-Embedding-0.6B": {
        "dimension": 1024,
        "max_context": 32768,
        "description": "High-efficiency model with excellent performance-to-size ratio",
        "vram_gb": "2.3GB",
        "fallback_batch_size": 256,
        "vram_tier": "minimal",  # Usable on all GPUs
        # Matryoshka Representation Learning (MRL) support
        "mrl_dimensions": [1024, 512, 256, 128, 64, 32],  # Supported MRL dimensions
        "truncate_dim": None,  # Optional: Set to reduce output dimension (e.g., 512)
        # Instruction tuning for code retrieval
        "instruction_mode": "custom",  # "custom" or "prompt_name"
        "query_instruction": "Instruct: Retrieve source code implementations matching the query\nQuery: ",
        "prompt_name": "query",  # Alternative: use model's built-in prompt (generic)
    },
    "codefuse-ai/F2LLM-v2-0.6B": {
        "dimension": 1024,
        "max_context": 40960,
        "description": "Qwen3-0.6B-based embedding (MTEB avg 66.47 vs Qwen3-0.6B 64.02)",
        "vram_gb": "2.2GB",
        "fallback_batch_size": 256,
        "vram_tier": "minimal",  # Usable on all GPUs
        # Instruction tuning for code retrieval (same "Instruct: ...\nQuery: "
        # template family as Qwen3-Embedding; documents are embedded raw)
        "instruction_mode": "custom",  # "custom" or "prompt_name"
        "query_instruction": "Instruct: Retrieve source code implementations matching the query\nQuery: ",
        "prompt_name": "query",  # Alternative: model's built-in generic passage prompt
        # Code->code (find_similar) query side. F2LLM-v2's xCodeEval Code2Code pool
        # ("retrieve similar code", other solutions to the same problem) matches
        # similar-code retrieval; the CodeSearchNet-CCR pool ("most relevant code
        # snippet") trains prefix->continuation and ranks callers over siblings
        # (see EmbeddingConfig.instructed_similar)
        "code2code_instruction": "Instruct: Retrieve similar code given the following code\nQuery: ",
    },
    "codefuse-ai/F2LLM-v2-1.7B": {
        "dimension": 2048,
        "max_context": 40960,
        "description": "Qwen3-1.7B-based F2LLM-v2 (28 layers, 2048d); workstation-class",
        "vram_gb": "3.5GB",  # 3.44 GB bf16 weights; activations on top (see EMBEDDER_F2LLM_1P7B_AB)
        "fallback_batch_size": 128,  # 2x the 0.6B hidden size -> half its fallback batch
        "vram_tier": "workstation",  # 18 GB+ GPUs; A/B evaluation/EMBEDDER_F2LLM_1P7B_AB_20261019.md
        "instruction_mode": "custom",  # same template as F2LLM-v2-0.6B
        "query_instruction": "Instruct: Retrieve source code implementations matching the query\nQuery: ",
        "prompt_name": "query",
        "code2code_instruction": "Instruct: Retrieve similar code given the following code\nQuery: ",
    },
    "codefuse-ai/F2LLM-v2-330M": {
        "dimension": 896,
        "max_context": 40960,
        "description": "Pruned F2LLM-v2-0.6B (16 layers, MTEB-Code 75.74); laptop-class",
        "vram_gb": "~0.7GB",  # 668.7 MB bf16 weights
        "fallback_batch_size": 256,
        "vram_tier": "minimal",  # Usable on all GPUs
        "instruction_mode": "custom",  # same template as F2LLM-v2-0.6B
        "query_instruction": "Instruct: Retrieve source code implementations matching the query\nQuery: ",
        "prompt_name": "query",
        "code2code_instruction": "Instruct: Retrieve similar code given the following code\nQuery: ",
    },
    "codefuse-ai/F2LLM-v2-160M": {
        "dimension": 640,
        "max_context": 40960,
        "description": "Pruned F2LLM-v2-0.6B (9 layers, MTEB-Code 70.38); smallest F2LLM",
        "vram_gb": "~0.35GB",  # about 0.32 GB bf16 weights
        "fallback_batch_size": 256,
        "vram_tier": "minimal",  # Usable on all GPUs
        "instruction_mode": "custom",  # same template as F2LLM-v2-0.6B
        "query_instruction": "Instruct: Retrieve source code implementations matching the query\nQuery: ",
        "prompt_name": "query",
        "code2code_instruction": "Instruct: Retrieve similar code given the following code\nQuery: ",
    },
}


# Multi-hop search configuration
# Based on empirical testing: 2 hops with 0.3 expansion provides optimal balance
# of discovery quality and performance (+25-35ms overhead, 93%+ queries benefit)


def spec(
    *,
    range: tuple[float, float] | None = None,
    choices: tuple[str, ...] | None = None,
    flat_alias: str | None = None,
    env: str | None = None,
    mcp: str | None = None,
    reader: str | None = None,
    schema_only: bool = False,
    construction_baked: bool = False,
    benchmark_locked: str | None = None,
) -> dict[str, Any]:
    """Build a ``field(metadata=...)`` dict for one config field — the single
    declaration site for its validation rule, legacy/env alias, MCP exposure,
    liveness anchor, and benchmark lock (see ADR-0022).

    Every key is explicit and defaults to absent/``None`` — nothing here is
    inferred from the field's name, so a field with no alias or no env var
    stays that way rather than acquiring one by convention.  ``reader`` names
    the production file whose behavior the field actually controls (checked
    by ``test_config_field_liveness.py``); ``schema_only=True`` is the escape
    hatch for a field that has no single behavioral reader. ``construction_baked``
    marks a field that is read once into a collaborator at construction time
    (e.g. a cached ``HybridSearcher``/reranker instance) rather than live per
    call — mutating it on the config singleton is a no-op until that
    collaborator is rebuilt (see ``evaluation/arm_overrides.py``'s
    ``requires_rebuild`` and Part 2 / C1 of the ADR-0018 follow-on plan).
    ``benchmark_locked`` is the human-readable "why this must not be
    re-tuned" citation (an ADR, a recorded sweep, or an A/B report) for a
    field whose value was pinned by a benchmark on this repo's golden set;
    ``search/index_probe.py`` derives ``FORBIDDEN_AUTO_TUNE_KEYS`` and the
    ``:tuned_parameters`` Benchmark-Locked panel from these rows, so the
    citation lives once, next to the value it protects.
    """
    meta: dict[str, Any] = {}
    if range is not None:
        meta["range"] = range
    if choices is not None:
        meta["choices"] = choices
    if flat_alias is not None:
        meta["flat_alias"] = flat_alias
    if env is not None:
        meta["env"] = env
    if mcp is not None:
        meta["mcp"] = mcp
    if reader is not None:
        meta["reader"] = reader
    if schema_only:
        meta["schema_only"] = True
    if construction_baked:
        meta["construction_baked"] = True
    if benchmark_locked is not None:
        meta["benchmark_locked"] = benchmark_locked
    return meta


@dataclass
class EmbeddingConfig:
    """Embedding model configuration (14 fields)."""

    model_name: str = field(
        default="BAAI/bge-m3",
        metadata=spec(
            flat_alias="embedding_model_name",
            env="CLAUDE_EMBEDDING_MODEL",
            reader="embeddings/model_loader.py",
        ),
    )
    dimension: int = field(
        default=1024,  # Derived, not configured: overwritten from
        # MODEL_REGISTRY[model_name] on every from_dict() and save_config() call
        # (_apply_model_registry_dimension). Editing this value in the JSON file
        # has no effect.
        metadata=spec(flat_alias="model_dimension", reader="embeddings/embedder.py"),
    )
    batch_size: int = field(
        default=64,  # Dynamic based on model, see MODEL_REGISTRY. Used only
        # when performance.enable_dynamic_batch_size is False or no CUDA GPU
        # is available — otherwise calculate_optimal_batch_size() overrides it.
        metadata=spec(
            flat_alias="embedding_batch_size",
            env="CLAUDE_EMBEDDING_BATCH_SIZE",
            reader="embeddings/embedder.py",
        ),
    )
    query_cache_size: int = field(
        default=128,  # LRU cache size for query embeddings
        metadata=spec(
            flat_alias="query_cache_size",
            env="CLAUDE_QUERY_CACHE_SIZE",
            reader="embeddings/embedder.py",
        ),
    )

    # Context Enhancement Features (v0.8.0+)
    enable_import_context: bool = field(
        default=True,  # Include import statements in embeddings
        metadata=spec(
            flat_alias="enable_import_context",
            reader="embeddings/document_composer.py",
        ),
    )
    enable_class_context: bool = field(
        default=True,  # Include parent class signature for methods
        metadata=spec(
            flat_alias="enable_class_context",
            reader="embeddings/document_composer.py",
        ),
    )
    max_import_lines: int = field(
        default=25,  # Maximum import lines to extract
        metadata=spec(
            flat_alias="max_import_lines", reader="embeddings/document_composer.py"
        ),
    )
    max_class_signature_lines: int = field(
        default=20,  # Maximum lines for class signature
        metadata=spec(
            flat_alias="max_class_signature_lines",
            reader="embeddings/document_composer.py",
        ),
    )
    enable_structural_header: bool = field(
        default=True,  # Prepend file path + chunk type + qualified name
        metadata=spec(
            flat_alias="enable_structural_header",
            reader="embeddings/document_composer.py",
        ),
    )
    body_truncation: str = field(
        default="fill_budget",
        metadata=spec(
            choices=("head_tail_lines", "fill_budget"),
            flat_alias="embedding_body_truncation",
            env="CLAUDE_EMBEDDING_BODY_TRUNCATION",
            reader="embeddings/document_composer.py",
        ),
    )  # How EmbeddingDocumentComposer.compose() truncates an oversized chunk
    # body. "head_tail_lines" (the old default) caps at 20 head / 10 tail
    # *lines* regardless of remaining char budget -- for chunks with short
    # average line length (prose-as-.py, dense one-statement-per-line code)
    # this binds long before the budget does, wasting most of max_chars
    # (diagnose /diagnose Item 1, 2026-09-23: tmp/diag_compose_truncation.py
    # found 307/307 sampled oversized repo chunks composed to well under 0.8x
    # their remaining budget, median 0.22x). "fill_budget" drops the line
    # caps and fills head/tail by character budget instead (70% head /
    # remainder tail). ADOPTED as the default 2026-09-23 after a
    # pre-registered A/B against the 09-20 canon (both the adoption gate --
    # no paired CI excluded 0 in the negative direction on MRR/recall@10/20
    # across 63q/133q/f-via-similar, guard-rails PASS, pool_hit_rate
    # non-decreasing on all 3 views -- and the drift gate vs
    # evaluation/CANON_20260920_REBASELINE.md passed); see
    # evaluation/CANON_20260923_REBASELINE.md for the full gate results.
    # Pass "head_tail_lines" explicitly (config, flat alias, or
    # CLAUDE_EMBEDDING_BODY_TRUNCATION) to restore the pre-2026-09-23 byte-
    # identical legacy behavior.

    # Persistent content-hash embedding cache (Round 3)
    enable_chunk_cache: bool = field(
        default=True,  # Skip GPU re-embedding for unchanged chunks
        metadata=spec(reader="embeddings/chunk_cache.py"),
    )
    chunk_cache_max_entries: int = field(
        default=0,  # 0 = auto (max(2 * live_keys, 2_000), 32MB clamp)
        metadata=spec(reader="embeddings/chunk_cache.py"),
    )
    chunk_cache_borrow: bool = field(
        # Copy vectors from the caches of the other checkouts of the same git
        # repository (main checkout and worktrees) instead of embedding the
        # same text again. Read-only on their files; vectors are bit-identical
        # (ADR-0094).
        default=True,
        metadata=spec(reader="embeddings/chunk_cache.py"),
    )
    instructed_similar: bool = field(
        default=False,  # find_similar_code reuses the anchor's stored document vector
        metadata=spec(
            flat_alias="instructed_similar",
            env="CLAUDE_INSTRUCTED_SIMILAR",
            reader="search/hybrid_searcher.py",
        ),
    )  # When True and the model registry entry has "code2code_instruction",
    # HybridSearcher.find_similar_to_chunk re-embeds the anchor chunk's composed
    # document as an *instructed query* (F2LLM-v2's code2code training shape:
    # instructed query, raw passage) instead of reusing its stored document
    # vector. Needs the anchor's persisted bm25_text (hybrid-path indexes).


class SearchMode(StrEnum):
    """The four search-mode values accepted by SearchModeConfig.default_mode.

    A real str subclass — every ``== "hybrid"`` comparison, dict-key lookup,
    and JSON round-trip (dataclasses.asdict + json.dump) keeps working
    unchanged. Centralizes the mode literals so a typo can't silently fall
    through search dispatch logic to the wrong branch.
    """

    HYBRID = "hybrid"
    SEMANTIC = "semantic"
    BM25 = "bm25"
    AUTO = "auto"


@dataclass
class SearchModeConfig:
    """Search mode and BM25 settings."""

    # Typed as ``str`` (not SearchMode) so values loaded from JSON — which are
    # always plain str — remain valid without extra coercion; SearchMode.HYBRID
    # is itself a valid str default since StrEnum subclasses str.
    default_mode: str = field(
        default=SearchMode.HYBRID,
        metadata=spec(
            choices=tuple(m.value for m in SearchMode),
            flat_alias="default_search_mode",
            env="CLAUDE_SEARCH_MODE",
            reader="mcp_server/server.py",
        ),
    )  # hybrid, semantic, bm25, auto
    enable_hybrid: bool = field(
        default=True,
        metadata=spec(
            flat_alias="enable_hybrid_search",
            env="CLAUDE_ENABLE_HYBRID",
            reader="mcp_server/search_factory.py",
        ),
    )

    # Hybrid Search Weights
    #
    # NOT construction_baked: HybridSearcher.__init__ takes no weight
    # parameters. Both fields are read live from effective_config on every
    # search() call (hybrid_searcher.py:731-739), so mutating them on the
    # live config takes effect on the next call — no searcher rebuild needed.
    bm25_weight: float = field(
        default=0.35,
        metadata=spec(
            range=(0.0, 1.0),
            flat_alias="bm25_weight",
            env="CLAUDE_BM25_WEIGHT",
            mcp="search_mode",
            reader="search/hybrid_searcher.py",
            benchmark_locked="ADR-0019 (intent-adaptive fusion rejected, static weights kept)",
        ),
    )
    dense_weight: float = field(
        default=0.65,
        metadata=spec(
            range=(0.0, 1.0),
            flat_alias="dense_weight",
            env="CLAUDE_DENSE_WEIGHT",
            mcp="search_mode",
            reader="search/hybrid_searcher.py",
            benchmark_locked="ADR-0019 (intent-adaptive fusion rejected, static weights kept)",
        ),
    )

    # BM25 Configuration
    # Okapi BM25 scoring parameters (rank_bm25 defaults). k1 controls term-
    # frequency saturation; b controls document-length normalization. No
    # re-index needed — bm25_index.py re-applies configured k1/b against the
    # saved corpus stats on load. But they are read once at HybridSearcher
    # construction (BM25Index build/load/rebuild), not at query time: mutating
    # a live SearchConfig singleton is inert until the index reloads or the
    # searcher is rebuilt (construction_baked=True below drives
    # arm_overrides.requires_rebuild() accordingly). Both are benchmark_locked
    # (see their spec() rows); that lock governs whether the ADR-0014
    # auto-tuning probe may write a key, a different question from whether a
    # benchmark arm must rebuild the cached searcher. (Replaces the dead
    # ``bm25_k_parameter`` field, which was never read by any scoring path.)
    bm25_k1: float = field(
        default=1.5,
        metadata=spec(
            flat_alias="bm25_k1",
            reader="search/hybrid_searcher.py",
            construction_baked=True,
            benchmark_locked="fusion sweep saturated",
        ),
    )
    bm25_b: float = field(
        default=0.75,
        metadata=spec(
            flat_alias="bm25_b",
            reader="search/hybrid_searcher.py",
            construction_baked=True,
            benchmark_locked="fusion sweep saturated",
        ),
    )
    # Read once at construction, same rebuild caveat as k1/b.
    bm25_use_stopwords: bool = field(
        default=True,
        metadata=spec(
            flat_alias="bm25_use_stopwords",
            reader="search/hybrid_searcher.py",
            construction_baked=True,
            benchmark_locked="A/B 2026-08-01: removing regresses recall@5/MRR",
        ),
    )
    # Not in FORBIDDEN_AUTO_TUNE_KEYS — covered by neither guardrail today.
    # Read once at construction like the other four BM25 tuning knobs.
    bm25_use_stemming: bool = field(
        default=True,  # Snowball stemmer for word normalization
        metadata=spec(
            flat_alias="bm25_use_stemming",
            env="CLAUDE_BM25_USE_STEMMING",
            reader="search/hybrid_searcher.py",
            construction_baked=True,
        ),
    )
    # Tokenizer variant (arXiv 2605.18561): "legacy" = destructive camel/snake
    # split + stemming; "whole" = identifiers kept intact, no stemming;
    # "additive" = whole identifiers + camel/snake sub-tokens; "case_gated" =
    # additive, but sub-tokens only for identifiers with a case transition. Changing this
    # requires a re-index (index/query tokenization must match) — also read
    # once at construction (construction_baked=True).
    # Default "whole": +0.05/+0.07 Recall@5, +0.09/+0.10 MRR vs legacy on the
    # 96q/63q golden sets (BM25-standalone, bm25_tokenizer_ab.py 2026-07-26).
    bm25_tokenizer: str = field(
        default="whole",
        metadata=spec(
            choices=("legacy", "whole", "additive", "case_gated"),
            flat_alias="bm25_tokenizer",
            reader="search/hybrid_searcher.py",
            construction_baked=True,
            benchmark_locked="INDEX_VERSION 4 (identifier-preserving 'whole' tokenizer)",
        ),
    )
    # Reserved fused-pool slots for BM25-unique candidates. Under weighted RRF
    # (bm25 0.35 / dense 0.65, rrf_k 100) the best BM25-unique candidate scores
    # below the worst dense candidate, so the fused pool is 100% dense-sourced
    # (see evaluation/POOL_MISS_DIAGNOSIS.md). N > 0 fills the last N pool
    # slots with the top BM25-only candidates so the neural reranker can judge
    # them. 0 = disabled (today's behavior).
    bm25_reserved_slots: int = field(
        default=0,
        metadata=spec(
            flat_alias="bm25_reserved_slots",
            reader="search/search_executor.py",
            benchmark_locked="rejected 2026-07-28 (9/9 sweep runs, no Q12 pool_hit)",
        ),
    )
    min_bm25_score: float = field(
        default=0.1,
        metadata=spec(flat_alias="min_bm25_score", reader="search/search_executor.py"),
    )
    # Leg-search depth multiplier: search_k = max(reranker_budget, k * this).
    # Widening legs does NOT widen the fused pool (fusion_k stays at
    # reranker_budget) — it only changes which candidates compete for the
    # existing cut. 5 = today's hardcoded behavior, byte-identical default.
    # Screening probe (evaluation/LEG_DEPTH_FUSION_PROBE_20260814.md): depth
    # 200 (multiplier 10 at hop-1's k=20) nets +3 gold-membership rescues on
    # both golden sets under RRF — a passed gate, not a predicted end-metric
    # win; membership gains have historically not always converted (see
    # bm25_reserved_slots above). Live, not construction-baked.
    leg_search_multiplier: int = field(
        default=5,
        metadata=spec(
            range=(1, 40),
            flat_alias="leg_search_multiplier",
            reader="search/search_executor.py",
        ),
    )
    # Fusion function for combining BM25 + dense legs. "rrf" = today's
    # weighted reciprocal-rank fusion (byte-identical default). "tm2c2" =
    # theoretical-min/max-normalized convex combination (Bruch, Gai & Ingber,
    # ACM TOIS 2023, arXiv 2210.11934) — only reopened as viable at leg depth
    # >= 100 (evaluation/LEG_DEPTH_FUSION_PROBE_20260814.md Gate B; at the
    # depth-50 leg the golds it fuses were never retrieved at all, see the
    # closed evaluation/TM2C2_FUSION_PROBE_20260814.md). Variant legs
    # (query_expansion) always fall back to RRF regardless of this setting.
    fusion_function: str = field(
        default="rrf",
        metadata=spec(
            choices=("rrf", "tm2c2"),
            flat_alias="fusion_function",
            reader="search/search_executor.py",
        ),
    )
    # TM2C2 convex-combination weight on the normalized dense leg (1 - alpha
    # on BM25). Only read when fusion_function="tm2c2". Pre-registered
    # alpha=0.8 passed Gate B (net +3 gold rescues, 133q, depth 100);
    # alpha=0.65 failed badly (net -4 to -12 across both datasets/depths) and
    # stays rejected — do not sweep other values without a new probe.
    tm2c2_alpha: float = field(
        default=0.8,
        metadata=spec(
            range=(0.0, 1.0),
            flat_alias="tm2c2_alpha",
            reader="search/search_executor.py",
        ),
    )

    # Reranking Configuration
    rrf_k_parameter: int = field(
        default=100,
        metadata=spec(
            flat_alias="rrf_k_parameter",
            reader="search/hybrid_searcher.py",
            construction_baked=True,
            benchmark_locked="fusion sweep saturated, do not re-sweep",
        ),
    )

    # Search Result Limits
    default_k: int = field(
        default=7,
        metadata=spec(
            range=(1, 50),
            flat_alias="default_k",
            env="CLAUDE_DEFAULT_K",
            reader="mcp_server/tools/search_handlers.py",
        ),
    )  # SSCG MRR +0.093, R@7 +0.122 vs 4 (commit 447dc9a); aligned with
    # find_similar_code's default (commit 730f67c)
    max_k: int = field(
        default=50,
        metadata=spec(
            range=(1, 100),
            flat_alias="max_k",
            env="CLAUDE_MAX_K",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )  # range is the invariant ceiling the search_code.k schema publishes; max_k's
    # own *value* (a per-install setting) is a separate, unpublished runtime clamp

    # Context budget (0 = unlimited)
    default_max_context_tokens: int = field(
        default=0,
        metadata=spec(reader="mcp_server/tools/search_orchestrator.py"),
    )


@dataclass
class PerformanceConfig:
    """GPU, parallelism, caching settings (16 fields)."""

    use_parallel_search: bool = field(
        default=True,
        metadata=spec(
            flat_alias="use_parallel_search",
            env="CLAUDE_USE_PARALLEL",
            mcp="performance_search",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )
    # Read once at HybridSearcher construction (ThreadPoolExecutor max_workers);
    # not in index_probe.py's FORBIDDEN_AUTO_TUNE_KEYS — covered by neither
    # guardrail today, same gap as bm25_use_stemming above.
    max_parallel_workers: int = field(
        default=2,
        metadata=spec(
            flat_alias="max_parallel_workers",
            reader="search/hybrid_searcher.py",
            construction_baked=True,
        ),
    )

    # Parallel Chunking Configuration
    enable_parallel_chunking: bool = field(
        default=True,  # Enable parallel file chunking
        metadata=spec(
            flat_alias="enable_parallel_chunking",
            env="CLAUDE_ENABLE_PARALLEL_CHUNKING",
            reader="search/incremental_indexer.py",
        ),
    )
    max_chunking_workers: int = field(
        default=8,  # ThreadPoolExecutor workers for chunking
        metadata=spec(
            flat_alias="max_chunking_workers",
            env="CLAUDE_MAX_CHUNKING_WORKERS",
            reader="search/incremental_indexer.py",
        ),
    )
    enable_entity_tracking: bool = field(
        default=True,  # Enable P4-5 entity extractors (enums, defaults, context managers)
        metadata=spec(
            flat_alias="enable_entity_tracking",
            env="CLAUDE_ENABLE_ENTITY_TRACKING",
            reader="chunking/multi_language_chunker.py",
        ),
    )

    # GPU Configuration
    # Gates dynamic embedding-batch-size calculation only (embed_chunks());
    # does NOT select the compute device. CUDA is used whenever available
    # regardless of this flag — disabling it falls back to the fixed
    # embedding.batch_size, not to CPU.
    prefer_gpu: bool = field(
        default=True,
        metadata=spec(
            flat_alias="prefer_gpu",
            env="CLAUDE_PREFER_GPU",
            reader="embeddings/embedder.py",
        ),
    )
    vram_limit_fraction: float = field(
        default=0.80,  # Hard VRAM ceiling (80% of dedicated)
        metadata=spec(reader="embeddings/vram_budget.py"),
    )
    allow_ram_fallback: bool = field(
        default=True,  # Allow spillover to system RAM (slower but reliable); indexing
        # overrides this locally via temporary_ram_fallback_off()
        metadata=spec(
            flat_alias="allow_shared_memory", reader="embeddings/vram_budget.py"
        ),
    )

    # Precision Configuration (fp16/bf16 for faster inference)
    enable_fp16: bool = field(
        default=True,  # Enable fp16 for GPU (30-50% faster inference)
        metadata=spec(
            flat_alias="enable_fp16",
            env="CLAUDE_ENABLE_FP16",
            reader="embeddings/model_loader.py",
        ),
    )
    prefer_bf16: bool = field(
        default=True,  # Prefer bf16 on Ampere+ GPUs (better accuracy than fp16)
        metadata=spec(
            flat_alias="prefer_bf16",
            env="CLAUDE_PREFER_BF16",
            reader="embeddings/model_loader.py",
        ),
    )

    # Dynamic Batch Sizing (GPU-based optimization)
    enable_dynamic_batch_size: bool = field(
        default=True,  # Enable GPU-based auto-sizing
        metadata=spec(
            flat_alias="enable_dynamic_batch_size",
            env="CLAUDE_DYNAMIC_BATCH_ENABLED",
            reader="embeddings/embedder.py",
        ),
    )
    dynamic_batch_min: int = field(
        default=16,  # Minimum batch size (lowered for fragmentation headroom)
        metadata=spec(
            flat_alias="dynamic_batch_min",
            env="CLAUDE_DYNAMIC_BATCH_MIN",
            reader="embeddings/vram_budget.py",
        ),
    )
    dynamic_batch_max: int = field(
        default=64,  # Maximum batch size (safer for 8-16GB GPUs)
        metadata=spec(
            flat_alias="dynamic_batch_max",
            env="CLAUDE_DYNAMIC_BATCH_MAX",
            reader="embeddings/vram_budget.py",
        ),
    )

    # Auto-reindexing
    enable_auto_reindex: bool = field(
        default=True,
        metadata=spec(
            flat_alias="enable_auto_reindex",
            env="CLAUDE_AUTO_REINDEX",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )
    # Deprecated, no effect: auto-reindex staleness is content-only (a Merkle
    # diff, ADR-0058). Kept so existing search_config.json files, the
    # CLAUDE_MAX_INDEX_AGE env var and search_code's max_age_minutes argument
    # stay accepted.
    max_index_age_minutes: float = field(
        default=30.0,
        metadata=spec(
            flat_alias="max_index_age_minutes",
            env="CLAUDE_MAX_INDEX_AGE",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )

    # Per-project overrides layer (ADR-0014). Read from the GLOBAL config layer
    # only (an overrides file cannot re-enable itself). Env escape hatch:
    # CLAUDE_DISABLE_PROJECT_OVERRIDES.
    enable_project_overrides: bool = field(
        default=True,
        metadata=spec(reader="search/index_probe.py"),
    )


@dataclass
class MultiHopConfig:
    """Multi-hop search settings (6 fields)."""

    enabled: bool = field(
        default=True,
        metadata=spec(
            flat_alias="enable_multi_hop",
            env="CLAUDE_ENABLE_MULTI_HOP",
            reader="search/hybrid_searcher.py",
        ),
    )
    hop_count: int = field(
        default=2,
        metadata=spec(
            range=(1, 3),
            flat_alias="multi_hop_count",
            env="CLAUDE_MULTI_HOP_COUNT",
            reader="search/hybrid_searcher.py",
        ),
    )  # Number of expansion hops
    expansion: float = field(
        default=0.5,  # Expansion factor per hop (0.25 arm rejected 2026-08-02:
        # replicated recall losses H034/H067; 0.5 stays)
        metadata=spec(
            flat_alias="multi_hop_expansion",
            env="CLAUDE_MULTI_HOP_EXPANSION",
            reader="search/hybrid_searcher.py",
            benchmark_locked="expansion_factor stays 0.5 (0.25 arm rejected 2026-08-02)",
        ),
    )
    initial_k_multiplier: float = field(
        default=2.0,  # Multiplier for initial results (k * multiplier)
        metadata=spec(
            flat_alias="multi_hop_initial_k_multiplier",
            env="CLAUDE_MULTI_HOP_INITIAL_K_MULTIPLIER",
            reader="search/multi_hop_searcher.py",
        ),
    )
    multi_hop_mode: str = field(
        default="hybrid",  # "semantic" | "graph" | "hybrid"
        metadata=spec(
            flat_alias="multi_hop_mode",
            reader="search/multi_hop_searcher.py",
            benchmark_locked="tuned; do not re-tune without a new A/B",
        ),
    )
    edge_weights: dict[str, float] | None = field(
        default=None,  # None = DEFAULT_EDGE_WEIGHTS
        metadata=spec(reader="search/hybrid_searcher.py"),
    )


@dataclass
class IntentConfig:
    """Intent classification settings (6 fields)."""

    enabled: bool = field(
        # Default on: ADR-0028 took this off pending a repair of the SIMILARITY-intent symbol
        # extractor (_extract_symbol_from_query), which was misfiring on trailing prose words
        # instead of the query's actual anchor symbol. ADR-0029 repaired the extractor and
        # re-gated it: on the same substrate, the find_similar redirect now beats the normal
        # ranked path on MRR for the 9 similarity queries without falling below the find_similar
        # ceiling on recall@20, on both the 63q and 133q golden datasets. See ADR-0029.
        default=True,  # Enable intent classification for query routing
        metadata=spec(
            flat_alias="intent_enabled",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )
    confidence_threshold: float = field(
        default=0.4,  # Minimum confidence for intent-specific routing
        metadata=spec(
            flat_alias="intent_confidence_threshold",
            reader="search/intent_classifier.py",
        ),
    )
    default_intent: str = field(
        default="HYBRID",  # Default intent when confidence is low
        metadata=spec(
            flat_alias="intent_default_intent", reader="search/intent_classifier.py"
        ),
    )
    log_classifications: bool = field(
        default=True,  # Log intent classification decisions
        metadata=spec(
            flat_alias="intent_log_classifications",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )
    semantic_enabled: bool = field(
        default=True,  # Enable semantic anchor-embedding scoring
        metadata=spec(
            flat_alias="intent_semantic_enabled",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )
    semantic_weight: float = field(
        default=0.3,  # Semantic score weight in ensemble (0.0-1.0)
        metadata=spec(
            flat_alias="intent_semantic_weight",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )


@dataclass
class RerankerConfig:
    """Neural reranker settings (15 fields)."""

    enabled: bool = field(
        default=True,  # Enabled by default (Quality First)
        metadata=spec(
            flat_alias="reranker_enabled",
            env="CLAUDE_RERANKER_ENABLED",
            mcp="reranker",
            reader="search/reranking_engine.py",
        ),
    )
    model_name: str = field(
        default="Alibaba-NLP/gte-reranker-modernbert-base",  # Cross-encoder reranker model
        metadata=spec(
            flat_alias="reranker_model_name",
            env="CLAUDE_RERANKER_MODEL",
            mcp="reranker",
            reader="search/reranking_engine.py",
        ),
    )
    top_k_candidates: int = field(
        default=30,  # Rerank top 30 from RRF (Q2 sweep 2026-07-26:
        # 30 vs 50 quality-neutral within ±0.025 on both golden sets, -32% latency;
        # listwise reranking saturates ≈30 candidates)
        metadata=spec(
            range=(5, 100),
            flat_alias="reranker_top_k_candidates",
            env="CLAUDE_RERANKER_TOP_K",
            mcp="reranker",
            reader="search/reranking_engine.py",
        ),
    )
    min_vram_gb: float = field(
        default=2.0,  # Auto-disable below this threshold (reranker uses ~1.5GB).
        # Bypassed entirely when performance.allow_ram_fallback=True — that
        # check short-circuits first in should_enable_neural_reranking().
        metadata=spec(
            flat_alias="reranker_min_vram_gb",
            env="CLAUDE_RERANKER_MIN_VRAM_GB",
            mcp="reranker_echo",
            reader="search/reranking_engine.py",
        ),
    )
    batch_size: int = field(
        default=16,  # NeuralReranker/GenerativeReranker inference batch size.
        # Ignored by the Jina listwise rerankers (v3/v3.5, class JinaRerankerV3;
        # v3 is the deployed default), which batch internally and never read
        # this field.
        metadata=spec(
            flat_alias="reranker_batch_size",
            env="CLAUDE_RERANKER_BATCH_SIZE",
            mcp="reranker_echo",
            reader="search/neural_reranker.py",
            construction_baked=True,
        ),
    )
    dedupe_split_blocks: bool = field(
        default=True,  # Collapse split_block fragments to one result before final truncation
        metadata=spec(
            flat_alias="reranker_dedupe_split_blocks",
            env="CLAUDE_RERANKER_DEDUPE_SPLIT_BLOCKS",
            reader="search/reranking_engine.py",
        ),
    )
    single_pass: bool = field(
        default=False,  # Q3: skip hop-1 and multi-hop-merge neural rerank
        # passes; run ONE listwise pass over the final merged pool (hop-1 + multi-hop
        # + ego expansion) at the tail of HybridSearcher.search(). Trade-off: multi-hop
        # expansion seeds degrade from neural-reranked to RRF-fusion order, and the
        # merged-pool window interleave (ADR-0079) is skipped: the pool is
        # ordered by plain score and truncated to k (MultiHopSearcher.search,
        # pinned by test_search_multi_hop_single_pass_ignores_window_shaping).
        metadata=spec(
            flat_alias="reranker_single_pass",
            env="CLAUDE_RERANKER_SINGLE_PASS",
            reader="search/search_executor.py",
            benchmark_locked="kills recall; latency knob only, not quality",
        ),
    )
    instruction: str = field(
        default="",  # GenerativeReranker only. Empty means "use the
        # model's built-in code-retrieval default" (see GenerativeReranker docstring).
        metadata=spec(
            flat_alias="reranker_instruction",
            env="CLAUDE_RERANKER_INSTRUCTION",
            reader="search/neural_reranker.py",
            construction_baked=True,
        ),
    )
    doc_max_chars: int = field(
        default=4000,  # GenerativeReranker only (pointwise — cost scales
        # with batch_size, so it can afford a larger per-document budget).
        metadata=spec(
            flat_alias="reranker_doc_max_chars",
            env="CLAUDE_RERANKER_DOC_MAX_CHARS",
            reader="search/neural_reranker.py",
            construction_baked=True,
        ),
    )
    listwise_doc_max_chars: int = field(
        default=1000,  # Jina listwise rerankers only (v3/v3.5, class
        # JinaRerankerV3) — ALL candidates share one context window, so cost
        # scales with the packed sequence length via attention activation
        # memory — not context-window occupancy. A 4-run SSCG sweep at 4000
        # measured peak_vram_reserved_gb 27.66 on a 24GB card (WDDM
        # shared-memory spill, no OOM raised — see allow_ram_fallback), 42-45/96
        # queries stalling past 8s (max 354.9s), and every quality metric
        # flat-to-negative within the +/-0.02 MRR noise floor vs this default.
        # Measured on v3 (docs/adr/0011-listwise-reranker-doc-cap.md); v3's
        # cost model is O(n^2) full attention, v3.5's hybrid sliding-window
        # attention may not reproduce this cliff at the same value — a v3.5
        # cap sweep is a follow-up only if v3.5 wins its own head-to-head
        # (see evaluation/JINA_V35_AB_*.md).
        metadata=spec(
            flat_alias="reranker_listwise_doc_max_chars",
            env="CLAUDE_RERANKER_LISTWISE_DOC_MAX_CHARS",
            reader="search/neural_reranker.py",
            construction_baked=True,
        ),
    )
    listwise_dtype: str = field(
        default="auto",
        metadata=spec(
            choices=("auto", "fp32", "bf16", "fp16"),
            flat_alias="reranker_listwise_dtype",
            env="CLAUDE_RERANKER_LISTWISE_DTYPE",
            reader="search/neural_reranker.py",
            construction_baked=True,
        ),
    )  # Jina listwise rerankers only (v3/v3.5, class JinaRerankerV3). Weight
    # dtype for the listwise reranker: "auto" (checkpoint default — bf16), "fp32", "bf16",
    # or "fp16". bf16 listwise scoring is run-to-run non-deterministic at
    # ranking boundaries (4-5 golden queries flip between identical SSCG
    # runs); "fp32" trades ~2x reranker VRAM (~2.4 GB for the 0.6B model)
    # for reproducible scores. Construction-baked like listwise_doc_max_chars:
    # _ensure_reranker() rebuilds only on model_name change, so a dtype-only
    # config change needs a searcher reset to take effect (the SSCG
    # benchmark's --reranker-dtype handles this via
    # _maybe_reset_for_construction_overrides).
    doc_representation_mode: str = field(
        default="full",
        metadata=spec(
            choices=("full", "signature_head"),
            flat_alias="reranker_doc_representation_mode",
            env="CLAUDE_RERANKER_DOC_REPRESENTATION_MODE",
            reader="search/neural_reranker.py",
            construction_baked=True,
            benchmark_locked=(
                "signature_head rejected 2026-08-14 (REMAINING_LEVERS_AB: recall@10/20 "
                "CI-negative on 133q, 11 pool_hit losses vs 2 gains)"
            ),
        ),
    )  # A4 pilot (docs/plans/RAG_IMPROVEMENT_ROADMAP_20260814.md): how
    # _build_rerank_document renders each candidate for the listwise/generative
    # rerankers. "full" = current behaviour (byte-identical). "signature_head" =
    # ID header + path/parent line + capped docstring + ~12 head lines — a
    # body-light representation probing whether full-body documents *dilute*
    # listwise ranking. Default stays "full" unless the consolidated A/B
    # campaign passes its recall CI gate. Construction-baked: the SSCG
    # --reranker-sweep mode iterates configs within ONE process and
    # _ensure_reranker() reloads only on model_name change — a mode-only
    # change between sweep entries silently no-ops; use one process per arm.
    listwise_packed_token_budget: int = field(
        default=8192,  # Ceiling on one Jina listwise block's packed prompt
        # length (query + preamble + all documents in that block). Peak
        # attention-score-matrix VRAM scales ~64 bytes/element x L^2 (16
        # heads, bfloat16, two live buffers — see
        # docs/adr/0076-bound-the-listwise-packed-window-by-tokens.md).
        # JinaRerankerV3.rerank() engages this by lowering the tokenizer's
        # model_max_length, which makes Jina's own multi-block flush loop
        # (vendor modeling.py) sub-divide the window instead of packing
        # everything into one flat prompt — v3 only (see
        # _resolve_length_kwargs). At 8192 the fitted peak is ~11.3 GiB,
        # inside the tightest observed cap (11.99 GiB) with ~0.7 GiB
        # headroom. Not benchmark_locked: a safety ceiling, not a
        # quality-tuned value.
        metadata=spec(
            range=(2048, 32768),
            flat_alias="reranker_listwise_packed_token_budget",
            env="CLAUDE_RERANKER_LISTWISE_PACKED_TOKEN_BUDGET",
            reader="search/neural_reranker.py",
            construction_baked=True,
        ),
    )
    listwise_window_fit: str = field(
        default="truncate",  # How JinaRerankerV3 keeps a packed listwise
        # window within listwise_packed_token_budget. "truncate" (default,
        # ADR-0077): adaptively lower a uniform per-document token cap
        # (derive_listwise_doc_budget) until the whole window packs into
        # ONE listwise block -- top_k_candidates is never reduced, only
        # document bodies are trimmed (falling back to signature_head
        # representation, then to the "split" backstop, if even that
        # starves). "split" (ADR-0076's original mechanism, kept as an
        # escape hatch): allow Jina's own multi-block flush loop to
        # sub-divide the window instead -- this is what the invariant
        # replaces, since a cross-block query-vector blend measurably
        # degrades ranking (docs/adr/0077-single-block-listwise-invariant.md).
        # Construction-baked like listwise_packed_token_budget:
        # _ensure_reranker() rebuilds only on model_name change.
        metadata=spec(
            choices=("truncate", "split"),
            flat_alias="reranker_listwise_window_fit",
            env="CLAUDE_RERANKER_LISTWISE_WINDOW_FIT",
            reader="search/neural_reranker.py",
            construction_baked=True,
            benchmark_locked=(
                "ADR-0077 Gate 2026-09-20: truncate ships on correctness grounds "
                "(single-block invariant, ADR-0076's split-tail safety claim refuted "
                "by vendor modeling.py). Decisive A/B (budget=7000, split vs truncate) "
                "neutral both datasets, all CIs include 0, no guard-rail breach. Leg-1 "
                "inertness check showed an apparent 63q recall regression against the "
                "stale 09-08 canon; isolated via split-vs-truncate at budget=8192 on "
                "identical substrate -- bit-identical (0 movers), proving the "
                "regression is substrate drift, not this field"
            ),
        ),
    )

    listwise_attention_backend: str = field(
        default="cudnn",  # Which SDPA kernel JinaRerankerV3 lets torch pick
        # for the listwise forward pass. "cudnn" (default since 2026-10-19,
        # ADR-0088): [CUDNN_ATTENTION, MATH] -- cuDNN fused attention (sm80+,
        # cuDNN 9.x) tried first (sdpa_kernel set_priority=True; plain
        # filtering leaves MATH ahead of cuDNN in torch's fixed order and the
        # knob is inert), MATH kept in the list so an ineligible shape or a
        # machine without cuDNN attention falls back instead of raising.
        # "default": no sdpa_kernel context, torch's own dispatch -- on
        # Windows + transformers 5.x GQA (16 Q / 8 KV heads) that lands on the
        # math backend, which materializes the full L^2 score matrix (the
        # 7-11 GB peak in docs/PERF.md; every canon before 2026-10-19 ran on
        # it). "efficient": [EFFICIENT_ATTENTION, MATH]. "math": [MATH]
        # (forces the pre-10-19 canon kernel even where torch would pick
        # another). "cudnn" and "efficient" are CUDA-only: on any other
        # device they behave as "default" (torch's own CPU dispatch; pinning
        # the list there would push CPU onto the math kernel too).
        # Each value is a different floating-point substrate:
        # pre-registered A/B before any default change
        # (evaluation/ATTN_BACKEND_AB_20261018.md).
        # Construction-baked like listwise_dtype: _ensure_reranker() rebuilds
        # only on model_name change.
        metadata=spec(
            choices=("default", "cudnn", "efficient", "math"),
            flat_alias="reranker_listwise_attention_backend",
            env="CLAUDE_RERANKER_LISTWISE_ATTENTION_BACKEND",
            reader="search/neural_reranker.py",
            construction_baked=True,
            benchmark_locked=(
                "ADR-0088: SDPA backend changes floating-point reranker output; "
                'only "cudnn" is bit-identical with the 2026-10-19 canon '
                "(evaluation/CANON_20261019_CUDNN_ATTN.md). Change only via a "
                "pre-registered A/B like evaluation/ATTN_BACKEND_AB_20261018.md"
            ),
        ),
    )


@dataclass
class OutputConfig:
    """MCP output formatting settings (5 fields)."""

    format: str = field(
        default="ultra",  # verbose, compact, ultra (default: ultra for 45-55% token reduction)
        metadata=spec(
            choices=("verbose", "compact", "ultra"),
            flat_alias="output_format",
            reader="mcp_server/server.py",
        ),
    )
    source_order_output: bool = field(
        default=False,  # Emit results in relevance order (blended_score desc); set True to restore DOS-RAG file/line ordering
        metadata=spec(
            flat_alias="source_order_output",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )
    include_subgraph: bool = field(
        default=False,  # Serialize ego_graph subgraph_* blocks into the response
        metadata=spec(
            flat_alias="include_subgraph", reader="search/graph_scoring_stage.py"
        ),
    )
    include_result_graph: bool = field(
        default=False,  # Attach per-result `graph` dict to each result
        metadata=spec(
            flat_alias="include_result_graph",
            reader="mcp_server/tools/search_orchestrator.py",
        ),
    )
    sparse_threshold: float = field(
        default=0.25,  # ultra: fields with fill_ratio below this move to a sparse index/value side-structure instead of a dense column
        metadata=spec(
            range=(0.0, 1.0),
            flat_alias="sparse_threshold",
            reader="mcp_server/output_formatter.py",
        ),
    )


@dataclass
class ChunkingConfig:
    """Chunking algorithm settings (14 fields)."""

    # Large function splitting (cAST paper: AST-aware splitting improves Recall@5 +66%)
    enable_large_node_splitting: bool = field(
        default=True,  # Split functions > max_chunk_lines
        metadata=spec(
            flat_alias="enable_large_node_splitting",
            mcp="chunking",
            reader="chunking/languages/base.py",
        ),
    )
    max_chunk_lines: int = field(
        default=100,  # Maximum lines before AST block splitting
        metadata=spec(
            range=(10, 1000),
            flat_alias="max_chunk_lines",
            mcp="chunking",
            reader="chunking/languages/base.py",
        ),
    )

    # Splitting-specific configs (separate from merging)
    split_size_method: str = field(
        default="characters",
        metadata=spec(
            choices=("lines", "characters"),
            flat_alias="split_size_method",
            mcp="chunking",
            reader="chunking/sizing.py",
        ),
    )  # "lines" or "characters"
    max_split_chars: int = field(
        default=3000,
        metadata=spec(
            range=(1000, 10000),
            flat_alias="max_split_chars",
            mcp="chunking",
            reader="chunking/sizing.py",
        ),
    )  # Character-based splitting (~750 tokens, optimal for retrieval)

    # File-level module summaries (A2: improve GLOBAL query recall)
    enable_file_summaries: bool = field(
        default=True,  # Generate module-summary chunks per file
        metadata=spec(mcp="chunking", reader="search/summary_stage.py"),
    )

    # Adaptive chunk sizing (research: P75 baseline + complexity modulation)
    sizing_mode: str = field(
        default="adaptive",
        metadata=spec(
            choices=("fixed", "adaptive"),
            mcp="chunking",
            reader="chunking/sizing.py",
        ),
    )  # "fixed" (static) or "adaptive" (repo-profiled)
    adaptive_multiplier_max: float = field(
        default=1.3,
        metadata=spec(range=(1.0, 2.0), mcp="chunking", reader="chunking/sizing.py"),
    )  # T_max = P75_baseline × this (low-complexity)
    adaptive_multiplier_min: float = field(
        default=0.5,
        metadata=spec(range=(0.1, 1.0), mcp="chunking", reader="chunking/sizing.py"),
    )  # T_min = P75_baseline × this (high-complexity)
    max_complexity_cap: int = field(
        default=30,
        metadata=spec(range=(5, 100), mcp="chunking", reader="chunking/sizing.py"),
    )  # Cv normalization ceiling (CC >= cap → Cv = 1.0)

    # GLSL call-graph extraction (Phase 2b): filter TouchDesigner's TD-prefixed
    # shader-include builtins (TDPanelSize, TDOutputSwizzle, ...) out of
    # metadata["calls"] alongside the always-on GLSL builtin/type-constructor
    # filter. Disable for non-TouchDesigner GLSL projects where a real
    # user-defined symbol might start with "TD".
    glsl_filter_td_prefix: bool = field(
        default=True,
        metadata=spec(mcp="chunking", reader="chunking/languages/glsl.py"),
    )

    # File-size cap on the chunking path (Workstream B3): repo_profiler.py
    # already skips files over this size when building the adaptive-sizing
    # profile, but chunk_file() had no equivalent guard, so a giant vendored
    # file the profiler considered out of scope could still reach the
    # chunker. Same default as the profiler's own (former) MAX_FILE_SIZE_BYTES
    # constant, which now reads this field instead of hardcoding its own copy.
    max_file_size_bytes: int = field(
        default=24 * 1024 * 1024,  # 24 MiB (TD_Glossary_tox ADR 0014, 2026-09-19:
        # sized to `tdgraph_contract.CHUNKER_MAX_DOC_BYTES`, the producer's
        # whole-artifact admission gate for `*.tdgraph.json` exports; see
        # tests/unit/chunking/test_td_graph_doc_budget.py)
        metadata=spec(
            range=(1024, 100 * 1024 * 1024),
            flat_alias="max_file_size_bytes",
            mcp="chunking",
            reader="chunking/multi_language_chunker.py",
        ),
    )

    # TouchDesigner network snapshot indexing (ADR-0062, Part C). Off by
    # default: a `.tdgraph.json` file is otherwise an unrecognized extension,
    # exactly as it is today. Consumed through the single gate helper
    # `chunking.language_registry.td_network_indexing_enabled()` -- do not
    # read this field directly anywhere else.
    enable_td_network_indexing: bool = field(
        default=False,
        metadata=spec(
            flat_alias="enable_td_network_indexing",
            mcp="chunking",
            reader="chunking/language_registry.py",
        ),
    )

    # WGSL whole-file chunks (ADR-0093). On by default: each `.wgsl` file
    # becomes one `whole_file` chunk with its full text, since no maintained
    # tree-sitter grammar parses current WGSL. Consumed through the single
    # gate helper `chunking.language_registry.wgsl_whole_file_enabled()`.
    enable_wgsl_whole_file: bool = field(
        default=True,
        metadata=spec(
            flat_alias="enable_wgsl_whole_file",
            mcp="chunking",
            reader="chunking/language_registry.py",
        ),
    )

    split_oversized_preamble: bool = field(
        default=True,
        metadata=spec(
            flat_alias="split_oversized_preamble",
            env="CLAUDE_SPLIT_OVERSIZED_PREAMBLE",
            reader="chunking/languages/base.py",
        ),
    )  # `_collect_module_preamble_chunks` emits every root-level statement
    # run (import-time side effects, module constants, prose-as-.py files)
    # as a single verbatim `module_preamble` chunk with no size check --
    # unlike the function-split path, which applies max_chunk_lines /
    # max_split_chars. A 1,034-line prose file therefore becomes one chunk,
    # silently truncated by the embedding composer. Packs oversized runs at
    # root sibling boundaries at the static max_split_chars threshold (Card B
    # plan, 2026-09-23: 25 oversized preamble runs this repo, 28 in
    # twozero-dev). Default-on since 2026-09-23 after a pre-registered A/B
    # against the 2026-09-23 canon passed all three gates (drift, adoption,
    # determinism) -- no golden-set gold sits in any affected run, so the
    # effect was on pool composition only; adopted on the correctness case
    # plus a clean gate pass (evaluation/CANON_20260923_PREAMBLE_PACKING.md).


@dataclass
class EgoGraphConfig:
    """Ego-graph retrieval settings (RepoGraph ICLR 2025)."""

    enabled: bool = field(
        default=True,  # Enable ego-graph expansion
        metadata=spec(
            flat_alias="ego_graph_enabled", reader="search/hybrid_searcher.py"
        ),
    )
    k_hops: int = field(
        default=2,
        metadata=spec(
            range=(1, 3),
            flat_alias="ego_graph_k_hops",
            reader="search/ego_graph_retriever.py",
        ),
    )  # Number of hops (1=direct neighbors, 2=include second-degree)
    max_neighbors_per_hop: int = field(
        default=10,  # Max neighbors per hop
        metadata=spec(
            range=(1, 50),
            flat_alias="ego_graph_max_neighbors_per_hop",
            reader="search/ego_graph_retriever.py",
            benchmark_locked=(
                "EGO_GATE2_AB_20260901: w50-vs-w15 recall@10/recall@20 upside CI "
                "includes zero on both 63q and 133q; 133q latency +311ms/query "
                "flagged — gate-2 cap-relief seam rejected, stays at canon default 10"
            ),
        ),
    )
    relation_types: list | None = field(
        default=None,  # Filter to specific relations (None = all)
        metadata=spec(
            flat_alias="ego_graph_relation_types",
            reader="graph/traversal_policy.py",
        ),
    )
    include_anchor: bool = field(
        default=True,  # Include original anchor nodes in results
        metadata=spec(
            flat_alias="ego_graph_include_anchor",
            reader="search/ego_graph_retriever.py",
        ),
    )
    deduplicate: bool = field(
        default=True,  # Remove duplicate chunk_ids
        metadata=spec(
            flat_alias="ego_graph_deduplicate", reader="search/ego_graph_retriever.py"
        ),
    )
    # RepoGraph relation filtering (Feature #5)
    exclude_stdlib_imports: bool = field(
        default=True,  # Filter stdlib from graph traversal
        metadata=spec(reader="graph/traversal_policy.py"),
    )
    exclude_third_party_imports: bool = field(
        default=True,  # Filter third-party from traversal
        metadata=spec(reader="graph/traversal_policy.py"),
    )
    # Weighted graph traversal
    edge_weights: dict[str, float] | None = field(
        default_factory=lambda: DEFAULT_EDGE_WEIGHTS.copy(),
        metadata=spec(reader="graph/traversal_policy.py"),
    )  # Use weighted BFS by default (calls > imports priority)
    # QW3: expansion mode — "bfs" (default) or "ppr" (Personalized PageRank)
    expansion_mode: str = field(
        default="bfs",
        metadata=spec(choices=("bfs", "ppr"), reader="search/ego_graph_retriever.py"),
    )  # "bfs" = k-hop BFS, "ppr" = Personalized PageRank
    ppr_alpha: float = field(
        default=0.85,  # PPR damping factor (standard default)
        metadata=spec(reader="search/ego_graph_retriever.py"),
    )
    # QW5: minimum cosine similarity threshold for ego-graph neighbor filtering
    min_similarity_threshold: float = field(
        default=0.15,  # Neighbors below this are filtered out
        metadata=spec(reader="search/ego_graph_retriever.py"),
    )
    # Fix #4: bound ego-graph output by dropping the cross-encoder's own
    # negative judgments instead of a relative-ratio floor (which inverts
    # when best_score <= 0 and needs a per-query-unstable magic constant).
    # Only source == "ego_graph" results with reranker_score <= 0 are
    # dropped; anchors and multi_hop/graph_hop results are never filtered.
    drop_nonpositive_output: bool = field(
        default=False,
        metadata=spec(
            flat_alias="drop_nonpositive_output",
            reader="search/hybrid_searcher.py",
            benchmark_locked=(
                "CONFIDENCE_EGO_AB_20260816: recall@20 CI excludes zero on the loss "
                "side on both 63q and 133q; recall@10 upside CI includes zero both "
                "sets — fails the Phase 5 gate, stays default-off"
            ),
        ),
    )


@dataclass
class ParentRetrievalConfig:
    """Parent chunk retrieval settings for Match Small, Retrieve Big."""

    enabled: bool = field(
        default=False,  # Disabled — parents get score=0, no ranking value
        metadata=spec(reader="search/hybrid_searcher.py"),
    )
    include_parent_content: bool = field(
        default=True,  # Include parent's full content
        metadata=spec(reader="search/hybrid_searcher.py"),
    )


@dataclass
class GraphEnhancedConfig:
    """Graph-enhanced search settings."""

    centrality_method: str = field(
        default="pagerank",  # Centrality algorithm
        metadata=spec(
            flat_alias="centrality_method", reader="search/graph_scoring_stage.py"
        ),
    )
    # Blending weight (0=semantic, 1=centrality). 0.0 per 2026-07-26 SSCG sweep:
    # recall falls monotonically with alpha on both golden sets (replicated
    # R@5 -0.027 at 0.2, -0.038 at 0.3 vs 0.0) with no MRR gain; the
    # query-aware boost suite in CentralityRanker.rerank() stays active.
    centrality_alpha: float = field(
        default=0.0,
        metadata=spec(
            flat_alias="centrality_alpha",
            reader="search/graph_scoring_stage.py",
            benchmark_locked="higher alphas cost recall (replicated)",
        ),
    )
    centrality_annotation: bool = field(
        default=True,  # Always annotate centrality when graph exists
        metadata=spec(
            flat_alias="centrality_annotation", reader="search/graph_scoring_stage.py"
        ),
    )
    centrality_reranking: bool = field(
        default=True,  # Always rerank by blended score
        metadata=spec(
            flat_alias="centrality_reranking", reader="search/graph_scoring_stage.py"
        ),
    )
    # Chunk-size normalization (penalize oversized chunks)
    enable_size_normalization: bool = field(
        default=True,  # Enable logarithmic size penalty
        metadata=spec(
            flat_alias="enable_size_normalization", reader="search/centrality_ranker.py"
        ),
    )
    size_norm_target_lines: int = field(
        default=200,  # Target chunk size (no penalty below this)
        metadata=spec(
            flat_alias="size_norm_target_lines", reader="search/centrality_ranker.py"
        ),
    )
    size_norm_alpha: float = field(
        default=0.1,  # Penalty strength (higher = stronger penalty)
        metadata=spec(
            flat_alias="size_norm_alpha", reader="search/centrality_ranker.py"
        ),
    )
    # Centrality-adaptive BM25 boost (LIMIT paper insight)
    # High-centrality chunks (utility functions, base classes) are exactly where
    # single-vector embeddings fail. Extra boost compensates for this limitation.
    centrality_bm25_boost: bool = field(
        default=True,  # Enable adaptive boost for high-centrality results
        metadata=spec(
            flat_alias="centrality_bm25_boost", reader="search/centrality_ranker.py"
        ),
    )
    centrality_boost_threshold: float = field(
        default=0.02,  # Centrality score threshold to trigger boost
        metadata=spec(
            flat_alias="centrality_boost_threshold",
            reader="search/centrality_ranker.py",
        ),
    )
    centrality_boost_factor: float = field(
        default=5.0,  # Multiplier: boost = centrality * factor
        metadata=spec(
            flat_alias="centrality_boost_factor", reader="search/centrality_ranker.py"
        ),
    )
    centrality_boost_cap: float = field(
        default=0.15,  # Maximum boost added to blended_score
        metadata=spec(
            flat_alias="centrality_boost_cap", reader="search/centrality_ranker.py"
        ),
    )
    # Excludes phantom placeholder nodes (unresolved call/symbol targets, e.g.
    # "str"/"int"/"__init__") from centrality computation. Pre-flight on this
    # repo's own index (scripts/benchmark/graph_phantom_preflight.py) found
    # phantoms are 75% of the top-20 raw-PageRank nodes and the #1 node
    # ("str") is a phantom -- max-normalizing against it pushes ~99% of real
    # chunks below centrality_boost_threshold. Benchmark-locked pending the
    # pre-registered A/B (ADR-0055); default False keeps every path
    # byte-identical until that A/B lands.
    centrality_exclude_phantoms: bool = field(
        default=False,
        metadata=spec(
            flat_alias="centrality_exclude_phantoms",
            reader="search/centrality_ranker.py",
            benchmark_locked=(
                "ADR-0055 pending: pre-flight found phantoms are 75% of the top-20 "
                "raw-PageRank nodes on this repo's own index and the #1 node is a "
                "phantom; pre-registered A/B result not yet recorded, stays default-off"
            ),
        ),
    )
    # Excludes class -> method `contains` edges (emitted from parent_chunk_id,
    # 1,095 on this repo's own index) from centrality computation, scoring
    # PageRank on the call/type/import topology alone. Isolation knob for the
    # 2026-09-05b canon's open item. `contains` never reaches ego/multi-hop
    # traversal; PageRank reaches ranking through two channels -- the
    # BM25-adaptive centrality boost and the ego-graph neighbour ordering
    # (EgoGraphRetriever.set_centrality_scores). Offline probe
    # (scripts/benchmark/probe_contains_centrality.py, 2026-09-06): 7/2,651
    # real chunks change boost, 6 golden-relevant, all by <= 0.0032
    # blended_score. Paired A/B on the identical index (2026-09-06,
    # evaluation/CONTAINS_CENTRALITY_ISOLATION_20260906.md): MRR -0.0004 on
    # both 63q and 133q, 133q recall@10 -0.0048, no CI excludes 0 -- the
    # centrality channel is measurably inert; REJECTED for default-on.
    # Default False keeps every path byte-identical.
    centrality_exclude_containment: bool = field(
        default=False,
        metadata=spec(
            flat_alias="centrality_exclude_containment",
            reader="search/centrality_ranker.py",
            benchmark_locked=(
                "[decision] contains-centrality isolation A/B 2026-09-06 "
                "(evaluation/CONTAINS_CENTRALITY_ISOLATION_20260906.md): paired on the "
                "identical index, MRR -0.0004 on both 63q/133q, 133q recall@10 -0.0048, "
                "no CI excludes 0; channel inert, REJECTED, stays default-off"
            ),
        ),
    )
    # Post-centrality result cap: total results kept = k * this multiplier
    # (k primary + (multiplier-1)*k graph/ego/parent context chunks)
    max_results_multiplier: int = field(
        default=8,
        metadata=spec(
            flat_alias="max_results_multiplier", reader="search/graph_scoring_stage.py"
        ),
    )
    # RepoScope-style call-evidence scoring for graph-hop candidates (A1):
    # _graph_expand assigns min(anchor·cosine + λ·log2(1 + shared hop-1 call
    # links), anchor) instead of the flat 0.0 that sorted graph candidates
    # below every other score scale at the rerank-window cut. Ships disabled
    # pending paired-CI A/B (docs/plans/RAG_IMPROVEMENT_ROADMAP_20260814.md).
    graph_hop_call_evidence_enabled: bool = field(
        default=False,
        metadata=spec(
            flat_alias="graph_hop_call_evidence_enabled",
            reader="search/multi_hop_searcher.py",
        ),
    )
    # λ per log2 unit of shared-reference call links. The paper's λ1:λ2 = 1:2
    # ratio rescaled to this pipeline's score range (anchor·cosine typically
    # ~0.1-0.5); tuned only via the A/B arms, never hand-tuned.
    graph_hop_call_evidence_lambda: float = field(
        default=0.05,
        metadata=spec(
            flat_alias="graph_hop_call_evidence_lambda",
            reader="search/multi_hop_searcher.py",
        ),
    )
    # DyCoder-style confidence-weighted traversal (A2): drop graph edges whose
    # resolved confidence (graph.graph_storage.edge_confidence) falls below
    # this floor during _graph_expand's get_neighbors BFS. Resolver-verified
    # edges use their float resolver_confidence; legacy-tagged and untagged
    # `calls` edges resolve to 0.5-0.7; only a non-call edge with neither a
    # float nor a tag counts as 1.0 and always survives. Ships as 0.0 =
    # byte-identical no-op pending A/B.
    min_traversal_confidence: float = field(
        default=0.0,
        metadata=spec(
            flat_alias="min_traversal_confidence",
            reader="graph/traversal_policy.py",
        ),
    )
    # Weighted BFS only: multiply each edge's type-weight by its resolved
    # confidence so ambiguous-AST edges (0.5) stop competing equally with
    # resolver-validated edges (0.98) for expansion priority.
    traversal_confidence_weighting_enabled: bool = field(
        default=False,
        metadata=spec(
            flat_alias="traversal_confidence_weighting_enabled",
            reader="graph/traversal_policy.py",
        ),
    )
    # Drop `tag:ambiguous` call edges (AST same-name fan-out, no float
    # resolver_confidence; graph.graph_storage.is_ambiguous_call_edge) from
    # ego-graph and multi-hop traversal. Unlike min_traversal_confidence this
    # touches nothing else: tag:exact (0.7), phantom-callee edges (0.5) and
    # every resolver-validated edge survive. Offline replay 2026-09-02
    # (evaluation/AMBIGUOUS_EDGE_REPLAY_20260902.md) passed the >=2 net-rescue
    # bar on both 63q and 133q; ships default-off pending the live A/B and is
    # benchmark_locked (see its spec() row).
    drop_ambiguous_traversal_edges: bool = field(
        default=False,
        metadata=spec(
            flat_alias="drop_ambiguous_traversal_edges",
            reader="graph/traversal_policy.py",
            benchmark_locked=(
                "AMBIGUOUS_EDGE_AB_20260902: live 63q/133q A/B gated on recall@10/"
                "recall@20 paired bootstrap; retrieval-quality knob, human decision"
            ),
        ),
    )
    # Fix #2 (partial mitigation): default for find_connections' `hide_ambiguous`
    # arg when the caller omits it. When true, callees/callers tagged
    # confidence == "ambiguous" are dropped from the returned list (but not
    # from the pre-filter callee_confidence/caller_confidence counts).
    # `recovered`-tagged symbol-retry edges are NOT covered by this filter and
    # can still be false — see docs/adr (Fix #2 partial-mitigation note).
    # Promoted True 2026-08-16 (evaluation/CONFIDENCE_EGO_AB_20260816.md):
    # run_caller_recall gate passed both directions — recall byte-identical
    # (callers 11/13, callees 5/7 edges found in both arms), precision up
    # (callers 0.4051->0.4082, callees 0.2648->0.4014). Explicit `hide_ambiguous:
    # false` in a call still overrides this default.
    hide_ambiguous_edges_default: bool = field(
        default=True,
        metadata=spec(
            flat_alias="hide_ambiguous_edges_default",
            reader="mcp_server/tools/search_handlers.py",
        ),
    )


@dataclass
class ObservabilityConfig:
    """OTel tracing configuration (traces-only v1; metrics deferred to v2)."""

    enabled: bool = field(
        default=False,
        metadata=spec(
            flat_alias="otel_enabled",
            env="CLAUDE_OTEL_ENABLED",
            reader="utils/observability.py",
        ),
    )
    service_name: str = field(
        default="claude-context-local",
        metadata=spec(
            flat_alias="otel_service_name",
            reader="utils/observability.py",
        ),
    )
    exporter: str = field(
        default="otlp",
        metadata=spec(
            choices=("otlp", "console", "none"),
            flat_alias="otel_exporter",
            env="CLAUDE_OTEL_EXPORTER",
            reader="utils/observability.py",
        ),
    )  # otlp | console(->stderr) | none
    otlp_endpoint: str = field(
        default="http://localhost:4318",
        metadata=spec(
            flat_alias="otel_endpoint",
            env="CLAUDE_OTEL_ENDPOINT",
            reader="utils/observability.py",
        ),
    )
    sample_ratio: float = field(
        default=1.0,
        metadata=spec(
            flat_alias="otel_sample_ratio",
            env="CLAUDE_OTEL_SAMPLE",
            reader="utils/observability.py",
        ),
    )
    capture_query_text: bool = field(
        default=False,
        metadata=spec(
            flat_alias="otel_capture_query_text",
            env="CLAUDE_OTEL_CAPTURE_QUERY",
            reader="search/hybrid_searcher.py",
        ),
    )  # off by default (query text can be sensitive)


@dataclass
class QueryExpansionConfig:
    """Curated-vocabulary query expansion settings (6 fields).

    When enabled, queries whose lowercased text contains a concept trigger
    from ``config/query_expansion_variants.yaml`` gain extra discounted
    fusion legs built from that concept's code-domain terms (see
    ``search/query_expansion.py``). Bridges zero-identifier English
    paraphrases ("survive a restart") to the identifiers code actually
    uses ("save", "persist", "disk"). Unmatched or disabled queries take
    exactly the unexpanded two-leg fusion path.
    """

    enabled: bool = field(
        default=False,
        metadata=spec(
            flat_alias="query_expansion_enabled",
            reader="search/search_executor.py",
            benchmark_locked="ADR-0012 re-eval closed 2026-08-02, stays disabled",
        ),
    )  # Opt-in pending A/B (flip on pass, BM25-only)
    variants_path: str = field(
        default="",  # Empty = package default config/query_expansion_variants.yaml
        metadata=spec(
            flat_alias="query_expansion_variants_path",
            reader="search/search_executor.py",
        ),
    )
    max_variants: int = field(
        default=2,
        metadata=spec(
            flat_alias="query_expansion_max_variants",
            reader="search/search_executor.py",
        ),
    )  # Max matched concepts per query (deterministic order)
    variant_weight_discount: float = field(
        default=0.5,
        metadata=spec(
            flat_alias="query_expansion_weight_discount",
            reader="search/search_executor.py",
        ),
    )  # Variant-leg weight = base leg weight * this
    apply_to_bm25: bool = field(
        default=True,
        metadata=spec(
            flat_alias="query_expansion_apply_to_bm25",
            reader="search/search_executor.py",
        ),
    )  # Add expanded-query BM25 leg(s)
    apply_to_dense: bool = field(
        default=False,
        metadata=spec(
            flat_alias="query_expansion_apply_to_dense",
            reader="search/search_executor.py",
        ),
    )  # Add expanded-query dense leg(s) — needs its own A/B


@dataclass
class CallGraphConfig:
    """Call-graph resolver pipeline settings (17 fields).

    Controls which static-analysis backends run at full-index time to inject
    cross-module ``calls`` edges into the code graph.

    ``resolvers`` below governs Stages 1-2 only. Names map to concrete classes
    in the ``chunking/relationships/`` package; only resolvers that are also
    *available* (i.e. their optional dependency is installed) are executed::

        "pyan"   → PyanResolver   (pyan3>=2.8.0, optional extra [callgraph])
        "libcst" → LibCSTResolver (libcst>=1.8.6, optional extra [callgraph])

    Stage 3 (LSP/basedpyright) is governed **solely** by ``lsp_enabled``
    below — it is not a ``resolvers`` entry, and ``resolvers: []`` does not
    disable it. Any name in ``resolvers`` other than ``"pyan"``/``"libcst"``
    is silently ignored (``search/call_edge_injection.py``).

    The ``"ast"`` entry is a documentation placeholder — in-house AST edges are
    produced during chunking and are already in the graph before the injection
    seam runs.
    """

    resolvers: list[str] | None = field(
        default=None,
        metadata=spec(
            reader="search/call_edge_injection.py",
            benchmark_locked=(
                "[precision] RESOLVER_TIER_CALIBRATION_20260902 §11/§12: "
                "execution-witnessed per-tier scoring; B4 decided pyan stays "
                "(post-gate prec_lb_cov 0.2510->0.6032, recall_marginal flat) -- "
                "dropping a resolver is a human decision"
            ),
        ),
    )
    """Resolver names to attempt in the injection pipeline.

    Default: ``["pyan", "libcst"]`` (both in the ``[callgraph]`` extra).
    Set to ``["pyan"]`` to disable LibCST (Stage 2), ``[]`` to skip both.
    Does **not** affect the LSP resolver (Stage 3) — see ``lsp_enabled``.
    """

    lsp_enabled: bool = field(
        default=True,
        metadata=spec(
            reader="search/call_edge_injection.py",
            benchmark_locked=(
                "[retrieval-neutral] CANON_20260914B_LSP_REBASELINE.md: clean "
                "same-corpus leg A/B gate PASSED on all three views "
                "(|dMRR|<=0.02, drecall@20>=-0.02 or CI-indistinguishable from "
                "it) -- 113 new call edges + 1847 confidence upgrades, no "
                "measurable ranking harm; turning this off is a human decision"
            ),
        ),
    )
    """Enable the basedpyright LSP resolver (Stage 3).

    Requested by default; no-ops unless the ``[lsp]`` extra is installed:
    ``pip install -e ".[lsp]"``. Adds basedpyright as the highest-accuracy
    resolver (confidence 0.98) but is the slowest and requires a
    full-type-check pass.
    """

    lsp_timeout_seconds: float = field(
        default=30.0,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """Per-request timeout for LSP JSON-RPC calls (seconds).

    Increase for large codebases where basedpyright type-checking takes longer.
    """

    lsp_total_timeout_seconds: float = field(
        default=180.0,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """**Floor** for the aggregate wall-clock budget of the *entire* LSP pass
    (seconds) — the pass never gets *less* time than this, regardless of
    project size.

    Unlike ``lsp_timeout_seconds`` (per JSON-RPC request), this bounds the
    whole ``resolve()`` call across all files. If exceeded, the basedpyright
    subprocess is force-killed and edges collected so far are returned —
    partial LSP results are safe because LSP only *upgrades confidence* on
    edges the pyan/libcst resolvers already produced.

    The effective budget scales above this floor with project size — see
    ``lsp_seconds_per_chunk`` and ``lsp_total_timeout_cap_seconds``.
    """

    lsp_seconds_per_chunk: float = field(
        default=0.012,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """Marginal LSP budget added per indexed chunk (seconds/chunk).

    ``LSPResolver.resolve()`` derives the effective aggregate budget as
    ``startup + lsp_seconds_per_chunk * n_probes`` (one ``prepareCallHierarchy``
    probe per chunk), then clamps it to
    ``[lsp_total_timeout_seconds, lsp_total_timeout_cap_seconds]``. The
    default is calibrated ~1.5x above the worst measured rate (0.0079 s/chunk
    on a deep third-party type graph) so a static under-count doesn't
    silently truncate the pass. Over-budgeting is free — the pass exits as
    soon as it finishes, so this only matters when it is too low.
    """

    lsp_total_timeout_cap_seconds: float = field(
        default=1800.0,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """Upper bound on the derived LSP aggregate budget (seconds), regardless
    of how many chunks ``lsp_seconds_per_chunk`` would otherwise imply.

    Caps how long a pathologically large project can occupy the LSP stage.
    Partial results below the cap are safe for the same reason a mid-pass
    timeout is safe — see ``lsp_total_timeout_seconds``.
    """

    pyan_total_timeout_seconds: float = field(
        default=600.0,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """**Floor** for the aggregate wall-clock budget of the *entire* pyan
    pass (seconds) — the pass never gets *less* time than this, regardless
    of project size.

    Mirrors ``lsp_total_timeout_seconds``. If exceeded, ``PyanResolver``
    abandons the tier entirely and returns ``[]`` — unlike LSP, a partial
    pyan pass is not safe to keep: without a completed ``postprocess()``,
    ``uses_edges`` still holds unresolved imports and wildcard placeholders.
    libcst/lsp edges are unaffected.

    The effective budget scales above this floor with project size — see
    ``pyan_seconds_per_file`` and ``pyan_total_timeout_cap_seconds``.
    """

    pyan_seconds_per_file: float = field(
        default=2.5,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """Marginal pyan budget added per analysed file (seconds/file).

    ``PyanResolver.resolve()`` derives the effective aggregate budget as
    ``max(pyan_total_timeout_seconds, pyan_seconds_per_file * len(py_files))``,
    then clamps it to ``pyan_total_timeout_cap_seconds``. Mirrors
    ``lsp_seconds_per_chunk``.
    """

    pyan_total_timeout_cap_seconds: float = field(
        default=3600.0,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """Upper bound on the derived pyan aggregate budget (seconds), regardless
    of how many files ``pyan_seconds_per_file`` would otherwise imply.

    Caps how long a pathologically large project can occupy the pyan stage.
    Mirrors ``lsp_total_timeout_cap_seconds``.
    """

    use_pyproject_toml: bool = field(
        default=False,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """Derive LibCST FQNs from the nearest ``pyproject.toml`` package root.

    Enable for *src-layout* projects (``src/mypkg/mod.py``) where the project
    root is *not* the Python package root.  With the default ``False``, LibCST
    computes FQNs relative to the repo root (``src.mypkg.mod``), which will
    fail to match graph chunk IDs.  Setting this to ``True`` makes LibCST look
    for the nearest ``pyproject.toml`` and strips the ``src/`` prefix so FQNs
    resolve correctly (``mypkg.mod``).

    Has no effect when ``"libcst"`` is not in ``resolvers``.
    """

    min_confidence: float = field(
        default=0.65,
        metadata=spec(reader="search/call_edge_injection.py"),
    )
    """Minimum resolver confidence required to inject an edge (inclusive floor).

    Edges from ``run_resolvers()`` whose ``confidence`` is strictly below this
    threshold are discarded before injection.  The default ``0.65`` drops
    wildcard-fan-out pyan edges (0.6) while keeping whole-project pyan (0.75)
    and higher-confidence resolvers.

    Reference confidence tiers:
    - ``0.5`` / ``0.7`` — in-house AST (single-file, already in graph)
    - ``0.6``           — pyan expand_unknowns wildcard fan-out
    - ``0.75``          — pyan whole-project name resolution
    - ``0.90``          — LibCST FQN cross-module resolution
    - ``0.98``          — LSP / basedpyright type-level resolution

    Example: set ``0.75`` to drop wildcard-fan-out pyan edges; set ``0.90``
    to keep only LibCST and LSP edges.
    """

    inject_on_incremental: bool = field(
        default=False,
        metadata=spec(
            reader="search/index_write_stage.py",
            benchmark_locked=(
                "[latency] ADR-0044 + INJECT_ON_INCREMENTAL_COST_20260903: "
                "measured on this repo's 233-file substrate at +36-38s per "
                "incremental pass (~10-19x baseline), flat in K -- the "
                "reopening condition (a changed-file-scoped injection "
                "variant landing) is unmet, default stays False"
            ),
        ),
    )
    """Run the resolver-pipeline call-edge injection on incremental passes too.

    Default ``False``: gated in ``IndexWriteStage.inject_call_edges_if_enabled``,
    so only a full-index pass injects (via ``IndexWriteStage.run``). Incremental passes
    prune graph nodes for changed/removed files (``remove_file_nodes``) and
    re-add them via ``add_embeddings``; ``IndexWriteStage.resolve_call_edges``
    then restores the edges the graph builder resolves itself (ADR-0096). A
    pyan/LibCST/LSP edge survives only when its caller's file is unchanged and
    its callee at most moved within its file; the others are not regenerated
    short of a full reindex. Setting this to ``True`` closes that gap by re-running
    injection at the end of every incremental pass (scoped to the full
    indexed set, not just the changed files — see
    ``chunking/relationships/call_edge_resolver.py``'s ``prepare_scoped_files``).

    Measured on this repo (`evaluation/INJECT_ON_INCREMENTAL_COST_20260903.md`):
    +36-38s per incremental pass (~10-19x the opt-out baseline), flat in K
    because the resolver pass rescans the whole indexed ``.py`` set regardless
    of how many files actually changed — the RW-lock hold time (ADR-0008) is
    that same delta, since the pass runs under the reindex-vs-search lock.
    ADR-0044's reopening condition (a changed-file-scoped injection variant
    landing, whose cost scales with change size rather than project size) is
    unmet, so this stays ``False``. See ``benchmark_locked`` above.
    """

    ambiguous_fanout_cap: int = field(
        default=3,
        metadata=spec(
            range=(1.0, 50.0),
            reader="search/graph_integration.py",
            benchmark_locked=(
                "[graph] ADR-0060 §probe: cap=3 holds voro-engine ambiguous-edge "
                "growth to +36,318 (+90% links) vs +77,172 (+190%) uncapped; "
                "CANON_GATE_FANOUT_CAP_20260903 confirms Python retrieval "
                "unaffected (63q 0.8348 / 133q 0.6375, both flat). ADR-0070 "
                "§Rust reuse: openheizenberg 190-row hand-labeled sample "
                "confirms the cap is load-bearing for Rust's own worst "
                "fan-out names (new/default/cook/spec) without a dedicated "
                "probe; stratum C (capped ambiguous set) measures 0.375 "
                "precision -- expected, since that population is hidden by "
                "default via hide_ambiguous_edges_default, not a regression "
                "in the cap itself (RUST_CALLGRAPH_PRECISION_SAMPLE_20260908)"
            ),
        ),
    )
    """Maximum candidate edges written for one ambiguous C-family or Rust
    call site.

    Applies to the same-pass tree-sitter build in
    ``GraphIntegration._get_ambiguous_candidates`` -- a different stage than
    the cross-module resolver pipeline the fields above tune (``min_confidence``
    et al.). Gated to C-family languages (``"c"``, ``"cpp"``) and Rust
    (``"rust"``) only; Python call sites are never capped regardless of this
    value, so Python stays byte-identical.

    C/C++ symbol names collide far more than Python's -- vendored headers,
    STL member names, and decl/def pairs all land in the same
    ``name_to_chunk_ids`` bucket (the separator-agnostic indexing above).
    Left uncapped, one ambiguous call site writes one edge per candidate: on
    voro-engine this produced 77,172 new edges (+190% graph links) from 1,850
    call sites with fan-out >=10. The default ``3`` was the Phase-0 probe's
    measured sweet spot -- 36,318 edges (+90% links) while keeping every
    candidate for names with <=3 collisions.

    Rust's own worst fan-out names (`new`, `default`, `cook`, `spec` --
    trait-object-shaped `Arc<dyn NodeType>` constructors, up to 39 owners for
    `new`) reuse this same measured cap rather than a dedicated Rust probe.
    Confirmed, not revised, by the ``openheizenberg`` Phase-4 hand-labeled
    precision sample (ADR-0070): the cap is load-bearing for these names,
    and the default-visible A+B gate passes independent of the capped
    ambiguous stratum's own 0.375 precision -- that stratum is hidden by
    default (``hide_ambiguous_edges_default``) regardless of this cap's
    value, see ADR-0070 for the failure-mode breakdown.
    """

    rust_use_paths: bool = field(
        default=True,
        metadata=spec(reader="search/graph_integration.py"),
    )
    """Resolve Rust call paths through ``use`` imports and the module tree.

    When on, ``GraphIntegration._two_pass_build`` reads each Rust caller's
    Cargo workspace from disk (``search.rust_module_index.RustModuleIndex``)
    and, for plain and path calls (not ``x.m()`` receiver calls), narrows the
    candidates to the module the path names, or writes no resolved edge when
    the path leads to ``std``/``core``/``alloc`` or a declared outside
    dependency. Paths it cannot decide keep today's resolution. Rust only:
    other languages stay byte-identical. On since the ADR-0091 hand-label gate
    passed (40/40 rows on hyprzero, +10.3 s graph build); set False to get the
    ADR-0070 name-only tier back.
    """
    rust_scip: bool = field(
        default=False,
        metadata=spec(reader="search/graph_integration.py"),
    )
    """Resolve Rust calls from a rust-analyzer SCIP reference table (opt-in).

    Needs ``<storage>/scip/refs.sqlite`` from ``tools/scip_index.py`` (launcher
    menu: Make SCIP Index); without it the build logs one line and goes on
    without this tier. When on, ``GraphIntegration._two_pass_build`` decides
    every Rust call, receiver calls ``x.m()`` included, whose caller file and
    definition file still match the hashes the producer recorded: a project
    function gets one exact edge (``resolver_source="scip"``), a function outside
    the indexed sources gets no resolved edge. Calls it cannot decide go to
    ``rust_use_paths`` and then the name-only tier. Rust only (ADR-0092).
    """
    rust_analyzer_path: str = field(
        default="",
        metadata=spec(reader="tools/scip_index.py"),
    )
    """The rust-analyzer executable ``tools/scip_index.py`` runs (launcher menu 8/9).

    Empty: the first ``rust-analyzer`` on PATH, then ``~/.cargo/bin`` (the
    rustup build). Set it to use another build, such as a weekly GitHub release:
    on hyprzero the 2026-12-07 release made the table in 436 s against rustup
    1.100.0's 1,018 s (``evaluation/SCIP_SPEED_AB_20261213.md``). The
    ``--rust-analyzer`` flag wins over this setting.
    """
    rust_analyzer_num_threads: int = field(
        default=0,
        metadata=spec(reader="tools/scip_index.py"),
    )
    """Cache-priming workers for ``rust-analyzer scip`` (``--num-threads``).

    0: rust-analyzer's own default (physical cores). On hyprzero, 28 (all logical
    CPUs) cut the weekly build's run from 436 s to 221 s. The ``--num-threads``
    flag wins over this setting.
    """

    def __post_init__(self) -> None:
        if self.resolvers is None:
            self.resolvers = ["pyan", "libcst"]


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> None:
    """Merge *override* into *base* in-place.

    One level of nesting is sufficient for SearchConfig (sub-config dicts are flat).
    Sub-config dicts are merged field-by-field so an override touching only a subset
    of fields does not wipe out the rest.
    """
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            base[key].update(value)
        else:
            base[key] = value


def _dotted_keys(nested: dict[str, Any], _prefix: str = "") -> list[str]:
    """Flatten a nested dict to sorted dotted leaf-key paths.

    ``{"performance": {"max_chunking_workers": 12}}`` →
    ``["performance.max_chunking_workers"]``.  Used for override provenance.
    """
    keys: list[str] = []
    for key, value in nested.items():
        path = f"{_prefix}{key}"
        if isinstance(value, dict) and value:
            keys.extend(_dotted_keys(value, f"{path}."))
        else:
            keys.append(path)
    return sorted(keys)


def validate_field_value(spec_cls: type, field_name: str, value: Any) -> str | None:
    """Return an error message if *value* violates *spec_cls*'s field metadata, else None.

    Reads ``{"range": (lo, hi)}`` (inclusive numeric bounds) or ``{"choices": (...)}``
    (allowed string values) from :func:`dataclasses.fields` metadata.  Fields with no
    matching metadata key are accepted unconditionally.

    *spec_cls* is the **real** dataclass type (e.g. ``ChunkingConfig``) — never pass
    ``type(mock_instance)`` or the function will not find the spec.
    """
    for f in dataclasses.fields(spec_cls):
        if f.name != field_name:
            continue
        spec = f.metadata
        if "range" in spec:
            lo, hi = spec["range"]
            if not (lo <= value <= hi):
                return f"Invalid {field_name}: {value}. Must be between {lo} and {hi}"
        if "choices" in spec and value not in spec["choices"]:
            return (
                f"Invalid {field_name}: {value}. Must be one of {list(spec['choices'])}"
            )
        return None  # found the field — spec passes (or no relevant key)
    return None  # unknown field — no spec to enforce


def _derive_flat_key_aliases(
    subconfig_types: dict[str, type],
) -> dict[str, tuple[str, str]]:
    """Derive the legacy-flat-key alias map from each field's ``spec(flat_alias=...)``.

    Single declaration site per ADR-0022: a field states its own alias (or
    leaves it unset), rather than restating that decision in a second
    hand-maintained table.
    """
    aliases: dict[str, tuple[str, str]] = {}
    for section_name, section_cls in subconfig_types.items():
        for f in dataclasses.fields(section_cls):
            alias = f.metadata.get("flat_alias")
            if alias is not None:
                aliases[alias] = (section_name, f.name)
    return aliases


def _derive_env_mapping(
    subconfig_types: dict[str, type],
    bool_converter: Callable[[str], bool],
) -> dict[str, tuple[str, Callable[[str], Any]]]:
    """Derive the ``CLAUDE_*`` env-var mapping from each field's ``spec(env=...)``.

    The converter is inferred from the field's declared type — ``bool`` uses
    the tolerant *bool_converter* (``bool("false")`` is truthy, so the raw
    type is never usable directly); ``str``/``int``/``float`` use the type
    itself. Every env-settable field is also flat-aliased (asserted by
    ``test_search_config.py``), so ``flat_alias`` doubles as the dict key the
    validation path looks up in ``_FLAT_KEY_ALIASES``. See ADR-0022.
    """
    type_converters: dict[type, Callable[[str], Any]] = {
        str: str,
        int: int,
        float: float,
        bool: bool_converter,
    }
    mapping: dict[str, tuple[str, Callable[[str], Any]]] = {}
    for section_cls in subconfig_types.values():
        for f in dataclasses.fields(section_cls):
            env_var = f.metadata.get("env")
            if env_var is None:
                continue
            mapping[env_var] = (
                f.metadata["flat_alias"],
                type_converters[cast(type, f.type)],
            )
    return mapping


def _derive_mcp_field_names(section_cls: type, *mcp_tags: str) -> tuple[str, ...]:
    """Field names (declaration order) whose ``spec(mcp=...)`` is one of *mcp_tags*.

    Derives the MCP config handlers' per-tool field maps (e.g. ``configure_chunking``'s
    settable fields, ``configure_reranker``'s settable + read-only echo fields) from the
    same spec table instead of a hand-maintained tuple. See ADR-0022.
    """
    return tuple(
        f.name
        for f in dataclasses.fields(section_cls)
        if f.metadata.get("mcp") in mcp_tags
    )


def _derive_construction_baked_fields(
    subconfig_types: dict[str, type],
) -> frozenset[tuple[str, str]]:
    """Derive the set of (section_name, field_name) pairs baked into a
    collaborator at construction time from each field's ``spec(construction_baked=True)``.

    Single declaration site per ADR-0022: a field states its own liveness
    (read fresh every call vs. baked into e.g. a cached ``HybridSearcher``/
    reranker at construction), rather than restating that domain knowledge in
    a hand-written six-argument None-check (the original
    ``_maybe_reset_for_construction_overrides`` in
    ``scripts/benchmark/run_sscg_benchmark.py``). Used by
    ``evaluation/arm_overrides.py``'s ``requires_rebuild`` to decide whether
    an A/B arm's override needs a fresh searcher instead of a live mutation.
    """
    baked: set[tuple[str, str]] = set()
    for section_name, section_cls in subconfig_types.items():
        for f in dataclasses.fields(section_cls):
            if f.metadata.get("construction_baked"):
                baked.add((section_name, f.name))
    return frozenset(baked)


def _derive_benchmark_locks(subconfig_types: dict[str, type]) -> dict[str, str]:
    """Derive ``{"section.field": citation}`` for every field declared with
    ``spec(benchmark_locked=...)``.

    Despite the name, ``benchmark_locked`` is an auto-tune interdiction with a
    written reason, not strictly "this exact value was benchmark-optimal" --
    two existing rows cite a pending A/B and a human retrieval-quality
    decision rather than a completed measurement (see
    ``graph_enhanced.centrality_exclude_phantoms`` /
    ``graph_enhanced.drop_ambiguous_traversal_edges``). The common thread is
    ``index_probe.py``'s own rule: a probe has no golden set on arbitrary
    projects, so these stay human decisions. Citations increasingly open with
    a bracketed genre tag (``[retrieval]``/``[latency]``/``[graph]``/
    ``[precision]``/``[pending]``/``[decision]``) so the panel stays
    self-documenting without a second metadata key.

    Single declaration site per ADR-0022: a locked field carries its own "do
    not re-tune" citation on its ``spec()`` row instead of being restated in
    a hand-typed frozenset and a parallel citations dict in
    ``search/index_probe.py``. ``index_probe.FORBIDDEN_AUTO_TUNE_KEYS`` and
    ``index_probe.BENCHMARK_LOCK_CITATIONS`` are views over this table (plus
    the one non-benchmark routing lock, ``embedding.model_name``).
    """
    locks: dict[str, str] = {}
    for section_name, section_cls in subconfig_types.items():
        for f in dataclasses.fields(section_cls):
            citation = f.metadata.get("benchmark_locked")
            if citation is not None:
                locks[f"{section_name}.{f.name}"] = citation
    return locks


class SearchConfig:
    """Root configuration with nested sub-configs.

    Split into focused sub-configs for organization; see ``_SUBCONFIG_FIELDS``
    below for the current, single-source-of-truth list of section names (this
    docstring used to hand-duplicate that list and had drifted to 8 of 14
    sections before being replaced by this pointer -- see ADR-0022).

    Initialization style (nested configs only):
        config = SearchConfig(embedding=EmbeddingConfig(model_name="..."))
    """

    def __init__(
        self,
        embedding: EmbeddingConfig | None = None,
        search_mode: SearchModeConfig | None = None,
        performance: PerformanceConfig | None = None,
        multi_hop: MultiHopConfig | None = None,
        intent: IntentConfig | None = None,
        reranker: RerankerConfig | None = None,
        output: OutputConfig | None = None,
        chunking: ChunkingConfig | None = None,
        ego_graph: EgoGraphConfig | None = None,
        parent_retrieval: ParentRetrievalConfig | None = None,
        graph_enhanced: GraphEnhancedConfig | None = None,
        observability: ObservabilityConfig | None = None,
        call_graph: CallGraphConfig | None = None,
        query_expansion: QueryExpansionConfig | None = None,
    ):
        """Initialize SearchConfig with nested sub-configs.

        Args:
            embedding: EmbeddingConfig instance (optional, defaults to EmbeddingConfig())
            search_mode: SearchModeConfig instance (optional, defaults to SearchModeConfig())
            performance: PerformanceConfig instance (optional, defaults to PerformanceConfig())
            multi_hop: MultiHopConfig instance (optional, defaults to MultiHopConfig())
            intent: IntentConfig instance (optional, defaults to IntentConfig())
            reranker: RerankerConfig instance (optional, defaults to RerankerConfig())
            output: OutputConfig instance (optional, defaults to OutputConfig())
            chunking: ChunkingConfig instance (optional, defaults to ChunkingConfig())
            ego_graph: EgoGraphConfig instance (optional, defaults to EgoGraphConfig())
            parent_retrieval: ParentRetrievalConfig instance (optional, defaults to ParentRetrievalConfig())
            graph_enhanced: GraphEnhancedConfig instance (optional, defaults to GraphEnhancedConfig())
            observability: ObservabilityConfig instance (optional, defaults to ObservabilityConfig())
            call_graph: CallGraphConfig instance (optional, defaults to CallGraphConfig())
            query_expansion: QueryExpansionConfig instance (optional, defaults to QueryExpansionConfig())
        """
        # Initialize nested configs with defaults
        self.embedding = embedding if embedding is not None else EmbeddingConfig()
        self.search_mode = (
            search_mode if search_mode is not None else SearchModeConfig()
        )
        self.performance = (
            performance if performance is not None else PerformanceConfig()
        )
        self.multi_hop = multi_hop if multi_hop is not None else MultiHopConfig()
        self.intent = intent if intent is not None else IntentConfig()
        self.reranker = reranker if reranker is not None else RerankerConfig()
        self.output = output if output is not None else OutputConfig()
        self.chunking = chunking if chunking is not None else ChunkingConfig()
        self.ego_graph = ego_graph if ego_graph is not None else EgoGraphConfig()
        self.parent_retrieval = (
            parent_retrieval
            if parent_retrieval is not None
            else ParentRetrievalConfig()
        )
        self.graph_enhanced = (
            graph_enhanced if graph_enhanced is not None else GraphEnhancedConfig()
        )
        self.observability = (
            observability if observability is not None else ObservabilityConfig()
        )
        self.call_graph = call_graph if call_graph is not None else CallGraphConfig()
        self.query_expansion = (
            query_expansion if query_expansion is not None else QueryExpansionConfig()
        )

    # ------------------------------------------------------------------
    # Serialization schema — single source of truth
    # Adding a field to a sub-config dataclass is sufficient; no manual
    # update of to_dict / from_dict is required.
    # ------------------------------------------------------------------

    _SUBCONFIG_FIELDS: tuple[str, ...] = (
        "embedding",
        "search_mode",
        "performance",
        "multi_hop",
        "intent",
        "reranker",
        "output",
        "chunking",
        "ego_graph",
        "parent_retrieval",
        "graph_enhanced",
        "observability",
        "call_graph",
        "query_expansion",
    )

    # frozenset for O(1) membership tests in _flat_to_nested / is_nested checks
    _SUBCONFIG_NAMES: frozenset[str] = frozenset(_SUBCONFIG_FIELDS)

    _SUBCONFIG_TYPES: dict[str, type] = {
        "embedding": EmbeddingConfig,
        "search_mode": SearchModeConfig,
        "performance": PerformanceConfig,
        "multi_hop": MultiHopConfig,
        "intent": IntentConfig,
        "reranker": RerankerConfig,
        "output": OutputConfig,
        "chunking": ChunkingConfig,
        "ego_graph": EgoGraphConfig,
        "parent_retrieval": ParentRetrievalConfig,
        "graph_enhanced": GraphEnhancedConfig,
        "observability": ObservabilityConfig,
        "call_graph": CallGraphConfig,
        "query_expansion": QueryExpansionConfig,
    }

    # Maps legacy flat config keys (and env-var flat keys) to
    # (sub_config_name, field_name) in the nested schema.
    # Used by _flat_to_nested() and by SearchConfigManager.load_config()
    # to translate env overrides into the nested structure before merging.
    #
    # Derived from each field's spec(flat_alias=...) — see ADR-0022. The
    # backward-compat shim ("allow_shared_memory" -> performance.allow_ram_fallback)
    # is declared the same way, as PerformanceConfig.allow_ram_fallback's alias.
    _FLAT_KEY_ALIASES: dict[str, tuple[str, str]] = _derive_flat_key_aliases(
        _SUBCONFIG_TYPES
    )

    # (section_name, field_name) pairs baked into a collaborator (cached
    # HybridSearcher / reranker) at construction time rather than read live
    # per search call — mutating one on the config singleton is a no-op until
    # that collaborator is rebuilt. Derived from each field's
    # spec(construction_baked=True) — see ADR-0022 and
    # evaluation/arm_overrides.py's requires_rebuild().
    _CONSTRUCTION_BAKED_FIELDS: frozenset[tuple[str, str]] = (
        _derive_construction_baked_fields(_SUBCONFIG_TYPES)
    )

    # "section.field" -> why it must not be auto-tuned. Derived from each
    # field's spec(benchmark_locked=...) — see ADR-0022. search/index_probe.py
    # builds FORBIDDEN_AUTO_TUNE_KEYS / BENCHMARK_LOCK_CITATIONS from this.
    _BENCHMARK_LOCK_CITATIONS: dict[str, str] = _derive_benchmark_locks(
        _SUBCONFIG_TYPES
    )

    @staticmethod
    def requires_rebuild(flat: dict[str, Any]) -> bool:
        """True if any dotted-key override in *flat* touches a
        ``spec(construction_baked=True)`` field.

        *flat* keys are ``"section.field"`` dotted paths (e.g.
        ``"reranker.top_k_candidates"``), matching
        ``evaluation/arm_overrides.py``'s ``normalize_overrides`` shape. This
        is the public predicate that module's own ``requires_rebuild``
        delegates to (D7) instead of reading ``_CONSTRUCTION_BAKED_FIELDS``
        directly across the layer; ``mcp_server/tools/config_handlers.py``'s
        config handlers use it the same way to skip an unnecessary
        ``reset_searcher()`` when nothing touched actually requires one.

        Malformed keys (no ``"."``, or an unrecognized section) simply never
        match anything in ``_CONSTRUCTION_BAKED_FIELDS`` and are treated as
        not baked — this function does not validate; callers that need a
        hard failure on a bad key (e.g. ``arm_overrides.validate_overrides``)
        do that separately, before calling this.
        """
        touched = {
            cast(tuple[str, str], tuple(key.split(".", 1)))
            for key in flat
            if "." in key
        }
        return bool(touched & SearchConfig._CONSTRUCTION_BAKED_FIELDS)

    def to_dict(self) -> dict[str, Any]:
        """Convert to nested dictionary for JSON serialization.

        Uses dataclasses.asdict so every sub-config field is included automatically.
        Adding a field to a sub-config dataclass requires no change here.
        """
        return {
            name: dataclasses.asdict(getattr(self, name))
            for name in self._SUBCONFIG_FIELDS
        }

    @staticmethod
    def _build_subconfig(cls_type: type, data: dict[str, Any]) -> Any:
        """Instantiate a sub-config dataclass from a dict, using dataclass defaults for
        any missing keys.  Unknown keys are silently dropped (forward-compatible).
        """
        valid = {f.name for f in dataclasses.fields(cls_type)}
        return cls_type(**{k: v for k, v in data.items() if k in valid})

    @classmethod
    def _flat_to_nested(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Translate a flat (legacy / env-var) key dict into the nested sub-config structure.

        Only keys present in _FLAT_KEY_ALIASES are translated; unknown keys are dropped.
        """
        nested: dict[str, dict[str, Any]] = {}
        for flat_key, value in data.items():
            if flat_key in cls._FLAT_KEY_ALIASES:
                sub_name, field_name = cls._FLAT_KEY_ALIASES[flat_key]
                nested.setdefault(sub_name, {})[field_name] = value
        return nested

    @staticmethod
    def _apply_model_registry_dimension(embedding_data: dict[str, Any]) -> None:
        """Sync dimension (and optionally batch_size) from MODEL_REGISTRY in-place.

        Extracted to avoid duplicating the auto-update logic across the two old
        from_dict branches.
        """
        model_name = embedding_data.get("model_name")
        if model_name:
            model_config = get_model_config(model_name)
            if model_config:
                embedding_data["dimension"] = (
                    model_config.get("truncate_dim") or model_config["dimension"]
                )
                if "batch_size" not in embedding_data:
                    embedding_data["batch_size"] = model_config.get(
                        "fallback_batch_size", 128
                    )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SearchConfig":
        """Create from dictionary (supports both flat and nested formats).

        Detects format automatically:
        - Nested: {"embedding": {...}, "search_mode": {...}, ...}
        - Flat (legacy): {"embedding_model_name": "...", "default_search_mode": "...", ...}

        Dataclass defaults are the single source of truth for missing keys — no
        hard-coded fallback values in this method.  Adding a field to any sub-config
        dataclass is sufficient; this method does not need to be updated.

        Args:
            data: Dictionary in either format

        Returns:
            SearchConfig with populated nested sub-configs
        """
        # Detect nested format: any key that is a sub-config section name with a dict
        # value.  Checking all section names (not just "embedding") handles partial
        # nested dicts produced by env-only loads or single-section overrides.
        is_nested = any(
            isinstance(v, dict) and k in cls._SUBCONFIG_NAMES for k, v in data.items()
        )

        if is_nested:
            # Shallow-copy sub-dicts so we never mutate the caller's data
            nested: dict[str, Any] = {
                k: dict(v) if isinstance(v, dict) else v for k, v in data.items()
            }
            # Backward-compat: allow_shared_memory may appear inside the nested
            # performance dict (pre-v0.8.0 configs that were partially upgraded).
            perf = nested.get("performance")
            if (
                isinstance(perf, dict)
                and "allow_shared_memory" in perf
                and "allow_ram_fallback" not in perf
            ):
                perf["allow_ram_fallback"] = perf.pop("allow_shared_memory")
        else:
            # LEGACY: Flat format (pre-v0.8.0) — translate via alias map
            nested = cls._flat_to_nested(data)

        cls._apply_model_registry_dimension(nested.setdefault("embedding", {}))

        return cls(
            **{
                name: cls._build_subconfig(
                    cls._SUBCONFIG_TYPES[name], nested.get(name) or {}
                )
                for name in cls._SUBCONFIG_FIELDS
            }
        )


# Nested file layer from the last successful parse of each config file, keyed
# by resolved path. Reused when that file becomes unreadable mid-session (e.g. a
# USB volume drop), so live settings don't silently revert to defaults. Module
# level so it survives the `_config_manager = None` reset that every
# switch_project / index_directory performs (mcp_server/state.py
# invalidate_config_caches); keyed by path so a manager for one file never
# receives another file's settings.
_last_file_layers: dict[str, dict[str, Any]] = {}


def _layer_key(config_file: str | Path) -> str:
    return str(Path(config_file).resolve())


def _file_mtime(path: Path) -> float | None:
    """Return *path*'s mtime, or None when it is missing or cannot be read.

    Any OSError counts: Path.exists() lets access-denied, I/O and device
    errors through, and a drive drop can raise any of them.
    """
    try:
        return path.stat().st_mtime
    except OSError:
        return None


class SearchConfigManager:
    """Manages search configuration from environment variables and config files."""

    def __init__(self, config_file: str | None = None):
        self.logger = logging.getLogger(__name__)
        self.config_file = config_file or self._get_default_config_path()
        # Resolved once: load_config runs per file and per query, and its
        # cache-hit path must stay a single stat().
        self._kept_key = _layer_key(self.config_file)
        self._config = None
        self._config_mtime: float | None = None  # Track file modification time
        # (path, mtime) of the applied per-project overrides file — part of the
        # hot-reload cache key so project switches and hand-edits invalidate.
        self._overrides_key: tuple[str, float] | None = None
        self._active_overrides_meta: dict[str, Any] | None = None
        # Guards the reload body in load_config() (#reindex-log-audit-2026-07-30):
        # a cache-key change (e.g. index_probe rewriting search_overrides.json)
        # can be observed by every ThreadPoolExecutor worker in the same instant,
        # and without a lock each one redundantly re-parses and re-merges the
        # config. RLock because get_active_overrides_meta() re-enters load_config().
        self._lock = threading.RLock()

    def _resolve_overrides_path(
        self, storage_dir: str | Path | None = None
    ) -> Path | None:
        """Path to a project's search_overrides.json, or None.

        *storage_dir* defaults to the active project's. None when there is no
        storage dir, the file does not exist, or
        ``CLAUDE_DISABLE_PROJECT_OVERRIDES`` is truthy (escape hatch checked
        before anything else).
        """
        if self._bool_from_env(os.environ.get("CLAUDE_DISABLE_PROJECT_OVERRIDES", "")):
            return None
        if storage_dir is None:
            storage_dir = get_active_project_storage_dir()
        if not storage_dir:
            return None
        path = Path(storage_dir) / PROJECT_OVERRIDES_FILENAME
        return path if path.exists() else None

    def get_active_overrides_meta(self) -> dict[str, Any] | None:
        """Provenance of the applied per-project overrides, or None if inactive.

        Keys: ``path``, ``probe_version``, ``generated_at``, ``keys`` (sorted
        dotted config keys).  Forces a (cached) load so the answer is current.
        """
        self.load_config()
        return self._active_overrides_meta

    def _get_default_config_path(self) -> str:
        """Get default config file path (delegates to shared config_paths module)."""
        return resolve_config_path()

    def load_config(self) -> SearchConfig:
        """Load configuration from file and environment variables."""
        # Check if file changed since last load.
        # stat() is called on every load_config() invocation to support hot-reload
        # without a file-watcher thread (#61). A single stat() is ~1 µs — cheaper than
        # any alternative that avoids it entirely — so this is intentional, not a
        # performance concern. The cache hit-path (mtime unchanged) returns immediately.
        current_mtime = None
        _config_path = Path(self.config_file)
        # search_config.json is a gitignored, machine-local file (see .gitignore /
        # search_config.json.example). When it hasn't been created yet, fall back to
        # the committed template so shared defaults still apply -- read-only: this
        # branch never affects save_config(), which always writes self.config_file.
        # A real file that was read before and has since vanished is not "not
        # created yet": its kept layer wins over the template (below).
        # One stat() per path, and any OSError means "missing or unreadable": a
        # drive drop can raise access-denied or device errors, not only "not
        # found", and those must reach the kept-layer fallback below.
        _read_path = _config_path
        current_mtime = _file_mtime(_config_path)
        if current_mtime is None and self._kept_key not in _last_file_layers:
            _example_path = _config_path.with_name(_config_path.name + ".example")
            _example_mtime = _file_mtime(_example_path)
            if _example_mtime is not None:
                _read_path = _example_path
                current_mtime = _example_mtime

        # Per-project overrides file (ADR-0014) participates in the cache key:
        # switching projects or hand-editing the file must trigger a reload.
        override_path = self._resolve_overrides_path()
        overrides_key: tuple[str, float] | None = None
        if override_path is not None:
            try:
                overrides_key = (str(override_path), override_path.stat().st_mtime)
            except OSError:
                override_path = None

        # Double-checked locking: cheap outer test avoids the lock on the hot
        # path (#reindex-log-audit-2026-07-30). Only a cache-key change (config
        # file edit, or index_probe rewriting search_overrides.json) reaches the
        # lock below — otherwise every ThreadPoolExecutor worker racing a cache
        # miss (e.g. ParallelChunker calling get_chunking_config() per file)
        # would redundantly re-parse and re-merge the config in lockstep.
        if (
            self._config is not None
            and current_mtime == self._config_mtime
            and overrides_key == self._overrides_key
        ):
            return self._config

        with self._lock:
            # Re-check inside the lock: another thread may have already
            # completed the reload while we were waiting to acquire it.
            if (
                self._config is not None
                and current_mtime == self._config_mtime
                and overrides_key == self._overrides_key
            ):
                return self._config

            # Start with defaults
            config_dict: dict[str, Any] = {}

            # Load from file if it could be stat()-ed above
            if current_mtime is not None:
                try:
                    with open(_read_path) as f:
                        raw = json.load(f)
                    self.logger.info(f"Loaded search config from {_read_path}")
                    config_dict = self._nested_layer(raw)
                    # Keep only what the real file held: the template is not a
                    # file that can vanish, so it is never kept.
                    if _read_path == _config_path:
                        _last_file_layers[self._kept_key] = copy.deepcopy(config_dict)
                except OSError as e:
                    self._reuse_last_file_layer(config_dict, _read_path, e)
                except Exception as e:  # noqa: BLE001 - parse-recovery: malformed config file, fall back to defaults
                    self.logger.warning(f"Failed to load config file {_read_path}: {e}")
            elif self._kept_key in _last_file_layers:
                self._reuse_last_file_layer(
                    config_dict, _read_path, "file missing or unreadable"
                )

            self._config, self._active_overrides_meta = self._merge_layers(
                config_dict, override_path
            )

            # Store mtimes after loading
            self._config_mtime = current_mtime
            self._overrides_key = overrides_key

            self.logger.info(
                f"Search mode: {self._config.search_mode.default_mode}, "
                f"hybrid enabled: {self._config.search_mode.enable_hybrid}"
            )

            return self._config

    @staticmethod
    def _nested_layer(raw: dict[str, Any]) -> dict[str, Any]:
        """A parsed config file in nested form.

        Normalised to nested format so env overrides can be deep-merged without
        mixing flat and nested keys in a single dict.
        """
        file_is_nested = any(
            isinstance(v, dict) and k in SearchConfig._SUBCONFIG_NAMES
            for k, v in raw.items()
        )
        return raw if file_is_nested else SearchConfig._flat_to_nested(raw)

    def _merge_layers(
        self, config_dict: dict[str, Any], override_path: Path | None
    ) -> tuple[SearchConfig, dict[str, Any] | None]:
        """Merge the project overrides and the environment over *config_dict*.

        Returns the config and the provenance of the applied overrides (None
        when none applied). *config_dict* is the global file layer and is
        changed in place.
        """
        # Per-project overrides (ADR-0014): deep-merged over the global file so
        # probe results apply only to the active project.  Env vars are merged
        # last (below) and therefore still win — the human-in-the-loop escape.
        # The enable flag is read from the GLOBAL layer only, so an overrides
        # file can never re-enable itself.
        overrides_meta: dict[str, Any] | None = None
        if override_path is not None and config_dict.get("performance", {}).get(
            "enable_project_overrides", True
        ):
            try:
                with open(override_path) as f:
                    raw_overrides = json.load(f)
                overrides = raw_overrides.get("overrides") or {}
                if not isinstance(overrides, dict):
                    raise TypeError("'overrides' must be a JSON object")
                _deep_merge(config_dict, overrides)
                overrides_meta = {
                    "path": str(override_path),
                    "probe_version": raw_overrides.get("probe_version"),
                    "generated_at": raw_overrides.get("generated_at"),
                    "keys": _dotted_keys(overrides),
                }
                self.logger.info(
                    f"Applied project overrides from {override_path}: "
                    f"{', '.join(overrides_meta['keys']) or '(none)'}"
                )
            except Exception as e:  # noqa: BLE001 - parse-recovery: malformed overrides file, skip the layer
                self.logger.warning(
                    f"Failed to load project overrides {override_path}: {e}"
                )

        # Translate env-var flat keys to nested and deep-merge so they apply over
        # a nested config file (previously the update() call was a no-op for nested
        # files because the flat env keys were never read by the nested branch).
        env_overrides = self._load_from_environment()
        env_nested = SearchConfig._flat_to_nested(env_overrides)
        _deep_merge(config_dict, env_nested)

        return SearchConfig.from_dict(config_dict), overrides_meta

    def load_for_storage(self, storage_dir: str | Path) -> SearchConfig:
        """The config the server would load for the project stored in *storage_dir*.

        Reads the files fresh and caches nothing, and leaves the active project
        and this manager's cache alone: for tools that look at several projects
        (the launcher's project lists). A missing base file falls back to the
        template, and an unreadable one to defaults, as in :meth:`load_config`.
        """
        path = Path(self.config_file)
        if not path.exists():
            path = path.with_name(path.name + ".example")
        config_dict: dict[str, Any] = {}
        try:
            with open(path) as f:
                config_dict = self._nested_layer(json.load(f))
        except OSError:
            pass
        except Exception as e:  # noqa: BLE001 - parse-recovery: malformed config file, fall back to defaults
            self.logger.warning(f"Failed to load config file {path}: {e}")
        config, _ = self._merge_layers(
            config_dict, self._resolve_overrides_path(storage_dir)
        )
        return config

    def _reuse_last_file_layer(
        self, config_dict: dict[str, Any], path: Path, reason: object
    ) -> None:
        """Fill ``config_dict`` from the last good parse when the file is unreadable.

        Without a previous parse (first load) nothing is filled, so the caller
        falls back to defaults exactly as before.
        """
        last_layer = _last_file_layers.get(self._kept_key)
        if last_layer is None:
            self.logger.warning(f"Failed to load config file {path}: {reason}")
            return
        config_dict.update(copy.deepcopy(last_layer))
        self.logger.warning(
            f"Config file {path} is unreadable ({reason}); keeping the last-loaded "
            "settings. Restore the file or restart the server."
        )

    def _load_from_environment(self) -> dict[str, Any]:
        """Load configuration from environment variables."""
        # Derived from each field's spec(env=...) — see ADR-0022.
        env_mapping = _derive_env_mapping(
            SearchConfig._SUBCONFIG_TYPES, self._bool_from_env
        )

        config_dict: dict[str, Any] = {}
        for env_var, (config_key, converter) in env_mapping.items():
            env_value = os.environ.get(env_var)
            if env_value is not None:
                try:
                    converted = converter(env_value)
                except ValueError as e:
                    self.logger.warning(
                        f"Invalid value for {env_var}: {env_value} ({e})"
                    )
                    continue

                # Validate against the same field metadata the MCP config handlers
                # use (validate_field_value), so an env override can't smuggle in a
                # value the file-based path would never persist. Warn-and-skip,
                # matching the ValueError handling above.
                alias = SearchConfig._FLAT_KEY_ALIASES.get(config_key)
                if alias is not None:
                    section, field_name = alias
                    spec_cls = SearchConfig._SUBCONFIG_TYPES[section]
                    err = validate_field_value(spec_cls, field_name, converted)
                    if err:
                        self.logger.warning(f"Invalid value for {env_var}: {err}")
                        continue

                config_dict[config_key] = converted
                self.logger.debug(
                    f"Set {config_key} = {config_dict[config_key]} from {env_var}"
                )

        # Auto-detect: if standard OTEL_* vars are present without CLAUDE_OTEL_ENABLED,
        # treat as opted-in with OTLP (network exporter — never touches stdio).
        if (
            "CLAUDE_OTEL_ENABLED" not in os.environ
            and "otel_enabled" not in config_dict
            and any(k.startswith("OTEL_") for k in os.environ)
        ):
            config_dict["otel_enabled"] = True
            if "otel_exporter" not in config_dict:
                config_dict["otel_exporter"] = "otlp"
            self.logger.info(
                "[OTEL] Auto-detected OTEL_* env vars — enabling OTLP tracing"
            )

        return config_dict

    def _bool_from_env(self, value: str) -> bool:
        """Convert environment variable string to boolean."""
        return value.lower() in ("true", "1", "yes", "on", "enabled")

    def _read_global_config_dict(self) -> dict[str, Any]:
        """Read ``self.config_file`` as a nested dict, ignoring project overrides
        and env vars — i.e. exactly the "global layer" ``load_config`` starts from
        before ``_deep_merge``-ing the overrides file in. Returns ``{}`` if the
        file does not exist or fails to parse (same fallback ``load_config`` uses).
        """
        config_path = Path(self.config_file)
        if not config_path.exists():
            return {}
        try:
            with open(config_path) as f:
                raw = json.load(f)
        except Exception:  # noqa: BLE001 - parse-recovery, mirrors load_config
            return {}
        file_is_nested = any(
            isinstance(v, dict) and k in SearchConfig._SUBCONFIG_NAMES
            for k, v in raw.items()
        )
        return raw if file_is_nested else SearchConfig._flat_to_nested(raw)

    def _prune_active_overrides(self, config_dict: dict[str, Any]) -> None:
        """Strip the active project's overridden fields from *config_dict* in-place.

        ``load_config`` deep-merges the active project's ``search_overrides.json``
        (ADR-0014) into the returned config, so ``config`` — and therefore
        ``config_dict`` — can carry values that only apply to that project.
        Without this guard, every ``load_config()`` -> mutate -> ``save_config()``
        handler (e.g. ``handle_configure_search_mode``) would silently promote
        those project-scoped values into the global config file. Each overridden
        field is restored to whatever the global file currently has on disk for
        it, or omitted entirely if the global file never set it.
        """
        meta = self._active_overrides_meta
        if not meta:
            return
        global_dict = self._read_global_config_dict()
        for dotted in meta["keys"]:
            section, _, field = dotted.partition(".")
            if not field:
                continue  # defensive: SearchConfig overrides are always "section.field"
            global_section = global_dict.get(section)
            if isinstance(global_section, dict) and field in global_section:
                config_dict.setdefault(section, {})[field] = global_section[field]
            else:
                config_dict.get(section, {}).pop(field, None)

    def save_config(self, config: SearchConfig) -> None:
        """Save configuration to file with atomic write protection."""
        try:
            # Auto-sync dimension from model registry before saving
            model_config = get_model_config(config.embedding.model_name)
            if model_config:
                # Use truncate_dim if MRL is enabled, otherwise use native dimension
                config.embedding.dimension = (
                    model_config.get("truncate_dim") or model_config["dimension"]
                )

            # Create directory if needed (pathlib handles the current-dir no-op case)
            Path(self.config_file).parent.mkdir(parents=True, exist_ok=True)

            config_dict = config.to_dict()  # Serialize BEFORE opening file
            self._prune_active_overrides(config_dict)
            write_json_atomic(self.config_file, config_dict)
            # The file now holds config_dict: keep it as this file's last good
            # layer, so a vanish after the save restores the saved settings.
            _last_file_layers[self._kept_key] = copy.deepcopy(config_dict)

            self.logger.info(f"Saved search config to {self.config_file}")
            self._config = config  # Update cached config
            # Sync mtime so the next load_config() short-circuits to the cache
            # instead of re-reading and re-parsing the file we just wrote.
            self._config_mtime = Path(self.config_file).stat().st_mtime

        except Exception as e:
            self.logger.error(f"Failed to save config to {self.config_file}: {e}")
            raise  # Re-raise so caller knows save failed

    def get_search_mode_for_query(
        self, query: str, explicit_mode: str | None = None
    ) -> str:
        """Determine best search mode for a query."""
        config = self.load_config()

        # Use explicit mode if provided
        if explicit_mode and explicit_mode != SearchMode.AUTO:
            return explicit_mode

        # Use default mode if not auto
        if config.search_mode.default_mode != SearchMode.AUTO:
            return config.search_mode.default_mode

        # Auto-detect based on query characteristics
        query_lower = query.lower()

        # Text-heavy queries -> BM25
        if any(
            keyword in query_lower for keyword in ["string", "message", "error", "log"]
        ):
            return SearchMode.BM25

        # Code structure queries -> semantic
        if any(
            keyword in query_lower
            for keyword in ["class", "function", "method", "interface"]
        ):
            return SearchMode.SEMANTIC

        # Default to hybrid for balanced approach
        return SearchMode.HYBRID


# Global configuration manager instance
_config_manager: SearchConfigManager | None = None

# Transient override set by temporary_ram_fallback_off() during indexing.
# Lives at module scope so it survives _config_manager = None (which clears
# the singleton but does NOT touch this binding) and is never serialised to
# disk, so it cannot trigger the Merkle reindex-loop that a disk write would.
_indexing_ram_fallback_override: bool | None = None


def set_indexing_ram_fallback_override(value: bool | None) -> None:
    """Set (or clear) the transient RAM-fallback override used during indexing.

    Call with ``False`` to suppress PyTorch VRAM spillover during indexing even
    when ``allow_ram_fallback=True`` in the persisted config.  Call with ``None``
    to restore normal config-driven behaviour.  This flag is module-level and
    survives ``_config_manager = None`` resets that happen on every model switch.
    """
    global _indexing_ram_fallback_override
    _indexing_ram_fallback_override = value


def get_indexing_ram_fallback_override() -> bool | None:
    """Return the current transient RAM-fallback override, or None if not set."""
    return _indexing_ram_fallback_override


# Per-project overrides layer (ADR-0014).
PROJECT_OVERRIDES_FILENAME = "search_overrides.json"

# Storage directory of the currently active project (set by the MCP server on
# switch_project / index_directory).  Module-level for the same
# survive-singleton-reset reason as _indexing_ram_fallback_override: it must
# outlive `_config_manager = None` resets on model switches.
_active_project_storage_dir: str | None = None


def set_active_project_storage_dir(path: str | Path | None) -> None:
    """Point the config layer at the active project's storage directory.

    Enables the per-project ``search_overrides.json`` merge in
    :meth:`SearchConfigManager.load_config`.  Pass ``None`` to detach (no
    project active).  The manager's hot-reload cache key includes the override
    file's path+mtime, so no explicit invalidation is required here — the next
    ``load_config()`` picks up the new project's overrides automatically.
    """
    global _active_project_storage_dir
    _active_project_storage_dir = str(path) if path else None


def get_active_project_storage_dir() -> str | None:
    """Return the active project's storage directory, or None if unset."""
    return _active_project_storage_dir


def get_config_manager(config_file: str | None = None) -> SearchConfigManager:
    """Get or create global configuration manager."""
    global _config_manager
    if _config_manager is None:
        _config_manager = SearchConfigManager(config_file)
    return _config_manager


def get_search_config() -> SearchConfig:
    """Get current search configuration."""
    return get_config_manager().load_config()


def get_chunking_config():
    """Get ChunkingConfig from the current search config, or None if unavailable.

    Safe to call from ``chunking/`` modules — uses a try/except guard so the
    chunker can still function when the search config is not yet initialised.
    """
    try:
        config = get_search_config()
        return config.chunking if config else None
    except AttributeError:
        return None


def is_hybrid_search_enabled() -> bool:
    """Check if hybrid search is enabled."""
    config = get_search_config()
    return config.search_mode.enable_hybrid


def get_default_search_mode() -> str:
    """Get default search mode."""
    config = get_search_config()
    return config.search_mode.default_mode


def get_model_registry() -> dict[str, dict[str, Any]]:
    """Get the model registry with all supported models."""
    return MODEL_REGISTRY


def get_model_config(model_name: str) -> dict[str, Any] | None:
    """Get configuration for a specific model."""
    return MODEL_REGISTRY.get(model_name)


def get_model_slug(model_name: str) -> str:
    """Convert model name to filesystem-safe slug for storage paths.

    Generates unique, readable slugs for model storage directories and snapshots.
    Prevents collisions between models with same dimension (e.g., BGE-M3 and Qwen3-0.6B).

    Args:
        model_name: Full model name (e.g., "BAAI/bge-m3", "Qwen/Qwen3-Embedding-0.6B")

    Returns:
        Lowercase slug suitable for filesystem paths

    Examples:
        >>> get_model_slug("BAAI/bge-m3")
        'bge-m3'
        >>> get_model_slug("Qwen/Qwen3-Embedding-0.6B")
        'qwen3-0.6b'
        >>> get_model_slug("codefuse-ai/F2LLM-v2-0.6B")
        'f2llm-v2-0.6b'
        >>> get_model_slug("google/embeddinggemma-300m")
        'gemma-300m'
    """
    # Remove organization prefix (everything before /)
    if "/" in model_name:
        model_name = model_name.split("/")[-1]

    # Convert to lowercase
    slug = model_name.lower()

    # Remove common model prefixes/suffixes for brevity
    slug = slug.replace("embedding", "").replace("embed", "")
    slug = slug.replace("-base", "").replace("-code", "")

    # Clean up consecutive hyphens and leading/trailing hyphens
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-")

    return slug
