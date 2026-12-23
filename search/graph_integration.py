"""Graph integration layer for call graph storage operations."""

import ast
import logging
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, NamedTuple


# Import graph storage for call graph
try:
    from graph.graph_storage import CodeGraphStorage

    GRAPH_STORAGE_AVAILABLE = True
except ImportError:
    GRAPH_STORAGE_AVAILABLE = False
    CodeGraphStorage = None

from chunking.language_registry import PSEUDO_LANGUAGES
from chunking.relationships.relationship_types import RelationshipEdge, RelationshipType
from graph.schema import (
    EDGE_ATTR_CONFIDENCE,
    EDGE_ATTR_LINE,
    EDGE_ATTR_TYPE,
    NODE_ATTR_LANGUAGE,
    is_phantom_node,
)
from search.chunk_id import is_chunk_id as _is_chunk_id
from search.config import get_search_config
from search.graph_view import GraphView
from utils.path_utils import normalize_path


def _chunk_line_span(chunk_id: str) -> tuple[int, int] | None:
    """``(start, end)`` from a chunk id's ``"start-end"`` segment, or None."""
    parts = chunk_id.split(":")
    if len(parts) >= 2:
        start, _, end = parts[1].partition("-")
        try:
            return int(start), int(end or start)
        except ValueError:
            return None
    return None


def _rust_call_segments(
    callee_name: str, callee_qualified: str | None
) -> list[str] | None:
    """A Rust plain or path call's ``::`` segments, generic arguments removed.

    ``Vec::<u8>::new`` -> ``["Vec", "new"]``. None for a qualified-self path
    (``<T as Trait>::m``), which only type information can resolve.
    """
    if not callee_qualified:
        return [callee_name]
    if callee_qualified.startswith("<"):
        return None
    text, depth, out = callee_qualified, 0, []
    for ch in text:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif depth == 0:
            out.append(ch)
    segments = [s.strip() for s in "".join(out).split("::")]
    return [s for s in segments if s] or None


class _RustUsePass:
    """One build's Rust use-path decisions (ADR-0091 "D").

    :meth:`decide` returns None to leave a call to today's resolution, or
    ``(resolution, targets)``: an empty ``targets`` refuses the call (only the
    bare-name phantom edge stays), one target is an exact edge, several are
    ambiguous edges among the module-narrowed candidates only.
    """

    def __init__(
        self, fanout_cap: int, rust_chunks: dict[str, tuple[str, int, int, str]]
    ) -> None:
        from search.rust_module_index import RustModuleIndex

        self.index = RustModuleIndex()
        self.rust_chunks = rust_chunks
        self.fanout_cap = fanout_cap
        self.counts = dict.fromkeys(
            ("resolved", "fallback", "refused_external", "internal_missing", "unknown"),
            0,
        )
        self._started = time.perf_counter()

    def decide(
        self,
        caller_file: str,
        line: int,
        callee_name: str,
        callee_qualified: str | None,
        name_to_chunk_ids: dict[str, list[str]],
    ) -> tuple[str, list[str]] | None:
        rust_chunks = self.rust_chunks
        segments = _rust_call_segments(callee_name, callee_qualified)
        if segments is None or not line:
            self.counts["unknown"] += 1
            return None
        resolution = self.index.resolve(caller_file, line, segments)
        if resolution.kind == "external":
            self.counts["refused_external"] += 1
            return "rust_use", []
        if resolution.kind != "internal" or resolution.item is None:
            self.counts["unknown"] += 1
            return None
        if not resolution.rest:
            return self._free_item(resolution, name_to_chunk_ids, rust_chunks)
        if len(resolution.rest) == 1:
            return self._type_member(resolution, name_to_chunk_ids, rust_chunks)
        self.counts["unknown"] += 1
        return None

    def _free_item(self, resolution, name_to_chunk_ids, rust_chunks):
        candidates = [
            cid
            for cid in name_to_chunk_ids.get(resolution.item, ())
            if cid in rust_chunks and rust_chunks[cid][3] != "method"
        ]
        spans = self.index.module_spans(resolution)
        in_module = [
            cid for cid in candidates if self._in_spans(rust_chunks[cid], spans)
        ]
        if in_module:
            return self._pick("resolved", "rust_use", in_module)
        crate_files = self.index.crate_files(resolution)
        in_crate = [
            cid
            for cid in candidates
            if self.index.normalize(rust_chunks[cid][0]) in crate_files
        ]
        if len(in_crate) == 1:
            self.counts["fallback"] += 1
            return "rust_use_fallback", in_crate
        self.counts["internal_missing"] += 1
        return "rust_use", []

    def _type_member(self, resolution, name_to_chunk_ids, rust_chunks):
        key = f"{resolution.item}::{resolution.rest[0]}"
        candidates = [
            cid for cid in name_to_chunk_ids.get(key, ()) if cid in rust_chunks
        ]
        for files in (
            self.index.crate_files(resolution),
            self.index.impl_crate_files(resolution),
        ):
            hits = [
                c
                for c in candidates
                if self.index.normalize(rust_chunks[c][0]) in files
            ]
            if hits:
                return self._pick("resolved", "rust_use", hits)
        self.counts["internal_missing"] += 1
        return "rust_use", []

    def _pick(
        self, counter: str, resolution: str, ids: list[str]
    ) -> tuple[str, list[str]]:
        self.counts[counter] += 1
        unique = sorted(set(ids))
        return resolution, unique[: self.fanout_cap]

    def _in_spans(self, chunk: tuple[str, int, int, str], spans) -> bool:
        """Whether the chunk is a direct member of one of the module spans.

        Tests the end line: a chunk starts at its attributes and comments
        (ADR-0095), so an inline `mod` chunk starts above its own hole.
        """
        file = self.index.normalize(chunk[0])
        line = chunk[2]
        for span in spans:
            if (
                span.file == file
                and span.start <= line <= span.end
                and not any(lo <= line <= hi for lo, hi in span.holes)
            ):
                return True
        return False

    def log(self, logger: logging.Logger) -> None:
        c = self.counts
        logger.info(
            "[RUST_USE] resolved=%d fallback=%d refused_external=%d "
            "internal_missing=%d unknown=%d files_parsed=%d secs=%.1f",
            c["resolved"],
            c["fallback"],
            c["refused_external"],
            c["internal_missing"],
            c["unknown"],
            self.index.files_parsed,
            time.perf_counter() - self._started,
        )


def _chunk_tail_name(chunk_id: str) -> str:
    """Last name in a chunk id's symbol segment: ``...:method:Engine.run`` -> ``run``."""
    symbol = chunk_id.rsplit(":", 1)[-1]
    return symbol.rsplit(".", 1)[-1]


# SCIP edges: compiler-resolved targets, below LSP's 0.98 because the join to a
# tree-sitter call site is by line and name, not by column.
_SCIP_RESOLVER_CONFIDENCE = 0.95


class _RustScipPass:
    """One build's Rust SCIP decisions (ADR-0092 "E", opt-in).

    Reads ``<storage>/scip/refs.sqlite`` (``search.scip_refs``). :meth:`decide`
    returns None to hand a call to D and the name-only tier, or
    ``("scip", targets)``: one target is an exact edge, no target refuses the
    call (only the bare-name phantom edge stays).
    """

    def __init__(
        self, refs: Any, rust_chunks: dict[str, tuple[str, int, int, str]]
    ) -> None:
        self.refs = refs
        self.rust_chunks = rust_chunks
        self._by_file: dict[str, list[tuple[int, int, str]]] | None = None
        outcomes = (
            "resolved",
            "refused_external",
            "no_ref",
            "no_doc",
            "multi",
            "dup_def",
            "stale_caller",
            "stale_def",
            "unmapped",
        )
        self.counts = dict.fromkeys(outcomes, 0)
        # Macro call candidates are counted apart, so `counts` keeps meaning
        # "tree-sitter call sites" (ADR-0092 amendment).
        self.macro_counts = dict.fromkeys(outcomes, 0)
        # Files whose hash no longer matches the manifest, for the stale warning.
        self._stale_files: set[str] = set()
        # Hashed files with no rows (uncovered: not a Cargo workspace member).
        self._uncovered_files: set[str] = set()
        self._started = time.perf_counter()

    @classmethod
    def open(
        cls,
        scip_dir: Path,
        rust_chunks: dict[str, tuple[str, int, int, str]],
        logger: logging.Logger,
    ) -> "_RustScipPass | None":
        from search.scip_refs import ScipRefs

        refs = ScipRefs.open(scip_dir)
        if refs is None:
            logger.info(
                "[RUST_SCIP] no SCIP table at %s; run tools/scip_index.py", scip_dir
            )
            return None
        return cls(refs, rust_chunks)

    def decide(
        self, caller_file: str, line: int, callee_name: str, *, in_macro: bool = False
    ) -> tuple[str, list[str]] | None:
        """Decide one Rust call; ``in_macro`` counts it in ``macro_counts``."""
        counts = self.macro_counts if in_macro else self.counts
        refs = self.refs
        caller = refs.relative(caller_file)
        # Before the freshness check: a new SCIP run cannot cover an uncovered
        # file, so an edit to it must not count toward the stale warning.
        if (
            caller is not None
            and line
            and refs.is_hashed(caller)
            and not refs.has_rows(caller)
        ):
            counts["no_doc"] += 1
            self._uncovered_files.add(caller)
            return None
        if caller is None or not line or not refs.is_fresh(caller):
            counts["stale_caller"] += 1
            if caller is not None and line:
                self._stale_files.add(caller)
            return None
        hits = refs.refs_at(caller, line, callee_name)
        if not hits:
            counts["no_ref"] += 1
            return None
        if len({hit[0] for hit in hits}) > 1:
            counts["multi"] += 1
            return None
        definitions = hits[0][1]
        if not definitions:
            counts["refused_external"] += 1
            return "scip", []
        if len(definitions) > 1:
            # One symbol string, several targets (each tests/*.rs is its own
            # crate): only the caller's own file is known to be the right one.
            definitions = tuple(d for d in definitions if d[0] == caller)
            if len(definitions) != 1:
                counts["dup_def"] += 1
                return None
        def_file, def_line = definitions[0]
        if not refs.is_fresh(def_file):
            counts["stale_def"] += 1
            self._stale_files.add(def_file)
            return None
        target = self._chunk_at(def_file, def_line, callee_name)
        if target is None:
            counts["unmapped"] += 1
            return None
        counts["resolved"] += 1
        return "scip", [target]

    def _chunk_at(self, def_file: str, def_line: int, name: str) -> str | None:
        """Innermost Rust chunk named ``name`` whose span holds ``def_line``."""
        if self._by_file is None:
            by_file: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
            for cid, (file, start, end, _kind) in self.rust_chunks.items():
                relative = self.refs.relative(file)
                if relative is not None:
                    by_file[relative].append((start, end, cid))
            self._by_file = by_file
        best: tuple[int, str] | None = None
        for start, end, cid in self._by_file.get(def_file, ()):
            if start <= def_line <= end and _chunk_tail_name(cid) == name:
                size = end - start
                if (
                    best is None
                    or size < best[0]
                    or (size == best[0] and cid < best[1])
                ):
                    best = (size, cid)
        return best[1] if best else None

    def log(self, logger: logging.Logger) -> None:
        c = self.counts
        logger.info(
            "[RUST_SCIP] resolved=%d refused_external=%d no_ref=%d no_doc=%d (%d files) "
            "multi=%d dup_def=%d stale_caller=%d stale_def=%d unmapped=%d secs=%.1f",
            c["resolved"],
            c["refused_external"],
            c["no_ref"],
            c["no_doc"],
            len(self._uncovered_files),
            c["multi"],
            c["dup_def"],
            c["stale_caller"],
            c["stale_def"],
            c["unmapped"],
            time.perf_counter() - self._started,
        )
        # The counters give call counts; this line says the table needs a
        # refresh, once per build, when stale calls pass 10% of the decisions
        # a table could make (calls in uncovered files are left out).
        total = sum(c.values()) - c["no_doc"]
        if total and (c["stale_caller"] + c["stale_def"]) * 10 > total:
            logger.warning(
                "[RUST_SCIP] SCIP table is stale for %d files; run Make SCIP Index",
                len(self._stale_files),
            )
        m = self.macro_counts
        if any(m.values()):
            logger.info(
                "[RUST_SCIP_MACRO] candidates=%d resolved=%d refused_external=%d "
                "no_ref=%d no_doc=%d multi=%d dup_def=%d stale_caller=%d "
                "stale_def=%d unmapped=%d",
                sum(m.values()),
                m["resolved"],
                m["refused_external"],
                m["no_ref"],
                m["no_doc"],
                m["multi"],
                m["dup_def"],
                m["stale_caller"],
                m["stale_def"],
                m["unmapped"],
            )

    def close(self) -> None:
        self.refs.close()


