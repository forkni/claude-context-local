"""Graph integration layer for call graph storage operations."""

import ast
import functools
import logging
import posixpath
import re
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple


# Import graph storage for call graph
try:
    from graph.graph_storage import CodeGraphStorage

    GRAPH_STORAGE_AVAILABLE = True
except ImportError:
    GRAPH_STORAGE_AVAILABLE = False
    CodeGraphStorage = None

from chunking.language_registry import PSEUDO_LANGUAGES
from chunking.language_registry import language_group as _language_group
from chunking.relationships.relationship_types import RelationshipEdge, RelationshipType
from graph.schema import (
    EDGE_ATTR_CONFIDENCE,
    EDGE_ATTR_LINE,
    EDGE_ATTR_REFUSED,
    EDGE_ATTR_TYPE,
    NODE_ATTR_FILE,
    NODE_ATTR_HAS_BODY,
    NODE_ATTR_LANGUAGE,
    NODE_ATTR_NAME,
    NODE_ATTR_SPLIT_PART,
    NODE_ATTR_TYPE,
    is_phantom_node,
)
from search.chunk_id import is_chunk_id as _is_chunk_id
from search.config import get_search_config
from search.graph_view import GraphView
from utils.path_utils import normalize_path


if TYPE_CHECKING:
    from graph.graph_storage import DefinitionFacts, NodeChanges
    from search.metadata import MetadataStore
    from search.rust_module_index import RustModuleIndex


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


# Resolution of a call that the use paths put in the project, but not at a chunk:
# a trait's default method or a macro can still give it one.
_RUST_USE_MISSING = "rust_use_missing"


class _RustUsePass:
    """One build's Rust use-path decisions (ADR-0091 "D").

    :meth:`decide` returns None to leave a call to today's resolution, or
    ``(resolution, targets)``: an empty ``targets`` refuses the call (only the
    bare-name phantom edge stays), one target is an exact edge, several are
    ambiguous edges among the module-narrowed candidates only.
    """

    def __init__(
        self,
        fanout_cap: int,
        rust_chunks: dict[str, tuple[str, int, int, str]],
        index: "RustModuleIndex | None" = None,
    ) -> None:
        from search.rust_module_index import RustModuleIndex

        self.index = index or RustModuleIndex()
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
        return _RUST_USE_MISSING, []

    def _type_member(self, resolution, name_to_chunk_ids, rust_chunks):
        key = f"{resolution.item}::{resolution.rest[0]}"
        candidates = [
            cid for cid in name_to_chunk_ids.get(key, ()) if cid in rust_chunks
        ]
        # impl_crate_files parses every crate that can hold an `impl` of the
        # type (seconds on a big workspace), so ask only when it can matter.
        for crate_files in (self.index.crate_files, self.index.impl_crate_files):
            if not candidates:
                break
            files = crate_files(resolution)
            hits = [
                c
                for c in candidates
                if self.index.normalize(rust_chunks[c][0]) in files
            ]
            if hits:
                return self._pick("resolved", "rust_use", hits)
        self.counts["internal_missing"] += 1
        return _RUST_USE_MISSING, []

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
    call (only the bare-name phantom edge stays). A call of a project item that
    has no chunk (an enum variant, code that a macro writes) is refused too:
    the item is known, so another one of that name is wrong.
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
            return "scip", []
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


def _has_edges(metadata: "Mapping[str, Any]") -> bool:
    """Whether the chunk needs a graph node for its links, whatever its type.

    The unnamed chunk with a Rust file's statics calls what they initialize.
    """
    return bool(metadata.get("relationships") or metadata.get("calls"))


def _is_semantic(metadata: "Mapping[str, Any]") -> bool:
    """Whether the chunk is a symbol that has a graph node.

    A ``template`` chunk can also be an alias (``template <...> using``), which
    nothing calls. Only a function template has ``split_part`` (ADR-0060).
    """
    return metadata.get("chunk_type") in SEMANTIC_TYPES or bool(
        metadata.get("split_part")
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

# Real cross-group call pairs (caller group, callee group) to keep, e.g. a
# Python package that loads a Rust extension through pyo3. Empty on purpose:
# no measured case exists yet (hyprzero and twozero-dev 2026-11-24 had 0 real
# edges in 427 checked). Adding a pair needs that kind of evidence.
_CROSS_GROUP_CALL_ALLOWLIST: frozenset[tuple[str, str]] = frozenset()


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
_C_FAMILY_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {".c", ".cpp", ".cc", ".cxx", ".cu"}
)


@functools.lru_cache(maxsize=1 << 17)
def _is_c_family_source_file(chunk_id: str) -> bool:
    """True when a chunk_id's file portion has a C/C++ *source* (not header)
    extension -- ``.c``/``.cpp``/``.cc``/``.cxx``/``.cu`` vs. ``.h``/``.hpp``/etc.

    Used by prefer-definition disambiguation: a symbol declared in a header
    and defined in its matching source file should resolve to the
    definition, which carries the body and thus the outbound call edges.
    """
    file_portion = chunk_id.split(":", 1)[0]
    suffix = Path(file_portion).suffix.lower()
    return suffix in _C_FAMILY_SOURCE_EXTENSIONS


def _symbol_parts(symbol: str) -> list[str]:
    """Names in a C/C++ symbol, outermost first, without template arguments.

    ``ns.Foo<Box<T>>::run`` gives ``["ns", "Foo", "run"]``.
    """
    stripped = 1
    while stripped:
        symbol, stripped = re.subn(r"<[^<>]*>", "", symbol)
    return [part for part in symbol.replace("::", ".").split(".") if part]


