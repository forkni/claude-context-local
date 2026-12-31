"""Tool specs for the low-level MCP server.

One ``ToolSpec`` row is the single declaration of an MCP tool's wire schema,
handler, and dispatch-time guards. Three things a caller used to have to keep
in sync by hand now derive from it instead:

- ``TOOL_DISPATCH`` — ``{name: handler}``, used by ``handle_call_tool`` in
  server.py and the HTTP ``switch_project`` route.
- ``ADVANCED_TOOLS`` / ``build_tool_list`` — the advanced-tools tier and the
  published tool list (see tool-count budget below).
- The mutation-lock / index-guard flags — ``mutation_lock`` and
  ``requires_index`` are derived properties, read off each handler's
  ``__mcp_guards__`` stamp (set by ``@with_mutation_lock`` /
  ``@require_indexed_project``) rather than hand-typed per row, so a spec can
  no longer drift from its handler's actual decorator chain (docs/adr/0057).
  ``tests/unit/mcp_server/test_tool_specs.py`` pins that derivation against
  an independently recomputed stamp.

This supersedes the former ``tool_registry.py`` / ``tool_handlers.py`` split,
which held the same 18-tool knowledge in two hand-synced tables (joined only
by a parity test) plus a hand-maintained, bytecode-inspecting mutation-lock
test set. It extends ADR-0049's ``EnricherSpec`` pattern
(``mcp_server/enricher_specs.py``) from request-scoped display parameters to
whole tools.

Tool-count budget (§VI-C, "MCP Server Architecture Patterns for LLM-Integrated
Applications", Rodrigues & Vas, arXiv:2606.30317): LLM tool-selection accuracy
falls below 90% once a context holds ~10-15 tools (Haiku-class models) / ~20-30
(Sonnet-class). Listing all 20 tools unconditionally risks that budget once this
server is loaded alongside other MCP servers in the same client session.

Tools are tagged CORE or ADVANCED (see ``advanced=`` on each row). By default
build_tool_list() returns CORE tools only (10). Set the environment variable
MCP_EXPOSE_ADVANCED_TOOLS=1 to list all 20. This only affects what list_tools
advertises to the LLM — TOOL_DISPATCH still dispatches every tool by name
regardless of this flag, so advanced tools remain callable by any client that
already knows their name/schema (tests, scripts, power users).

A second, independent knob narrows the advertised list further: set
MCP_TOOL_ALLOWLIST to a comma-separated list of tool names to advertise only
that subset (still subject to the advanced-tier filter above — an allowlisted
advanced tool still needs MCP_EXPOSE_ADVANCED_TOOLS=1 to be listed). Unset
(the default) means no restriction. Intended for dedicated single-purpose
server instances — e.g. serving only get_procedural_guidance to an experiment
arm without exposing the rest of this server's tools (and their prompt-size
cost) to that arm. Like MCP_EXPOSE_ADVANCED_TOOLS, this only affects
advertisement; TOOL_DISPATCH is unaffected.

Config-backed properties (bounds/enum sourced from search/config.py's spec()
metadata) spread their fragment from mcp_server.config_schema.CONFIG_BACKED;
see that module's docstring for why a field's default is never published here.
Properties with no config field backing them (see config_schema.HAND_TYPED for
the rationale) stay hand-typed in place.
"""

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from mcp.types import Tool

from graph.procedural_graph import NODE_ID_PATTERN, PG_RELATIONS
from mcp_server.config_schema import (
    CONFIG_BACKED,
    HAND_TYPED,
    OUTPUT_FORMAT_PROPERTY,
    SEARCH_MODE_ENUM,
)
from mcp_server.enricher_specs import ENRICHER_SPECS
from mcp_server.tools.config_handlers import (
    handle_configure_chunking,
    handle_configure_reranking,
    handle_configure_search_mode,
    handle_switch_embedding_model,
    handle_switch_project,
)
from mcp_server.tools.index_handlers import (
    handle_clear_index,
    handle_delete_project,
    handle_index_directory,
)
from mcp_server.tools.procedural_handlers import (
    handle_edit_procedural_graph,
    handle_get_procedural_guidance,
)
from mcp_server.tools.search_handlers import (
    handle_find_connections,
    handle_find_path,
    handle_find_similar_code,
    handle_search_code,
)
from mcp_server.tools.status_handlers import (
    handle_cleanup_resources,
    handle_get_index_status,
    handle_get_memory_status,
    handle_get_search_config_status,
    handle_list_embedding_models,
    handle_list_projects,
)


def _advanced_tools_enabled() -> bool:
    """Whether list_tools should include the ADVANCED_TOOLS tier.

    Controlled by MCP_EXPOSE_ADVANCED_TOOLS (default off — see module docstring
    for the tool-count budget this protects).
    """
    return os.getenv("MCP_EXPOSE_ADVANCED_TOOLS", "").lower() in ("1", "true", "yes")


def _tool_allowlist() -> frozenset[str] | None:
    """Restrict what list_tools advertises to a named subset.

    Controlled by MCP_TOOL_ALLOWLIST (comma-separated tool names); None when
    unset, meaning "no restriction". Like MCP_EXPOSE_ADVANCED_TOOLS this only
    affects advertisement -- TOOL_DISPATCH still dispatches every tool by name.
    Intended for dedicated single-purpose server instances (e.g. serving only
    get_procedural_guidance to an experiment arm).
    """
    raw = os.getenv("MCP_TOOL_ALLOWLIST", "").strip()
    if not raw:
        return None
    return frozenset(n.strip() for n in raw.split(",") if n.strip())


@dataclass(frozen=True)
class ToolSpec:
    """The wire interface and dispatch-time guards of one MCP tool.

    name: MCP tool name, as published to clients and used as the
        TOOL_DISPATCH key.
    description: published verbatim in list_tools.
    input_schema: published verbatim in list_tools; built the same way as
        before (CONFIG_BACKED / HAND_TYPED fragment spreads, ADR-0042/0046).
    handler: the decorated async handler TOOL_DISPATCH resolves to.
    mutation_lock / requires_index: not stored — reported by the properties
        below, read off handler.__mcp_guards__ (docs/adr/0057). A row can no
        longer drift from what its handler is actually decorated with.
    advanced: True if this tool sits in the ADVANCED_TOOLS tier (hidden from
        list_tools unless MCP_EXPOSE_ADVANCED_TOOLS=1 — see module docstring).
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict], Awaitable[dict | list]]
    advanced: bool

    @property
    def mutation_lock(self) -> Literal["decorator", "internal", None]:
        """Returns "decorator" if the handler itself is wrapped in
        @with_mutation_lock, "internal" if it acquires the lock explicitly
        further down the call stack instead (index_directory — see
        handle_index_directory's docstring for why it can't be decorated
        directly), or None if the tool never mutates shared ApplicationState.
        """
        guards = getattr(self.handler, "__mcp_guards__", frozenset())
        if "mutation_lock:internal" in guards:
            return "internal"
        return "decorator" if "mutation_lock" in guards else None

    @property
    def requires_index(self) -> bool:
        """True if the handler is wrapped in @require_indexed_project (the
        four search_handlers.py tools)."""
        guards = getattr(self.handler, "__mcp_guards__", frozenset())
        return "requires_index" in guards


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="search_code",
        description="""PREFERRED: Use this tool for code analysis and understanding tasks. Provides semantic search with intelligent multi-model routing for optimal results.

