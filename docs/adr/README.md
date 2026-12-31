# Architecture Decision Records

Index of all ADRs for claude-context-local. Each record captures a decision, its context, and
the alternatives considered — including declined options, which are as valuable as accepted ones
for avoiding re-litigating settled questions.

| # | Title | Status | Date |
|---|---|---|---|
| [0001](0001-faiss-as-vector-index-backend.md) | Use FAISS as the vector index backend; do not migrate to turbovec | accepted | 2026-05-15 |
| [0002](0002-pyrefly-over-pyright.md) | Use Pyrefly as the type checker; do not adopt Pyright or Mypy | accepted | 2026-05-15 |
| [0003](0003-decline-llm-hierarchical-summaries.md) | Decline LLM-generated hierarchical summaries from NVIDIA/context-aware-rag | accepted | 2026-05-23 |
| [0004](0004-scoped-tracing-only-observability.md) | Scoped tracing-only OTel observability; rejected full OTel + metrics | accepted | 2026-05-23 |
| [0005](0005-no-di-container-module-singleton-state.md) | Prefer module singletons over DI containers for process-global state | accepted | 2026-05-29 |
| [0006](0006-thread-safety-of-module-singletons.md) | Thread-safety of module singletons via coarse locks | accepted | 2026-06-11 |
| [0007](0007-onnx-token-contract-and-activation-floors.md) | 2048-token ONNX contract and `max()` activation-cost floors | superseded (`72b6881`) | 2026-06-12 |
| [0008](0008-reindex-search-rwlock.md) | Reader-writer lock for auto-reindex vs. in-flight searches | accepted (amended 2026-07-27) | 2026-07-12 |
| [0009](0009-decline-parse-once-profile-chunk.md) | Decline parse-once tree reuse between the profile and chunk passes | accepted | 2026-07-20 |
| [0010](0010-centrality-memo-invalidation.md) | Centrality memo invalidation: version counter, not node/edge counts | accepted | 2026-07-27 |
| [0011](0011-listwise-reranker-doc-cap.md) | Cap JinaRerankerV3's listwise document budget at 1000 chars | accepted | 2026-07-28 |
| [0012](0012-curated-vocabulary-query-expansion.md) | Curated-vocabulary query expansion over PRF or LLM query rewriting | accepted | 2026-07-28 |
| [0013](0013-hop1-reserve-at-final-pool.md) | Reserve hop-1 winners at the multi-hop rerank window, not at hop-1 fusion | superseded by 0079 | 2026-07-28 |
| [0014](0014-per-project-search-config-overrides.md) | Per-project search config overrides via `search_overrides.json` | accepted | 2026-07-29 |
| [0015](0015-remove-community-subsystem.md) | Remove the community-detection subsystem; cancel the Leiden migration | accepted | 2026-07-30 |
| [0016](0016-remove-dspy-eval-subsystem.md) | Remove the DSPy eval subsystem | accepted | 2026-08-01 |
| [0017](0017-adopt-mcp-sdk-v2.md) | Adopt MCP Python SDK v2 | accepted | 2026-08-01 |
| [0018](0018-retrieval-request-carries-effective-config.md) | `RetrievalRequest` carries the effective config; per-layer re-fetch removed | accepted | 2026-08-01 |
| [0019](0019-reject-intent-adaptive-fusion-weights.md) | Reject intent-adaptive fusion weights (measured, replicated, removed) | accepted | 2026-08-01 |
| [0020](0020-config-field-liveness-audit.md) | Config field liveness audit: wire the hardcoded, delete the orphaned | accepted | 2026-08-02 |
| [0021](0021-benchmark-hash-seed-determinism.md) | Benchmark determinism: pin PYTHONHASHSEED, reject the GPU kernel pin | accepted | 2026-08-02 |
| [0022](0022-config-field-spec-and-liveness-ratchet.md) | Config field spec table and liveness ratchet | accepted | 2026-08-02 |
| [0023](0023-benchmark-routes-through-orchestrator.md) | Route the SSCG benchmark through `SearchOrchestrator` | accepted | 2026-08-02 |
| [0024](0024-repin-sscg-canon-post-c3.md) | Re-pin the SSCG canon after the C3 searcher-construction / config-metadata fixes | accepted | 2026-08-03 |
| [0025](0025-clear-index-directory-in-place.md) | Clear and resync index objects in place instead of replacing them | accepted | 2026-08-03 |
| [0026](0026-canon-repin-and-b1b-intent-arm.md) | Re-pin the SSCG canon to `canon_f1` and capture the `canon_B1b` intent-on arm | accepted | 2026-08-04 |
| [0027](0027-parallel-edge-bucketing.md) | Parallel edges carry through `find_connections` instead of collapsing to one primary type | accepted | 2026-08-04 |
| [0028](0028-intent-off-by-default-and-remove-find-path-redirect.md) | Default intent classification off; remove the `find_path` redirect | accepted | 2026-08-04 |
| [0029](0029-repair-symbol-extraction-and-regate-find-similar.md) | Repair `_extract_symbol_from_query` and re-gate the `find_similar` redirect | accepted | 2026-08-04 |
| [0030](0030-deepen-config-searcher-seam.md) | Deepen the config→searcher seam (C3 + C4) | accepted | 2026-08-05 |
| [0031](0031-delete-intent-policy-tables.md) | Delete the two intent policy tables (QW5 + A1) | accepted | 2026-08-05 |
| [0032](0032-config-liveness-audit.md) | Config liveness audit: 124/124 fields live, five defects fixed | accepted | 2026-08-06 |
| [0033](0033-lift-torch-ceiling.md) | Lift the torch `<2.9.0` ceiling, bump the ML stack | accepted | 2026-08-06 |
| [0034](0034-pyan-gpl-quarantine.md) | GPL-2.0-or-later quarantine for the pyan call-graph tier | superseded (ADR-0089) | 2026-08-07 |
| [0035](0035-cpp-call-edge-tier-scope.md) | C/C++ call-edge strategy: tree-sitter tier only, sequenced behind chunking parity | accepted | 2026-08-07 |
| [0036](0036-include-dirs-additive-for-dependency-trees.md) | Make `include_dirs` additive for dependency trees, narrowing for source | accepted | 2026-08-07 |
| [0037](0037-decline-index-version-bump-for-cpp-parity.md) | Decline an `INDEX_VERSION` bump for C++ chunking parity | accepted | 2026-08-12 |
| [0038](0038-cpp-only-container-traversal-seam.md) | Fix the container-traversal seam for C++ only; defer the Rust/C# analogues | accepted | 2026-08-12 |
| [0039](0039-merged-pool-provenance-bands.md) | Replace the merged-pool score sort's incidental graph band with an explicit one | superseded by 0079 | 2026-08-15 |
| [0040](0040-probe-harness-seam.md) | Shared interface for offline retrieval probes: `evaluation/probe_harness.py` | accepted | 2026-08-17 |
| [0041](0041-find-connections-indirect-caller-fanout.md) | Dedup/sort `find_connections`' `indirect_callers`; decline the fan-out cap | accepted | 2026-08-18 |
| [0042](0042-publish-invariants-not-values.md) | Derive the MCP tool schema's bounds/enums from `spec()`; never derive `default` | accepted | 2026-08-19 |
| [0043](0043-point-stale-prose-counts-at-derived-source.md) | Point stale ADR/README prose counts at their derived source, not a re-pinned number | accepted | 2026-08-19 |
| [0044](0044-incremental-call-edge-injection-opt-in-only.md) | Incremental-pass call-edge re-injection: opt-in only, default stays off | accepted | 2026-08-19 |
| [0045](0045-extract-embedding-document-composer.md) | Extract the embedding-document composer from `CodeEmbedder` | accepted | 2026-08-19 |
| [0046](0046-single-source-mcp-parameter-defaults.md) | Single-source hand-typed MCP parameter defaults through `config_schema.py` | accepted | 2026-08-19 |
| [0047](0047-result-source-strenum.md) | Replace `SearchResult.source`'s bare `str` with a `ResultSource` StrEnum | accepted | 2026-08-19 |
| [0048](0048-base-searcher-execute-seam.md) | One retrieval seam on `BaseSearcher`: `execute(request)` behind `search(...)` | accepted | 2026-08-19 |
| [0049](0049-enricher-spec-rows.md) | One spec row per request-scoped result enricher; derive schema, default, plan, and gate | accepted | 2026-08-20 |
| [0050](0050-per-layer-confidence-unknown-defaults.md) | Decline a shared policy object for the four `resolver_confidence`-unknown defaults | accepted | 2026-08-20 |
| [0051](0051-delete-graph-scoring-stage-upward-import.md) | Delete `GraphScoringStage`'s upward `mcp_server` import instead of moving the class | accepted | 2026-08-20 |
| [0052](0052-index-write-stage-owns-add-and-inject-for-incremental-passes.md) | IndexWriteStage owns index-adds and the injection gate for both passes | accepted | 2026-08-20 |
| [0053](0053-resource-refresher-protocol-seam.md) | Lift the MCP process-resource lifecycle out of `IncrementalIndexer` via a protocol seam | accepted | 2026-08-20 |
| [0054](0054-route-cuda-extensions-to-cpp-grammar.md) | Route CUDA (.cu/.cuh) extensions to the existing tree-sitter-cpp grammar | accepted | 2026-08-22 |
| [0055](0055-exclude-phantom-nodes-from-centrality.md) | Exclude phantom placeholder nodes from centrality computation (default off) | accepted | 2026-08-22 |
| [0056](0056-spec-row-edge-emission-seam.md) | Spec-row seam (`EDGE_EMISSION_SPECS`) for tree-sitter chunker-native call/relationship edges | accepted | 2026-08-23 |
| [0057](0057-derive-tool-guard-flags-from-decorators.md) | Derive `ToolSpec.mutation_lock` / `.requires_index` from decorator stamps | accepted | 2026-08-23 |
| [0058](0058-index-freshness-verdict.md) | Add a content-only `index_is_current` freshness verdict | accepted | 2026-08-30 |
| [0059](0059-execution-witnessed-callgraph-ground-truth.md) | Execution-witnessed call-graph ground truth for resolver-tier calibration | accepted | 2026-09-02 |
| [0060](0060-c-family-call-edge-tier.md) | C/C++ call-edge tier: tree-sitter name matching, shipped | accepted | 2026-09-03 |
| [0061](0061-fold-split-block-spans-in-line-map.md) | Fold split_block fragments into one line-map span keyed to the first fragment | accepted | 2026-09-03 |
| [0062](0062-td-network-indexing.md) | Index `.tdgraph.json` TouchDesigner network snapshots (Part C) | accepted | 2026-09-03 |
| [0063](0063-python-decorated-class-container-traversal.md) | Make Python decorated classes container nodes | accepted | 2026-09-05 |
| [0064](0064-index-write-target-protocol-seam.md) | Name the `IndexWriteStage` write-target seam with an `IndexWriteTarget` protocol (closes ADR-0030's deferred C1) | accepted | 2026-09-06 |
| [0065](0065-relationship-analyzer-result-projection-unification.md) | Unify RelationshipAnalyzer's three result-row projections (a different C2 from ADR-0030's) | accepted | 2026-09-06 |
| [0066](0066-free-synthetic-reorder-from-graph-guard.md) | Free the synthetic-chunk reorder from Block F's graph guard (C3) | accepted | 2026-09-06 |
| [0067](0067-widen-find-similar-code-exclude-same-file-starvation.md) | Widen `find_similar_code(exclude_same_file=True)` on starved pools | accepted | 2026-09-07 |
| [0068](0068-cleanup-probe-migration-and-canon-repin.md) | Cleanup + probe-harness migration + the owed canon re-pin | accepted | 2026-09-07 |
| [0069](0069-fix-phantom-node-shadowing-of-resolved-call-edges.md) | Fix phantom-node shadowing of resolved call edges (D1 + D2) | accepted | 2026-09-08 |
| [0070](0070-rust-call-edge-tier.md) | Rust call-graph tier: chunking, extraction, resolution | accepted | 2026-09-08 |
| [0071](0071-lsp-stage3-goes-live-bge-m3.md) | LSP Stage-3 resolver tier goes live on the bge-m3 lineage | accepted | 2026-09-14 |
| [0072](0072-td-edge-type-vocabulary-is-declared-and-drift-tested.md) | TD edge-type vocabulary is declared and drift-tested (`clones`) | accepted | 2026-09-15 |
| [0073](0073-td-network-edges-carry-only-honest-provenance.md) | TD network edges carry only honest provenance | accepted | 2026-09-15 |
| [0074](0074-procedural-graphs-are-stored-in-seed-format-outside-codegraphstorage.md) | Procedural graphs are stored in seed format outside CodeGraphStorage | accepted | 2026-09-16 |
| [0075](0075-td-graph-doc-budget-is-pinned-to-the-producer-contract.md) | TD graph doc budget is pinned to the producer contract (5 MB -> 24 MiB) | accepted | 2026-09-19 |
| [0076](0076-bound-the-listwise-packed-window-by-tokens.md) | Bound the Jina listwise packed window by tokens | accepted | 2026-09-19 |
| [0077](0077-single-block-listwise-invariant.md) | Make single-block listwise reranking an invariant | accepted | 2026-09-19 |
| [0078](0078-reject-real-toon-text-output.md) | Reject real TOON v4.1 text output; keep the improved `ultra` | accepted | 2026-09-21 |
| [0079](0079-gar-style-rerank-window-membership.md) | Decide rerank-window membership by interleaving, not by sorting mixed score scales | accepted | 2026-10-01 |
| [0080](0080-hide-faiss-positions-behind-code-index-manager.md) | Hide FAISS positions behind `CodeIndexManager` | accepted | 2026-10-01 |
| [0081](0081-graph-view-owns-all-graph-reads.md) | `GraphView` owns every code-graph read outside `graph/` | accepted | 2026-10-01 |
| [0082](0082-explicit-cache-pass-kind-and-index-kind-invariant.md) | Explicit `PassKind` for the chunk cache; index-kind invariant pinned | accepted | 2026-10-01 |
| [0083](0083-faiss-index-parameter-policy.md) | FAISS index parameter policy: inner-product IVF, 50K flat ceiling, size-derived `nlist`/`nprobe` | accepted | 2026-10-05 |
| [0084](0084-f2llm-330m-for-laptop-and-minimal-tiers.md) | F2LLM-v2-330M is the recommended embedder for the laptop and minimal VRAM tiers | accepted | 2026-10-08 |
| [0085](0085-instructed-find-similar-flag-off.md) | Instructed find_similar ships flag-off; F2LLM query wording unchanged | accepted | 2026-10-08 |
| [0086](0086-vram-budget-has-one-home.md) | VRAM budget has one home: `VramBudget` in `embeddings/vram_budget.py` | accepted | 2026-10-13 |
| [0087](0087-recover-dropped-c-family-regions.md) | Recover dropped C-family regions: parse-only repairs, preamble descent, doc-comment adoption | accepted | 2026-10-14 |
| [0088](0088-cudnn-attention-for-listwise-reranker.md) | Run the Jina listwise reranker on cuDNN fused attention by default | accepted | 2026-10-19 |
| [0089](0089-relicense-gpl-3-0-only.md) | Relicense the project as GPL-3.0-only | accepted | 2026-10-22 |
| [0090](0090-language-group-fence-for-call-edges.md) | Resolve call targets only inside the caller's language group | accepted | 2026-11-24 |
| [0091](0091-rust-use-path-resolution.md) | Resolve Rust call paths through use imports and the module tree | accepted | 2026-11-24 |
| [0092](0092-rust-scip-call-edge-tier.md) | Resolve Rust calls from a rust-analyzer SCIP table (opt-in) | accepted | 2026-11-24 |
| [0093](0093-wgsl-whole-file-chunks.md) | Index WGSL shaders as whole-file chunks | accepted | 2026-11-24 |
| [0094](0094-borrow-chunk-embeddings-from-sibling-checkouts.md) | Borrow chunk embeddings from the other checkouts of the same git repository | accepted | 2026-11-29 |
| [0095](0095-rust-leading-attributes-and-doc-comments.md) | Rust chunks start at the item's attributes and doc comments | accepted | 2026-12-23 |
| [0096](0096-resolve-call-edges-against-the-whole-graph.md) | Resolve call edges against every chunk in the graph, on every index pass | accepted | 2026-12-24 |
| [0097](0097-follow-git-ignore-rules.md) | Keep files that Git ignores out of the index | accepted | 2026-12-29 |
| [0098](0098-split-large-c-family-functions.md) | Split large functions so that search sees all of them | accepted | 2026-12-29 |
| [0099](0099-link-rust-traits-to-their-implementations.md) | Link Rust traits to their implementations | accepted | 2026-12-31 |

## Adding a new ADR

1. Copy the format of a recent record (title as H1 — no `ADR-NNNN:` prefix — then plain
   `Status:` / `Date:` lines, `## Context`, `## Decision`, `## Reasons` or `## Consequences`).
2. Number sequentially, zero-padded to 4 digits: `00NN-kebab-case-title.md`.
3. Add a row to the table above.
4. Link the ADR from `CHANGELOG.md` and/or `docs/VERSION_HISTORY.md` when the decision ships.