@functools.lru_cache(maxsize=1 << 17)
def _innermost_name(chunk_id: str) -> tuple[str, ...]:
    """Parent and name of a C/C++ chunk, equal for a declaration and its definition.

    ``v.h:5-5:method:Foo.run`` and ``v.cpp:9-20:function:ns.Foo<T>::run`` both give
    ``("Foo", "run")``: a chunk in a header holds only its innermost parent.
    """
    return tuple(_symbol_parts(chunk_id.split(":", 3)[-1])[-2:])


class _FileIncludes:
    """The ``#include`` lines of one C/C++ file.

    The include folders of the build are not known. A line names the file at
    its path from the including folder, where the compiler looks first. When
    no candidate is there, it names every file whose path ends with the line's
    path: two files that end alike then both count as included.
    """

    __slots__ = ("_folder", "_lines", "_matches")

    def __init__(self, file: str) -> None:
        self._folder = posixpath.dirname(file)
        self._lines: list[tuple[str, str]] = []
        # By file: the lines that name it by place, and those that do by ending.
        self._matches: dict[str, tuple[frozenset[int], frozenset[int]]] = {}

    def add(self, include: str) -> None:
        include = normalize_path(include)
        near = posixpath.normpath(posixpath.join(self._folder, include))
        tail = "/".join(p for p in include.split("/") if p not in ("", ".", ".."))
        self._lines.append((near, tail))

    def _lines_naming(self, chunk_id: str) -> tuple[frozenset[int], frozenset[int]]:
        file = chunk_id.partition(":")[0]
        found = self._matches.get(file)
        if found is None:
            path = normalize_path(file)
            by_place = frozenset(
                i for i, (near, _) in enumerate(self._lines) if path == near
            )
            by_ending = frozenset(
                i
                for i, (_, tail) in enumerate(self._lines)
                if path == tail or path.endswith("/" + tail)
            )
            found = self._matches[file] = (by_place, by_ending - by_place)
        return found

    def named(self, candidates: list[str]) -> list[str]:
        """The candidates in a file that one of the lines names, in their order."""
        lines = [self._lines_naming(c) for c in candidates]
        placed = frozenset().union(*(by_place for by_place, _ in lines))
        return [
            c
            for c, (by_place, by_ending) in zip(candidates, lines, strict=True)
            if by_place or by_ending - placed
        ]


def _definitions_of(
    candidates: list[str],
    beside: set[str],
    definitions: "Mapping[str, _BuildSpec]",
) -> list[str]:
    """The C/C++ candidates of one symbol that can be the definition of a call.

    A function with a body beside the call (in the caller's file, or in a file
    it includes) is meant, not a function of that name elsewhere: a second body
    makes a second function. A declaration beside the call leads to a body
    elsewhere. One in a header has it in a source file, if there is one. One in
    a source file does not say where: two bodies are then a tie.

    Args:
        candidates: The candidates of the symbol.
        beside: The candidates beside the call; can hold other symbols.
        definitions: Every chunk by its id, for ``has_body``. When that is
            unknown (an index from before it), the candidate in a source file
            is taken as the body.
    """
    in_source = {c for c in candidates if _is_c_family_source_file(c)}

    def has_body(chunk_id: str) -> bool:
        spec = definitions.get(chunk_id)
        if spec is None or spec.has_body is None:
            return chunk_id in in_source
        return spec.has_body

    with_body = [c for c in candidates if has_body(c)]
    near = [c for c in candidates if c in beside]
    near_with_body = [c for c in with_body if c in beside]
    in_header = bool(near) and in_source.isdisjoint(near)
    # Beside a body, a declaration in a source file is a forward declaration. In
    # a header it can be an overload that has its body in a source file.
    if near_with_body and (len(near_with_body) == len(near) or not in_header):
        return near_with_body
    if in_header:
        source_bodies = [c for c in with_body if c in in_source]
        with_body = (near_with_body + source_bodies) or with_body
    return with_body or [c for c in candidates if c in in_source]


def _index_includes(definitions: "Iterable[_BuildSpec]") -> dict[str, _FileIncludes]:
    """Map each C/C++ file (as in a chunk id) to its ``#include`` lines."""
    includes: dict[str, _FileIncludes] = {}
    for spec in definitions:
        if spec.chunk_type == "include" and spec.language in _C_FAMILY_LANGUAGES:
            file = normalize_path(spec.chunk_id.partition(":")[0])
            if file not in includes:
                includes[file] = _FileIncludes(file)
            includes[file].add(spec.name)
    return includes


class _BuildSpec(NamedTuple):
    """One chunk as :meth:`GraphIntegration._two_pass_build` sees it.

    A caller comes from its stored metadata
    (:meth:`GraphIntegration._make_spec_from_embedding`), a definition from its
    graph node (:meth:`GraphIntegration._definitions`; no ``calls``). Holds only
    what call resolution reads; the chunk's node, relationships and containment
    are written by :meth:`GraphIntegration.add_chunk`.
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
    has_body: bool | None = None  # C/C++ functions of a definition; None: unknown
    split_part: str | None = None  # pieces of a function; see ChunkMetadata


# `resolver_source` values of the call edges that _two_pass_build itself writes.
# Any other value is an edge that a resolver tier (pyan, LibCST, LSP) added or
# upgraded (search/call_edge_injection.py).
_OWN_RESOLVER_SOURCES: frozenset[str | None] = frozenset({None, "scip", "scip_macro"})


def _parent_from_chunk_id(chunk_id: str, name: str) -> str | None:
    """Parent name in a chunk id's ``Parent.name`` symbol segment, if any."""
    symbol = chunk_id.split(":", 3)[-1]
    suffix = f".{name}"
    return symbol.removesuffix(suffix) or None if symbol.endswith(suffix) else None