def _chunk_start_line(chunk_id: str) -> int:
    """Start line parsed from a chunk id's ``"start-end"`` segment.

    Returns a large sentinel when the id has no parseable span so such ids
    sort last (used to pick a file's entry chunk / a split function's first
    block).
    """
    parts = chunk_id.split(":")
    if len(parts) >= 2:
        try:
            return int(parts[1].split("-")[0])
        except (ValueError, IndexError):
            pass
    return 2**31


def _is_file_scripted_by(metadata: "dict[str, Any] | None") -> bool:
    """True for a TD ``scripted_by`` edge that joins a DAT to its synced file."""
    meta = metadata or {}
    return meta.get("td_edge_type") == "scripted_by" and meta.get("via") == "file"


def is_pseudo_language_node(storage: Any, chunk_id: str) -> bool:
    """True when *chunk_id* is a graph node in a pseudo-language (``td_network``).

    Goes through ``storage.get_node_language`` so any storage-like object
    (including test doubles without a real NetworkX graph) can be queried;
    unknown nodes and storages without the accessor are treated as real code.
    """
    getter = getattr(storage, "get_node_language", None)
    if getter is None:
        return False
    return getter(chunk_id) in PSEUDO_LANGUAGES


def prefer_real_language_nodes(storage: Any, chunk_ids: list[str]) -> list[str]:
    """Stable-sort *chunk_ids* so pseudo-language nodes come last.

    Used by the lenient (user-facing) symbol resolvers: a TD operator named
    ``view`` stays reachable, but a Python ``view`` wins when both exist.
    """
    return sorted(chunk_ids, key=lambda cid: is_pseudo_language_node(storage, cid))


def is_chunk_id(node_id: str) -> bool:
    """Check if a graph node ID is a real chunk ID (not a bare symbol name).

    Real chunk IDs have format: "file.py:10-20:function:name" (3+ colons).
    Symbol names: "Exception", "login" (0-2 colons).

    Args:
        node_id: Graph node identifier to check

    Returns:
        True if node_id is a valid chunk ID, False if it's a bare symbol
    """
    return _is_chunk_id(node_id)


def _qualified_to_file_suffix(
    callee_qualified: str | None, caller_file: str
) -> str | None:
    """Convert a dotted qualified callee name into a project-relative
    ``.py`` file-path suffix, so ``_resolve_call_target`` can scope-match
    candidates by the file the caller's own import actually points at.

    Absolute imports (``pkg.mod.symbol``) resolve directly: the last dotted
    segment is the imported symbol, the rest is the module path
    (``pkg/mod.py``). Relative imports (``.mod.symbol``, ``..pkg.mod.symbol``)
    resolve relative to the caller's own directory: each leading dot beyond
    the first walks up one directory from ``caller_file``'s directory.

    Returns None when the suffix can't be derived: no qualified name, a
    single-segment absolute import (no module/symbol split, e.g. an aliased
    ``import os as o``), or a relative level that walks above the caller's
    own directory depth.
    """
    if not callee_qualified:
        return None

    # Count leading dots to determine the relative level (0 = absolute).
    level = 0
    while level < len(callee_qualified) and callee_qualified[level] == ".":
        level += 1
    rest = callee_qualified[level:]
    if not rest:
        return None

    caller_norm = normalize_path(caller_file)
    dir_parts = caller_norm.rsplit("/", 1)[0].split("/") if "/" in caller_norm else []

    if level == 0:
        # Absolute: "pkg.mod.symbol" -> module "pkg.mod", trailing "symbol".
        module_part, sep, _symbol = rest.rpartition(".")
        if not sep:
            return None  # single segment: can't split module from symbol
        return normalize_path(module_part.replace(".", "/") + ".py")

    # Relative: `level` leading dots; level-1 is how many directories to walk
    # up from the caller's own directory (mirrors Python's import semantics).
    up_levels = level - 1
    if up_levels > len(dir_parts):
        return None
    if up_levels:
        dir_parts = dir_parts[: len(dir_parts) - up_levels]

    module_part, sep, _symbol = rest.rpartition(".")
    if not sep:
        # Bare single segment after the dots ("from . import helper" ->
        # ".helper"): the segment itself is the submodule name.
        module_part = rest

    suffix_parts = (
        [*dir_parts, module_part.replace(".", "/")] if module_part else dir_parts
    )
    if not suffix_parts:
        return None
    return normalize_path("/".join(suffix_parts) + ".py")


def _file_suffix_matches(chunk_id: str, suffix: str) -> bool:
    """Return True when a chunk_id's file portion and a derived file suffix
    refer to the same file, anchored on directory boundaries.

    Handles the absolute-vs-relative path mismatch between ``caller_file``
    (often the ABSOLUTE OS path — see ``ChunkMetadata.file_path``) and
    chunk_id file portions (always project-relative): one side may be a
    longer, absolute-rooted path while the other is the bare relative file.
    Matching is boundary-anchored on ``/`` so "auth.py" never matches inside
    "oauth.py" (mirrors ``utils.path_utils.path_matches``'s exact-equality
    design, widened to a directory-boundary suffix check since one side here
    is a derived path, not a literal target set).
    """
    file_portion = normalize_path(chunk_id.split(":", 1)[0])
    suffix_norm = normalize_path(suffix)
    if file_portion == suffix_norm:
        return True
    return file_portion.endswith("/" + suffix_norm) or suffix_norm.endswith(
        "/" + file_portion
    )


def _rust_qualified_resolved(
    callee_qualified: str | None, name_to_chunk_ids: dict[str, list[str]]
) -> bool:
    """True when a Rust method call's ``callee_qualified`` text is itself a
    unique key in ``name_to_chunk_ids`` -- i.e. the qualified-first branch in
    ``_resolve_call_target`` (Wall-2 item 3) would resolve it.

    Mirrors that branch's own lookup+uniqueness check rather than changing
    ``_resolve_call_target``'s return contract to also report *how* a match
    was found: the two call sites (confidence tagging here, resolution
    there) both need the same yes/no answer to the same question, and a
    small duplicated lookup is simpler than threading resolution provenance
    back through a function whose only other caller only ever wants the
    chunk id.

    This is the Rust analogue of ADR-0060's blanket
    ``is_method_call and language in _C_FAMILY_LANGUAGES`` downgrade, except
    inverted: `self.m()` is type-scoped at parse time (the enclosing
    ``impl``'s type is baked into ``callee_qualified`` by
    ``RustChunker._dispatch_call_site``), so a Rust method call that
    resolves through its qualified spelling is genuinely exact, not a
    name-only guess. Every other Rust method call (a non-``self`` receiver,
    or a ``self``-receiver whose qualified spelling didn't uniquely match)
    still gets the same "ambiguous" downgrade C-family gets unconditionally.
    """
    if not callee_qualified:
        return False
    candidates = name_to_chunk_ids.get(callee_qualified)
    return bool(candidates and len(candidates) == 1)


# Semantic chunk types that can have relationships
# Based on Codanna's approach: index ALL semantic symbols
SEMANTIC_TYPES = (
    "function",
    "method",
    "decorated_definition",
    "class",
    "struct",
    "interface",
    "enum",
    "trait",
    "impl",
    "constant",
    "variable",
    "merged",  # Sibling chunks combined during chunking (legacy, pre-existing indices)
    "split_block",  # Large node split blocks (AST block splitting)
    "operator",  # TouchDesigner network operator (ADR-0062, Part C)
    "network",  # TouchDesigner network/COMP summary chunk (ADR-0062, Part C)
)