WHEN TO USE:
- Understanding how specific functionality is implemented
- Finding similar patterns across the codebase
- Discovering related functions/classes by behavior
- Searching for code that handles specific use cases
- Analyzing architectural patterns and relationships

WHEN NOT TO USE:
- Simple exact text/pattern matching (use generic grep/search tools instead)
- When the codebase hasn't been indexed yet (use index_directory first)

RETURNS:
- query: the query string that was executed
- results: ranked list of chunks, each with chunk_id, file, lines, kind
  (function/class/method/module/...), score, and — when available — name,
  reranker_score, complexity_score, summary (module docstring preview),
  source ("ego_graph" for expanded graph-neighbor results)
- subgraph_nodes / subgraph_edges: present when a result subgraph is serialized
- system_message: routing/reindex guidance for the calling model

BUSY REPLY (not an error): while the project's index is being rewritten
(index_directory, an auto-reindex, or another process such as
tools/batch_index.py) longer than MCP_SEARCH_BUSY_WAIT_SECONDS
(default 5), the reply is status="busy" with no results: message (what runs,
phase, progress, time left), server_activity (operations: kind, phase,
done/total, elapsed_seconds, eta_seconds), retry_after_seconds, and job_id
when a job runs. Wait retry_after_seconds and call again, or poll
get_index_status(job_id=...). Do not restart the server or re-index.""",
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": 'Natural language description of functionality you\'re looking for. Examples: "error handling", "user authentication", "database connection"',
                },
                "chunk_id": {
                    "type": "string",
                    "description": 'Direct lookup by chunk_id (from previous search results). Format: "file.py:10-20:function:name". Use this for unambiguous follow-up queries. Provide either query OR chunk_id, not both.',
                },
                "k": {
                    **CONFIG_BACKED["search_code.k"],
                    "description": "Number of results to return (default: the configured search_mode.default_k, max recommended: 20)",
                },
                "search_mode": {
                    "type": "string",
                    "enum": list(SEARCH_MODE_ENUM),
                    **HAND_TYPED["search_code.search_mode"].schema,
                    "description": "Search mode selection",
                },
                "file_pattern": {
                    "type": "string",
                    "description": 'Filter by filename/path pattern (e.g., "auth", "utils", "models")',
                },
                "include_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Only search in these directories (e.g., ["src/", "lib/"]). Uses path prefix matching.',
                },
                "exclude_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Exclude these directories from search (e.g., ["tests/", "node_modules/"]). Uses path prefix matching.',
                },
                "chunk_type": {
                    "type": "string",
                    "enum": [
                        "function",
                        "class",
                        "method",
                        "module",
                        "module_preamble",
                        "decorated_definition",
                        "interface",
                        "enum",
                        "struct",
                        "type",
                        "merged",
                        "split_block",
                        "operator",
                        "network",
                        "whole_file",
                    ],
                    "description": "Filter by code structure type (function, class, method, module, module_preamble, decorated_definition, interface, enum, struct, type, merged, split_block, operator, network, whole_file -- operator and network only present when enable_td_network_indexing is on, ADR-0062; whole_file is one chunk per WGSL file, ADR-0093), or None for all",
                },
                "include_context": {
                    "type": "boolean",
                    **HAND_TYPED["search_code.include_context"].schema,
                    "description": "Include similar chunks and relationships (default: True, recommended)",
                },
                "auto_reindex": {
                    **CONFIG_BACKED["search_code.auto_reindex"],
                    "description": "Automatically reindex if index is stale. Omit to use the server's configured value (get_search_config_status.auto_reindex_enabled).",
                },
                "max_age_minutes": {
                    **CONFIG_BACKED["search_code.max_age_minutes"],
                    "description": "Deprecated, no effect: auto-reindex runs only when files changed since the last index (a content diff), whatever the index's age. Still accepted for compatibility.",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
                "ego_graph_enabled": {
                    "type": "boolean",
                    "description": "Per-call override for RepoGraph-style k-hop ego-graph expansion. This is a real two-way gate: pass True to force expansion on for this call, or False to force it off, regardless of the server's configured default. Omit the argument entirely to defer to the running server's default instead (check get_search_config_status.ego_graph_enabled) — that is the only way to get the server default; an explicit False here always disables expansion for this call. When enabled, expands search results by retrieving graph neighbors (callers, callees, related code) for richer context. Based on ICLR 2025 RepoGraph paper showing 32.8% improvement.",
                },
                "ego_graph_k_hops": {
                    **CONFIG_BACKED["search_code.ego_graph_k_hops"],
                    "description": "Depth of ego-graph traversal. Controls how many relationship hops to follow. Higher values provide more context but may include less relevant code. Omit to use the server's configured value (get_search_config_status.ego_graph_k_hops).",
                },
                "ego_graph_max_neighbors_per_hop": {
                    **CONFIG_BACKED["search_code.ego_graph_max_neighbors_per_hop"],
                    "description": "Maximum neighbors to retrieve per hop. Limits expansion to prevent context explosion while maintaining relevance. Omit to use the server's configured value (get_search_config_status.ego_graph_max_neighbors_per_hop).",
                },
                "include_parent": {
                    "type": "boolean",
                    **HAND_TYPED["search_code.include_parent"].schema,
                    "description": "Enable parent chunk retrieval (default: False). When a method is matched, also retrieves its enclosing class for fuller context. Implements 'Match Small, Retrieve Big' pattern for improved comprehension.",
                },
                # Request-scoped enricher opt-ins: one derived property per
                # EnricherSpec row (mcp_server/enricher_specs.py) — default
                # still routes through HAND_TYPED so the ADR-0046 ratchet
                # keeps guarding schema/handler agreement.
                **{
                    s.param: {
                        "type": "boolean",
                        **HAND_TYPED[f"search_code.{s.param}"].schema,
                        "description": s.description,
                    }
                    for s in ENRICHER_SPECS
                },
                "max_context_tokens": {
                    **CONFIG_BACKED["search_code.max_context_tokens"],
                    "description": "Maximum total tokens in results (0 = unlimited). Prevents LLM context overflow by truncating results when budget exceeded.",
                },
            },
            "required": [],
        },
        handler=handle_search_code,
        advanced=False,
    ),
    ToolSpec(
        name="index_directory",
        description="""SETUP REQUIRED: Index a codebase for semantic search. Must run this before using search_code on a new project. Supports 9 languages: Python, JavaScript, TypeScript (including TSX), Go, Rust, C, C++, C#, and GLSL.