def _lookup_names(name: str, parent_name: str | None, language: str) -> list[str]:
    """Names under which a call can find the chunk *name*.

    C/C++ chunk names arrive under both separators for the same logical symbol:
    a synthesized ``Parent.method`` for in-class declarations, and a verbatim
    ``Parent::method`` for out-of-class definitions. Indexing both spellings --
    full name, last segment, and parent plus leaf under both separators -- lands
    a declaration/definition pair in the same bucket, which is the prerequisite
    for prefer-definition disambiguation. Do NOT switch to ``::`` only: that
    would split the two halves of the same symbol into different buckets.

    Rust chunk names never contain ``::`` (``RustChunker``'s ``name`` is always
    a bare identifier), but its resolved ``self.``/``Type::``/``Self::`` calls
    carry ``Parent::method`` (``RustChunker._dispatch_call_site``), the key of
    the qualified-first branch in ``_resolve_call_target``.
    """
    if not name or name == "unknown":  # "unknown" is the placeholder name
        return []
    names = [name]
    if "." in name:
        names.append(name.split(".")[-1])
    if parent_name:
        names.append(f"{parent_name}.{name}")
    if language in _C_FAMILY_LANGUAGES or language in _RUST_LANGUAGES:
        if "::" in name:
            names += [name.split("::")[-1], name.replace("::", ".")]
        if parent_name:
            names.append(f"{parent_name}::{name}")
    if language in _C_FAMILY_LANGUAGES:
        # A C++ call holds two parts at most (`_qualified_call_name`), and
        # `namespace a::b` gives the parent "a::b".
        parts = f"{parent_name or ''}::{name}".replace(".", "::").split("::")
        innermost = "::".join(p for p in parts[-2:] if p)
        if innermost not in names:
            names.append(innermost)
    return names


