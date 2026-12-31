# MCP Tools Reference

## Quick Integration Guide

This modular reference can be embedded in any project instructions for Claude Code integration.

---

## Available MCP Tools (20)

Tools are split into two tiers (`mcp_server/tool_specs.py`): **10 core tools** are
always listed by `list_tools`; **10 advanced tools** — `configure_search_mode`,
`configure_reranking`, `configure_chunking`, `switch_embedding_model`,
`list_embedding_models`, `get_search_config_status`, `clear_index`, `delete_project`,
`get_procedural_guidance`, `edit_procedural_graph`
(runtime-tuning / destructive / rarely-needed operations) — are hidden by default and
only appear once the server env var `MCP_EXPOSE_ADVANCED_TOOLS=1` (or `true`/`yes`) is
set. This keeps the advertised tool count small without removing the capability. All
20 tools remain callable directly regardless of the `list_tools` filter.

| Tool | Priority | Purpose | Parameters |
| ------ | ---------- | --------- | ------------ |
| **search_code** | 🔴 **ESSENTIAL** | Find code with natural language OR lookup by symbol ID | query OR chunk_id, k (no schema default at all — falls back to `get_search_config_status.search_mode.default_k`; `search_config.json.example` sets that to 7), search_mode="auto" (routes by query intent; pass a mode explicitly to force it), file_pattern, include_dirs, exclude_dirs, chunk_type, include_context=True, auto_reindex=True, max_age_minutes (deprecated, no effect: auto-reindex runs only when files changed), ego_graph_enabled (tri-state: omit to defer to `get_search_config_status.ego_graph_enabled`; pass True/False to override for this call only), ego_graph_k_hops=2, ego_graph_max_neighbors_per_hop=10, include_parent=False, max_context_tokens=0, include_top_callers=False, include_top_callees=False, include_signatures=False |
| **find_connections** | 🟡 **IMPACT** | Analyze dependencies & impact (v0.14.0: layered resolver pipeline AST→pyan→LibCST→LSP; bidirectional `direct_callees`; per-entry `resolver_source`/`resolver_confidence` provenance; `caller_confidence`/`callee_confidence` breakdowns) | chunk_id (preferred) OR symbol_name, max_depth=3, exclude_dirs, relationship_types, hide_ambiguous=True |
| **find_path** | 🟡 **IMPACT** | Trace shortest path between code entities in relationship graph | source OR source_chunk_id, target OR target_chunk_id, edge_types, max_hops=10 |
| **index_directory** | 🔴 **SETUP** | Index project | directory_path (required), incremental=True, wait=True, include_dirs, exclude_dirs |
| **find_similar_code** | 🟡 **IMPACT** | Find alternative implementations | chunk_id (required), k=4, exclude_same_file=False (set true for cross-file analogues — sibling implementations in other files; leave false for neighbors within the reference chunk's own file, e.g. other methods of the same class) |
| configure_search_mode | Config | Set search mode & weights | search_mode="hybrid", bm25_weight=0.35, dense_weight=0.65, enable_parallel=True |
| configure_reranking | Config | Configure neural reranker settings (BGE OR Jina v3, runtime configurable) | enabled, model_name, top_k_candidates=30 |
| configure_chunking | Config | Configure code chunking settings | enable_large_node_splitting, max_chunk_lines, split_size_method, max_split_chars, enable_file_summaries, sizing_mode |
| get_search_config_status | Config | View current configuration | *(no parameters)* |
| get_index_status | Status | Check index health & model info; `index_statistics` includes `index_kind` (`flat` or `ivf`) and, for IVF indexes, `ivf_nlist` and `ivf_nprobe`; also returns `index_is_current` (True/False/null — content-only Merkle diff vs the working tree, ADR-0058) and `pending_changes` `{added, modified, removed}` | job_id (optional — status of a background index job) |
| get_memory_status | Monitor | Check RAM/VRAM usage | *(no parameters)* |
| list_projects | Management | Show indexed projects grouped by path | check_freshness=False (True adds the per-model `index_is_current` verdict for every project without switching) |
| switch_project | Management | Change active project | project_path (required) |
| clear_index | Reset | Delete current index (all dimensions) | *(no parameters)* |
| delete_project | Management | Safely delete indexed project | project_path (required), force=False |
| cleanup_resources | Cleanup | Free memory/caches (GPU + index) | *(no parameters)* |
| list_embedding_models | Model | View available embedding models | *(no parameters)* |
| switch_embedding_model | Model | Switch embedding model (instant <150ms) | model_name (required) |
| get_procedural_guidance | Guidance | Locate a procedural graph (ADR-0074) at an agent's last action and extract nearby Φ guidance text (condition/guidance/pitfalls); a miss returns the full graph with `located=false` | graph (required), last_action (required), hops=2 (clamped 1-4) |
| edit_procedural_graph | Guidance | Apply a typed, validated edit (add/delete nodes, add/delete edges) to a procedural graph; invalid edits never write | graph (required), edit (required), dry_run=True |

**One active project/model at a time:** `switch_project`, `switch_embedding_model`,
`configure_search_mode`, `configure_reranking`, `configure_chunking`, `clear_index`, and
`delete_project` all mutate process-wide server state (active project, active model,
search config). Over the HTTP transport (`stateless=True`, shared by all connected
clients) these calls are serialized on a global lock so two concurrent clients can't
interleave a mutation with each other's reads — but the state itself is still global:
switching the project/model from one client switches it for every client. Avoid running
these calls concurrently against unrelated projects from multiple clients.

**`index_directory`'s `include_dirs`/`exclude_dirs` replace, not merge.** Omitting either
parameter reuses the list stored from project creation. Passing a new list **replaces the
stored list wholesale** — it does not merge with it — so always re-pass every directory you
still want filtered, or the omitted ones become indexable again. Passing `[]` clears the
filter explicitly. Any change to the effective filters (including the implicit "add one more
excluded dir") is detected against the stored snapshot and **forces a full, non-incremental
reindex** even if `incremental=True` was requested — `batch_index.py` prints the effective
filters before indexing starts so you can confirm the full list took effect.

**`index_directory`'s pattern syntax is gitignore-style, not prefix matching** (this differs
from `search_code`'s `include_dirs`/`exclude_dirs` below, which are pure path-prefix filters
over an already-built index). A pattern with **no `/`** matches its basename at **any depth**
— `include_dirs=["diffusers"]` matches every directory named `diffusers` anywhere under the
project root, not just at the top level. A pattern **containing `/`** (or a leading `/`) is
**root-anchored** — `include_dirs=["src/core"]` matches only `<root>/src/core`. Wildcards
(`*`, `?`, `[abc]`, and `**` for "zero or more segments") are supported in either form.
Absolute paths are accepted and resolved against the project root; an absolute path that
doesn't resolve under the root is dropped with a loud warning rather than silently ignored.

**An include pattern overrides a default-ignored directory for that target only.**
Directories like `venv`, `site-packages`, `node_modules`, and `build` are excluded by
default (`chunking/language_registry.py`), but an explicit include re-admits exactly the
path(s) it names — e.g. `include_dirs=["venv/Lib/site-packages/torch"]` indexes `torch` even
though both `venv` and `site-packages` are default-ignored; every *other* default-ignored
directory stays excluded. `exclude_dirs` always wins over `include_dirs` on a matching path.

**Zero-match patterns are never silent.** Any include or exclude pattern that matches zero
files/directories is logged as a warning naming the exact pattern. If **every** include
pattern matches zero files, indexing aborts with an error instead of writing an empty index
over a working one. To preview a filter set before paying for a full index, use
`python tools/batch_index.py --path <dir> --mode new --dry-run --include-dirs "a,b,c"` —
it prints a per-pattern file-count/size breakdown and exits without indexing.

---

## Filter Parameters for search_code

| Parameter | Type | Description | Valid Values |
| ----------- | ------ | ------------- | -------------- |
| **file_pattern** | string | Substring match on file path | Any string (e.g., "auth", "test_", "utils/") |
| **include_dirs** | array | Only search in these directories (prefix match) | `["src/", "lib/"]` |
| **exclude_dirs** | array | Exclude from search (prefix match) | `["tests/", "vendor/", "node_modules/"]` |
| **chunk_type** | string | Filter by code structure type | `"function"`, `"class"`, `"method"`, `"module"`, `"module_preamble"`, `"decorated_definition"`, `"interface"`, `"enum"`, `"struct"`, `"type"`, `"merged"`, `"split_block"`, `"operator"`, `"network"`, `"whole_file"` |

**Synthetic Summary Chunk Types (v0.9.0+)**:

- `"module"`: File-level module summary chunks (A2 feature). Synthetic chunks generated per file with 2+ real chunks, containing file path, module name, classes, functions, key methods, imports, and docstring excerpts. Improves GLOBAL query recall.

**Chunking Chunk Types (v0.8.4+)**:

- `"merged"`: Sibling chunks combined by `LanguageChunker._create_merged_chunk`. Multiple related code blocks merged together for better semantic context (e.g., related helper functions merged with main class).
- `"module_preamble"`: Real (non-synthetic) top-of-file statements — import-time side effects, module-level constants/config, `if __name__ == "__main__":` guards — that sit between chunked functions/classes but have no chunkable ancestor node type. Unlike `"module"`, this contains the actual verbatim source with real line numbers, and is never subject to synthetic-chunk demotion/exclusion.
- `"split_block"`: Large function blocks split at AST boundaries when exceeding `max_chunk_lines` (default: 100 lines). Enables better granularity for very large functions.

**TouchDesigner Network Chunk Types (v0.26.0+, ADR-0062, opt-in)**:

- `"operator"`: One TD operator (COMP/DAT/TOP/etc.) from a `.tdgraph.json` network snapshot — name, type, class hierarchy, wiring, docking, params, references, folded into NL content.
- `"network"`: The network-level summary chunk for a `.tdgraph.json` file — node/edge counts, family breakdown, top-level operators, tag groups.
- Both only appear when `enable_td_network_indexing` is turned on in `search_config.json` (default off — see `configure_chunking`) and the index contains `.tdgraph.json` files.

### Directory Filtering (v0.5.9+)

**Path Matching**: Uses prefix matching with normalized separators (`\` → `/`)

```python
# Only search in source directories
search_code("auth handler", include_dirs=["src/", "lib/"])

# Exclude tests and vendor
search_code("database connection", exclude_dirs=["tests/", "vendor/"])

# Combine both
search_code("user model", include_dirs=["src/"], exclude_dirs=["src/tests/"])
```

**For find_connections**: Use `exclude_dirs` to filter symbol resolution:

```python
# Find production code, not test doubles
find_connections(symbol_name="UserService", exclude_dirs=["tests/"])
```

**Note**: In `find_connections`, `exclude_dirs` applies to symbol resolution only. Callers are not filtered (to preserve test coverage visibility).

**Lookup by name** (`find_connections(symbol_name=...)`, `find_path(source=..., target=...)`): only a
symbol with that name is answered. `Type::method` is also tried as `Type.method`.

- No match: an error with `candidates`, at most 5 chunk_ids (the owner type first, then search
  hits). Call again with one of them as `chunk_id`. `candidates` are suggestions, not answers.
- Several matches: an error with `match_count` and `candidates` (at most 5 chunk_ids), and no
  connections or path. `find_connections`: call again with one of them as `chunk_id`, or narrow the
  name with `Type.method` or `exclude_dirs`. `find_path`: the reply names the `endpoint` (`source`
  before `target`); call again with `source_chunk_id` or `target_chunk_id`. A `chunk_id` that is gone
  gets the same reply when its name fits several symbols in its file, or in other files when its file
  has none.
  - One symbol are: a type with its impl blocks or constructor; the parts of a split function; a
    function with its `@overload` stubs; a property with its setter; and a C or C++ prototype with its
    definition. The type or the definition is answered, and `other_match_count` and `other_matches`
    report the other chunks. When the implementation of an overload is also decorated, the first
    decorated chunk is answered, which is normally a stub.
  - A `chunk_id` that is gone and names one of several decorated chunks (a property getter or setter)
    means the one with the same line count. When no one chunk has that count, the reply has
    `candidates`.
  - Two functions with one qualified name in one file are two symbols: C++ overloads, `A::run` and
    `B::run`, or `fmt` in two trait impls of a type. Call again with a `chunk_id`.
  - A prototype is a C or C++ chunk of at most 200 characters that ends in `;` and has no body. A
    prototype with a bare name pairs only with a definition of that exact name.
- For a name that only search finds (the graph does not have it), `match_count` counts the first 30
  hits, so it can be lower than the real number.
- A `chunk_id` may leave out the line range (`path:kind:name` or `path:name`): the symbol in that file is
  preferred.
- `find_path` prefers a definition to a placeholder (a called name that the index could not bind). When the
  path can only end on such a call, the reply has `via_symbol_name`, and `target_resolved` has
  `unresolved: true`, also for a `target_chunk_id`.
- `find_path` takes an ambiguous call (one that can mean several functions) only when there is no path
  without one within `max_hops`, also when the path without one is longer. A final call that the index
  could not bind (`via_symbol_name`) counts as ambiguous too. Such an edge has `confidence: "ambiguous"`,
  and `ambiguous_calls` in the reply gives their number. Check these calls in the source.
- A call that holds only a bare name ends a path only when the caller's language can call the
  target's and no other symbol in that language group has the name. Limits: a C++ definition outside its class (`Foo::bar`) is
  not counted under `bar`; the one symbol can still be a call that the index refused to bind; and a
  call that holds a dotted name (`A.run`) is not checked.
- The line-count match for a gone `chunk_id` can pick the other accessor after an edit changed the
  length of the asked one; `find_path` does not list the other chunks. A gone `chunk_id` of an
  `@overload` stub can return only stubs as candidates.
- `search_code("find code similar to X")` compares with `X` only when one symbol has that name. If none
  or several have, it is a normal search.

**Filter by relationship types** (v0.8.4+): Use `relationship_types` to get only specific relationship data:

```python
# Get only inheritance relationships
find_connections(symbol_name="BaseClass", relationship_types=["inherits"])
# Returns: Only parent_classes/child_classes populated, all others empty

# Get only import relationships
find_connections(chunk_id="...", relationship_types=["imports"])
# Returns: Only imports/imported_by populated

# Get multiple specific types
find_connections(
    symbol_name="MyClass", relationship_types=["inherits", "imports", "decorates"]
)
```

**Valid relationship types**: `calls`, `inherits`, `uses_type`, `imports`, `decorates`, `raises`, `catches`, `instantiates`, `implements`, `overrides`, `defines_constant`, `defines_enum_member`, `defines_class_attr`, `defines_field`, `uses_constant`, `uses_default`, `uses_global`, `asserts_type`, `uses_context_manager`, `contains`

`contains` is a containment edge from a class chunk to each method/function chunk nested in
it (derived from the chunker's `parent_chunk_id`, confidence 1.0, `via: parent_chunk_id`), so
`find_path` can walk class → method; it is also one of the TouchDesigner network types below
(network/COMP → operator).

**TouchDesigner network types** (only when `enable_td_network_indexing` is on and the index
holds `.tdgraph.json` files, ADR-0062): `wires_to`, `contains`, `docked_to`, `scripted_by`,
`references_op`, `binds_to`, `exports_to`, `shares_tag`, `clones` (Clone COMP → its Clone
Master, ADR-0072). `scripted_by` edges carry a `via`
metadata value of `callbacks` / `execute` (host operator → its callbacks/execute DAT, in-network)
or `file` (DAT operator → the external script it is synced to via the DAT's `file` par). `via:
file` edges also carry `file` (project-relative path), `synced` (the DAT's `syncfile` toggle)
and, once the graph is built with that file indexed, `retargeted: true` plus `original_target`
(the edge is moved from the never-materialised module id onto the file's first real chunk).
TD operator names never resolve Python call targets: a Python `view()` call does not bind to a
TD operator named `view`, and symbol lookups prefer real-language chunks when both share a name.

**Note**: `uses_global` and `asserts_type` require entity tracking
(`enable_entity_tracking`, default `True`) and populate only after the index is (re)built
with it enabled — a stale index built before these extractors existed returns no data for
either filter until reindexed.

### Filter Examples

```bash
# Find functions in test files only
/search_code "authentication" --file_pattern "test_"

# Find only classes
/search_code "user model" --chunk_type "class"

# Find methods in specific module
/search_code "database" --file_pattern "models" --chunk_type "method"
```

### Filter Best Practices

**⚠️ Post-Filtering Behavior**: Filters apply AFTER search, not during.

**Implications**:

- Query must find semantically relevant code first
- Filter then removes non-matching results
- Generic queries may return 0 results if initial search doesn't find matching files

**Examples**:

| Query | Filter | Expected Result |
| ------- | -------- | ----------------- |
| `"test"` | `indexer` | ❌ 0 results (query too generic) |
| `"index directory embedding"` | `indexer` | ✅ Results from indexer files |
| `"search implementation"` | `hybrid` | ✅ Results from hybrid_searcher.py |

**Recommendation**: Use specific, descriptive queries when filtering:

- ❌ `"test"` with `file_pattern="indexer"` → Too generic
- ✅ `"incremental index file update"` with `file_pattern="indexer"` → Specific query

**Multi-Hop Note**: Filters are applied to both initial results AND expanded results to maintain consistency.

---

## Ego-Graph Expansion Parameters (v0.8.4+)

**Feature**: RepoGraph-style k-hop ego-graph retrieval for context expansion (ICLR 2025)

**Purpose**: Automatically retrieve graph neighbors (callers, callees, related code) for search results to provide richer context beyond semantic similarity.

| Parameter | Type | Default | Range | Description |
| ----------- | ------ | --------- | ------- | ------------- |
| `ego_graph_enabled` | boolean | *(no schema default — tri-state)* | - | Enable k-hop neighbor expansion from call graph. Omit to defer to the server's configured value (`get_search_config_status.ego_graph_enabled`); pass `true`/`false` explicitly to override for this call only |
| `ego_graph_k_hops` | integer | 2 | 1-3 | Graph traversal depth (1=direct neighbors, 2=neighbors of neighbors) |
| `ego_graph_max_neighbors_per_hop` | integer | 10 | 1-50 | Limit neighbors per hop to prevent explosion |

**⭐ NEW (v0.8.3): Automatic Import Filtering**

When ego-graph expansion is enabled, **stdlib and third-party imports are automatically filtered** from graph traversal (RepoGraph Feature #5: Repository-Dependent Relation Filtering). This results in:

- **30-50% fewer edges** traversed (cleaner graphs)
- **More relevant neighbors** (project-internal code only)
- **Faster graph traversal** (fewer nodes to process)

Filtering uses Python 3.10+ `sys.stdlib_module_names` for comprehensive stdlib detection and auto-discovers project modules from directory structure.

### Usage Examples

```python
# Basic ego-graph expansion (2-hop, max 10 neighbors per hop)
search_code("authentication handler", ego_graph_enabled=True)

# Shallow expansion (only direct neighbors)
search_code("database connection", ego_graph_enabled=True, ego_graph_k_hops=1)

# Deep expansion with more neighbors
search_code(
    "request processing",
    ego_graph_enabled=True,
    ego_graph_k_hops=3,
    ego_graph_max_neighbors_per_hop=20,
)
```

### Performance Characteristics

- **Neighbor retrieval**: 780-1000 neighbors per anchor (complex classes)
- **Symbol filtering**: 4-33 symbol-only nodes removed per anchor
- **Expansion factor**: 3.5-4.6× (e.g., 5 anchors → 23 total results)
- **Overhead**: Minimal (~0-5ms for graph traversal)

### Result Marking

Ego-graph neighbors are marked in results with:

- `score`: 0.0 (neighbors are context, not direct matches)
- `source`: "ego_graph" (identifies origin)
- `rank`: 0 (default rank)

---

## Parent-Child Retrieval Parameters (v0.8.4+)

**Feature**: "Match Small, Retrieve Big" pattern for improved LLM comprehension

**Purpose**: When a method is matched during search, automatically retrieve its enclosing class to provide full context. Solves the "orphan chunk" problem where methods lack class-level context.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `include_parent` | boolean | false | Enable parent chunk retrieval for methods |

### Usage Examples

```python
# Basic parent retrieval (method + enclosing class)
search_code("validate user data", chunk_type="method", include_parent=True)

# Search for authentication methods with class context
search_code("authentication methods", include_parent=True)
```

### How It Works

1. **Search Phase**: Find methods matching your query
2. **Expansion Phase**: For each matched method, retrieve its parent class using `parent_chunk_id` metadata
3. **Results**: Return both the method (scored) and its parent class (score=0.0)

### Performance Characteristics

- **Expansion overhead**: Minimal (~0-5ms for metadata lookup)
- **Result expansion**: 1-2× (e.g., 5 methods → 5-10 total results)
- **Re-indexing**: Required once to populate `parent_chunk_id` metadata

### Result Marking

Parent chunks are marked in results with:

- `score`: 0.0 (parents provide context, not direct matches)
- `source`: "parent_expansion" (identifies origin)
- `rank`: 0 (default rank)

### Example Output

```json
{
  "results": [
    {
      "chunk_id": "auth.py:45-52:method:validate",
      "kind": "method",
      "score": 0.89,
      "name": "validate"
    },
    {
      "chunk_id": "auth.py:10-60:class:User",
      "kind": "class",
      "score": 0.0,
      "source": "parent_expansion",
      "name": "User"
    }
  ]
}
```

---

## Top-Caller Hints (opt-in, 2026-08-14)

**Feature**: `include_top_callers=True` on `search_code` attaches up to 2 caller hints to each result.

**Purpose**: Callers are the highest-utility context an agent cannot derive from the result itself. This surfaces "who calls this?" inline instead of requiring a follow-up `find_connections` call.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `include_top_callers` | boolean | false | Attach `top_callers` (≤2 entries) to each search result |
| `include_top_callees` | boolean | false | Attach `top_callees` (≤2 entries) to each search result (added 2026-09-02) |
| `include_signatures` | boolean | false | Attach a signature-only `signature` string to each result (~687 tokens/query overhead, ~36% over the compact payload; module chunks skipped; non-Python degrades to the first 3 lines after any leading comments and `#[..]` attributes, ≤600 chars). Never touches scoring or ordering |

### Behavior

- Each entry is `{"name": <caller symbol>, "file": <caller file>}`, ranked by resolver confidence when available (insertion order otherwise — most in-file AST edges carry no float confidence, so ordering is a hint, not a guarantee).
- Looks up both the chunk-id graph node and the bare symbol-name node (unresolved AST call edges target the latter), deduplicated before the top-2 cut.
- Silently absent when the graph is unavailable or the result has no incoming call edges. Default off is byte-identical to prior output.

```python
search_code("rerank candidates", include_top_callers=True)
# result gains: "top_callers": [{"name": "search", "file": "search/hybrid_searcher.py"}, ...]

search_code("rerank candidates", include_top_callees=True)
# result gains: "top_callees": [{"name": "rerank", "file": "search/reranker.py"}, {"name": "len", "file": ""}]
```

### Callee variant (`include_top_callees`, 2026-09-02)

- Same shape over outgoing `calls` edges. Resolved chunk targets rank first (resolver
  confidence descending, discovery order otherwise); unresolved bare-symbol targets follow
  and render with `"file": ""`, since the graph has no file for them.
- No symbol-node lookup fallback: bare symbol nodes carry no outgoing edges, so unresolved
  callees only ever appear as targets.

---

## Ambiguous-Edge Filtering for find_connections (default-on since 2026-08-16)

**Feature**: `hide_ambiguous` on `find_connections` drops call-edge entries whose confidence tag is `"ambiguous"`. Default `true` (promoted 2026-08-16 — `run_caller_recall` gate: recall byte-identical, precision up both directions, see `evaluation/CONFIDENCE_EGO_AB_20260816.md`). Pass `hide_ambiguous=False` explicitly to see the raw, unfiltered edge list.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `hide_ambiguous` | boolean | true | Hide `"ambiguous"`-tagged entries from `direct_callers`, `direct_callees`, and `indirect_callers` |

### Behavior

- Display-layer filter scoped to the three call-edge lists only. `"exact"` and `"recovered"` entries are always kept; non-call relationship buckets (which carry float confidences) are untouched.
- **`caller_confidence`/`callee_confidence` breakdowns and `total_impacted` intentionally remain pre-filter totals** — the counters tell you how many entries existed before filtering (e.g. `ambiguous: 5` with an empty list means 5 were hidden).
- `hidden_indirect_callers` counts the indirect callers that were left out. It is absent when there are none.
- `dependency_graph` leaves the hidden callers out too.

---

## Search Result Fields

The `search_code` tool returns results with the following fields:

| Field | Type | Always Present | Description |
| ------- | ------ | ---------------- | ------------- |
| `chunk_id` | string | ✅ | Unique identifier (format: `"file:lines:type:name"`) |
| `kind` | string | ✅ | Chunk type (`function`, `class`, `method`, etc.) |
| `score` | float | ✅ | Relevance score (0.0-1.0, rounded to 2 decimals) |
| `source` | string | ⚠️ Optional | Result source (`"ego_graph"` for graph neighbors, omitted for direct matches) |
| `file` | string | ✅ (verbose only) | Relative file path (omitted in compact/ultra since `chunk_id` contains this) |
| `lines` | string | ✅ (verbose only) | Line range (e.g., `"10-25"`, omitted in compact/ultra) |
| `name` | string | ⚠️ Optional | Symbol name (when available) |
| `complexity_score` | integer | ⚠️ Optional | Cyclomatic complexity (functions/methods only) |
| `reranker_score` | float | ⚠️ Optional | Neural reranker score (when reranking enabled, rounded to 4 decimals) |
| `graph` | object | ⚠️ Optional | Call relationships (`calls`, `called_by` arrays) |
| `top_callers` | array | ⚠️ Optional | Up to 2 `{name, file}` caller hints (only with `include_top_callers=True`) |
| `top_callees` | array | ⚠️ Optional | Up to 2 `{name, file}` callee hints; `file` is `""` for unresolved bare-symbol targets (only with `include_top_callees=True`) |
| `signature` | string | ⚠️ Optional | Signature-only view of the chunk (only with `include_signatures=True`) |

### Field Details

**`complexity_score`** (Cyclomatic Complexity):

- **Only present for**: Functions and methods (Python only currently)
- **Calculation**: CC = 1 + decision_points (if/elif, for, while, except, and/or, ternary, match/case)
- **Use cases**:
  - Identify complex code needing refactoring (CC > 10 is high complexity)
  - Prioritize code review focus areas
  - Find simple entry points for code understanding (CC = 1-2)
- **Example**: `"complexity_score": 5` indicates 5 decision paths through the function

**`graph`** (Call Relationships):

- **Structure**: `{"calls": ["chunk_id1", ...], "called_by": ["chunk_id2", ...]}`
- **Only present when**: Graph storage is available and relationships exist
- **Use with**: `find_connections` for detailed dependency analysis

---

## Output Format Options

All 20 MCP tools support configurable output formatting via the `output_format` parameter. This allows you to optimize token usage while preserving 100% of data.

### Available Formats

| Format | Token Reduction | Use Case | Description |
| -------- | ---------------- | ---------- | ------------- |
| **verbose** | 0% (baseline) | Debugging, backward compatibility | Verbose JSON with indent=2, all fields included |
| **compact** | 30-40% | Middle ground, easier to read than tabular output | Omits empty fields, no indentation, removes redundant data |
| **ultra** | 45-55% | **Default.** Large result sets, bandwidth-constrained | Tabular arrays with header-declared fields (JSON carrier) |

### Configuration

**Set default format** (persists across sessions):

```bash
# Via interactive menu
start_mcp_server.cmd → 3. Search Configuration → A. Configure Output Format

# Or directly in search_config.json, under "output": {"format": ...}
"format": "ultra"  # verbose, compact, ultra (default)
```

**Override per-query**:

```python
# Use Ultra format for this query only
search_code("authentication", k=10, output_format="ultra")
find_connections(chunk_id="...", output_format="compact")
```

### Understanding Ultra Tabular Format

Ultra format optimizes token usage by declaring field names once in a header, then providing data as arrays of values.

#### Format Structure

**Header Pattern**: `"array_name[count]{field1,field2,field3}"`

- `array_name`: Name of the array (e.g., "results", "callers")
- `[count]`: Number of elements in the array
- `{fields}`: Comma-separated field names in order

**Data Pattern**: `[[val1, val2, val3], [val1, val2, val3], ...]`

- Each row is an array of values
- Values map to fields by position (index 0 → field1, index 1 → field2, etc.)

#### Examples

**Standard JSON** (baseline):

```json
{
  "results": [
    {"chunk_id": "auth.py:10-25:function:login", "kind": "function", "score": 0.95},
    {"chunk_id": "auth.py:30-45:function:logout", "kind": "function", "score": 0.87}
  ]
}
```

**Tokens**: ~60 chars for field names × 2 = 120 chars overhead

**Ultra Format** (45-55% reduction):

```json
{
  "results[2]{chunk_id,kind,score}": [
    ["auth.py:10-25:function:login", "function", 0.95],
    ["auth.py:30-45:function:logout", "function", 0.87]
  ]
}
```

**Tokens**: 36 chars for field names × 1 = 36 chars overhead (70% reduction)

#### Parsing Ultra Format

**Step-by-step algorithm**:

1. **Extract header**: `"results[2]{chunk_id,kind,score}"`
   - Array name: `"results"`
   - Count: `2`
   - Fields: `["chunk_id", "kind", "score"]`

2. **Map row values to fields**:

   ```python
   fields = ["chunk_id", "kind", "score"]
   row1 = ["auth.py:10-25:function:login", "function", 0.95]

   # Reconstruct object
   object1 = {
       "chunk_id": row1[0],  # "auth.py:10-25:function:login"
       "kind": row1[1],  # "function"
       "score": row1[2],  # 0.95
   }
   ```

3. **Result**: Standard JSON object reconstructed from tabular data

#### Real-World Example

**Query**: `find_connections("mcp_server/output_formatter.py:109-177:function:_to_ultra_format")`

**Ultra Response**:

```json
{
  "symbol": "_to_ultra_format",
  "chunk_id": "mcp_server/output_formatter.py:109-177:function:_to_ultra_format",
  "direct_callers[1]{chunk_id,kind,score}": [
    ["mcp_server/output_formatter.py:17-34:function:format_response", "function", 1.0]
  ],
  "caller_confidence": {
    "exact": 1,
    "recovered": 0,
    "ambiguous": 0
  },
  "similar_code[10]{chunk_id,kind,score}": [
    ["mcp_server/output_formatter.py:37-77:function:_to_compact_format", "function", 0.82],
    ["search/hybrid_searcher.py:245-289:function:_format_results", "function", 0.76],
    ...
  ]
}
```

**Token Savings**:

- Standard JSON: 10 similar_code results × 3 fields = 30 field name occurrences
- Ultra format: 3 field names declared once = 3 occurrences
- **Reduction**: (30-3)/30 = 90% field name token savings for this array

#### Schema Flexibility

Different arrays in the same response can have different schemas:

```json
{
  "direct_callers[1]{chunk_id,kind,score}": [...],
  "uses_types[1]{target_name,relationship_type,kind,line,confidence,note}": [...]
}
```

Notice:

- `direct_callers` has 3 fields
- `uses_types` has 6 fields
- Both use the same tabular header syntax

#### Nested Field Groups

A column that's a dict on every row (uniform key set) nests inside the
header instead of staying a raw JSON cell — e.g. `find_path`'s `path` array,
where each hop is `{"node": {...}, "edge_to_next": {...} | None}`:

```json
{
  "path[3]{node{chunk_id,name,type,file},edge_to_next{relationship_type,line}}": [
    ["a.py:1-10:function:a", "a", "function", "a.py", "calls", 3],
    ["b.py:1-10:function:b", "b", "function", "b.py", "calls", 7],
    ["c.py:1-10:function:c", "c", "function", "c.py", null, null]
  ]
}
```

The final hop has no successor edge, so `edge_to_next` is `null`-filled
rather than falling back to a flat, unnested header for the whole array —
row cells still follow a depth-first walk of the (possibly nested) field
list, exactly as for a flat column.

### Token Reduction Analysis

**Test Query**: `find_connections` with 5 callers + 10 similar_code results

| Format | Characters | Estimated Tokens | Reduction |
| -------- | ----------- | ------------------ | ----------- |
| JSON (verbose) | 3,259 | ~814 | 0% (baseline) |
| Compact | 2,167 | ~541 | 33.5% |
| Ultra | 1,877 | ~469 | 42.4% |

**Recommendation**:

- The server defaults to **ultra** (`OutputConfig.format`) — best token efficiency for large result sets (k > 10) or bandwidth-constrained environments; omit `output_format` to use it
- Use **compact** for a middle ground when tabular output is harder to read than plain JSON
- Use **verbose** only for debugging or when you need maximum readability

---

## Essential Workflow

**Discovery & Exploration**:

```
1. index_directory("C:\path\to\project")          # One-time setup
2. search_code("what you need")                    # Find code instantly
3. find_connections(chunk_id)                      # Analyze impact/dependencies
4. Read tool ONLY after search                     # Edit specific files
```

**Direct Symbol Lookup** (when you have chunk_id from previous search):

```
search_code(chunk_id="file.py:10-20:function:name")  # O(1) unambiguous lookup
```

---

## Busy Reply and Server Activity (2026-12-10)

A search waits for the project's reindex lock only for a short time. If an index
operation still runs after that wait, `search_code` returns a **busy reply**. The
reply tells the agent what the server does, so that the agent does not guess.

| Setting | Default | Effect |
|---|---|---|
| `MCP_SEARCH_BUSY_WAIT_SECONDS` | `5` | Maximum wait for the reindex lock (and for an auto-reindex that this search started). `0` = no wait. An invalid or negative value uses the default. Search work after the lock is not limited. |

Busy reply fields (`isError` is not set: the call worked):

```json
{
  "error": "Server busy",
  "status": "busy",
  "message": "Auto-reindexing D:\\proj: embedding 1200/5400, 95 s elapsed, ~240 s left. Retry in ~60 s or poll get_index_status(job_id='auto_reindex-3-1765380000').",
  "server_activity": [{"kind": "auto_reindex", "project": "D:\\proj", "job_id": "auto_reindex-3-1765380000",
                       "phase": "embedding", "done": 1200, "total": 5400,
                       "elapsed_seconds": 95.0, "eta_seconds": 240.0}],
  "retry_after_seconds": 60,
  "job_id": "auto_reindex-3-1765380000"
}
```

- `retry_after_seconds` is the ETA, limited to 5-60 s, or 30 s when the ETA is not known.
- Phases: `chunking` (files), `embedding` (chunks), `building graph`, `saving index`,
  `checking for changes`, `loading model <name>`. Only `chunking` and `embedding` have
  `done`/`total` and `eta_seconds`.
- A stale search starts the auto-reindex as a background job (`kind: auto_reindex`). It
  returns results when the reindex ends within the wait, otherwise the busy reply with the
  `job_id`. Other stale searches do not start a second reindex.
- `get_index_status` always returns `server_activity`: `{"state": "idle"}` or
  `{"state": "busy", "operations": [...]}`. With `job_id`, a running job also has `progress`.
- An index rebuild that another process runs (for example `tools/batch_index.py` from the
  server menu) is reported too. The indexer that holds the cross-process index write lock
  keeps `index_write.owner.json` next to it (pid, command, start time, phase and counts,
  refreshed every 2 s). A search waits for that process until the busy limit, then returns
  the busy reply. Its entry in `server_activity` has `"external": true`, `pid` and
  `command`, and there is no `job_id` to poll.

What the agent does with a busy reply: wait `retry_after_seconds`, then call `search_code`
again, or poll `get_index_status(job_id=...)` until `status` is `done`. Do not restart the
server and do not start `index_directory`.

### `find_connections`: busy reply and time limit (2026-12-15)

`find_connections` runs its analysis as a background job (`kind: find_connections`).

| Setting | Default | Effect |
|---|---|---|
| `MCP_FIND_CONNECTIONS_WAIT_SECONDS` | `20` | How long the call waits for the analysis before it returns the busy reply. `0` = always return the busy reply with a `job_id`. An invalid or negative value uses the default. |
| `MCP_FIND_CONNECTIONS_HARD_LIMIT_SECONDS` | `120` | Wall-clock limit of the analysis itself. An invalid, zero or negative value uses the default. |

- After the wait, the reply is the busy reply (same fields as above, `retry_after_seconds`
  10) with the `job_id`. Poll `get_index_status(job_id=...)`: when `status` is `done`, `result`
  holds the normal `find_connections` reply.
- An identical call (same chunk or symbol, depth, filters and `hide_ambiguous`) made while the
  job runs shares it. A call with other arguments starts its own job.
- The analysis stops at the hard limit. The reply then has `truncated: true`, `depth_reached`
  and `truncation_message`. `direct_callers` are always complete, since the limit is not checked
  at depth 1. `indirect_callers` are complete only up to `depth_reached`. Repeat with a smaller
  `max_depth`, `exclude_dirs` or `relationship_types` for a complete answer.
- A call that names only a bare symbol (`new`, `push`, `get`) counts for a definition only when
  no other real definition shares that name. Before this rule, a depth-3 analysis of one Rust
  function followed `new` and returned the callers of every `new` in the workspace (27,894
  entries, 457 KB, 176 s, 96 % of the callers looked up). The full chunk id and the
  `Type.method` form are always followed. A real call that only an unresolved bare-name edge
  records (for example `self.helper.method()` with no resolver result) is no longer reported
  when `method` is not unique.
- An indirect caller is `ambiguous` when any call between it and the symbol is, not only its own. By
  default `hide_ambiguous` therefore also hides callers that are linked only through a guessed call, and
  leaves them out of `dependency_graph`. `total_impacted` still counts them. A function that is a
  direct caller by an ambiguous call and an indirect one by a certain chain is in both lists, and counts once.
- A call by name alone, which no resolver bound, is `ambiguous`. Only a Python call of a Python builtin
  (`len`, `print`) is not. A Rust `a.zip(b)` is no certain caller of a project function `zip`.
- A call that holds only a name never links two languages that cannot call each other (a Rust `run()`
  and a Python `run`). This holds for callers, callees, the `called_by` list of a `chunk_id` lookup and
  `include_top_callers`. C and C++ can call each other, and so can JavaScript and TypeScript.
- `find_path` can still end on such a call, marked `via_symbol_name`, where `find_connections` lists no
  caller: for a function split into parts, or a name that another language also defines.

---

## Search Configuration

### Available Modes

- **hybrid** (default) - BM25 + semantic fusion (best accuracy)
- **semantic** - Dense vector search only (best for concepts)
- **bm25** - Sparse keyword search only (best for exact terms)
- **auto** - Adaptive mode selection

### Commands

```
/configure_search_mode "hybrid" 0.35 0.65  # Set mode + weights
/get_search_config_status                 # Check current config
```

---

## Chunking Configuration

### configure_chunking

**Purpose**: Configure code chunking settings at runtime

**Parameters**:

- `enable_large_node_splitting` (bool): Enable AST block splitting for large functions (default: True)
- `max_chunk_lines` (int): Maximum lines per chunk before splitting at AST boundaries (10-1000, default: 100)
- `split_size_method` (str): Size method for splitting - "lines" or "characters" (default: "characters")
- `max_split_chars` (int): Maximum characters per split chunk (1000-10000, default: 3000)
- `enable_file_summaries` (bool): Generate file-level module summary chunks (A2 feature, default: True)
- `sizing_mode` (str): Chunk sizing algorithm - "fixed" or "adaptive" (repo-profiled P75 + complexity, default: "adaptive")
- `adaptive_multiplier_max` (float): T_max multiplier for low-complexity functions (1.0-2.0, default: 1.3)
- `adaptive_multiplier_min` (float): T_min multiplier for high-complexity functions (0.1-1.0, default: 0.5)
- `max_complexity_cap` (int): Cyclomatic complexity ceiling for normalization (5-100, default: 30)
- `glsl_filter_td_prefix` (bool): Filter TouchDesigner `TD*`-prefixed builtins from GLSL call-graph edges (default: True)
- `max_file_size_bytes` (int): Files larger than this are skipped by the chunker (1024-104857600, default: 25165824 / 24 MiB, sized to TD_Glossary_tox's `tdgraph_contract.CHUNKER_MAX_DOC_BYTES` - TD_Glossary_tox ADR 0014, 2026-09-19). The adaptive-sizing profiler's `repo_profiler.MAX_FILE_SIZE_BYTES` reads this same field, but only once at import time - changing it at runtime (e.g. via a live config reload) does not move the profiler's already-frozen constant.

**Note**: Re-index project to apply changes.

### Commands

```
/configure_chunking --enable_large_node_splitting true --max_split_chars 1600
/configure_chunking --sizing_mode adaptive
/get_search_config_status  # View current chunking settings
```

---

## Output & Ranking Enhancements

Configured via `search_config.json` or the `start_mcp_server.cmd` UI (Search Configuration → 8).

### Source-Position Reranking (`OutputConfig.source_order_output`, default: False)

After retrieval, results emit in **relevance order** (centrality-reranked blended_score descending) by default. Module summary chunks are demoted to the tail for non-GLOBAL queries. `reranker_score` is preserved per-row for optional consumer re-sort.

Set `source_order_output=true` to restore **DOS-RAG file/line ordering**: results from the same file are grouped and sorted by start line, with `[... N lines omitted ...]` gap indicators between non-contiguous chunks. Useful when feeding chunks verbatim to a long-context LLM that benefits from reading code in document order.

**Research basis**: DOS RAG (EMNLP 2025) — +5.3% LLM accuracy when an LLM reads chunks in document order. Does not improve agent/ranked-retrieval use cases where the caller re-ranks by score. MCP pipeline eval (2026-06-26, 45 A/B/C queries): switching to relevance order gave MRR 0.700→0.8278, Hit@7 0.978.

### Centrality-Adaptive BM25 Boost (`GraphEnhancedConfig`)

High-centrality chunks (base classes, utility functions, heavily-imported modules) receive an additive score boost based on their PageRank centrality. This compensates for the sign-rank bottleneck proved by the LIMIT paper (DeepMind, ICLR 2026) — single-vector retrieval systematically under-ranks high-connectivity nodes.

| Field | Default | Description |
| ------- | --------- | ------------- |
| `centrality_bm25_boost` | `True` | Enable adaptive boost |
| `centrality_boost_threshold` | `0.02` | Centrality score minimum to trigger boost |
| `centrality_boost_factor` | `5.0` | Multiplier: `boost = centrality × factor` |
| `centrality_boost_cap` | `0.15` | Maximum additive boost to blended_score |
| `centrality_exclude_phantoms` | `False` | Exclude phantom placeholder nodes (unresolved call/symbol targets, e.g. `str`/`int`/`__init__`) from centrality computation. **File-only** — not settable via `configure_*` MCP tools; it's a `FORBIDDEN_AUTO_TUNE_KEYS` entry pending a pre-registered A/B (ADR-0055), so it must be hand-edited in `search_config.json` and is intentionally not exposed for MCP-driven tuning. |
| `centrality_exclude_containment` | `False` | Exclude class → method `contains` edges (emitted from `parent_chunk_id`) from centrality computation, scoring PageRank on the call/type/import topology alone. Isolation knob for the `contains`-centrality channel (`evaluation/CONTAINS_CENTRALITY_ISOLATION_20260906.md`). **File-only** — a `FORBIDDEN_AUTO_TUNE_KEYS` entry pending its paired A/B; hand-edit in `search_config.json` or pass `--set graph_enhanced.centrality_exclude_containment=true` to the SSCG benchmark harness. |

### File-Role Tagging (`role:src/test/doc/config`)

At index time, every chunk is tagged with its file role via `_classify_file_role()`. Role tags flow into `CentralityRanker.rerank()` for query-aware demotion:

| Role | Demotion (default query) | Boost (role-specific query) |
| ------ | -------------------------- | ----------------------------- |
| `src` | — (baseline) | — |
| `test` | 0.85× | 1.15× when query contains test keywords |
| `doc` | 0.80× | — (no boost when doc intent detected) |
| `config` | 0.88× | — |

---

## Performance Metrics

| Metric | Traditional Reading | Semantic Search (First) | Semantic Search (Cached) | Improvement |
| -------- | --------------------- | ------------------------- | -------------------------- | ------------- |
| Tokens | 5,600 | 400 | 400 | 93% reduction |
| Speed | 30-60s | 8-15s (includes 5-10s model load) | 3-5s | 2-3x faster |
| VRAM | 0 MB | 0 MB → 1.5-5.3 GB (on-demand) | 1.5-5.3 GB | Lazy loading |
| Accuracy | Hit-or-miss | Targeted | Targeted | Precision |

**Performance Notes (v0.5.17+)**:

- **Startup**: 3-5s server start, 0 MB VRAM (models load on first search)
- **First search per session**: 8-15s total (5-10s one-time model loading + 3-5s search)
- **Subsequent searches**: 3-5s (models stay loaded in memory)
- **Manual cleanup**: Use `/cleanup_resources` to unload models and return to 0 MB VRAM

**Timing Instrumentation (v0.8.6+)**:

- **Enable logging**: Set `CLAUDE_LOG_LEVEL=INFO` to see `[TIMING]` logs for 5 critical operations
- **Instrumented operations**: `embed_query`, `bm25_search`, `dense_search`, `neural_rerank`, `multi_hop_search`
- **Log format**: `[TIMING] operation_name: Xms` (milliseconds, 2 decimal precision)
- **Module**: `utils/timing.py` provides `@timed()` decorator and `Timer()` context manager
- **Overhead**: <0.1ms per operation (negligible)

---

## Example Usage

```
# Index project
/index_directory "C:\Projects\MyApp"

# Search for functionality
/search_code "authentication login functions"
/search_code "error handling try except"
/search_code "database connection setup"

# Find similar code
/find_similar_code "auth.py:15-42:function:login"

# Find similar code in OTHER files only (cross-file analogues)
/find_similar_code "auth.py:15-42:function:login" exclude_same_file=true

# Configure search
/configure_search_mode "hybrid" 0.35 0.65
/get_search_config_status

# Model management
/list_embedding_models
/switch_embedding_model "BAAI/bge-m3"
```

---

## cleanup_resources - Manual Memory Cleanup

**Tool**: `cleanup_resources`
**Priority**: 🔧 Maintenance
**Purpose**: Free model memory, GPU cache, and index data

### When to Use

- After indexing large projects (free VRAM)
- When switching between multiple projects
- Before intensive GPU operations
- If you notice high VRAM usage (check with `/get_memory_status`)
- To return to baseline 0 MB VRAM state

### What It Does

1. **Unloads all embedding models** from VRAM (returns to 0 MB baseline)
2. **Clears GPU cache** (`torch.cuda.empty_cache()`)
3. **Clears FAISS index data** from memory
4. **Runs Python garbage collection** (7000+ objects typically)
5. **Returns memory statistics** (models unloaded, GPU freed, objects collected)

### Parameters

**None** - No parameters required

### Usage Examples

```bash
# Basic usage - free all memory
/cleanup_resources
# Output: {"success": true, "message": "Resources cleaned up successfully"}

# Check memory before cleanup
/get_memory_status
# Output: {"allocated_vram_mb": 5300, "models_loaded": 3}

# Clean up resources
/cleanup_resources

# Check memory after cleanup
/get_memory_status
# Output: {"allocated_vram_mb": 0, "models_loaded": 0}
```

### Common Workflow

```bash
# 1. Index large project (uses memory)
/index_directory "C:\LargeProject"

# 2. Perform searches (models loaded, ~5.3 GB VRAM)
/search_code "authentication"
/search_code "database connection"

# 3. Done with project - free memory
/cleanup_resources
# ✓ Models unloaded
# ✓ GPU cache freed
# ✓ Index data cleared
# ✓ 7000+ objects garbage collected

# 4. Switch to different project
/switch_project "C:\AnotherProject"

# 5. Next search will reload models (5-10s)
/search_code "error handling"  # Triggers model load
```

### Performance Impact

| Metric | Value | Notes |
| -------- | ------- | ------- |
| **VRAM freed** | Returns to 0 MB | Baseline state |
| **Operation time** | 1-2s | Fast cleanup |
| **Next search** | +5-10s delay | One-time model reload |
| **Recommended frequency** | After project switches | Or when memory constrained |

### Memory Lifecycle (v0.5.17+)

```
Server startup:              0 MB VRAM (lazy loading)
       ↓ First search:       5-10s model loading
       ↓ Models loaded:      1.5-5.3 GB VRAM (depending on config)
       ↓ Searches:           3-5s per search
       ↓ cleanup_resources:  Returns to 0 MB
       ↓ Next search:        5-10s model reload (one-time)
```

### Benefits

- **Free VRAM**: Return to baseline 0 MB state
- **Multi-project workflow**: Clean slate between projects
- **GPU memory management**: Prevent OOM errors
- **Debugging**: Clear state for troubleshooting

### Notes

- **Automatic on exit**: Resources automatically cleaned on server shutdown
- **Models reload automatically**: Next search triggers 5-10s load (normal behavior)
- **No data loss**: Index files remain on disk, only in-memory state cleared
- **Safe operation**: Can run anytime without breaking functionality

---

## Symbol ID Lookup Examples (Phase 1.1)

**Feature**: O(1) unambiguous symbol retrieval using chunk IDs from previous search results.

**Format**: `"file.py:start-end:type:name"`

**Examples**:

```
# Direct lookup (no semantic search overhead)
/search_code --chunk_id "auth.py:15-42:function:login"
/search_code --chunk_id "models.py:100-150:class:User"
/search_code --chunk_id "utils.py:50-75:function:validate_email"

# Use chunk_id from previous search results
# Step 1: Semantic search returns chunk_id in results
/search_code "authentication functions"
# Result includes: "chunk_id": "auth.py:15-42:function:login"

# Step 2: Direct lookup for unambiguous retrieval
/search_code --chunk_id "auth.py:15-42:function:login"
```

**Benefits**:

- **O(1) retrieval**: No semantic search overhead
- **Unambiguous**: Exact symbol match, no ranking needed
- **Tool chaining**: Use chunk_id from search → find_connections → read file
- **AI-suggested**: System messages guide you to use chunk_id when available

---

## Dependency Analysis Examples (Phase 1.3)

**Tool**: `find_connections` - Multi-hop dependency graph analysis

**Purpose**: Understand code impact before refactoring/modification.

**Accuracy**: Layered resolver pipeline — confidence-precedence merge (higher resolver upgrades lower per edge pair):

- AST resolver: 0.5 (intra-file) / 0.7 (cross-file) — always-on, in-house
- pyan3 resolver: 0.75 — cross-module, requires `pip install -e ".[callgraph]"`
- LibCST FQN resolver: 0.90 — `FullyQualifiedNameProvider`, requires `[callgraph]` extra
- LSP/basedpyright resolver: 0.98 — highest accuracy, `lsp_enabled=true` by default in `search_config.json`; requires `pip install -e ".[lsp]"` to activate (no-ops otherwise)

**Examples**:

```
# Analyze function dependencies
/find_connections "auth.py:15-42:function:login"

# Or search by symbol name (may be ambiguous)
/find_connections --symbol_name "authenticate_user"

# Control traversal depth (default: 3)
/find_connections "auth.py:15-42:function:login" --max_depth 5
```

**Output Includes**:

- **Direct callers**: Functions that call this symbol (inbound `calls` edges only)
- **Direct callees**: Functions this symbol calls (outbound `calls` edges only, v0.14.0+)
- **Indirect callers**: Multi-hop call chains (depth 1-N, `calls` edges only)
- **Typed relationships**: Every other edge type (`inherits`, `imports`, `uses_type`, `contains`,
  `docked_to`, `shares_tag`, `clones`, …) appears only in its own `relationships` section, never in the
  caller/callee lists or in `total_impacted`
- **Similar code**: Semantically related implementations
- **Impact severity**: Low/Medium/High based on caller count
- **Dependency graph**: DOT-format graph for visualization
- **Per-entry provenance**: `confidence` (string tag: `"exact"/"recovered"/"ambiguous"`), `resolver_source` (`"ast"|"pyan"|"libcst"|"lsp"`; Rust also `"scip"|"scip_macro"|"trait_impl"`), `resolver_confidence` (float 0.5–0.98)
- **Confidence breakdowns**: `caller_confidence` and `callee_confidence` — `{exact, recovered, ambiguous}` counts, plus `unresolved` when it is not 0: calls that hold only a name which several symbols share (`new`, `push`). They are not listed, because any pick would be a guess. A name with one definition is listed as `recovered`

**Example Output**:

```json
{
  "symbol": "authenticate_user",
  "chunk_id": "auth.py:15-42:function:login",
  "direct_callers": [
    {
      "chunk_id": "api.py:100-120:function:login_endpoint",
      "name": "login_endpoint",
      "confidence": "exact",
      "resolver_source": "libcst",
      "resolver_confidence": 0.9
    }
  ],
  "direct_callees": [
    {
      "chunk_id": "db.py:30-55:function:query_user",
      "name": "query_user",
      "confidence": "exact",
      "resolver_source": "pyan",
      "resolver_confidence": 0.75
    }
  ],
  "indirect_callers": {
    "depth_2": [
      {"chunk_id": "routes.py:50-70:function:auth_route", "name": "auth_route"}
    ]
  },
  "similar_code": [
    {"chunk_id": "oauth.py:30-55:function:oauth_login", "similarity": 0.87}
  ],
  "caller_confidence": {"exact": 1, "recovered": 0, "ambiguous": 0},
  "callee_confidence": {"exact": 1, "recovered": 0, "ambiguous": 0},
  "impact_summary": {
    "direct_callers": 2,
    "total_connected": 5,
    "severity": "Medium",
    "recommendation": "Review callers before modification"
  },
  "dependency_graph": "digraph {\n  authenticate_user -> login_endpoint\n  ...}"
}
```

**Use Cases**:

- **Before refactoring**: Check what code depends on target function
- **Impact assessment**: Understand blast radius of breaking changes
- **Code navigation**: Discover related functionality
- **Documentation**: Generate dependency diagrams

**System Message Integration**: Results include AI guidance on next steps (e.g., "Consider reading api.py to review direct caller implementation").

---

### Graph-Based Relationships (v0.5.6+)

**Feature**: `find_connections` now includes detailed relationship analysis for inheritance, type usage, and imports.

⚠️ **Re-indexing required**: Projects indexed before v0.5.6 need re-indexing for Phase 3 relationships to populate.

**Additional Output Fields**:

| Field | Description | Output Format |
| ------- | ------------- | --------------- |
| `parent_classes` | Classes this class inherits from | Full chunk details if one class in the index has the name, else name and `note` |
| `child_classes` | Classes that inherit from this class | Full chunk details |
| `uses_types` | Types used in this function/method | Name-only (type names) |
| `used_as_type_in` | Functions/methods that use this as a type | Full chunk details |
| `imports` | Modules/symbols imported by this code | Name-only (module paths) |
| `imported_by` | Code that imports this symbol | Full chunk details |

**Forward Relationships** (this chunk is the source):

```json
{
  "parent_classes": [
    {
      "chunk_id": "models.py:5-30:class:BaseRecord",
      "file": "models.py",
      "lines": "5-30",
      "kind": "class",
      "target_name": "BaseRecord",
      "relationship_type": "inherits",
      "line": 10,
      "confidence": 1.0,
      "note": "Found by name only"
    },
    {
      "chunk_id": "",
      "target_name": "BaseModel",
      "relationship_type": "inherits",
      "line": 10,
      "confidence": 1.0,
      "note": "External or builtin type (not in index)",
      "resolvable": false
    }
  ],
  "uses_types": [
    {
      "target_name": "User",
      "relationship_type": "uses_type",
      "line": 15,
      "confidence": 1.0,
      "metadata": {"annotation_location": "parameter"}
    },
    {
      "target_name": "int",
      "relationship_type": "uses_type",
      "line": 15,
      "confidence": 1.0,
      "metadata": {"annotation_location": "return"}
    }
  ],
  "imports": [
    {
      "target_name": "typing.List",
      "relationship_type": "imports",
      "line": 1,
      "confidence": 1.0,
      "metadata": {"import_type": "from"}
    }
  ]
}
```

**Reverse Relationships** (this chunk is the target):

```json
{
  "child_classes": [
    {
      "chunk_id": "models.py:40-60:class:DerivedModel",
      "file": "models.py",
      "lines": "40-60",
      "kind": "class",
      "source_name": "DerivedModel",
      "relationship_type": "inherits",
      "line": 40,
      "confidence": 1.0
    }
  ],
  "used_as_type_in": [
    {
      "chunk_id": "service.py:10-20:function:process_user",
      "file": "service.py",
      "lines": "10-20",
      "kind": "function",
      "source_name": "process_user",
      "relationship_type": "uses_type",
      "line": 10,
      "confidence": 1.0
    }
  ],
  "imported_by": [
    {
      "chunk_id": "main.py:1-50:function:main",
      "file": "main.py",
      "lines": "1-50",
      "kind": "function",
      "source_name": "main",
      "relationship_type": "imports",
      "line": 1,
      "confidence": 1.0
    }
  ]
}
```

**Known Limitations**:

1. **Forward relationships** (parent_classes, uses_types, imports):
   - `parent_classes`, `implements_protocols`, `exceptions_raised`, `exceptions_caught` and `instantiates` give
     the class when only one class in the index has the name. When several have it, `candidates` lists up to 5
   - The `note` "Found by name only" means that an import or a namespace can still mean another class
   - In `parent_classes`, a Python base written with its module (`module.Base`) is not looked up
   - Cannot provide file location or line details for external types (stdlib, builtins)
   - Example: `"int"`, `"User"`, `"typing.List"` are names, not resolvable symbols

2. **Type resolution**:
   - A class is looked up by its name, not through the imports of the file
   - A Rust trait of an `impl` is looked up through the `use` paths. The trait's method shows as the direct
     caller of each implementation (`resolver_source: "trait_impl"`), and the callers through the trait as
     indirect callers. Such a caller can also mean another implementation

3. **External dependencies**:
   - Standard library imports (`os`, `sys`) and builtins (`int`, `str`) are tracked but not resolvable
   - Shown with relationship type but no file/chunk information

4. **Graceful degradation**:
   - If source chunk lookup fails, partial info returned with `"note"` field explaining limitation
   - Example: `{"source_chunk_id": "...", "note": "Source chunk not found in index"}`

**Best Practices**:

- ✅ Use `chunk_id` parameter for unambiguous lookup (preferred)
- ✅ Check both forward and reverse relationships for complete picture
- ✅ For forward relationships, expect name-only output (this is by design)
- ✅ For reverse relationships, expect full chunk details (file, lines, kind)
- ⚠️ Be aware that external types (stdlib, builtins) won't have chunk_ids

---

### Call Graph Resolution (v0.5.12+)

**Feature**: Improved method call resolution for accurate dependency tracking.

**Problem Solved**: Before v0.5.12, calls like `self.method()` or `obj.method()` couldn't be traced to their actual definitions, causing false positives and missed connections in `find_connections`.

**Resolution Features**:

| Version | Feature | Accuracy |
| --------- | --------- | ---------- |
| v0.5.12 | Qualified chunk_ids + self/super resolution | ~70% |
| v0.5.13 | + Type annotation resolution | ~80% |
| v0.5.14 | + Assignment tracking | ~85-90% |
| v0.5.15 | + Import resolution | ~90% |

**Qualified Chunk IDs for Methods**:

Methods are now stored with their class context:

```python
class UserService:
    def get_user(self, id):  # chunk_id: "service.py:5-10:method:UserService.get_user"
        pass


class AdminService:
    def get_user(self, id):  # chunk_id: "service.py:15-20:method:AdminService.get_user"
        pass
```

**Self/Super Resolution**:

```python
class DataProcessor:
    def process(self):
        self.validate()  # Resolves to "DataProcessor.validate"
        super().cleanup()  # Resolves to "BaseProcessor.cleanup"
```

**Type Annotation Resolution** (v0.5.13):

```python
def process_order(order: Order, payment: PaymentGateway):
    order.validate()  # Resolves to "Order.validate"
    payment.charge(amount)  # Resolves to "PaymentGateway.charge"
```

**Example - Finding Method Callers**:

```bash
# Find all callers of a specific method (qualified name)
/find_connections "service.py:5-10:method:UserService.get_user"

# Output now shows callers through typed parameters:
# - api/handlers.py:25 process_request(svc: UserService) → svc.get_user()
# - tests/test_user.py:10 test via self.service.get_user()
```

**Requirements**:

- **Re-indexing required**: Projects indexed before v0.5.12 need re-indexing
- **Python only**: Type resolution currently Python-specific
- See `docs/ADVANCED_FEATURES_GUIDE.md#call-graph-resolution-v0512` for full details

---

## AI Guidance Messages (Phase 1.2)

**Feature**: Context-aware tool chaining suggestions automatically added to MCP responses.

**How It Works**:

- All MCP tools return optional `system_message` field
- Contains AI-readable guidance for intelligent tool chaining
- Non-intrusive (separate from main results)
- Tool-specific recommendations

**Example - search_code() with chunk_id available**:

```json
{
  "results": [...],
  "system_message": "💡 TIP: Use chunk_id 'auth.py:15-42:function:login' with find_connections() to analyze dependencies, or with search_code(chunk_id=...) for O(1) direct lookup."
}
```

**Example - find_connections() with high impact**:

```json
{
  "direct_callers": [...],
  "impact_summary": {"severity": "High"},
  "system_message": "⚠️ HIGH IMPACT: This function has 8 direct callers. Consider: 1) Review all callers before modification 2) Use search_code(chunk_id=...) to read each caller 3) Plan backward-compatible changes"
}
```

**Example - index_directory() completion**:

```json
{
  "success": true,
  "chunks_added": 1199,
  "system_message": "✅ Indexing complete! Try: search_code('your query') to find code, or find_connections(chunk_id) to analyze dependencies."
}
```

**Benefits**:

- **Intelligent workflows**: AI learns optimal tool sequences
- **Reduced user friction**: Suggestions appear automatically
- **Context-aware**: Messages adapt to result content
- **Non-intrusive**: Doesn't pollute main response data

**Tool Coverage**:

- `search_code`: Suggests chunk_id usage when available
- `find_connections`: Impact severity warnings + next steps
- `index_directory`: Post-indexing workflow suggestions
- `find_similar_code`: Chunk chaining recommendations

---

## Critical Rules

- ✅ **ALWAYS** use `search_code()` for exploration/understanding
- ✅ **ALWAYS** index before searching: `index_directory(path)`
- ✅ **USE** `chunk_id` for O(1) lookups when available (follow system messages)
- ✅ **USE** `find_connections()` before modifying code (impact analysis)
- ❌ **NEVER** read files without searching first
- ❌ **NEVER** use `Glob()` or `grep` for code exploration

**Every file read without search wastes 1,000+ tokens**

---

## Supported Features

- **Languages**: Python, JavaScript, TypeScript, Go, Rust, C, C++ (incl. CUDA), C#, GLSL (9 languages, 29 extensions), plus WGSL (`.wgsl`) as one `whole_file` chunk per file, with no functions or calls (ADR-0093, `enable_wgsl_whole_file`, default on)
- **Parsing**: AST (Python) + Tree-sitter (all others)
- **Search Modes**: Semantic, BM25, Hybrid
- **Chunking**: Functions, classes, methods, interfaces, enums, modules, etc.
- **Token Reduction**: 40-45% via semantic chunking

---

## Quick Setup (Windows)

```powershell
# 1. Install system
.\install-windows.cmd

# 2. Configure Claude Code
.\scripts\batch\manual_configure.bat

# 3. Start using
/index_directory "C:\Projects\MyProject"
/search_code "your query here"
```

---

## Cross-Platform Notes

- **Windows**: Batch scripts + PowerShell automation
- **Linux/Mac**: Use equivalent shell scripts
- **Working Directory**: `mcp_server_wrapper.bat` ensures correct context
- **Path Handling**: Automatic Windows/Unix path resolution

---

## Integration Checklist

- [ ] MCP server installed and configured
- [ ] Claude Code config updated (`configure_claude_code.ps1`)
- [ ] Hugging Face authentication completed
- [ ] Project indexed with `index_directory()`
- [ ] Search mode configured (hybrid recommended)
- [ ] Embedding model selected (BGE-M3 recommended for accuracy)

---

## Troubleshooting

| Issue | Solution |
| ------- | ---------- |
| "Model not found" | Run `scripts\powershell\hf_auth.ps1` |
| "Index stale" | Use `auto_reindex=True` (default) |
| "Slow searches" | Check `/get_memory_status`, run `/cleanup_resources` |
| "Wrong results" | Try different search mode: `/configure_search_mode` |
| "Dimension mismatch" | Re-index after model switch |

---

## Token Efficiency Example

**Traditional approach** (reading 3 files):

- auth.py (2,000 tokens)
- login.py (1,800 tokens)
- session.py (1,800 tokens)
- **Total**: 5,600 tokens

**Semantic search approach**:

- Query: "authentication login functions"
- Results: 3 relevant chunks (400 tokens)
- **Total**: 400 tokens

**Savings**: 63% token reduction + 2-3x speed increase

---

## End of Modular Reference

This reference is maintained in: `docs/MCP_TOOLS_REFERENCE.md`

For full documentation, see project `CLAUDE.md` and `README.md`