# Common Python method/attribute names that are almost certainly stdlib
# or built-in targets when the project itself does not define them.
# We drop these ONLY when `name_to_chunk_ids` has no matching project chunk.
# If the project defines its own `get`, `format`, etc., the edge is kept.
_COMMON_METHODS: frozenset[str] = frozenset(
    {
        "append",
        "extend",
        "get",
        "items",
        "keys",
        "values",
        "split",
        "join",
        "strip",
        "replace",
        "format",
        "lower",
        "upper",
    }
)

# Languages that get the C-family Wall-2 treatment (separator-agnostic
# indexing, prefer-definition disambiguation, the STL/idiom blocklist
# below). `.cu`/`.cuh` route to the "cpp" grammar (language_registry.py's
# EXT_TO_LANGUAGE), so there is no separate "cu" key to add here.
_C_FAMILY_LANGUAGES: frozenset[str] = frozenset({"c", "cpp"})

# Languages that get the Rust Wall-2 treatment (qualified-callee-first
# lookup, the std/core idiom blocklist below, the shared ambiguous fan-out
# cap). Deliberately its own frozenset, not merged into `_C_FAMILY_LANGUAGES`:
# Rust's confidence-tagging rule (Wall-2 item 6, `_rust_qualified_resolved`)
# diverges from C-family's blanket method-call downgrade, so every gate
# needs to distinguish the two families even where the *treatment* happens
# to be identical (e.g. separator-agnostic indexing, the fan-out cap).
_RUST_LANGUAGES: frozenset[str] = frozenset({"rust"})

# Language groups (CONTEXT.md "Language group"): languages whose code can call
# each other directly. A language not listed here is a group of its own.
_LANGUAGE_GROUPS: dict[str, str] = {
    "c": "c_family",
    "cpp": "c_family",
    "javascript": "js_ts",
    "typescript": "js_ts",
    "tsx": "js_ts",
}

# Real cross-group call pairs (caller group, callee group) to keep, e.g. a
# Python package that loads a Rust extension through pyo3. Empty on purpose:
# no measured case exists yet (hyprzero and twozero-dev 2026-11-24 had 0 real
# edges in 427 checked). Adding a pair needs that kind of evidence.
_CROSS_GROUP_CALL_ALLOWLIST: frozenset[tuple[str, str]] = frozenset()


def _language_group(language: str | None) -> str:
    """Return the language group of *language* (itself when not grouped)."""
    lang = language or ""
    return _LANGUAGE_GROUPS.get(lang, lang)


def _call_target_map(
    name_maps: dict[str, defaultdict[str, list[str]]], caller_language: str | None
) -> dict[str, list[str]]:
    """Return the name map a call from *caller_language* may resolve against.

    The caller's own group map, plus any allowlisted callee groups. A read-only
    lookup view: the per-group maps themselves are never mutated here.
    """
    group = _language_group(caller_language)
    extra = [
        callee for caller, callee in _CROSS_GROUP_CALL_ALLOWLIST if caller == group
    ]
    own: dict[str, list[str]] = name_maps.get(group) or {}
    if not extra:
        return own
    merged: dict[str, list[str]] = {name: list(ids) for name, ids in own.items()}
    for callee_group in extra:
        for name, ids in (name_maps.get(callee_group) or {}).items():
            merged.setdefault(name, []).extend(ids)
    return merged


# C-family sibling of `_COMMON_METHODS`: STL container/smart-pointer/idiom
# member names that are almost certainly library targets (std::vector,
# std::string, std::unique_ptr, std::atomic, std::map, ...) when the
# project itself defines no symbol of that name. Same "unless the project
# defines it" rule as `_COMMON_METHODS` -- see `_resolve_call_target`.
_C_FAMILY_COMMON_MEMBERS: frozenset[str] = frozenset(
    {
        "size",
        "data",
        "empty",
        "push_back",
        "pop_back",
        "begin",
        "end",
        "c_str",
        "load",
        "store",
        "clear",
        "find",
        "contains",
        "assign",
        "insert",
        "erase",
        "reset",
        "get",
        "at",
        "count",
        "length",
    }
)

# Rust sibling of `_C_FAMILY_COMMON_MEMBERS`: std/core trait-method and
# collection-idiom names (`Iterator`, `Option`/`Result`, `Vec`/`String`,
# `Clone`/`Into`) that are almost certainly library targets when the
# project itself defines no symbol of that name. Same "unless the project
# defines it" rule as `_COMMON_METHODS`/`_C_FAMILY_COMMON_MEMBERS` -- see
# `_resolve_call_target`.
_RUST_COMMON_MEMBERS: frozenset[str] = frozenset(
    {
        "clone",
        "unwrap",
        "unwrap_or",
        "unwrap_or_else",
        "unwrap_or_default",
        "expect",
        "map",
        "map_err",
        "and_then",
        "iter",
        "iter_mut",
        "into_iter",
        "collect",
        "into",
        "as_ref",
        "as_str",
        "as_slice",
        "to_string",
        "to_owned",
        "len",
        "is_empty",
        "push",
        "pop",
        "get",
        "get_mut",
        "insert",
        "remove",
        "contains",
        "contains_key",
        "clear",
    }
)

# File extensions that hold a C/C++ definition rather than a declaration --
# used by prefer-definition disambiguation (Wall-2 item 4).
_C_FAMILY_SOURCE_EXTENSIONS: frozenset[str] = frozenset({".cpp", ".cc", ".cxx", ".cu"})


def _is_c_family_source_file(chunk_id: str) -> bool:
    """True when a chunk_id's file portion has a C/C++ *source* (not header)
    extension -- ``.cpp``/``.cc``/``.cxx``/``.cu`` vs. ``.h``/``.hpp``/etc.

    Used by prefer-definition disambiguation: a symbol declared in a header
    and defined in its matching source file should resolve to the
    definition, which carries the body and thus the outbound call edges.
    """
    file_portion = chunk_id.split(":", 1)[0]
    suffix = Path(file_portion).suffix.lower()
    return suffix in _C_FAMILY_SOURCE_EXTENSIONS


class _BuildSpec(NamedTuple):
    """Normalised, input-type-agnostic spec for a single chunk in a two-pass build.

    Produced by :meth:`GraphIntegration._make_spec_from_embedding` and
    :meth:`GraphIntegration._make_spec_from_chunk`; consumed by
    :meth:`GraphIntegration._two_pass_build`.  All fields are already resolved
    to the types that the graph-storage API expects — no isinstance checks or
    dict-vs-object branches inside the builder.
    """

    chunk_id: str
    name: str  # "unknown" when the original was missing/empty
    chunk_type: str
    file_path: str
    language: str
    parent_name: str | None
    calls: (
        list  # list[dict]: callee_name, line_number, is_method_call, callee_qualified
    )
    relationships: list  # list[RelationshipEdge] — already constructed
    parent_chunk_id: str | None = None  # enclosing class chunk id (methods only)


def _containment_edge(parent_chunk_id: str, chunk_id: str) -> RelationshipEdge:
    """``contains`` edge from an enclosing class chunk to its member chunk.

    Derived from the chunker's ``parent_chunk_id`` (set on ``method``/
    ``function`` chunks nested in a class -- see
    ``MultiLanguageChunker._resolve_parent_chunk_id``), which reaches the
    graph layer in every chunk's metadata but was consumed only by
    ``include_parent`` retrieval. Without it the graph had no class->method
    path at all, so ``find_path`` could not walk class -> method (nor
    operator -> scripted_by -> class -> method for TD-synced scripts).
    ``add_relationship_edge`` takes the target verbatim, so the edge lands on
    the real class node, or on a phantom that ``add_node`` promotes when the
    class chunk arrives later in the batch.
    """
    return RelationshipEdge(
        source_id=parent_chunk_id,
        target_name=chunk_id,
        relationship_type=RelationshipType.CONTAINS,
        line_number=_chunk_start_line(chunk_id),
        confidence=1.0,
        metadata={"via": "parent_chunk_id", "resolver_source": "chunker"},
    )