def _index_names(
    definitions: "Iterable[_BuildSpec]",
) -> dict[str, defaultdict[str, list[str]]]:
    """Map each lookup name to its chunk ids, one map per language group.

    A call only resolves among chunks of its own group (CONTEXT.md "Language
    group"), so a Python `Path(...)` or `.pop()` never lands on a Rust
    `Path`/`pop` (hyprzero 2026-11-24: 0/80 sampled python->rust edges real,
    evaluation/LANGUAGE_FENCE_A1_SAMPLE_20261124.md).

    Name-resolution fence: pseudo-language chunks
    (``chunking.language_registry.PSEUDO_LANGUAGES``, e.g. TouchDesigner
    ``td_network`` operator chunks) are left out, so a Python call to ``view``
    never binds to a TD operator that happens to be named ``view`` (ADR-0062).
    ``include`` chunks are left out too: ``string(x)`` does not call the line
    ``#include <string>``. Of a split function (not in GLSL) only the first
    piece is a call target.
    """
    name_maps: dict[str, defaultdict[str, list[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for spec in definitions:
        if spec.language in PSEUDO_LANGUAGES or spec.chunk_type == "include":
            continue
        if spec.split_part == "rest":
            continue
        group_map = name_maps[_language_group(spec.language)]
        for key in _lookup_names(spec.name, spec.parent_name, spec.language):
            group_map[key].append(spec.chunk_id)
    return name_maps


def _not_methods(
    candidates: list[str],
    caller: "_BuildSpec | None",
    definitions: "Mapping[str, _BuildSpec]",
) -> list[str]:
    """*candidates* that a bare Python call ``name()`` can mean.

    Only ``obj.name()`` calls a method. The body of a class can call its own
    functions by their bare name.
    """

    def _is_method(chunk_id: str) -> bool:
        spec = definitions.get(chunk_id)
        if spec is None or not spec.parent_name:
            return False
        if (
            caller is not None
            and caller.name == spec.parent_name
            and caller.chunk_type in ("class", "decorated_definition")
            and caller.chunk_id.split(":")[0] == chunk_id.split(":")[0]
        ):
            return False
        return (spec.split_part or spec.chunk_type) in (
            "method",
            "decorated_definition",
        )

    return [c for c in candidates if not _is_method(c)]


class _RustNameMatch(NamedTuple):
    """What a Rust call can mean when only its text is known."""

    candidates: list[str]
    certain: bool  # False: the call's path does not name any of the candidates


def _rust_name_match(
    candidates: list[str],
    callee_qualified: str | None,
    is_method_call: bool,
    definitions: "Mapping[str, _BuildSpec]",
) -> _RustNameMatch:
    """The *candidates* of one name that a Rust call's text can mean.

    ``x.m()`` calls a method and ``f()`` never does. In ``Q::m()``, ``Q`` is the
    type of the method, or the module or crate of the function. When no
    candidate fits ``Q`` (a type of another crate, an alias, a generic
    parameter), all of them stay as a guess: ``certain`` is False.
    """

    def _is_method(chunk_id: str) -> bool:
        spec = definitions.get(chunk_id)
        if spec is not None and spec.split_part:
            return spec.split_part == "method"
        return chunk_id.split(":")[2:3] == ["method"]

    if not candidates:
        return _RustNameMatch([], True)
    if is_method_call:
        return _RustNameMatch([c for c in candidates if _is_method(c)], True)
    if not callee_qualified or "::" not in callee_qualified:
        return _RustNameMatch([c for c in candidates if not _is_method(c)], True)
    segments = _rust_call_segments("", callee_qualified)
    if not segments or len(segments) < 2:
        return _RustNameMatch(candidates, False)
    qualifier = segments[-2]
    if qualifier in ("self", "super", "crate"):
        return _RustNameMatch([c for c in candidates if not _is_method(c)], True)

    def _fits(chunk_id: str) -> bool:
        parents = chunk_id.rsplit(":", 1)[-1].split(".")[:-1]
        if parents:
            return parents[-1] == qualifier
        path = normalize_path(chunk_id.partition(":")[0]).split("/")
        module = path.pop().removesuffix(".rs")
        if module in ("mod", "lib", "main") and path:
            module = path.pop()
            if module == "src" and path:
                module = path.pop().replace("-", "_")  # the crate
        return module == qualifier

    fitting = [c for c in candidates if _fits(c)]
    return _RustNameMatch(fitting or candidates, bool(fitting))


def _rust_locations(
    definitions: "Iterable[_BuildSpec]",
) -> dict[str, tuple[str, int, int, str]]:
    """Map each Rust chunk id to its ``(file, start line, end line, chunk type)``.

    Of a split function only the first piece, as the function or method it is.
    """
    locations: dict[str, tuple[str, int, int, str]] = {}
    for spec in definitions:
        if spec.language in _RUST_LANGUAGES and spec.split_part != "rest":
            span = _chunk_line_span(spec.chunk_id)
            if span is not None:
                kind = spec.split_part or spec.chunk_type
                locations[spec.chunk_id] = (spec.file_path, *span, kind)
    return locations


def _match_definitions(
    changes: "NodeChanges",
) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """Tell the definitions that only moved from those that really changed.

    A chunk id holds the chunk's line range, so an edit gives a new id to every
    chunk below it. When a file still has the same number of chunks of one kind
    and symbol, they are the same definitions at new lines: a call has the same
    candidates in the same order, so its edge only needs the new id. A C/C++
    function that gained or lost its body is another definition.

    Returns:
        The new id of each moved chunk by its old id, and the ``(language group,
        lookup name)`` pairs whose set of definitions changed.
    """

    def by_definition(
        nodes: "dict[str, DefinitionFacts]",
    ) -> dict[tuple, list[str]]:
        found: dict[tuple, list[str]] = defaultdict(list)
        for chunk_id in sorted(nodes, key=_chunk_start_line):
            file, _, kind_and_symbol = chunk_id.split(":", 2)
            found[file, kind_and_symbol, *nodes[chunk_id]].append(chunk_id)
        return found

    removed, added = by_definition(changes.removed), by_definition(changes.added)
    moved: dict[str, str] = {}
    changed: set[tuple[str, str]] = set()
    for definition in removed.keys() | added.keys():
        old_ids, new_ids = removed.get(definition, []), added.get(definition, [])
        if len(old_ids) == len(new_ids):
            moved.update(zip(old_ids, new_ids, strict=True))
            continue
        _, _, name, language, *_ = definition
        parent_name = _parent_from_chunk_id((old_ids or new_ids)[0], name)
        changed.update(
            (_language_group(language), key)
            for key in _lookup_names(name, parent_name, language)
        )
    return moved, changed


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
        # Per-build cache, reset at the start of each _two_pass_build call.
        self._file_ast_cache: dict[str, tuple[str, ast.Module | None]] = {}
        # The Rust module layout of the last build, for _link_rust_traits.
        self._rust_modules: RustModuleIndex | None = None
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
                # ast.parse refuses a byte order mark in a string
                src = Path(file_path).read_text(encoding="utf-8-sig", errors="replace")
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
                {
                    "chunk_id": fake_chunk_id,
                    "parent_class": parent_name,
                    "file_path": file_path,  # the extractor reads its imports
                },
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
    # Call resolution
    # ------------------------------------------------------------------

    def _make_spec_from_embedding(
        self, chunk_id: str, meta: dict[str, Any]
    ) -> "_BuildSpec | None":
        """Normalise one chunk's metadata into a _BuildSpec.

        Returns None if the chunk should be skipped (non-semantic chunk_type
        carrying no edges — the same rule as add_chunk, so a chunk
        takes part in call resolution exactly when it has a graph node).
        """
        chunk_type = meta.get("chunk_type", "")
        if not _is_semantic(meta) and not _has_edges(meta):
            return None

        file_path = meta.get("file_path", "")

        # Normalise calls: handle split_block extraction fallback
        raw_calls: list[Any] = meta.get("calls", [])
        if (
            chunk_type == "split_block"
            and not raw_calls
            and meta.get("split_part") != "rest"
        ):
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

        return _BuildSpec(
            chunk_id=chunk_id,
            name=meta.get("name", "unknown") or "unknown",
            chunk_type=chunk_type,
            file_path=file_path,
            language=meta.get("language", "python"),
            parent_name=meta.get("parent_name"),
            calls=calls,
            split_part=meta.get("split_part"),
        )

    def _two_pass_build(
        self, definitions: "list[_BuildSpec]", callers: "list[_BuildSpec]"
    ) -> "dict[str, int]":
        """Resolve the callers' calls and write the call edges.

        Pass 1 indexes the names of *definitions*. Pass 2 resolves each call of
        *callers* against them and writes its edges. The nodes must exist
        already (:meth:`add_chunk`).

        Args:
            definitions: Every chunk a call may resolve to. Their order decides
                which candidates survive the ambiguous fan-out cap.
            callers: The chunks whose calls to resolve.

        Returns:
            Stats dict with keys: ``call_edges``, ``resolved_edges``,
            ``ambiguous_edges``, ``phantom_edges``. ``ambiguous_edges`` counts
            calls resolved to multiple candidate *real* chunk nodes (no phantom
            created); ``phantom_edges`` counts calls left on a bare-symbol
            phantom node because no candidate chunk could be found at all.
        """
        if self.storage is None or not callers:
            return {}

        # === PASS 1: index the definitions ===
        # Read once per build, not per call site -- get_search_config() does a
        # cheap stat() each call (documented as intentional in
        # SearchConfigManager.load_config), but one value covers the build.
        call_graph_config = get_search_config().call_graph
        # ADR-0091/0092: Rust chunk locations for use-path narrowing and SCIP
        # targets, filled only when a knob is on, so knob-off builds do no
        # extra work.
        use_paths_on = call_graph_config.rust_use_paths is True
        scip_on = call_graph_config.rust_scip is True
        name_maps = _index_names(definitions)
        includes_by_file = _index_includes(definitions)
        by_id = {
            d.chunk_id: d
            for d in definitions
            if d.language in _C_FAMILY_LANGUAGES
            or d.language in _RUST_LANGUAGES
            or d.language == "python"
        }
        rust_chunks = _rust_locations(definitions) if use_paths_on or scip_on else None

        # === PASS 2: add call edges ===
        # Build-time ambiguous fan-out cap (Wall-2 item 5, C-family and Rust).
        fanout_cap = call_graph_config.ambiguous_fanout_cap
        rust_use = (
            _RustUsePass(fanout_cap, rust_chunks)
            if rust_chunks and use_paths_on
            else None
        )  # None when the knob is off or the project has no Rust chunk
        graph_path = getattr(self.storage, "graph_path", None)
        rust_scip = (
            _RustScipPass.open(
                Path(graph_path).parent / "scip", rust_chunks, self._logger
            )
            if rust_chunks and scip_on and isinstance(graph_path, (str, Path))
            else None
        )
        self._file_ast_cache = {}
        self._call_extractor = None  # it keeps the imports of each file
        self._seen_split_methods = set()
        call_edges = 0
        resolved_edges = 0
        ambiguous_edges = 0
        phantom_edges = 0

        for spec in callers:
            name_to_chunk_ids = _call_target_map(name_maps, spec.language)
            caller_includes = includes_by_file.get(
                normalize_path(spec.chunk_id.partition(":")[0])
            )
            # Names whose every unlinked call was refused, for EDGE_ATTR_REFUSED.
            refused_names: set[str] = set()
            open_names: set[str] = set()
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
                            if resolution == _RUST_USE_MISSING:
                                open_names.add(callee_name)
                            else:
                                refused_names.add(callee_name)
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
                    # `Type::m`/`Self::m`/`mod::fn`) are downgraded only when
                    # the path does not name the candidate (`_rust_name_match`).
                    if (
                        is_rust
                        and callee_qualified
                        and callee_qualified.startswith("Self::")
                        and spec.parent_name
                    ):
                        # In an impl the chunker has put the type there. In a
                        # default method it is the trait's own method.
                        callee_qualified = callee_qualified.replace(
                            "Self", spec.parent_name, 1
                        )
                    if is_rust:
                        is_guess = not _rust_qualified_resolved(
                            callee_qualified, name_to_chunk_ids
                        ) and (
                            is_method_call
                            or not _rust_name_match(
                                name_to_chunk_ids.get(callee_name, []),
                                callee_qualified,
                                is_method_call,
                                by_id,
                            ).certain
                        )
                    else:
                        is_guess = (
                            is_method_call and spec.language in _C_FAMILY_LANGUAGES
                        )
                    resolved = self._resolve_call_target(
                        callee_name,
                        name_to_chunk_ids,
                        caller_file=spec.file_path,
                        callee_qualified=callee_qualified,
                        language=spec.language,
                        caller=spec,
                        is_method_call=is_method_call,
                        includes=caller_includes,
                        definitions=by_id,
                    )
                    if resolved:
                        self.storage.add_call_edge(
                            caller_id=spec.chunk_id,
                            callee_name=resolved,
                            line_number=line_number,
                            is_method_call=is_method_call,
                            is_resolved=True,
                            confidence="ambiguous" if is_guess else "exact",
                        )
                        call_edges += 1
                        if is_guess:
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
                            caller=spec,
                            is_method_call=is_method_call,
                            includes=caller_includes,
                            definitions=by_id,
                        )
                        # The project has the name, but `x.round()` calls no
                        # free function and `f()` no method.
                        ruled_out = (
                            is_rust
                            and not ambiguous
                            and bool(name_to_chunk_ids.get(callee_name))
                        )
                        (refused_names if ruled_out else open_names).add(callee_name)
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
                for name in refused_names - open_names:
                    self.storage.upgrade_call_edge(
                        spec.chunk_id, name, **{EDGE_ATTR_REFUSED: True}
                    )

            except Exception as e:  # noqa: BLE001 - resilience: per-spec edge failure, continue with remaining specs
                self._logger.warning(f"Failed to add edges for {spec.chunk_id}: {e}")

        if rust_scip is not None:
            rust_scip.log(self._logger)
            rust_scip.close()
        if rust_use is not None:
            rust_use.log(self._logger)
            self._rust_modules = rust_use.index

        return {
            "call_edges": call_edges,
            "resolved_edges": resolved_edges,
            "ambiguous_edges": ambiguous_edges,
            "phantom_edges": phantom_edges,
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

        Runs from ``IndexWriteStage.retarget_td_script_edges`` after each
        index pass, so it must be -- and is -- idempotent: a second call
        returns 0.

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

            if not _is_semantic(metadata):
                # Allow through if it has relationships or calls (edge case)
                if not _has_edges(metadata):
                    self._chunk_stats["skipped_non_semantic"] += 1
                    return
                self._chunk_stats["non_semantic_with_relationships"] += 1

            self._chunk_stats["added"] += 1

            # Add node for this chunk
            facts = {
                key: metadata[key]
                for key in (NODE_ATTR_HAS_BODY, NODE_ATTR_SPLIT_PART)
                if metadata.get(key) is not None
            }
            self.storage.add_node(
                chunk_id=chunk_id,
                name=metadata.get("name") or "unknown",
                # pyrefly: ignore [bad-argument-type]
                chunk_type=chunk_type,
                file_path=metadata.get("file_path", ""),
                language=metadata.get("language", "python"),
                **facts,
            )

            self._add_bare_name_call_edges(chunk_id, metadata)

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

            # class -> method containment (see _containment_edge); a split
            # function is one member, its first piece
            parent_chunk_id = metadata.get("parent_chunk_id")
            if (
                parent_chunk_id
                and parent_chunk_id != chunk_id
                and metadata.get("split_part") != "rest"
            ):
                self.storage.add_relationship_edge(
                    _containment_edge(parent_chunk_id, chunk_id)
                )
                self._chunk_stats["containment_edges"] += 1

        except (KeyError, TypeError) as e:
            self._chunk_stats["errors"] += 1
            self._logger.warning(f"Failed to add {chunk_id} to graph: {e}")

    def _add_bare_name_call_edges(
        self, chunk_id: str, metadata: dict[str, Any]
    ) -> None:
        """Write one edge from the chunk to the bare name of each of its calls."""
        for call_dict in metadata.get("calls", []):
            if call_dict.get("in_macro"):
                # A macro call candidate is an edge only through the SCIP
                # tier (ADR-0092 amendment).
                continue
            self.storage.add_call_edge(
                caller_id=chunk_id,
                callee_name=call_dict.get("callee_name", "unknown"),
                line_number=call_dict.get("line_number", 0),
                is_method_call=call_dict.get("is_method_call", False),
            )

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

    def resolve_call_edges(self, metadata_store: "MetadataStore") -> None:
        """Bring the resolved call edges up to date with the chunk nodes.

        Run after an index pass has added (:meth:`add_chunk`) and removed its
        nodes. Calls resolve among all chunks in the graph, so the edges are
        those that a full index of the same files gives (ADR-0096 lists the
        Rust exceptions). Only callers whose result can differ are resolved
        again (:meth:`_callers_to_resolve`); in a full index that is every
        chunk. An edge into a chunk that only moved gets the chunk's new id.

        Edges that a resolver tier (pyan, LibCST, LSP) wrote or upgraded keep
        that tier's attributes.

        Args:
            metadata_store: Holds the stored calls of every chunk.
        """
        if self.storage is None:
            return
        changes = self.storage.take_node_changes()
        if not changes.added and not changes.removed:
            return
        definitions = self._definitions()
        callers = []
        tier_edges = []
        for chunk_id in self._callers_to_resolve(changes, definitions):
            metadata = metadata_store.get_chunk_metadata(chunk_id)
            if metadata is None:
                continue
            if chunk_id not in changes.added:
                tier_edges += self._drop_own_call_edges(chunk_id)
                self._add_bare_name_call_edges(chunk_id, metadata)
            spec = self._make_spec_from_embedding(chunk_id, metadata)
            if spec is not None:
                callers.append(spec)

        stats = self._two_pass_build(definitions, callers)

        for caller_id, callee_id, attrs in tier_edges:
            self.storage.upgrade_call_edge(caller_id, callee_id, **attrs)
        self._link_rust_traits(changes, definitions)
        # A split piece can lose its bare-name edge when its call resolves.
        self.storage.prune_orphan_symbol_nodes()
        self._logger.info(
            f"Resolved calls of {len(callers)} chunks "
            f"({len(changes.added)} new, {len(definitions)} in the graph): "
            f"{stats.get('call_edges', 0)} call edges "
            f"({stats.get('resolved_edges', 0)} resolved, "
            f"{stats.get('ambiguous_edges', 0)} ambiguous, "
            f"{stats.get('phantom_edges', 0)} phantom)"
        )

    def _link_rust_traits(
        self, changes: "NodeChanges", definitions: "list[_BuildSpec]"
    ) -> None:
        """Link traits to their implementations (search.rust_trait_links)."""
        # The module layout that the build has read; it can be stale next time.
        modules, self._rust_modules = self._rust_modules, None
        if get_search_config().call_graph.rust_use_paths is not True:
            return
        from search.rust_trait_links import link_trait_impls

        traits = _rust_locations(d for d in definitions if d.chunk_type == "trait")
        paths = _RustUsePass(2, traits, modules)

        def find_trait(
            file: str, line: int, path: str, name: str, by_name: dict[str, list[str]]
        ) -> str | None:
            decision = paths.decide(file, line, name, path, by_name)
            # "rust_use_fallback" is the only trait of that name in the crate, not
            # the one at the path: a macro can write another one there.
            if decision is None or decision[0] != "rust_use" or len(decision[1]) != 1:
                return None
            return decision[1][0]

        try:
            link_trait_impls(self.storage, changes, find_trait)
        except Exception as e:  # noqa: BLE001 - resilience: the calls stay usable without trait links
            self._logger.warning(f"Failed to link Rust traits: {e}")

    def _definitions(self) -> "list[_BuildSpec]":
        """Every chunk node, by file and start line.

        The order must not depend on when a chunk was indexed: it decides which
        candidates survive the fan-out cap, and which piece of a split method
        emits that method's calls.
        """
        definitions = [
            _BuildSpec(
                chunk_id=node_id,
                name=attrs[NODE_ATTR_NAME],
                chunk_type=attrs[NODE_ATTR_TYPE],
                file_path=attrs[NODE_ATTR_FILE],
                language=attrs[NODE_ATTR_LANGUAGE],
                parent_name=_parent_from_chunk_id(node_id, attrs[NODE_ATTR_NAME]),
                calls=[],
                has_body=attrs.get(NODE_ATTR_HAS_BODY),
                split_part=attrs.get(NODE_ATTR_SPLIT_PART),
            )
            for node_id, attrs in GraphView(self.storage).nodes_with_attrs()
            if attrs.get(NODE_ATTR_NAME) and not is_phantom_node(attrs)
        ]
        definitions.sort(
            key=lambda d: (
                d.chunk_id.partition(":")[0],
                _chunk_start_line(d.chunk_id),
                d.chunk_id,
            )
        )
        return definitions

    def _callers_to_resolve(
        self, changes: "NodeChanges", definitions: "list[_BuildSpec]"
    ) -> list[str]:
        """Ids of the chunks whose calls may resolve differently, in graph order.

        These are the new chunks, the callers of a name whose definitions
        changed, and the callers that lost an edge with a removed chunk. An edge
        lost only because its callee moved is written back here instead.
        """
        if len(changes.added) == len(definitions):
            return [d.chunk_id for d in definitions]
        view = GraphView(self.storage)
        moved, changed_names = _match_definitions(changes)
        callers = set(changes.added)
        for caller, callee, attrs in changes.cut_off_calls:
            if view.contains(caller) and caller not in changes.added:
                if callee in moved:
                    self.storage.restore_call_edge(caller, moved[callee], attrs)
                else:
                    callers.add(caller)
        for group, name in changed_names:
            callers.update(
                edge.source
                for edge in view.in_edges(name)
                if edge.key == "calls"
                and _language_group(
                    view.node_attrs(edge.source).get(NODE_ATTR_LANGUAGE)
                )
                == group
            )
        callers.update(self._split_callers_of(changed_names, definitions))
        return [d.chunk_id for d in definitions if d.chunk_id in callers]

    def _split_callers_of(
        self, names: set[tuple[str, str]], definitions: "list[_BuildSpec]"
    ) -> list[str]:
        """Split pieces with a call edge to a chunk that has one of the names.

        A split piece's calls come from its source, not from its metadata, so it
        can have a resolved edge without the bare-name edge that other callers
        are found by.
        """
        if not names:
            return []
        view = GraphView(self.storage)
        by_id = {d.chunk_id: d for d in definitions}
        return [
            d.chunk_id
            for d in definitions
            if d.chunk_type == "split_block"
            and any(
                edge.key == "calls"
                and (callee := by_id.get(edge.target)) is not None
                and any(
                    (_language_group(callee.language), name) in names
                    for name in _lookup_names(
                        callee.name, callee.parent_name, callee.language
                    )
                )
                for edge in view.out_edges(d.chunk_id)
            )
        ]

    def _drop_own_call_edges(self, caller_id: str) -> list[tuple[str, str, dict]]:
        """Remove the caller's call edges, except those of a resolver tier.

        Returns:
            ``(caller, callee, attributes)`` of each resolver tier's edge.
        """
        tier_edges = []
        for edge in GraphView(self.storage).out_edges(caller_id):
            if edge.key != "calls":
                continue
            if edge.attrs.get("resolver_source") in _OWN_RESOLVER_SOURCES:
                self.storage.remove_edge(caller_id, edge.target, edge.key)
            else:
                tier_edges.append((caller_id, edge.target, dict(edge.attrs)))
        return tier_edges

    def _resolve_call_target(
        self,
        callee_name: str,
        name_to_chunk_ids: dict[str, list[str]],
        caller_file: str | None = None,
        callee_qualified: str | None = None,
        language: str = "python",
        caller: "_BuildSpec | None" = None,
        is_method_call: bool = False,
        includes: "_FileIncludes | None" = None,
        definitions: "Mapping[str, _BuildSpec] | None" = None,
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
            caller: The calling chunk. C-family only: its kind and parents
                say which candidates a bare call can mean.
            is_method_call: True for ``obj.m()`` / ``ptr->m()``. C-family only.
            includes: The ``#include`` lines of the caller's file
                (:func:`_index_includes`). C-family only.
            definitions: Every chunk by its id. C-family only.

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
        if language == "python" and not is_method_call:
            candidates = _not_methods(candidates, caller, definitions or {})
        if language in _RUST_LANGUAGES:
            candidates = _rust_name_match(
                candidates, callee_qualified, is_method_call, definitions or {}
            ).candidates

        # C-family: the symbol nearest to the call, then its definition
        # (Wall-2 item 4, prefer-definition). See _c_family_choice. Also for
        # one candidate: a method is no target of a bare call in a function.
        if candidates and language in _C_FAMILY_LANGUAGES:
            target, _ = self._c_family_choice(
                callee_name,
                candidates,
                caller_file,
                caller,
                is_method_call,
                includes,
                definitions or {},
            )
            if target is not None:
                return target
        elif len(candidates) == 1:
            return candidates[0]

        # Context-aware disambiguation: prefer same-file match for ambiguous calls
        if len(candidates) > 1 and caller_file:
            # Scope-aware disambiguation: prefer the file the caller's own
            # import actually points at (Part 3 of the call-graph deepening).
            # Not for C-family: _c_family_choice has read the caller's file.
            c_family = language in _C_FAMILY_LANGUAGES
            suffix = (
                None
                if c_family
                else _qualified_to_file_suffix(callee_qualified, caller_file)
            )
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
            same_file = (
                []
                if c_family
                else [c for c in candidates if _file_suffix_matches(c, caller_file)]
            )
            if len(same_file) == 1:
                return same_file[0]

            # Split block disambiguation: when all candidates are split_blocks
            # of the same function (same file, same name), resolve to the first
            # block (lowest start line = function entry point). This fixes graph
            # isolation for large split functions. Only for GLSL: of the other
            # languages only a first piece is a candidate, so several are several
            # functions.
            if len(candidates) > 1 and language == "glsl":
                split_blocks = [c for c in candidates if ":split_block:" in c]
                if len(split_blocks) == len(candidates):
                    # All candidates are split_blocks - pick the entry block
                    split_blocks.sort(key=_chunk_start_line)
                    return split_blocks[0]

        # No match or still ambiguous — caller should check _get_ambiguous_candidates
        return None

    def _c_family_choice(
        self,
        callee_name: str,
        candidates: list[str],
        caller_file: str | None,
        caller: "_BuildSpec | None",
        is_method_call: bool,
        includes: "_FileIncludes | None",
        definitions: "Mapping[str, _BuildSpec]",
    ) -> tuple[str | None, list[str]]:
        """Choose the target of one C/C++ call among the candidates of its name.

        A candidate's symbol is its ``(parent, name)`` (:func:`_innermost_name`):
        a declaration and its definition are one symbol.

        1. A bare call in a namespace-scope function never means a class
           member, so methods and their out-of-class definitions are left out.
           Constructors stay: ``Foo()`` makes a ``Foo``.
        2. The symbols nearest to the call come first: those of the caller's
           own file, else those of a file it includes itself (with the
           source-file definition of a declaration found there).
        3. Of several symbols, the one in the caller's own class or namespace
           (not for ``obj.m()``: that is a member of the object's class).
        4. One symbol left gives its definition (:func:`_definitions_of`), else
           the only candidate.

        Each rule reads the caller's own chunk and file, and the file, kind and
        symbol of the candidates. It must not read more (a candidate's lines,
        the files that another file includes): an incremental pass resolves a
        caller again only when one of these, ``has_body`` or ``split_part``
        changes (:func:`_match_definitions`).

        The link is exact when rule 2 found the symbol near the call, or when
        the name has one symbol in the whole project. A choice that rests on
        rule 1 or 3 alone is returned as the single ambiguous candidate: on
        voro-engine a third of such targets were in no file the caller sees.

        Returns:
            ``(target, [])`` for an exact link, else ``(None, candidates)``
            with the candidates the call can mean, nearest first.
        """
        symbol = {c: _innermost_name(c) for c in candidates}

        def kind(chunk_id: str) -> str:
            # The id of a split function's piece says only `split_block`.
            spec = definitions.get(chunk_id)
            return (spec and spec.split_part) or chunk_id.split(":", 3)[2]

        pool = candidates
        bare = not is_method_call and "::" not in callee_name
        if (
            bare
            and caller is not None
            and (caller.split_part or caller.chunk_type) == "function"
            and "::" not in caller.name
        ):
            members = {
                symbol[c]
                for c in pool
                if kind(c) == "method" and symbol[c][:-1] != symbol[c][-1:]
            }
            pool = [c for c in pool if symbol[c] not in members]

        if caller is not None:
            # Both ids hold the relative path: `main.cpp` is not `tools/main.cpp`.
            own_file = caller.chunk_id.partition(":")[0]
            first = [c for c in pool if c.partition(":")[0] == own_file]
        else:
            first = [
                c for c in pool if caller_file and _file_suffix_matches(c, caller_file)
            ]
        beside = first
        if not first and includes is not None:
            beside = includes.named(pool)
            declared = {symbol[c] for c in beside}
            first = beside + [
                c
                for c in pool
                if c not in beside
                and _is_c_family_source_file(c)
                and symbol[c] in declared
            ]
        near = bool(first)
        first = first or pool
        # `obj.m()` is a member of the object's class, not of the caller's.
        if (
            caller is not None
            and not is_method_call
            and len({symbol[c] for c in first}) > 1
        ):
            scopes = _symbol_parts(f"{caller.parent_name or ''}.{caller.name}")[:-1]
            for scope in reversed(scopes):
                inside = [c for c in first if symbol[c][:-1] == (scope,)]
                if inside:
                    first = inside
                    # A namespace of that name is the caller's own. A class of
                    # that name in a file the caller does not see can be another
                    # class (`Node`, `State`): that stays a guess.
                    near = near or not any(kind(c) == "method" for c in inside)
                    break

        target = None
        if len({symbol[c] for c in first}) == 1:
            chosen = symbol[first[0]]
            defined = _definitions_of(
                [c for c in pool if symbol[c] == chosen], set(beside), definitions
            )
            if len(defined) == 1:
                target = defined[0]
            elif len(first) == 1 and not defined:
                target = first[0]
            else:
                # Overloads: their definitions before their declarations.
                first = defined + [c for c in first if c not in defined]
        if target is None:
            return None, first + [c for c in pool if c not in first]
        if near or len(set(symbol.values())) == 1:
            return target, []
        return None, [target]

    def _get_ambiguous_candidates(
        self,
        callee_name: str,
        name_to_chunk_ids: dict[str, list[str]],
        caller_file: str | None = None,
        callee_qualified: str | None = None,
        language: str = "python",
        fanout_cap: int | None = None,
        caller: "_BuildSpec | None" = None,
        is_method_call: bool = False,
        includes: "_FileIncludes | None" = None,
        definitions: "Mapping[str, _BuildSpec] | None" = None,
    ) -> list[str]:
        """Return candidate chunk_ids for a callee name that has multiple matches.

        Used by the call-site in ``_two_pass_build`` when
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
            caller: The calling chunk (C-family only).
            is_method_call: True for ``obj.m()`` / ``ptr->m()`` (C-family only).
            includes: The ``#include`` lines of the caller's file (C-family
                only). With these three, a C/C++ call gets only the
                candidates it can mean, nearest first, so that the cap cuts
                the far ones (:meth:`_c_family_choice`).
            definitions: Every chunk by its id (C-family only).

        Returns:
            List of candidate chunk_ids (possibly empty), truncated to
            `fanout_cap` entries when `language` is C-family or Rust and a
            cap is given.
        """
        candidates = list(name_to_chunk_ids.get(callee_name, []))
        if language == "python" and not is_method_call:
            candidates = _not_methods(candidates, caller, definitions or {})
        if language in _RUST_LANGUAGES:
            candidates = _rust_name_match(
                candidates, callee_qualified, is_method_call, definitions or {}
            ).candidates
        if candidates and language in _C_FAMILY_LANGUAGES:
            _, candidates = self._c_family_choice(
                callee_name,
                candidates,
                caller_file,
                caller,
                is_method_call,
                includes,
                definitions or {},
            )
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