WHEN TO USE:
- First time analyzing a new codebase
- After significant code changes that might affect search results
- When switching to a different project

PROCESS:
- Uses Merkle trees to detect file changes efficiently
- Only reprocesses changed/new files (incremental mode)
- Parses code files using AST (Python) and tree-sitter (JS/TS/TSX/Go/Rust/C/C++/C#/GLSL)
- Chunks code into semantic units (functions, classes, methods)
- Generates embeddings using configured embedding model
- Builds FAISS vector index for fast similarity search
- Stores metadata in SQLite database

RETURNS:
- wait=true (default): success, project (indexed path), mode ("incremental" or
  "full"), files_added, chunks_added, time_taken (seconds), files_modified /
  files_removed (included only when non-zero)
- wait=false: success, job_id, status="running", project — poll with
  get_index_status(job_id=...) until status is "done" (result holds the
  fields above) or "error" (error holds the failure message)""",
        input_schema={
            "type": "object",
            "properties": {
                "directory_path": {
                    "type": "string",
                    "description": "Absolute path to project root",
                },
                "incremental": {
                    "type": "boolean",
                    **HAND_TYPED["index_directory.incremental"].schema,
                    "description": "Use incremental indexing if snapshot exists (default: True)",
                },
                "wait": {
                    "type": "boolean",
                    **HAND_TYPED["index_directory.wait"].schema,
                    "description": "If true (default), block until indexing finishes and return the full result inline. If false, return immediately with a job_id and index in the background — poll get_index_status(job_id=...) for progress. Use false for large repos or first-time full indexes that may take minutes.",
                },
                "include_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Composition depends on what each pattern points at. A pattern that reaches into a dependency tree (venv, site-packages, node_modules, ...) is ADDITIVE — it is added on top of the normal root-down scope, re-admitting that one path even though its parent is ignored by default (e.g. ["venv/Lib/site-packages/torch"] indexes torch AND your own source, since venv/site-packages are ignored by default but torch is explicitly re-admitted). Any other pattern is NARROWING — it restricts indexing to just the paths named, discarding the rest of the project (e.g. ["src/core", "lib/utils"] indexes ONLY those two directories). Mixing both kinds unions them: narrowing patterns set the base scope, additive patterns add dependency paths on top. Set include_exclusive=true to force every pattern to be narrowing (whitelist-only), e.g. to index ONLY a set of libraries with no first-party source at all. Gitignore-style matching: a pattern with no "/" matches at ANY depth by basename; a pattern containing "/" is root-anchored; wildcards ("*", "?", "[abc]", "**") are supported. Absolute paths are accepted and resolved against the project root. A pattern matching zero files/directories is reported as a warning, not silently dropped; if EVERY include pattern matches nothing, indexing aborts with an error instead of writing an empty index. Omit to reuse the stored value from project creation; pass a new list to replace it wholesale (not merged), or [] to clear it. Changing this on an existing project forces a full (non-incremental) reindex.',
                },
                "exclude_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Exclude these directories from indexing, e.g. ["tests", "vendor"]. Same gitignore-style pattern syntax as include_dirs (any-depth basename match, root-anchored with "/", wildcards, absolute paths). Exclude always beats include on a matching path. Files that Git ignores (.gitignore, submodules included) stay out without being listed here; an entry that starts with "!" keeps an ignored folder in the index ("!scripts"; inside another ignored folder, give the path from the root, "!build/scripts"), and "!*" indexes everything Git ignores. Omit to reuse the stored value from project creation; pass a new list to replace it wholesale (not merged) — always include every directory you still want excluded — or [] to clear it. Changing this on an existing project forces a full (non-incremental) reindex.',
                },
                "include_exclusive": {
                    "type": "boolean",
                    "description": 'Escape hatch back to whitelist-only include_dirs. By default, an include_dirs pattern that reaches into a dependency tree (venv, site-packages, node_modules, ...) is ADDITIVE — it re-admits that path on top of the normal root-down scope, so your own source is still indexed. Any other include_dirs pattern (e.g. "src/core") is NARROWING — it restricts indexing to just the paths named, same as before. Set include_exclusive=true to force EVERY include_dirs pattern to be narrowing, i.e. index ONLY the named paths and nothing else — use this when you deliberately want a dependency-only index. Omit to reuse the stored value from project creation. Changing this on an existing project forces a full (non-incremental) reindex.',
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": ["directory_path"],
        },
        handler=handle_index_directory,
        advanced=False,
    ),
    ToolSpec(
        name="find_similar_code",
        description="""SPECIALIZED: Find code chunks functionally similar to a specific reference chunk. Use this when you want to discover code that does similar things to a known piece of code.

WHEN TO USE:
- Finding alternative implementations of the same functionality
- Discovering code duplication or similar patterns
- Understanding how a pattern is used throughout the codebase
- Refactoring: finding related code that might need similar changes

WORKFLOW:
1. First use search_code to find a reference chunk
2. Use the chunk_id from search results with this tool
3. Get ranked list of functionally similar code

RETURNS:
- reference_chunk: the input chunk_id (normalized)
- similar_chunks: ranked list of chunks, each with chunk_id, file, lines, kind
  (function/class/method/module/...), score, and — when available — name,
  complexity_score, summary (module docstring preview), source ("similarity")""",
        input_schema={
            "type": "object",
            "properties": {
                "chunk_id": {
                    "type": "string",
                    "description": 'ID from search_code results (format: "file:lines:type:name")',
                },
                "k": {
                    "type": "integer",
                    "description": "Number of similar chunks to return (default: the configured search_mode.default_k)",
                },
                "exclude_same_file": {
                    "type": "boolean",
                    **HAND_TYPED["find_similar_code.exclude_same_file"].schema,
                    "description": "Set true when you want cross-file analogues (sibling implementations in other files) — the reference chunk's own-file neighbors often dominate the top ranks. Leave false when you want neighbors within the reference chunk's own file (e.g. other methods of the same class).",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": ["chunk_id"],
        },
        handler=handle_find_similar_code,
        advanced=False,
    ),
    ToolSpec(
        name="get_index_status",
        description="""Check whether the active project's index exists, how large it is, and how stale it is. Also doubles as the poll target for a background index_directory(wait=false) job.

WHEN TO USE:
- Before the first search_code call in a new session, to confirm a project is indexed
- After index_directory, to confirm the run completed and see resulting counts
- To check index staleness before deciding whether to re-run index_directory
- After index_directory(wait=false), passing its job_id to poll progress

RETURNS:
- job_id passed: job_id, kind (index_directory / auto_reindex / find_connections), target,
  status ("running"/"done"/"error"), elapsed_seconds, and progress (while
  running: phase, done/total, eta_seconds), result (when done) or error
  (when failed)
- always (also without job_id): server_activity: {"state": "idle"} or
  {"state": "busy", "operations": [...]} — what the server is doing now
  (index, auto_reindex, model_load), with phase and progress; an index
  rebuild run by another process (tools/batch_index.py) on the active
  project is listed with external: true and that process's pid and command
- no job_id: index_statistics (total_chunks and, when hybrid search is
  enabled, bm25_documents, dense_vectors, synced), model_information,
  storage_directory, current_project, last_indexed_time (when the indexer
  last ran on the ACTIVE project — from Merkle metadata, updated on every
  re-index; NOT a staleness signal by itself), index_is_current (the
  definitive answer: True/False/null — a content-only Merkle diff against
  the working tree, so a freshly-built index never reads stale just because
  a timestamp is old; null if never indexed or the check failed),
  pending_changes ({added, modified, removed} counts, null alongside
  index_is_current=null). For any other project's freshness without
  switching, use list_projects(check_freshness=True) instead of
  switch_project + get_index_status.""",
        input_schema={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Optional job_id returned by index_directory(wait=false). When set, returns that background job's status instead of the regular index snapshot.",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_get_index_status,
        advanced=False,
    ),
    ToolSpec(
        name="list_projects",
        description="""List every project that has been indexed on this machine, with per-model chunk counts. Use this to find the exact project_path before switch_project.

WHEN TO USE:
- Unsure which projects are indexed or what their exact paths are
- Confirming a project was indexed under the expected name/path
- Checking whether a project has been indexed with more than one embedding model
- Checking any project's index freshness without mutating server state via
  switch_project (get_index_status only reports the ACTIVE project) — pass
  check_freshness=True for the definitive per-model verdict

RETURNS:
- projects: list of {project_name, project_path, project_hash, path_exists,
  models_indexed: [{model, dimension, chunks, created_at, last_indexed_at,
  index_is_current, pending_changes}]}
  NOTE: created_at is when this project/model was FIRST indexed — it is
  frozen at that point and never updated by later re-indexing. It is NOT a
  staleness signal. last_indexed_at (from Merkle metadata, updated on every
  re-index) says only *when* the indexer last ran — also not a staleness
  signal by itself, since an index can be old but still match the tree, or
  young but already behind it. index_is_current/pending_changes are the
  definitive answer — a content-only Merkle diff against the working tree —
  and are ONLY present when check_freshness=True (default False, since it
  scans every project/model's files; about 1-2s for ~16 projects, run in a
  separate process pool). Do not
  infer staleness from created_at or last_indexed_at when index_is_current
  is available.
- current_project: the currently active project path""",
        input_schema={
            "type": "object",
            "properties": {
                "check_freshness": {
                    "type": "boolean",
                    "description": "If true, additionally compute a real index_is_current/pending_changes verdict per model via a Merkle diff against the working tree (default false — a definitive but heavier per-project check; see RETURNS).",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_list_projects,
        advanced=False,
    ),
    ToolSpec(
        name="switch_project",
        description="""Switch the active project so subsequent search_code / find_connections / find_path calls target a different indexed codebase.

WHEN TO USE:
- Multiple projects are indexed and the wrong one is currently active
- Moving on to work on a different codebase in the same session

NOTE: this changes global server state (one active project at a time). On the
HTTP transport this affects all connected clients — verify the active project
with get_index_status if in doubt.

RETURNS:
- success, project (resolved path), indexed (bool)
- warning (if not yet indexed) or message confirming the switch""",
        input_schema={
            "type": "object",
            "properties": {
                "project_path": {
                    "type": "string",
                    "description": "Path to the project directory",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": ["project_path"],
        },
        handler=handle_switch_project,
        advanced=False,
    ),
    ToolSpec(
        name="clear_index",
        description="""Clear the entire search index and metadata for the current project. Deletes ALL dimension indices (768d, 1024d, etc.) and associated Merkle snapshots.

WHEN TO USE:
- Forcing a full rebuild from scratch (e.g. after a config change with no incremental path)
- Recovering from a corrupted or inconsistent index

WHEN NOT TO USE:
- Simply refreshing a stale index — use index_directory (incremental) instead
- Removing a project entirely — use delete_project (also removes project_info.json)

NOTE: this mutates global server state (the active project's index). On the
HTTP transport this affects all connected clients working on that project.

RETURNS:
- success, cleared_models (list of model-dir names whose indices were deleted)
- snapshots_cleared (Merkle snapshot count; omitted when zero)""",
        input_schema={
            "type": "object",
            "properties": {
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_clear_index,
        advanced=True,
    ),
    ToolSpec(
        name="delete_project",
        description="""Safely delete an indexed project and all associated data.

Properly closes database connections before deletion to prevent file lock errors.
Handles deletion of: vector indices (FAISS), metadata databases (SQLite), BM25 indices,
Merkle snapshots, and call graph data.

IMPORTANT: Use this tool instead of manual deletion when the MCP server is running.
If files are locked, they'll be queued for automatic retry on next server startup.

NOTE: this mutates global server state. On the HTTP transport this affects all
connected clients — deleting the active project (with force=True) leaves it
unindexed for everyone until switch_project / index_directory is called again.

RETURNS:
- success (bool): True if fully deleted
- deleted_directories: list of project directories that were removed
- deleted_snapshots: number of Merkle snapshots deleted
- errors: list of any deletion errors (omitted on full success)
- hint: suggestion text when deletion was blocked (e.g. file locks)""",
        input_schema={
            "type": "object",
            "properties": {
                "project_path": {
                    "type": "string",
                    "description": "Absolute path to the project directory to delete",
                },
                "force": {
                    "type": "boolean",
                    **HAND_TYPED["delete_project.force"].schema,
                    "description": "Force delete even if this is the current project (default: False)",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": ["project_path"],
        },
        handler=handle_delete_project,
        advanced=True,
    ),
    ToolSpec(
        name="get_memory_status",
        description="""Get current memory usage status for the index and system.

Shows available RAM/VRAM, current index memory usage, and whether GPU acceleration is active. Useful for monitoring memory consumption and optimizing performance.

RETURNS:
- system_memory: {total_gb, available_gb, used_gb, percent}
- gpu_memory: per-GPU {used_gb, free_gb, utilization_percent, ...}, or
  {"status": "No GPU available"}
- index_memory: {vectors, dimension, estimated_mb}, or {"status": "No index loaded"}
- per_model_vram_mb: VRAM usage per currently loaded embedding model""",
        input_schema={
            "type": "object",
            "properties": {
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_get_memory_status,
        advanced=False,
    ),
    ToolSpec(
        name="cleanup_resources",
        description="""Manually cleanup all resources to free memory.

Forces cleanup of indexes, embedding model(s), and GPU memory. Useful when switching between large projects or when memory is running low.

RETURNS:
- success, message confirming cleanup completed""",
        input_schema={
            "type": "object",
            "properties": {
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_cleanup_resources,
        advanced=False,
    ),
    ToolSpec(
        name="configure_search_mode",
        description="""Configure search mode and hybrid search parameters.

WHEN TO USE:
- Tuning the BM25/dense balance for a codebase where one signal underperforms
- Forcing a single mode (semantic or bm25) instead of hybrid/auto routing

Args:
    search_mode: Default search mode - "hybrid", "semantic", "bm25", or "auto"
    bm25_weight: Weight for BM25 sparse search (0.0 to 1.0)
    dense_weight: Weight for dense vector search (0.0 to 1.0)
    enable_parallel: Enable parallel BM25 + Dense search execution

NOTE: this changes global server config (one active setting at a time). On the
HTTP transport this affects all connected clients — verify with
get_search_config_status if in doubt.

RETURNS:
- success, config: {search_mode, bm25_weight, dense_weight, enable_parallel}""",
        input_schema={
            "type": "object",
            "properties": {
                "search_mode": {
                    "type": "string",
                    "enum": list(SEARCH_MODE_ENUM),
                    **HAND_TYPED["configure_search_mode.search_mode"].schema,
                    "description": 'Default search mode - "hybrid", "semantic", "bm25", or "auto"',
                },
                "bm25_weight": {
                    **CONFIG_BACKED["configure_search_mode.bm25_weight"],
                    "description": "Weight for BM25 sparse search (0.0 to 1.0)",
                },
                "dense_weight": {
                    **CONFIG_BACKED["configure_search_mode.dense_weight"],
                    "description": "Weight for dense vector search (0.0 to 1.0)",
                },
                "enable_parallel": {
                    **CONFIG_BACKED["configure_search_mode.enable_parallel"],
                    "description": "Enable parallel BM25 + Dense search execution",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_configure_search_mode,
        advanced=True,
    ),
    ToolSpec(
        name="get_search_config_status",
        description="""Show the search engine's live configuration — current mode, weights, reranker state, multi-hop settings, and k defaults.

WHEN TO USE:
- Verifying a configure_search_mode / configure_reranking / configure_chunking call took effect
- Checking whether a tool's schema-declared default (e.g. search_code's
  max_age_minutes) matches the server's actual configured value, since
  search_config.json can override factory defaults

RETURNS:
- search_mode, bm25_weight, dense_weight, rrf_k, use_parallel, embedding_model
- auto_reindex_enabled, max_index_age_minutes (deprecated, no effect:
  auto-reindex runs when files changed, whatever the index's age)
- bm25_use_stemming, multi_hop_enabled, multi_hop_count, multi_hop_expansion
- reranker_enabled, reranker_model, reranker_top_k_candidates
- default_k, max_k""",
        input_schema={
            "type": "object",
            "properties": {
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_get_search_config_status,
        advanced=True,
    ),
    ToolSpec(
        name="list_embedding_models",
        description="""List every embedding model available for indexing/search, with dimension, VRAM footprint, context length, and whether it's currently loaded.

WHEN TO USE:
- Choosing a model before the first index_directory on a new project
- Freeing VRAM: check `loaded` to see which models are currently in memory

RETURNS:
- models: list of {name, dimension, description, recommended_batch_size,
  vram_gb, max_context, loaded}
- current_model: the embedding model active for the current project""",
        input_schema={
            "type": "object",
            "properties": {
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_list_embedding_models,
        advanced=True,
    ),
    ToolSpec(
        name="switch_embedding_model",
        description="""Switch to a different embedding model without deleting existing indices.

Per-model indices enable instant switching - if you've already indexed a project with a model, switching back to it requires no re-indexing.

NOTE: this changes global server state (one active model at a time). On the
HTTP transport this affects all connected clients — verify with
get_search_config_status if in doubt.

RETURNS:
- success, old_model, new_model
- message, note (existing indices for other models are preserved per-model)""",
        input_schema={
            "type": "object",
            "properties": {
                "model_name": {
                    "type": "string",
                    "description": 'Model identifier from MODEL_REGISTRY (e.g., "BAAI/bge-m3")',
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": ["model_name"],
        },
        handler=handle_switch_embedding_model,
        advanced=True,
    ),
    ToolSpec(
        name="find_connections",
        description="""Find all code connections to a given symbol.

Discovers code connected to the target symbol through multiple relationship types:
- Direct callers (functions that call this)
- Direct callees (functions this symbol calls — outbound)
- Indirect callers (multi-hop call chain)
- Similar code (semantic similarity)
- Dependency graph visualization

WHEN TO USE:
- Before refactoring or modifying code
- Understanding code relationships and dependencies
- Finding all code connected to a symbol
- Impact assessment for breaking changes

RETURNS (direct_callers / indirect_callers / direct_callees are `calls`-edge
lists only; every other inbound/outbound relationship type — inherits, imports,
uses_type, contains, docked_to, shares_tag, clones, ... — appears solely in its typed
`relationships` section):
- direct_callers: list of chunks that call this symbol, each with
    - chunk_id, file, start/end lines, symbol info
    - confidence: "exact" | "recovered" | "ambiguous"
    - resolver_source: "ast" | "pyan" | "libcst" | "lsp" | "scip" | "scip_macro" |
      "trait_impl" (provenance; trait_impl: the caller is the trait's method, and a call
      through the trait can run this implementation or another one)
    - resolver_confidence: float (0.5–0.98, higher = more trusted)
- direct_callees: list of chunks this symbol calls (outbound), same fields
- caller_confidence / callee_confidence: breakdown (exact/recovered/ambiguous counts)
  (always pre-filter totals — unaffected by hide_ambiguous, so a hidden-edge
  count remains visible), plus unresolved when not 0: calls that hold only a name
  several symbols share; they are counted, not listed
- indirect_callers: multi-hop callers up to max_depth. A call that names only a
  bare symbol (`new`, `push`, `get`) counts for a definition only when no other
  definition shares that name, so callers of every same-named function are not
  reported as callers of this one. confidence is "ambiguous" when any call between
  the caller and this symbol is, not only the caller's own.
- hidden_indirect_callers: how many of them hide_ambiguous left out (absent when 0)
- similar_code: semantically similar implementations
- dependency_graph: DOT-format graph for visualization

BUSY REPLY (not an error): when the analysis takes longer than
MCP_FIND_CONNECTIONS_WAIT_SECONDS (default 20), the reply is status="busy" with
no results: message, server_activity, retry_after_seconds and job_id. The
analysis goes on in the background; poll get_index_status(job_id=...) until
status is "done" (result holds the usual reply). An identical call made meanwhile
shares the same job. Do not repeat the call with other arguments, restart the
server or re-index.

TIME LIMIT: an analysis stops after MCP_FIND_CONNECTIONS_HARD_LIMIT_SECONDS
(default 120). The reply is then partial: truncated=true, depth_reached and
truncation_message. direct_callers are always complete; indirect_callers are
complete only up to depth_reached. Repeat with a smaller max_depth, exclude_dirs
or relationship_types for a complete answer.

CALL-GRAPH ACCURACY:
The call edges are produced by a layered resolver pipeline:
  AST (0.5/0.7) → pyan (0.75) → libcst (0.90) → LSP (0.98)
Higher-confidence resolvers upgrade lower-confidence edges for the same pair.
Install `pip install -e ".[callgraph]"` to enable pyan3 + LibCST resolvers.
`lsp_enabled` is requested by default in call_graph config; basedpyright LSP
resolution no-ops unless `pip install -e ".[lsp]"` is also run — install both
extras to see `resolver_source: "lsp"` edges.""",
        input_schema={
            "type": "object",
            "properties": {
                "chunk_id": {
                    "type": "string",
                    "description": 'Direct chunk_id from search results (preferred for precise lookup). Format: "file.py:10-20:function:name"',
                },
                "symbol_name": {
                    "type": "string",
                    "description": "Symbol name to find: 'name' or 'Type.method' ('Type::method' also works). Use chunk_id when possible. A name that matches nothing returns an error with candidate chunk_ids, never another symbol's connections. A name that several symbols have returns an error with match_count and candidate chunk_ids, and no connections.",
                },
                "max_depth": {
                    "type": "integer",
                    **HAND_TYPED["find_connections.max_depth"].schema,
                    "minimum": 1,
                    "maximum": 5,
                    "description": "Maximum depth for dependency traversal (default: 3, affects indirect callers)",
                },
                "exclude_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Exclude these directories from symbol resolution and caller lookup (e.g., ["tests/"]). Default: None (searches all).',
                },
                "relationship_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Filter to only include specific relationship types (e.g., ["inherits", "imports", "decorates"]). If not provided, all relationship types are included. Valid types: calls, inherits, uses_type, imports, decorates, raises, catches, instantiates, implements, overrides, assigns_to, reads_from, defines_constant, defines_enum_member, defines_class_attr, defines_field, uses_constant, uses_default, uses_global, asserts_type, uses_context_manager, wires_to, docked_to, contains, references_op, binds_to, exports_to, scripted_by, shares_tag, clones. Note: uses_global and asserts_type require entity tracking (enable_entity_tracking, default True) and a reindex to populate on an existing index. contains is a class -> method/function containment edge (from the chunk metadata field parent_chunk_id) and, for TouchDesigner, network/COMP -> operator. The other TouchDesigner network types (wires_to, docked_to, references_op, binds_to, exports_to, scripted_by, shares_tag, clones) only populate when enable_td_network_indexing is on (ADR-0062, default off) and the index contains .tdgraph.json files. clones is COMP -> Clone Master (ADR-0072), only when the source .tox has cloning enabled.',
                },
                "hide_ambiguous": {
                    **CONFIG_BACKED["find_connections.hide_ambiguous"],
                    "description": 'Hide call edges tagged confidence="ambiguous" from direct_callers, direct_callees, and indirect_callers. Omit to use the server\'s configured value (get_search_config_status.hide_ambiguous_edges_default). Display-layer filter only: total_impacted, affected_files, and the caller_confidence/callee_confidence breakdowns remain pre-filter totals, so the ambiguous count stays visible even when the edges are hidden.',
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_find_connections,
        advanced=False,
    ),
    ToolSpec(
        name="find_path",
        description="""Find shortest path between two code entities in the relationship graph.

Traces how two symbols connect through calls, inheritance, imports, or other relationships.

WHEN TO USE:
- Tracing how code element A connects to code element B
- Understanding dependency chains between modules
- Finding call paths from entry points to specific functions
- Analyzing inheritance or import chains

RETURNS:
- Path as sequence of nodes with metadata
- Edge types traversed (calls, inherits, imports, etc.)
- Path length (number of hops)
- via_symbol_name / target_resolved.unresolved: the path ends on a call the index
  could not bind. A bare name ends a path only when no other symbol has it
- ambiguous_calls: only when every path within max_hops needs a call that can mean several
  functions; such an edge has confidence="ambiguous". A path without one wins, also when longer""",
        input_schema={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Source symbol name. Use source_chunk_id for precision. A name that matches nothing, or that several symbols have, returns an error with candidate chunk_ids and no path.",
                },
                "target": {
                    "type": "string",
                    "description": "Target symbol name. Use target_chunk_id for precision. A name that matches nothing, or that several symbols have, returns an error with candidate chunk_ids and no path.",
                },
                "source_chunk_id": {
                    "type": "string",
                    "description": 'Source chunk_id (preferred). Format: "file.py:10-20:function:name"',
                },
                "target_chunk_id": {
                    "type": "string",
                    "description": 'Target chunk_id (preferred). Format: "file.py:10-20:function:name"',
                },
                "max_hops": {
                    "type": "integer",
                    **HAND_TYPED["find_path.max_hops"].schema,
                    "minimum": 1,
                    "maximum": 20,
                    "description": "Maximum path length in edges (default: 10)",
                },
                "edge_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Filter path to only use specific relationship types (e.g., ["calls", "inherits"]). Valid types: calls, inherits, uses_type, imports, decorates, raises, catches, instantiates, implements, overrides, assigns_to, reads_from. If not provided, all relationship types are considered.',
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_find_path,
        advanced=False,
    ),
    ToolSpec(
        name="configure_reranking",
        description="""Configure neural reranker settings.

Args:
    enabled: Enable/disable neural reranking (default: True)
    model_name: Reranker model to use (default: Alibaba-NLP/gte-reranker-modernbert-base).
        Also supports the Jina listwise rerankers jinaai/jina-reranker-v3 and
        jinaai/jina-reranker-v3.5, Qwen/Qwen3-Reranker-0.6B, and BAAI/bge-reranker-v2-m3.
    top_k_candidates: Number of candidates to rerank (default: 30)

NOTE: this changes global server config (one active setting at a time). On the
HTTP transport this affects all connected clients — verify with
get_search_config_status if in doubt.

RETURNS:
- success, config: {enabled, model_name, top_k_candidates, min_vram_gb, batch_size}
- system_message noting changes take effect on the next search""",
        input_schema={
            "type": "object",
            "properties": {
                "enabled": {
                    **CONFIG_BACKED["configure_reranking.enabled"],
                    "description": "Enable/disable neural reranking",
                },
                "model_name": {
                    **CONFIG_BACKED["configure_reranking.model_name"],
                    "description": (
                        "Reranker model name, e.g. "
                        "Alibaba-NLP/gte-reranker-modernbert-base, "
                        "jinaai/jina-reranker-v3, jinaai/jina-reranker-v3.5, "
                        "Qwen/Qwen3-Reranker-0.6B, BAAI/bge-reranker-v2-m3."
                    ),
                },
                "top_k_candidates": {
                    **CONFIG_BACKED["configure_reranking.top_k_candidates"],
                    "description": "Number of candidates to rerank",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_configure_reranking,
        advanced=True,
    ),
    ToolSpec(
        name="configure_chunking",
        description="""Configure code chunking and splitting parameters. Changes are persisted to config; re-index the project to apply them to existing chunks.

WHEN TO USE:
- Tuning chunk granularity (max_chunk_lines, max_split_chars, sizing_mode) for
  a codebase with unusually large or small functions
- Disabling file summaries to speed up indexing on very large repos

Each field's factory default and valid range are documented on its own schema
property below (see this tool's input schema). Live values currently in
effect may differ from factory defaults — check get_search_config_status.

NOTE: this changes global server config (one active setting at a time). On the
HTTP transport this affects all connected clients.

RETURNS:
- success, config: echo of the chunking fields after the patch is applied
- system_message noting that re-indexing is required to apply changes""",
        input_schema={
            "type": "object",
            "properties": {
                "enable_large_node_splitting": {
                    **CONFIG_BACKED["configure_chunking.enable_large_node_splitting"],
                    "description": "Enable/disable AST block splitting for large functions",
                },
                "max_chunk_lines": {
                    **CONFIG_BACKED["configure_chunking.max_chunk_lines"],
                    "description": "Maximum lines per chunk before splitting at AST boundaries",
                },
                "split_size_method": {
                    **CONFIG_BACKED["configure_chunking.split_size_method"],
                    "description": "Size method for splitting - 'lines' or 'characters'",
                },
                "max_split_chars": {
                    **CONFIG_BACKED["configure_chunking.max_split_chars"],
                    "description": "Maximum characters per split chunk",
                },
                "enable_file_summaries": {
                    **CONFIG_BACKED["configure_chunking.enable_file_summaries"],
                    "description": "Enable/disable file-level module summary chunks (A2 feature)",
                },
                "sizing_mode": {
                    **CONFIG_BACKED["configure_chunking.sizing_mode"],
                    "description": "Chunk sizing algorithm: 'fixed' uses static thresholds, 'adaptive' profiles the repo (P75 baseline) and modulates per-function complexity",
                },
                "adaptive_multiplier_max": {
                    **CONFIG_BACKED["configure_chunking.adaptive_multiplier_max"],
                    "description": "T_max multiplier: P75_baseline × this gives the chunk size for low-complexity functions",
                },
                "adaptive_multiplier_min": {
                    **CONFIG_BACKED["configure_chunking.adaptive_multiplier_min"],
                    "description": "T_min multiplier: P75_baseline × this gives the chunk size for high-complexity functions",
                },
                "max_complexity_cap": {
                    **CONFIG_BACKED["configure_chunking.max_complexity_cap"],
                    "description": "Cyclomatic complexity ceiling for Cv normalization — functions above this are treated as maximally complex",
                },
                "glsl_filter_td_prefix": {
                    **CONFIG_BACKED["configure_chunking.glsl_filter_td_prefix"],
                    "description": "Filter TouchDesigner's TD-prefixed shader-include builtins (TDPanelSize, TDOutputSwizzle, ...) out of GLSL call-graph metadata. Disable for non-TouchDesigner GLSL projects where a real user-defined symbol might start with 'TD'.",
                },
                "max_file_size_bytes": {
                    **CONFIG_BACKED["configure_chunking.max_file_size_bytes"],
                    "description": "Files larger than this are skipped by the chunker (never chunked, never indexed). The adaptive-sizing profiler's repo_profiler.MAX_FILE_SIZE_BYTES reads this same field, but only once at import time -- changing it at runtime (e.g. via a live config reload) does not move the profiler's already-frozen constant.",
                },
                "enable_td_network_indexing": {
                    **CONFIG_BACKED["configure_chunking.enable_td_network_indexing"],
                    "description": "Index TouchDesigner network snapshots (.tdgraph.json) as a pseudo-language (ADR-0062). Off by default -- .tdgraph.json is otherwise an unrecognized extension. Re-index the project after enabling to pick up existing files.",
                },
                "enable_wgsl_whole_file": {
                    **CONFIG_BACKED["configure_chunking.enable_wgsl_whole_file"],
                    "description": "Index each WGSL shader (.wgsl) as one whole_file chunk with its full text (ADR-0093). On by default; no tree-sitter grammar parses current WGSL, so there are no function chunks or call edges. Re-index the project after changing it.",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": [],
        },
        handler=handle_configure_chunking,
        advanced=True,
    ),
    ToolSpec(
        name="get_procedural_guidance",
        description="""Look up a stored Procedural Graph (ADR-0074) at an agent's last action and return the nearby transitions as guidance text.

A Procedural Graph is a directed multigraph of actions ("nodes") and transitions ("edges") built by a separate producer tool; each transition carries condition/guidance/pitfalls text. This tool locates the graph at last_action and extracts an h-hop out-neighbourhood -- it never calls an LLM, and the returned text is meant to be appended to the calling agent's own next prompt.

WHEN TO USE:
- After completing a step in a known procedure, to see what to do (or watch out for) next
- Exploring a stored procedure's structure before starting it -- there is no whole-graph *parameter*, but a last_action that misses every node returns located: false plus every transition in the graph

WHEN NOT TO USE:
- last_action is not from the procedure's own closed vocabulary — a miss is reported (located: false) rather than guessed at; no fuzzy matching is attempted
- Editing the graph itself (use edit_procedural_graph)

RETURNS:
- graph: the graph name echoed back
- last_action, located (bool: whether last_action matched a node), hops (actual value used, clamped to 1-4)
- node_count, edge_count (edges in this response)
- guidance: plain-text block -- one header line, then one line per transition with its condition/guidance/pitfalls fields ("-" for an empty field)""",
        input_schema={
            "type": "object",
            "properties": {
                "graph": {
                    "type": "string",
                    "description": "Stored procedural graph name (as imported by scripts/import_procedural_graph.py)",
                },
                "last_action": {
                    "type": "string",
                    "description": "The agent's last completed action, as an exact node id from the procedure's closed vocabulary",
                },
                "hops": {
                    "type": "integer",
                    **HAND_TYPED["get_procedural_guidance.hops"].schema,
                    "minimum": 1,
                    "maximum": 4,
                    "description": "How many BFS levels of out-edges to extract from last_action (default: 2, clamped to 1-4)",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": ["graph", "last_action"],
        },
        handler=handle_get_procedural_guidance,
        advanced=True,
    ),
    ToolSpec(
        name="edit_procedural_graph",
        description="""Apply a typed, validated edit to a stored Procedural Graph (ADR-0074): add/delete nodes, add/delete transitions.

Every phase (delete_edges, delete_nodes, add_nodes, add_edges) runs in full and the graph is re-validated as a whole afterward -- deleting an absent node/edge or adding an already-present one is reported as an error, not silently ignored. The edit is only ever written to disk when it is both valid and dry_run is false; an invalid edit is never written regardless of dry_run.

WHEN TO USE:
- Correcting or extending a stored procedure's transitions (e.g. updating guidance/pitfalls text -- delete then re-add the same transition)
- Trying a candidate edit safely first (dry_run defaults to true)

WHEN NOT TO USE:
- Creating a new graph from scratch (use scripts/import_procedural_graph.py)
- Renaming a transition's Phi text in place — there is no "modify" verb; delete the old (src, relation, dst) and add it back with new text

RETURNS:
- graph: the graph name echoed back
- dry_run, valid, errors (list, empty on success), applied ({add_nodes, delete_nodes, add_edges, delete_edges} counts)
- node_count, edge_count reflecting the edited graph when valid, the original graph when not
- committed: true only when valid and dry_run is false""",
        input_schema={
            "type": "object",
            "properties": {
                "graph": {
                    "type": "string",
                    "description": "Stored procedural graph name to edit",
                },
                "edit": {
                    "type": "object",
                    "description": (
                        "All four keys are optional; unknown keys are an error. "
                        "add_nodes: list of {id: string}. "
                        "delete_nodes: list of node id strings (also drops their incident edges). "
                        "add_edges: list of {src, dst, relation, condition, guidance, pitfalls} (all strings). "
                        "delete_edges: list of {src, dst, relation} (identifies the transition to remove)."
                    ),
                    "properties": {
                        "add_nodes": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {
                                        "type": "string",
                                        "pattern": NODE_ID_PATTERN.pattern,
                                    },
                                },
                                "required": ["id"],
                                "additionalProperties": False,
                            },
                            "description": "Nodes to add: [{id: string}, ...]",
                        },
                        "delete_nodes": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Node ids to delete (their incident edges are dropped too)",
                        },
                        "add_edges": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "src": {"type": "string"},
                                    "dst": {"type": "string"},
                                    "relation": {
                                        "type": "string",
                                        "enum": list(PG_RELATIONS),
                                    },
                                    "condition": {"type": "string"},
                                    "guidance": {"type": "string"},
                                    "pitfalls": {"type": "string"},
                                },
                                "required": [
                                    "src",
                                    "dst",
                                    "relation",
                                    "condition",
                                    "guidance",
                                    "pitfalls",
                                ],
                                "additionalProperties": False,
                            },
                            "description": "Transitions to add: [{src, dst, relation, condition, guidance, pitfalls}, ...] (all string fields)",
                        },
                        "delete_edges": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "src": {"type": "string"},
                                    "dst": {"type": "string"},
                                    "relation": {
                                        "type": "string",
                                        "enum": list(PG_RELATIONS),
                                    },
                                },
                                "required": ["src", "dst", "relation"],
                                "additionalProperties": False,
                            },
                            "description": "Transitions to delete: [{src, dst, relation}, ...]",
                        },
                    },
                    "additionalProperties": False,
                },
                "dry_run": {
                    "type": "boolean",
                    **HAND_TYPED["edit_procedural_graph.dry_run"].schema,
                    "description": "When true (default), validate and report the edit without writing it to disk",
                },
                "output_format": {**OUTPUT_FORMAT_PROPERTY},
            },
            "required": ["graph", "edit"],
        },
        handler=handle_edit_procedural_graph,
        advanced=True,
    ),
)
"""All 20 tool specs, in published-schema order (matches the former
TOOL_REGISTRY key order)."""


TOOL_DISPATCH: dict[str, Callable[[dict], Awaitable[dict | list]]] = {
    s.name: s.handler for s in TOOL_SPECS
}
"""name -> handler, derived from TOOL_SPECS. Used by handle_call_tool
(server.py) and the HTTP switch_project route."""

TOOL_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    s.name: s.input_schema for s in TOOL_SPECS
}
"""name -> published inputSchema, derived from TOOL_SPECS. Used by
handle_call_tool to name missing required arguments before dispatch."""

ADVANCED_TOOLS: frozenset[str] = frozenset(s.name for s in TOOL_SPECS if s.advanced)
"""Tools gated behind MCP_EXPOSE_ADVANCED_TOOLS (default: hidden from
list_tools). Derived from each row's advanced= flag — see module docstring
for the tool-count budget this protects."""


def build_tool_list(
    include_advanced: bool | None = None,
    allowlist: frozenset[str] | None = None,
) -> list[Tool]:
    """Build the MCP Tool list from TOOL_SPECS.

    Args:
        include_advanced: Whether to include ADVANCED_TOOLS. Defaults to the
            MCP_EXPOSE_ADVANCED_TOOLS environment variable (see module docstring)
            when None. Pass explicitly (e.g. from tests) to override.
        allowlist: Restrict the result to these tool names. Defaults to the
            MCP_TOOL_ALLOWLIST environment variable (see module docstring) when
            None. Pass an explicit frozenset (e.g. from tests) to override.
    """
    if include_advanced is None:
        include_advanced = _advanced_tools_enabled()
    if allowlist is None:
        allowlist = _tool_allowlist()

    return [
        Tool(name=s.name, description=s.description, input_schema=s.input_schema)
        for s in TOOL_SPECS
        if (include_advanced or not s.advanced)
        and (allowlist is None or s.name in allowlist)
    ]


__all__ = [
    "ToolSpec",
    "TOOL_SPECS",
    "TOOL_DISPATCH",
    "TOOL_INPUT_SCHEMAS",
    "ADVANCED_TOOLS",
    "build_tool_list",
    *(s.handler.__name__ for s in TOOL_SPECS),
]