class GraphIntegration:
    """Wrapper for call graph storage operations.

    This class isolates all graph-related logic from CodeIndexManager,
    providing a clean interface for graph operations.
    """

    def __init__(self, project_id: str | None, storage_dir: Path) -> None:
        """Initialize graph storage if available.

        Args:
            project_id: Unique project identifier for graph storage
            storage_dir: Directory where index is stored (graph will be in parent dir)
        """
        self._setup_from_storage(None)

        if GRAPH_STORAGE_AVAILABLE and project_id:
            try:
                # Store graph in same directory as vector index
                graph_dir = storage_dir.parent
                # pyrefly: ignore [not-callable]
                self.storage = CodeGraphStorage(
                    project_id=project_id, storage_dir=graph_dir
                )
                self._logger.info(
                    f"Call graph storage initialized for project: {project_id}"
                )
            except Exception as e:  # noqa: BLE001 - resilience: optional graph storage init, indexing continues without it
                self._logger.warning(f"Failed to initialize graph storage: {e}")

    @classmethod
    def from_storage(cls, storage: Any) -> "GraphIntegration":
        """Create a GraphIntegration wrapping an existing CodeGraphStorage instance.

        Use this when the storage was constructed externally (e.g. reused from
        another manager) and you need a seam handle without re-initialising storage.

        Args:
            storage: An existing CodeGraphStorage instance, or None.
        """
        instance = cls.__new__(cls)
        instance._setup_from_storage(storage)
        return instance

    def _setup_from_storage(self, storage: Any) -> None:
        """Set the instance attributes shared by __init__ and from_storage.

        Keeping these in one place ensures the two construction paths never drift:
        any attribute added here is set whether the instance was built normally or
        via from_storage()'s cls.__new__ bypass.
        """
        self._logger = logging.getLogger(__name__)
        self.storage = storage
        self._call_extractor: Any = None  # lazy-initialized on first split_block call
        # Per-build caches reset at the start of each populate_from_embeddings /
        # build_graph_from_chunks call.
        self._file_ast_cache: dict[str, tuple[str, ast.Module | None]] = {}
        # Aggregate counters for add_chunk(), flushed to one summary line by
        # log_chunk_add_summary() -- see that method's docstring for why.
        self._chunk_stats: dict[str, int] = {
            "added": 0,
            "skipped_non_semantic": 0,
            "non_semantic_with_relationships": 0,
            "relationship_edges": 0,
            "containment_edges": 0,
            "storage_none": 0,
            "errors": 0,
        }
        # (file_path, name, func_lineno) → already emitted; dedup across split_block pieces
        self._seen_split_methods: set[tuple[str, str, int]] = set()

    def _extract_split_block_calls(
        self,
        file_path: str,
        parent_name: str | None,
        name: str,
        start_line: int,
        language: str = "python",
    ) -> list[dict[str, Any]]:
        """Extract call edges for a split_block chunk by re-reading its source file.

        Split_block chunks have empty ``calls`` because the AST extractor only runs
        on the *whole* node before splitting, and the stored ``content`` fragment is
        NOT valid Python (it's a bare body slice — ``ast.parse`` fails with
        "expected an indented block after function definition").

        This method avoids that problem by locating the **enclosing method in the
        source file** via line-range containment, then running the extractor on the
        full method source exactly once per (file, method) pair.

        GLSL split_block chunks never need this fallback and correctly no-op
        here: ``GLSLChunker.extract_metadata`` (chunking/languages/glsl.py)
        populates ``metadata["calls"]`` by walking the *original*, unsplit
        function_definition node — it never re-parses a (possibly invalid)
        content fragment the way this method's ``ast.parse`` does — so a
        GLSL split_block's ``calls`` is either genuinely non-empty already
        (handled by ``materialize_call_edges``,
        chunking/relationships/edge_specs.py) or genuinely empty (a fragment
        with no calls in its body slice), never
        empty-because-extraction-failed. The language guard below is what
        makes that distinction irrelevant here: any GLSL split_block that
        reaches this method with empty ``calls`` just returns ``[]`` again.

        Algorithm
        ---------
        1. Guard: non-Python languages are skipped (return []).
        2. Per-file AST cache: read + parse each file at most once per build pass
           (cache key = file_path; value = (source_text, ast.Module | None)).
        3. Find the deepest ``FunctionDef``/``AsyncFunctionDef`` whose
           ``lineno <= start_line <= end_lineno`` and whose ``name == bare_name``
           (and optionally ``parent_name`` for secondary disambiguation).
        4. Per-method dedup: track ``_seen_split_methods`` so only the *first*
           split_block of each logical method emits edges.  Subsequent pieces return [].
        5. Extract via ``PythonCallGraphExtractor.extract_calls`` on the full
           method source (``ast.get_source_segment``).

        Args:
            file_path: Absolute path to the source file containing the method.
            parent_name: Class name that owns the method, or None for module-level.
            name: Bare method name (e.g. ``"analyze_impact"``), *not* qualified.
            start_line: First line of this split_block fragment (1-based, same as
                the AST ``lineno`` convention).
            language: Chunk language tag; only ``"python"`` is processed.

        Returns:
            List of call dicts with keys ``callee_name``, ``line_number``,
            ``is_method_call``, ``callee_qualified`` — compatible with the
            PASS 2 call-resolution loop.
            Returns [] when the method is not found, the file is missing/unreadable,
            the language is not Python, or this is a duplicate split_block piece.
        """
        if language != "python":
            return []
        if not file_path or not name:
            return []

        # Lazy-init the extractor
        if self._call_extractor is None:
            from chunking.relationships.call_graph_extractor import (
                PythonCallGraphExtractor,
            )

            self._call_extractor = PythonCallGraphExtractor()

        # --- Per-file AST cache ---
        if file_path not in self._file_ast_cache:
            try:
                src = Path(file_path).read_text(encoding="utf-8", errors="replace")
                try:
                    tree = ast.parse(src)
                except SyntaxError:
                    tree = None
                self._file_ast_cache[file_path] = (src, tree)
            except OSError as e:
                self._logger.debug(f"split_block: cannot read {file_path}: {e}")
                self._file_ast_cache[file_path] = ("", None)

        src, tree = self._file_ast_cache[file_path]
        if tree is None:
            return []

        # --- Locate the enclosing FunctionDef by line-range + name ---
        # Use bare name (split_block stores bare, not qualified)
        bare_name = name.split(".")[-1] if "." in name else name
        best_func: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        best_span = -1  # prefer the smallest enclosing span (innermost match)

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name != bare_name:
                continue
            end_lineno = getattr(node, "end_lineno", None)
            if end_lineno is None:
                continue
            if node.lineno <= start_line <= end_lineno:
                span = end_lineno - node.lineno
                if best_func is None or span < best_span:
                    best_func = node  # type: ignore[assignment]
                    best_span = span

        if best_func is None:
            self._logger.debug(
                f"split_block: no FunctionDef '{bare_name}' enclosing line "
                f"{start_line} in {file_path}"
            )
            return []

        # --- Per-method dedup: only first split_block emits edges ---
        dedup_key = (file_path, bare_name, best_func.lineno)
        if dedup_key in self._seen_split_methods:
            return []
        self._seen_split_methods.add(dedup_key)

        # --- Extract calls from full method source ---
        method_src = ast.get_source_segment(src, best_func)
        if not method_src:
            return []

        # Build a fake chunk_id for the extractor (only used internally)
        fake_chunk_id = (
            f"{file_path}:{best_func.lineno}-{best_func.end_lineno}:method:{bare_name}"  # type: ignore[attr-defined]
        )
        try:
            call_edges = self._call_extractor.extract_calls(
                method_src,
                {"chunk_id": fake_chunk_id, "parent_class": parent_name},
            )
            # method_src starts at the def line, so the extractor's lines
            # count from it; shift them to file lines like every other edge.
            def_line = best_func.lineno
            result = [
                {
                    "callee_name": ce.callee_name,
                    "line_number": (
                        ce.line_number + def_line - 1
                        if ce.line_number > 0
                        else ce.line_number
                    ),
                    "is_method_call": ce.is_method_call,
                    "callee_qualified": ce.callee_qualified,
                }
                for ce in call_edges
            ]
            self._logger.debug(
                f"split_block call extraction: {len(result)} calls from "
                f"'{parent_name}.{bare_name}' in {file_path}"
            )
            return result
        except Exception as e:  # noqa: BLE001 - resilience: split_block call extraction optional, returns empty on failure
            self._logger.debug(
                f"split_block call extraction failed for {file_path}:{bare_name}: {e}"
            )
            return []

    # ------------------------------------------------------------------
    # Two-pass build helpers (T2 single-owner refactor)
    # ------------------------------------------------------------------

    def _make_spec_from_embedding(self, result: Any) -> "_BuildSpec | None":
        """Normalise an EmbeddingResult into a _BuildSpec.

        Returns None if the result should be skipped (non-semantic chunk_type
        carrying no relationship edges — mirrors add_chunk's escape hatch, so
        e.g. a GLSL include/macro chunk keeps its imports/defines_constant
        edges on this path too). Converts call dicts and relationship dicts to
        the canonical forms used by _two_pass_build so the builder is
        input-type-agnostic.
        """
        meta = result.metadata
        chunk_type = meta.get("chunk_type")
        if chunk_type not in SEMANTIC_TYPES:
            if not meta.get("relationships"):
                return None
            self._logger.debug(
                f"Processing non-semantic chunk with relationships: "
                f"{result.chunk_id} (type={chunk_type})"
            )

        chunk_id = result.chunk_id
        file_path = meta.get("file_path", "")

        # Normalise calls: handle split_block extraction fallback
        raw_calls: list[Any] = meta.get("calls", [])
        if chunk_type == "split_block" and not raw_calls:
            raw_calls = self._extract_split_block_calls(
                file_path=file_path,
                parent_name=meta.get("parent_name"),
                name=meta.get("name", ""),
                start_line=meta.get("start_line", 0),
                language=meta.get("language", "python"),
            )
        calls = [
            {
                "callee_name": c.get("callee_name", "unknown"),
                "line_number": c.get("line_number", 0),
                "is_method_call": c.get("is_method_call", False),
                "callee_qualified": c.get("callee_qualified"),
                "in_macro": bool(c.get("in_macro", False)),
            }
            for c in raw_calls
        ]

        # Normalise relationships: dict → RelationshipEdge
        relationships: list[RelationshipEdge] = []
        for rel_dict in meta.get("relationships", []):
            try:
                relationships.append(
                    RelationshipEdge(
                        source_id=rel_dict.get("source_id", chunk_id),
                        target_name=rel_dict.get("target_name", "unknown"),
                        relationship_type=RelationshipType(
                            rel_dict.get("relationship_type", "calls")
                        ),
                        line_number=rel_dict.get("line_number", 0),
                        confidence=rel_dict.get("confidence", 1.0),
                        metadata=rel_dict.get("metadata", {}),
                    )
                )
            except (ValueError, KeyError, TypeError) as e:
                self._logger.debug(
                    f"Failed to normalise relationship from {chunk_id}: {e}"
                )

        return _BuildSpec(
            chunk_id=chunk_id,
            name=meta.get("name", "unknown") or "unknown",
            chunk_type=chunk_type,
            file_path=file_path,
            language=meta.get("language", "python"),
            parent_name=meta.get("parent_name"),
            calls=calls,
            relationships=relationships,
            parent_chunk_id=meta.get("parent_chunk_id") or None,
        )

    def _make_spec_from_chunk(self, chunk: Any) -> "_BuildSpec | None":
        """Normalise a CodeChunk into a _BuildSpec.

        Returns None if the chunk should be skipped (missing chunk_id, or
        synthetic module chunk_type).  Handles both CallEdge objects
        and dicts for calls, and both RelationshipEdge objects and dicts for
        relationships, so the builder is input-type-agnostic.
        """
        if not chunk.chunk_id:
            return None
        if chunk.chunk_type == "module":
            return None

        file_path = chunk.file_path or ""
        chunk_type = chunk.chunk_type

        # Normalise calls: handle both object and dict forms + split_block fallback
        raw_calls: list[Any] = list(chunk.calls or [])
        if chunk_type == "split_block" and not raw_calls:
            raw_calls = self._extract_split_block_calls(
                file_path=file_path,
                parent_name=chunk.parent_name,
                name=chunk.name or "",
                start_line=chunk.start_line or 0,
                language=chunk.language or "python",
            )
        calls = []
        for call in raw_calls:
            if hasattr(call, "callee_name"):
                calls.append(
                    {
                        "callee_name": call.callee_name,
                        "line_number": call.line_number,  # pyrefly: ignore [missing-attribute]
                        "is_method_call": call.is_method_call,  # pyrefly: ignore [missing-attribute]
                        "callee_qualified": getattr(call, "callee_qualified", None),
                        "in_macro": bool(getattr(call, "in_macro", False)),
                    }
                )
            else:
                calls.append(
                    {
                        "callee_name": call.get("callee_name", "unknown"),
                        "line_number": call.get("line_number", 0),
                        "is_method_call": call.get("is_method_call", False),
                        "callee_qualified": call.get("callee_qualified"),
                        "in_macro": bool(call.get("in_macro", False)),
                    }
                )

        # Normalise relationships: accept objects and dicts
        relationships: list[RelationshipEdge] = []
        for rel in chunk.relationships or []:
            if isinstance(rel, RelationshipEdge):
                relationships.append(rel)
            elif isinstance(rel, dict):
                try:
                    relationships.append(
                        RelationshipEdge(
                            source_id=rel.get("source_id", chunk.chunk_id),  # pyrefly: ignore [bad-argument-type]
                            target_name=rel.get("target_name", "unknown"),
                            relationship_type=RelationshipType(
                                rel.get("relationship_type", "calls")
                            ),
                            line_number=rel.get("line_number", 0),
                            confidence=rel.get("confidence", 1.0),
                            metadata=rel.get("metadata", {}),
                        )
                    )
                except (ValueError, KeyError, TypeError) as e:
                    self._logger.debug(
                        f"Failed to normalise relationship from {chunk.chunk_id}: {e}"
                    )

        return _BuildSpec(
            chunk_id=chunk.chunk_id,
            name=chunk.name or "unknown",
            chunk_type=chunk_type,
            file_path=file_path,
            language=chunk.language or "python",
            parent_name=chunk.parent_name,
            calls=calls,
            relationships=relationships,
            parent_chunk_id=getattr(chunk, "parent_chunk_id", None) or None,
        )

    def _two_pass_build(
        self, specs: "list[_BuildSpec]", *, clear: bool
    ) -> "dict[str, int]":
        """Single owner of the two-pass node-then-edge graph build algorithm.

        Pass 1 adds all nodes and builds the symbol-resolution map.
        Pass 2 resets per-build caches and adds call + relationship edges.

        Pseudo-language specs (``chunking.language_registry.PSEUDO_LANGUAGES``,
        e.g. TouchDesigner ``td_network`` operator chunks) are added as nodes
        but never enter the symbol-resolution map: a Python call to ``view``
        must not bind to a TD operator that happens to be named ``view``
        (ADR-0062 "name-resolution fence").

        TD ``scripted_by`` edges with ``via == "file"`` target a module-summary
        id (``<file>.py:0-0:module:<stem>``) that never becomes a graph node.
        They are added verbatim here (landing on a phantom module node) and
        then moved onto the file's lowest-start-line real chunk by the
        storage-wide post-pass :meth:`retarget_scripted_by_edges`, which this
        method runs once at the end whenever the batch carried such an edge.
        The post-pass is storage-wide rather than batch-scoped because the
        ``.py`` chunks routinely arrive in a different batch (or a different
        incremental pass) than the DAT operator chunk, and because the
        per-chunk :meth:`add_chunk` path -- which runs *before* this method
        under ``HybridSearcher.add_embeddings`` -- creates the phantom first.

        Args:
            specs: Pre-normalised _BuildSpec items (None already filtered out).
            clear: When True, clears the graph before Pass 1 (used by
                build_graph_from_chunks for a fresh build).  When False, appends
                (used by populate_from_embeddings for incremental add).

        Returns:
            Stats dict with keys: ``nodes_added``, ``call_edges``,
            ``resolved_edges``, ``ambiguous_edges``, ``phantom_edges``,
            ``rel_edges``, ``scripted_by_retargeted``. ``ambiguous_edges``
            counts calls resolved to
            multiple candidate *real* chunk nodes (no phantom created);
            ``phantom_edges`` counts calls that created a new bare-symbol
            phantom node because no candidate chunk could be found at all.
        """
        if self.storage is None:
            return {}

        if clear:
            self.storage.clear()

        if not specs:
            return {}

        # === PASS 1: add nodes + build symbol-resolution maps ===
        # One map per language group (CONTEXT.md "Language group"): a call
        # only resolves among chunks of its own group, so a Python
        # `Path(...)` or `.pop()` never lands on a Rust `Path`/`pop`
        # (hyprzero 2026-11-24: 0/80 sampled python->rust edges real,
        # evaluation/LANGUAGE_FENCE_A1_SAMPLE_20261124.md).
        name_maps: dict[str, defaultdict[str, list[str]]] = defaultdict(
            lambda: defaultdict(list)
        )
        nodes_added = 0
        # Read once per build, not per call site -- get_search_config() does a
        # cheap stat() each call (documented as intentional in
        # SearchConfigManager.load_config), but one value covers the build.
        call_graph_config = get_search_config().call_graph
        # ADR-0091/0092: Rust chunk locations for use-path narrowing and SCIP
        # targets, filled only when a knob is on, so knob-off builds do no
        # extra work.
        use_paths_on = call_graph_config.rust_use_paths is True
        scip_on = call_graph_config.rust_scip is True
        rust_chunks: dict[str, tuple[str, int, int, str]] | None = (
            {} if use_paths_on or scip_on else None
        )

        for spec in specs:
            group_map = name_maps[_language_group(spec.language)]
            try:
                self.storage.add_node(
                    chunk_id=spec.chunk_id,
                    name=spec.name,
                    chunk_type=spec.chunk_type,
                    file_path=spec.file_path,
                    language=spec.language,
                )
                nodes_added += 1
                if rust_chunks is not None and spec.language in _RUST_LANGUAGES:
                    span = _chunk_line_span(spec.chunk_id)
                    if span is not None:
                        rust_chunks[spec.chunk_id] = (
                            spec.file_path,
                            span[0],
                            span[1],
                            spec.chunk_type,
                        )

                # Name-resolution fence: pseudo-language chunks are nodes but
                # never call targets (see method docstring / ADR-0062).
                if spec.language in PSEUDO_LANGUAGES:
                    continue

                # Index names for call-target resolution (skip "unknown" placeholder)
                if spec.name and spec.name != "unknown":
                    group_map[spec.name].append(spec.chunk_id)
                    if "." in spec.name:
                        group_map[spec.name.split(".")[-1]].append(spec.chunk_id)
                    if spec.parent_name:
                        group_map[f"{spec.parent_name}.{spec.name}"].append(
                            spec.chunk_id
                        )

                    # Separator-agnostic indexing (Wall-2 item 3 for
                    # C-family, item 2 for Rust -- Python identifiers never
                    # contain "::", so this branch never fires for them).
                    # C/C++ chunk names arrive under BOTH separators for the
                    # same logical symbol: a synthesized "Parent.method"
                    # (via parent_name, above) for in-class declarations,
                    # and a verbatim "Parent::method" for out-of-class
                    # definitions. Cross-indexing both spellings -- full
                    # name, last segment, and canonical parent+sep+leaf
                    # under both separators -- lands a decl/def pair in the
                    # same bucket, which is the prerequisite for prefer-
                    # definition disambiguation (item 4, C-family only --
                    # Rust has no header/source split for this to apply
                    # to). Do NOT switch to indexing "::" only: that would
                    # split the two halves of the same symbol into
                    # different buckets instead of unifying them.
                    #
                    # Rust chunk names never contain "::" (RustChunker's
                    # `name` is always a bare identifier -- see
                    # `_extract_name`/the impl-naming override in
                    # chunking/languages/rust.py), so the first branch below
                    # is a harmless no-op for Rust; it is gated together
                    # with the second branch only because both key off the
                    # same combined language check. The second branch is
                    # the one Rust actually needs: it indexes every chunk
                    # under its "Parent::method" spelling too, matching the
                    # literal "::"-separated qualified text Wall 1 emits
                    # for a resolved `self.`/`Type::`/`Self::` call
                    # (`RustChunker._dispatch_call_site`) -- the direct
                    # lookup key the qualified-first branch in
                    # `_resolve_call_target` (Wall-2 item 3) needs.
                    if (
                        spec.language in _C_FAMILY_LANGUAGES
                        or spec.language in _RUST_LANGUAGES
                    ) and ("::" in spec.name):
                        group_map[spec.name.split("::")[-1]].append(spec.chunk_id)
                        group_map[spec.name.replace("::", ".")].append(spec.chunk_id)
                    if (
                        spec.language in _C_FAMILY_LANGUAGES
                        or spec.language in _RUST_LANGUAGES
                    ) and spec.parent_name:
                        group_map[f"{spec.parent_name}::{spec.name}"].append(
                            spec.chunk_id
                        )
            except (AttributeError, KeyError, TypeError) as e:
                self._logger.warning(
                    f"Failed to add node {spec.chunk_id} to graph: {e}"
                )

        # === PASS 2: add call + relationship edges ===
        # Build-time ambiguous fan-out cap (Wall-2 item 5, C-family and Rust).
        fanout_cap = call_graph_config.ambiguous_fanout_cap
        rust_use = (
            _RustUsePass(fanout_cap, rust_chunks)
            if rust_chunks and use_paths_on
            else None
        )  # None when the knob is off or the batch has no Rust chunk
        graph_path = getattr(self.storage, "graph_path", None)
        rust_scip = (
            _RustScipPass.open(
                Path(graph_path).parent / "scip", rust_chunks, self._logger
            )
            if rust_chunks and scip_on and isinstance(graph_path, (str, Path))
            else None
        )
        self._file_ast_cache = {}
        self._seen_split_methods = set()
        call_edges = 0
        resolved_edges = 0
        ambiguous_edges = 0
        phantom_edges = 0
        rel_edges = 0
        containment_edges = 0
        file_scripted_by_edges = 0

        for spec in specs:
            name_to_chunk_ids = _call_target_map(name_maps, spec.language)
            try:
                for call in spec.calls:
                    callee_name = call["callee_name"]
                    line_number = call["line_number"]
                    is_method_call = call["is_method_call"]
                    callee_qualified = call.get("callee_qualified")
                    is_rust = spec.language in _RUST_LANGUAGES
                    if call.get("in_macro"):
                        # A macro call candidate becomes one exact edge only
                        # when SCIP confirms a project target; otherwise it is
                        # dropped, never given to D or the name-only tier.
                        macro_decision = (
                            rust_scip.decide(
                                spec.file_path, line_number, callee_name, in_macro=True
                            )
                            if rust_scip is not None and is_rust
                            else None
                        )
                        if macro_decision is not None and macro_decision[1]:
                            self.storage.add_call_edge(
                                caller_id=spec.chunk_id,
                                callee_name=macro_decision[1][0],
                                line_number=line_number,
                                is_method_call=is_method_call,
                                is_resolved=True,
                                confidence="exact",
                                resolution="scip",
                                resolver_source="scip_macro",
                                resolver_confidence=_SCIP_RESOLVER_CONFIDENCE,
                            )
                            call_edges += 1
                            resolved_edges += 1
                        continue
                    # E (ADR-0092) first, for every Rust call; then D (ADR-0091)
                    # for plain and path calls; None -> today's tiers.
                    decision = (
                        rust_scip.decide(spec.file_path, line_number, callee_name)
                        if rust_scip is not None and is_rust
                        else None
                    )
                    if (
                        decision is None
                        and rust_use is not None
                        and is_rust
                        and not is_method_call
                    ):
                        decision = rust_use.decide(
                            spec.file_path,
                            line_number,
                            callee_name,
                            callee_qualified,
                            name_to_chunk_ids,
                        )
                    if decision is not None:
                        resolution, targets = decision
                        if not targets:
                            # Refused: keep only the bare-name phantom edge,
                            # the same one add_chunk already wrote.
                            self.storage.add_call_edge(
                                caller_id=spec.chunk_id,
                                callee_name=callee_name,
                                line_number=line_number,
                                is_method_call=is_method_call,
                                is_resolved=False,
                            )
                            phantom_edges += 1
                        else:
                            confidence = "exact" if len(targets) == 1 else "ambiguous"
                            provenance = (
                                {
                                    "resolver_source": "scip",
                                    "resolver_confidence": _SCIP_RESOLVER_CONFIDENCE,
                                }
                                if resolution == "scip"
                                else {}
                            )
                            for target in targets:
                                self.storage.add_call_edge(
                                    caller_id=spec.chunk_id,
                                    callee_name=target,
                                    line_number=line_number,
                                    is_method_call=is_method_call,
                                    is_resolved=True,
                                    confidence=confidence,
                                    resolution=resolution,
                                    **provenance,
                                )
                            if confidence == "exact":
                                resolved_edges += 1
                            else:
                                ambiguous_edges += 1
                        call_edges += 1
                        continue
                    # C-family method-call resolution is type-blind (no receiver
                    # type info from tree-sitter), so even a uniquely-resolved
                    # candidate is frequently the wrong class -- measured
                    # precision 0.162 (is_method=True) vs. 0.839 (free functions),
                    # evaluation/CPP_CALLGRAPH_PRECISION_SAMPLE_20260903.md.
                    # Downgrade to the existing "ambiguous" tag so these are
                    # hidden by default the same way genuine multi-candidate
                    # fan-out already is (hide_ambiguous_edges_default), without
                    # adding a new confidence tier. Free-function and Python
                    # method-call edges are unaffected.
                    #
                    # Rust deliberately diverges (Wall-2 item 6): unlike
                    # tree-sitter-cpp, `RustChunker._dispatch_call_site`
                    # bakes the enclosing `impl` type into `callee_qualified`
                    # for every `self.m()` call, so tree-sitter *does* have
                    # receiver-type info for the self-receiver case -- it is
                    # not a name-only guess. Only downgrade a Rust method
                    # call when it did NOT resolve through that qualified
                    # spelling (`_rust_qualified_resolved` mirrors the
                    # qualified-first lookup in `_resolve_call_target`);
                    # free-function Rust edges (`is_method_call=False`, e.g.
                    # `Type::m`/`Self::m`/`mod::fn`) are never downgraded by
                    # this clause regardless of resolution path.
                    downgrade_method_confidence = (
                        is_method_call and spec.language in _C_FAMILY_LANGUAGES
                    ) or (
                        is_method_call
                        and spec.language in _RUST_LANGUAGES
                        and not _rust_qualified_resolved(
                            callee_qualified, name_to_chunk_ids
                        )
                    )
                    resolved = self._resolve_call_target(
                        callee_name,
                        name_to_chunk_ids,
                        caller_file=spec.file_path,
                        callee_qualified=callee_qualified,
                        language=spec.language,
                    )
                    if resolved:
                        self.storage.add_call_edge(
                            caller_id=spec.chunk_id,
                            callee_name=resolved,
                            line_number=line_number,
                            is_method_call=is_method_call,
                            is_resolved=True,
                            confidence=(
                                "ambiguous" if downgrade_method_confidence else "exact"
                            ),
                        )
                        call_edges += 1
                        if downgrade_method_confidence:
                            ambiguous_edges += 1
                        else:
                            resolved_edges += 1
                    else:
                        ambiguous = self._get_ambiguous_candidates(
                            callee_name,
                            name_to_chunk_ids,
                            caller_file=spec.file_path,
                            callee_qualified=callee_qualified,
                            language=spec.language,
                            fanout_cap=fanout_cap,
                        )
                        if ambiguous:
                            # Edges land between spec.chunk_id and real candidate
                            # chunk nodes only — no phantom node is created here.
                            for candidate_id in ambiguous:
                                self.storage.add_call_edge(
                                    caller_id=spec.chunk_id,
                                    callee_name=candidate_id,
                                    line_number=line_number,
                                    is_method_call=is_method_call,
                                    is_resolved=True,
                                    confidence="ambiguous",
                                )
                            call_edges += 1
                            ambiguous_edges += 1
                        else:
                            # callee_name is a bare symbol, not a chunk id — this
                            # is the only branch that creates a phantom node.
                            self.storage.add_call_edge(
                                caller_id=spec.chunk_id,
                                callee_name=callee_name,
                                line_number=line_number,
                                is_method_call=is_method_call,
                                is_resolved=False,
                            )
                            call_edges += 1
                            phantom_edges += 1

                for rel in spec.relationships:
                    if _is_file_scripted_by(rel.metadata):
                        file_scripted_by_edges += 1
                    self.storage.add_relationship_edge(rel)
                    rel_edges += 1

                # class -> method containment (see _containment_edge)
                if spec.parent_chunk_id and spec.parent_chunk_id != spec.chunk_id:
                    self.storage.add_relationship_edge(
                        _containment_edge(spec.parent_chunk_id, spec.chunk_id)
                    )
                    containment_edges += 1

            except Exception as e:  # noqa: BLE001 - resilience: per-spec edge failure, continue with remaining specs
                self._logger.warning(f"Failed to add edges for {spec.chunk_id}: {e}")

        if rust_scip is not None:
            rust_scip.log(self._logger)
            rust_scip.close()
        if rust_use is not None:
            rust_use.log(self._logger)

        # Only pay the storage-wide scan when this batch actually carried a
        # via=file scripted_by edge (keeps Mock-storage builds untouched).
        scripted_by_retargeted = (
            self.retarget_scripted_by_edges() if file_scripted_by_edges else 0
        )

        return {
            "nodes_added": nodes_added,
            "call_edges": call_edges,
            "resolved_edges": resolved_edges,
            "ambiguous_edges": ambiguous_edges,
            "phantom_edges": phantom_edges,
            "rel_edges": rel_edges,
            "containment_edges": containment_edges,
            "scripted_by_retargeted": scripted_by_retargeted,
        }

    def retarget_scripted_by_edges(self) -> int:
        """Move TD ``scripted_by``/``via=file`` edges off phantom module nodes.

        Storage-wide post-pass (ADR-0062 C6). Every such edge is emitted by
        ``TDNetworkChunker`` against the synced script's module-summary id
        (``<file>.py:0-0:module:<stem>``), which never becomes a graph node,
        so on arrival it lands on a ``symbol_name`` phantom. This pass finds
        every ``via == "file"`` edge whose target is still a phantom and, when
        the graph holds real (non-pseudo-language) chunks for
        ``metadata["file"]``, re-points it at the file's lowest-start-line
        chunk, stamping ``retargeted: True`` and ``original_target``. Phantoms
        left with no edges are pruned. Edges for files with no indexed chunks
        stay on their phantom and are retried on the next call.

        Runs from :meth:`_two_pass_build` (batch builds) and from
        ``IndexWriteStage.retarget_td_script_edges`` after each index pass,
        so it must be -- and is -- idempotent: a second call returns 0.

        Returns:
            Number of edges retargeted in this call.
        """
        if self.storage is None:
            return 0
        view = GraphView(self.storage)

        pending = [
            (e.source, e.target, e.key, e.attrs)
            for e in view.edges(RelationshipType.SCRIPTED_BY.value)
            if e.attrs.get("via") == "file"
            and not e.attrs.get("retargeted")
            and is_phantom_node(view.node_attrs(e.target))
        ]
        if not pending:
            return 0

        file_to_chunk_ids: dict[str, list[str]] = defaultdict(list)
        for node_id, node_data in view.nodes_with_attrs():
            if is_phantom_node(node_data):
                continue
            if node_data.get(NODE_ATTR_LANGUAGE) in PSEUDO_LANGUAGES:
                continue
            file_to_chunk_ids[node_id.split(":", 1)[0]].append(node_id)

        retargeted = 0
        for source, target, key, data in pending:
            candidates = file_to_chunk_ids.get(data.get("file", ""))
            if not candidates:
                continue
            new_target = min(candidates, key=_chunk_start_line)
            metadata = {
                k: v
                for k, v in data.items()
                if k not in (EDGE_ATTR_TYPE, EDGE_ATTR_LINE, EDGE_ATTR_CONFIDENCE)
            }
            metadata["retargeted"] = True
            metadata["original_target"] = target
            if not self.storage.remove_edge(source, target, key):
                continue
            self.storage.add_relationship_edge(
                RelationshipEdge(
                    source_id=source,
                    target_name=new_target,
                    relationship_type=RelationshipType.SCRIPTED_BY,
                    line_number=data.get(EDGE_ATTR_LINE, 0),
                    confidence=data.get(EDGE_ATTR_CONFIDENCE, 1.0),
                    metadata=metadata,
                )
            )
            retargeted += 1

        if retargeted:
            self.storage.prune_orphan_symbol_nodes()
            self._logger.info(
                f"[TD_SCRIPTED_BY] retargeted {retargeted} scripted_by edge(s) "
                "onto real script chunks"
            )
        return retargeted

    def add_chunk(self, chunk_id: str, metadata: dict[str, Any]) -> None:
        """Add chunk to call graph storage.

        Per-chunk tracing was replaced with aggregate counters
        (`self._chunk_stats`), flushed by `log_chunk_add_summary()` -- see
        that method's docstring for why.

        Relationship edges are written verbatim. TD ``scripted_by``/``via=file``
        edges therefore land on a phantom module node here and are joined to
        the script's real chunks afterwards by :meth:`retarget_scripted_by_edges`
        (run by the write stage after the whole batch), not per chunk.

        Args:
            chunk_id: Unique chunk identifier
            metadata: Chunk metadata including calls and relationships
        """
        if self.storage is None:
            self._chunk_stats["storage_none"] += 1
            return

        try:
            # Process all semantic chunk types for relationships
            # - Functions/methods: call relationships
            # - Classes/structs/interfaces/etc: inheritance, type usage
            chunk_type = metadata.get("chunk_type")
            relationships = metadata.get("relationships", [])

            if chunk_type not in SEMANTIC_TYPES:
                # Allow through if it has relationships (edge case)
                if not relationships:
                    self._chunk_stats["skipped_non_semantic"] += 1
                    return
                self._chunk_stats["non_semantic_with_relationships"] += 1

            self._chunk_stats["added"] += 1

            # Add node for this chunk
            self.storage.add_node(
                chunk_id=chunk_id,
                name=metadata.get("name", "unknown"),
                # pyrefly: ignore [bad-argument-type]
                chunk_type=chunk_type,
                file_path=metadata.get("file_path", ""),
                language=metadata.get("language", "python"),
            )

            # Add call edges from function call extraction
            calls = metadata.get("calls", [])
            for call_dict in calls:
                if call_dict.get("in_macro"):
                    # A macro call candidate is an edge only through the SCIP
                    # tier in a full build (ADR-0092 amendment).
                    continue
                self.storage.add_call_edge(
                    caller_id=chunk_id,
                    callee_name=call_dict.get("callee_name", "unknown"),
                    line_number=call_dict.get("line_number", 0),
                    is_method_call=call_dict.get("is_method_call", False),
                )

            # Add all relationship edges
            relationships = metadata.get("relationships", [])
            if relationships:
                self._chunk_stats["relationship_edges"] += len(relationships)
                for rel_dict in relationships:
                    try:
                        # Reconstruct RelationshipEdge from dict
                        edge = RelationshipEdge(
                            source_id=rel_dict.get("source_id", chunk_id),
                            target_name=rel_dict.get("target_name", "unknown"),
                            relationship_type=RelationshipType(
                                rel_dict.get("relationship_type", "calls")
                            ),
                            line_number=rel_dict.get("line_number", 0),
                            confidence=rel_dict.get("confidence", 1.0),
                            metadata=rel_dict.get("metadata", {}),
                        )

                        # Add to graph storage
                        self.storage.add_relationship_edge(edge)

                    except (ValueError, KeyError, TypeError) as e:
                        self._logger.warning(
                            f"Failed to add relationship edge from {chunk_id}: {e}"
                        )

            # class -> method containment (see _containment_edge)
            parent_chunk_id = metadata.get("parent_chunk_id")
            if parent_chunk_id and parent_chunk_id != chunk_id:
                self.storage.add_relationship_edge(
                    _containment_edge(parent_chunk_id, chunk_id)
                )
                self._chunk_stats["containment_edges"] += 1

        except (KeyError, TypeError) as e:
            self._chunk_stats["errors"] += 1
            self._logger.warning(f"Failed to add {chunk_id} to graph: {e}")

    def log_chunk_add_summary(self) -> None:
        """Emit one aggregate DEBUG line for the counters `add_chunk`
        accumulates, then reset them to zero.

        Call once after a batch of `add_chunk` calls (see
        `search/indexer.py`'s `add_embeddings` loop) instead of logging
        per chunk. Mirrors the existing `[LSP] probes=... items=...` /
        `[RESOLVERS] ... added=/upgraded=/dropped_*` summary-line style used
        elsewhere in the codebase for the same reason. A no-op if
        `add_chunk` was never called since the last flush (all counters
        still zero) -- keeps this silent on the many code paths (search,
        `find_connections`, etc.) that never touch the counters at all.

        This replaces three unconditional per-chunk DEBUG records `add_chunk`
        used to emit -- for a 26k-chunk TouchDesigner index, a major
        contributor to the file-log-handler rollover that motivated
        `mcp_server/server.py`'s `_SafeRotatingFileHandler`.
        """
        if not any(self._chunk_stats.values()):
            return
        self._logger.debug(
            "[GRAPH_ADD_CHUNK] added=%d skipped_non_semantic=%d "
            "non_semantic_with_relationships=%d relationship_edges=%d "
            "containment_edges=%d storage_none=%d errors=%d",
            self._chunk_stats["added"],
            self._chunk_stats["skipped_non_semantic"],
            self._chunk_stats["non_semantic_with_relationships"],
            self._chunk_stats["relationship_edges"],
            self._chunk_stats["containment_edges"],
            self._chunk_stats["storage_none"],
            self._chunk_stats["errors"],
        )
        for key in self._chunk_stats:
            self._chunk_stats[key] = 0

    def populate_from_embeddings(self, embedding_results: list[Any]) -> None:
        """Populate call graph from a list of EmbeddingResult objects.

        Batch two-pass method: builds a symbol-resolution map first, then adds
        edges using _resolve_call_target (canonical builtins-filter + same-file
        + split_block disambiguation + qualified-name indexing).

        Incremental-add counterpart to build_graph_from_chunks: does NOT clear
        the graph first (build_graph_from_chunks clears; this appends).

        Args:
            embedding_results: List of EmbeddingResult with .chunk_id and .metadata.
        """
        if self.storage is None or not embedding_results:
            return
        specs = [
            s
            for r in embedding_results
            if (s := self._make_spec_from_embedding(r)) is not None
        ]
        stats = self._two_pass_build(specs, clear=False)
        self._logger.info(
            f"Populated graph from embeddings: {stats.get('nodes_added', 0)} nodes, "
            f"{stats.get('call_edges', 0)} call edges "
            f"({stats.get('resolved_edges', 0)} resolved, "
            f"{stats.get('ambiguous_edges', 0)} ambiguous, "
            f"{stats.get('phantom_edges', 0)} phantom), "
            f"{stats.get('rel_edges', 0)} relationship edges, "
            f"{stats.get('containment_edges', 0)} containment edges"
        )

    def build_graph_from_chunks(self, chunks) -> None:
        """Build graph from chunks WITHOUT embeddings.

        Uses NetworkX DiGraph API:
        - G.add_node(chunk_id, **attrs)
        - G.add_edge(caller, callee, **attrs)

        Reference: https://networkx.org/documentation/stable/reference/classes/digraph.html

        Two-pass approach for symbol resolution:
        - Pass 1: Add all chunk nodes + build name→chunk_id mapping
        - Pass 2: Add edges with call target resolution (creates direct chunk-chunk edges)

        Args:
            chunks: List of CodeChunk with chunk_id, calls, relationships populated from AST
        """
        if self.storage is None:
            self._logger.warning(
                "Graph storage not initialized, cannot build from chunks"
            )
            return
        specs = [
            s
            for chunk in chunks
            if (s := self._make_spec_from_chunk(chunk)) is not None
        ]
        stats = self._two_pass_build(specs, clear=True)
        self._logger.info(
            f"Built graph from {stats.get('nodes_added', 0)} chunks: "
            f"{len(self.storage)} nodes, "
            f"{stats.get('resolved_edges', 0)} direct edges, "
            f"{stats.get('ambiguous_edges', 0)} ambiguous edges, "
            f"{stats.get('phantom_edges', 0)} phantom edges"
        )

    def _resolve_call_target(
        self,
        callee_name: str,
        name_to_chunk_ids: dict[str, list[str]],
        caller_file: str | None = None,
        callee_qualified: str | None = None,
        language: str = "python",
    ) -> str | None:
        """Resolve a call target name to its chunk_id.

        Returns a chunk_id when exactly one project match exists (or after
        prefer-definition / scope-aware / same-file / split_block
        disambiguation).  Returns ``None`` when the call should become a
        phantom node (true builtin, common stdlib/STL name with no project
        definition, or still-ambiguous multi-candidate).  For the
        still-ambiguous case, call ``_get_ambiguous_candidates`` to obtain
        all candidates and create ``confidence="ambiguous"`` edges instead.

        Args:
            callee_name: Symbol name from the call (e.g., "foo", "ClassName.method")
            name_to_chunk_ids: Mapping from symbol names to chunk_ids
            caller_file: Optional file path of caller for disambiguation
            callee_qualified: Optional dotted import-scope name of the callee
                (``CallEdge.callee_qualified``). When it derives a file suffix
                that uniquely narrows the candidates, that wins before the
                same-file fallback. For Rust it is instead a "::"-separated
                spelling tried as a direct lookup key (the qualified-first
                branch below) ahead of the file-suffix logic, which stays
                C-family-only.
            language: The calling chunk's language (``_BuildSpec.language``).
                Gates the Python-builtins check, the C-family
                blocklist/prefer-definition rules, and the Rust
                blocklist/qualified-first rules below so each language's
                resolution additions are byte-identical no-ops for the
                others. Defaults to "python" to preserve existing
                callers/tests that don't pass it.

        Returns:
            chunk_id if exactly one match, None otherwise
        """
        # Skip builtins (len, print, etc.) -- they never resolve to project
        # code. Python-only: gating on language stops this from
        # phantom-suppressing C++ project functions that happen to share a
        # name with a Python builtin (min, max, abs, hash, format, next,
        # filter, set, type, id, open, sum, all, any, iter, round, print...).
        if language == "python":
            import builtins

            if hasattr(builtins, callee_name):
                return None  # Create phantom node (will be filtered in traversals)

        # Qualified-first lookup (Wall-2 item 3, Rust only): `callee_qualified`
        # for Rust is the "::"-separated spelling `RustChunker._dispatch_call_site`
        # already resolved at parse time -- `Type::method` for a `self.`-receiver
        # or `Type::`/`Self::`-scoped call. Pass-1 indexes every chunk under
        # exactly this spelling (the `f"{spec.parent_name}::{spec.name}"` key
        # above), so if it uniquely matches, trust it ahead of every bare-name
        # rule below: this is the type-scoped signal ADR-0060's C-family
        # resolver never had. When it's absent or matches >1 chunk (e.g. two
        # unrelated types coincidentally sharing one qualified path across
        # files), fall through unchanged to bare-name resolution -- deliberately
        # not attempting further disambiguation here.
        if language in _RUST_LANGUAGES and callee_qualified:
            qualified_candidates = name_to_chunk_ids.get(callee_qualified)
            if qualified_candidates and len(qualified_candidates) == 1:
                return qualified_candidates[0]

        # Refined common-method blocklist: drop the name ONLY when the project has
        # no definition for it.  If the project defines its own `get`, `format`,
        # etc., we keep the edge (resolved below via same-file / unique-match).
        base_name = callee_name.split(".")[-1] if "." in callee_name else callee_name
        if language in _C_FAMILY_LANGUAGES:
            if (
                base_name in _C_FAMILY_COMMON_MEMBERS
                and callee_name not in name_to_chunk_ids
            ):
                return None
        elif language in _RUST_LANGUAGES:
            if (
                base_name in _RUST_COMMON_MEMBERS
                and callee_name not in name_to_chunk_ids
            ):
                return None
        elif base_name in _COMMON_METHODS and callee_name not in name_to_chunk_ids:
            return None

        candidates = name_to_chunk_ids.get(callee_name, [])

        if len(candidates) == 1:
            return candidates[0]

        # Prefer-definition disambiguation (Wall-2 item 4, C-family only):
        # once separator-agnostic Pass-1 indexing lands a decl/def pair in
        # the same bucket, a name like "execute" can resolve to a header
        # declaration and its out-of-class source definition. The
        # definition carries the body (and thus the outbound edges), so
        # prefer it whenever exactly one candidate is a source file and the
        # rest are headers. Independent of caller_file/same-file below.
        if len(candidates) > 1 and language in _C_FAMILY_LANGUAGES:
            definitions = [c for c in candidates if _is_c_family_source_file(c)]
            if len(definitions) == 1:
                return definitions[0]

        # Context-aware disambiguation: prefer same-file match for ambiguous calls
        if len(candidates) > 1 and caller_file:
            # Scope-aware disambiguation: prefer the file the caller's own
            # import actually points at (Part 3 of the call-graph deepening).
            suffix = _qualified_to_file_suffix(callee_qualified, caller_file)
            if suffix:
                scoped = [c for c in candidates if _file_suffix_matches(c, suffix)]
                if len(scoped) == 1:
                    return scoped[0]

            # Try same-file preference - overwhelmingly the intended target.
            # caller_file may be the ABSOLUTE OS path (ChunkMetadata.file_path)
            # while chunk_id file portions are project-relative, so match on a
            # directory-boundary-anchored suffix rather than raw substring
            # containment (a raw substring check can never match across that
            # boundary, and would also false-positive "auth.py" inside
            # "oauth.py").
            same_file = [c for c in candidates if _file_suffix_matches(c, caller_file)]
            if len(same_file) == 1:
                return same_file[0]

            # Split block disambiguation: when all candidates are split_blocks
            # of the same function (same file, same name), resolve to the first
            # block (lowest start line = function entry point). This fixes graph
            # isolation for large split functions.
            if len(candidates) > 1:
                split_blocks = [c for c in candidates if ":split_block:" in c]
                if len(split_blocks) == len(candidates):
                    # All candidates are split_blocks - pick the entry block
                    split_blocks.sort(key=_chunk_start_line)
                    return split_blocks[0]

        # No match or still ambiguous — caller should check _get_ambiguous_candidates
        return None

    def _get_ambiguous_candidates(
        self,
        callee_name: str,
        name_to_chunk_ids: dict[str, list[str]],
        caller_file: str | None = None,
        callee_qualified: str | None = None,
        language: str = "python",
        fanout_cap: int | None = None,
    ) -> list[str]:
        """Return candidate chunk_ids for a callee name that has multiple matches.

        Used by the call-site in ``_build_graph_from_chunks`` when
        ``_resolve_call_target`` returns ``None`` but the name *does* appear in
        ``name_to_chunk_ids`` — meaning the call is ambiguous rather than a true
        phantom.  The caller creates ``confidence="ambiguous"`` edges to each
        candidate so they are retained in the graph and surfaced at query time.

        Returns an empty list when the name is not in ``name_to_chunk_ids`` (true
        phantom / builtin / common-stdlib name with no project definition).

        Args:
            callee_name: Symbol name from the call.
            name_to_chunk_ids: Full symbol → chunk_ids map for the indexed project.
            caller_file: Caller file path (unused here, reserved for future use).
            callee_qualified: Dotted import-scope name of the callee (unused
                here, reserved for future use — by the time this is called,
                ``_resolve_call_target`` has already tried and failed to
                narrow candidates with it).
            language: Chunk source language (e.g. ``"python"``, ``"cpp"``,
                ``"c"``, ``"rust"``). Gates the build-time ambiguous fan-out
                cap (Wall-2 item 5) to C-family and Rust languages only —
                with the default ``"python"``, `fanout_cap` is never
                applied, so Python callers keep every candidate exactly as
                before this parameter existed.
            fanout_cap: Maximum number of candidates to return for a
                C-family or Rust ambiguous name
                (``CallGraphConfig.ambiguous_fanout_cap``, default 3 in
                production — Rust's own worst fan-out names, `new`/`default`/
                `cook`/`spec`, reuse this measured value rather than a
                dedicated Rust probe; see the Phase 4 precision sample for
                confirmation). Ignored unless `language` is C-family or
                Rust. ``None`` (the default here) disables capping entirely
                — the value existing direct callers (e.g. unit tests that
                construct this call without it) get.

        Returns:
            List of candidate chunk_ids (possibly empty), truncated to
            `fanout_cap` entries when `language` is C-family or Rust and a
            cap is given.
        """
        candidates = list(name_to_chunk_ids.get(callee_name, []))
        if (
            (language in _C_FAMILY_LANGUAGES or language in _RUST_LANGUAGES)
            and fanout_cap is not None
            and fanout_cap > 0
        ):
            candidates = candidates[:fanout_cap]
        return candidates

    def save(self) -> None:
        """Save call graph to disk."""
        # Check if graph storage exists and has nodes
        graph_status = "not None" if self.storage is not None else "None"
        graph_nodes = len(self.storage) if self.storage else 0
        self._logger.info(
            f"[SAVE] Graph storage check: storage={graph_status}, nodes={graph_nodes}"
        )

        if self.storage is not None and len(self.storage) > 0:
            try:
                self._logger.info(
                    f"[SAVE] Saving call graph with {len(self.storage)} nodes to {self.storage.graph_path}"
                )
                self.storage.save()
                self._logger.info("[SAVE] Successfully saved call graph")
            except (OSError, RuntimeError) as e:
                self._logger.warning(f"[SAVE] Failed to save call graph: {e}")
        else:
            skip_reason = "None" if self.storage is None else "empty (0 nodes)"
            self._logger.info(f"[SAVE] Skipping graph save: storage is {skip_reason}")

    def clear(self) -> None:
        """Clear call graph."""
        if self.storage is not None:
            try:
                self.storage.clear()
                self._logger.info("Call graph cleared")
            except (RuntimeError, AttributeError) as e:
                self._logger.warning(f"Failed to clear call graph: {e}")

    @property
    def is_available(self) -> bool:
        """Check if graph storage is available and initialized."""
        return self.storage is not None

    @property
    def node_count(self) -> int:
        """Get number of nodes in graph."""
        return len(self.storage) if self.storage else 0

    def __len__(self) -> int:
        """Return node count for len() support.

        WARNING: this class defines __len__ but not __bool__, so Python falls
        back to `len(obj) != 0` for `bool(obj)`. A freshly-created or just-cleared
        instance has 0 nodes and is therefore falsy despite being a perfectly
        valid, usable object. Callers checking for *existence* (as opposed to
        "does this have anything in it") must use `is not None`, not truthiness —
        see the clear_index() re-sync bug this caused in hybrid_searcher.py.
        """
        return self.node_count
