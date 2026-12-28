"""Single owner of the chunk_id wire format: 'file:lines:type:name'.

Format invariant: at least 3 colons, components are:
  parts[0] = relative file path (forward slashes after normalization)
  parts[1] = "start-end" line range
  parts[2] = chunk kind (function, class, method, split_block, ...)
  parts[3] = symbol name, possibly qualified ("ClassName.method")

All callers that need to read or validate chunk_ids should import from here
rather than re-implementing the format themselves.
"""

import logging
import re
from dataclasses import dataclass

from utils.path_utils import normalize_path


logger = logging.getLogger(__name__)

# Minimum number of ":" separators for a string to be a valid chunk_id.
# Symbol-only strings ("Exception", "login") have 0–2 colons.
MIN_CHUNK_ID_COLONS = 3


# ---------------------------------------------------------------------------
# ChunkId value type
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChunkId:
    """Parsed representation of a chunk_id string.

    Prefer the module-level helper functions for simple one-shot needs;
    use ChunkId.parse() when you need to access multiple fields.
    """

    file_path: str  # normalized (forward-slash) relative path
    line_start: int
    line_end: int
    kind: str  # e.g. "function", "class", "method", "split_block"
    name: str  # may be qualified: "ClassName.method"

    @classmethod
    def parse(cls, raw: str) -> "ChunkId | None":
        """Parse a raw chunk_id string.

        Returns None when the string does not match the expected format.

        Examples:
            >>> ChunkId.parse("search/filters.py:22-31:function:normalize_path")
            ChunkId(file_path='search/filters.py', line_start=22, line_end=31,
                    kind='function', name='normalize_path')
            >>> ChunkId.parse("login")   # bare symbol name
            None
        """
        parts = raw.split(":")
        if len(parts) < 4:
            return None
        line_range = parts[1]
        if "-" not in line_range:
            return None
        try:
            start, end = map(int, line_range.split("-", 1))
        except ValueError:
            return None
        return cls(
            file_path=normalize_path(parts[0]),
            line_start=start,
            line_end=end,
            kind=parts[2],
            name=parts[3],
        )

    @property
    def line_count(self) -> int:
        """Number of lines in this chunk (inclusive)."""
        return self.line_end - self.line_start + 1

    def without_line_range(self) -> str:
        """Return 'file:kind:name' without the line-range component.

        Used for split_block deduplication: two split_block pieces of the same
        function share the same without_line_range() value.
        """
        return f"{self.file_path}:{self.kind}:{self.name}"

    def __str__(self) -> str:
        """Round-trip back to the canonical wire format."""
        return f"{self.file_path}:{self.line_start}-{self.line_end}:{self.kind}:{self.name}"


# ---------------------------------------------------------------------------
# Module-level helpers — the seam most call sites actually use
# ---------------------------------------------------------------------------


def is_chunk_id(raw: str) -> bool:
    """Return True if *raw* looks like a chunk_id rather than a bare symbol name.

    Real chunk IDs have format: "file.py:10-20:function:name" (≥3 colons).
    Symbol names ("Exception", "login") have 0–2 colons.

    This is intentionally a cheap heuristic (colon count), not a full parse.
    """
    return raw.count(":") >= MIN_CHUNK_ID_COLONS


def _canonical_path_sep(path: str) -> str:
    """Backslashes (single or double/JSON-escaped) → '/', then collapse repeats.

    Idempotent.  A relative path never legitimately contains '//' or '\\', so
    collapsing is lossless.  Fixes the gap where ``normalize_path`` turns the
    double-escaped ``\\\\`` into ``//`` instead of ``/``.

    Examples:
        >>> _canonical_path_sep("search\\\\reranker.py")   # double-escaped
        "search/reranker.py"
        >>> _canonical_path_sep("search//reranker.py")     # repeated slash
        "search/reranker.py"
    """
    p = normalize_path(path)  # "\\" and "\" → "/" (double-backslash becomes "//")
    while "//" in p:
        p = p.replace("//", "/")
    return p


def normalize(raw: str) -> str:
    """Normalize path separators in *raw* to a single canonical forward slash.

    Handles Windows backslashes (single and JSON-double-escaped) in the
    file-path component and collapses any repeated slashes introduced by the
    double-escape round-trip.  Reconstructs the colon-delimited structure so
    only the file path is touched.

    This is the **single owner** of chunk_id path canonicalization.  Route all
    callers here rather than reimplementing.

    Idempotent: ``normalize(normalize(x)) == normalize(x)``

    Examples:
        >>> normalize("search\\\\reranker.py:36-137:method:rerank")
        "search/reranker.py:36-137:method:rerank"
        >>> normalize("search\\reranker.py:36-137:method:rerank")
        "search/reranker.py:36-137:method:rerank"
        >>> normalize("search/reranker.py:36-137:method:rerank")
        "search/reranker.py:36-137:method:rerank"
    """
    parts = raw.split(":")
    if len(parts) >= 4:
        return f"{_canonical_path_sep(parts[0])}:{':'.join(parts[1:])}"
    return _canonical_path_sep(raw)


def extract_name(raw: str) -> str:
    """Extract the symbol name (4th component) from a chunk_id.

    Returns an empty string if the string has fewer than 4 components.

    Examples:
        "search/searcher.py:37-52:method:IntelligentSearcher.__init__"
            → "IntelligentSearcher.__init__"
        "scripts/list_projects_display.py:24-85:function:main" → "main"
        "login"  → ""
    """
    parts = raw.split(":")
    return parts[3] if len(parts) >= 4 else ""


def extract_line_count(raw: str) -> int:
    """Parse the line-range component and return the line count.

    Returns 0 when the format is unrecognised or the range cannot be parsed.

    Examples:
        "embeddings/embedder.py:276-1330:class:CodeEmbedder" → 1055
        "search/filters.py:22-31:function:normalize_path" → 10
        "invalid:format" → 0
    """
    parts = raw.split(":")
    if len(parts) < 2:
        logger.warning("Malformed chunk_id (insufficient parts): %s", raw)
        return 0
    line_range = parts[1]
    if "-" not in line_range:
        logger.warning("Malformed chunk_id (no line range): %s", raw)
        return 0
    try:
        start, end = map(int, line_range.split("-", 1))
        return end - start + 1
    except (ValueError, IndexError):
        logger.warning("Malformed chunk_id (invalid line range): %s", raw)
        return 0


def strip_line_range(raw: str) -> str:
    """Return 'file:kind:name' without the line-range component.

    Mirrors ChunkId.without_line_range() for callers that do not need a parsed
    ChunkId object.  Returns *raw* unchanged when it has fewer than 4 components.

    Used for split_block deduplication in MRR / Recall evaluation.

    Examples:
        "search/filters.py:22-31:function:normalize_path"
            → "search/filters.py:function:normalize_path"
        "login" → "login"
    """
    parts = raw.split(":")
    if len(parts) < 4:
        return raw
    return f"{parts[0]}:{parts[2]}:{parts[3]}"


# Kinds that are structural artifacts of chunking rather than real symbol
# kinds.  ``split_block`` fragments of one oversized method/function must
# share a dedup key with each other (and with golden labels, which use the
# parent kind).  Extend this mapping if new synthetic kinds appear.
_KIND_COLLAPSE = {"split_block": "method"}

#: Kinds the chunkers write between the line range and the name. Used to tell
#: the kind from the path in an id that was written without its line range.
_CHUNK_KINDS = frozenset(
    {
        "class",
        "declaration",
        "decorated_definition",
        "enum",
        "function",
        "function_expression",
        "generator_function_declaration",
        "impl",
        "include",
        "interface",
        "macro",
        "merged",
        "method",
        "module",
        "module_preamble",
        "namespace",
        "network",
        "operator",
        "preproc_call",
        "preproc_conditional",
        "split_block",
        "struct",
        "template",
        "trait",
        "type",
        "type_definition",
        "union",
        "whole_file",
    }
)

#: One colon between id components; the ``::`` of ``Type::method`` is no separator.
_SINGLE_COLON = re.compile(r"(?<!:):(?!:)")


def _is_line_range(component: str) -> bool:
    """Return True when *component* looks like a 'start-end' line range."""
    start, sep, end = component.partition("-")
    return bool(sep) and start.isdigit() and end.isdigit()


def dedup_key(raw: str) -> str:
    """Canonical identity key for split_block-aware deduplication.

    Strips the line-range component, normalizes path separators, and
    collapses ``split_block`` to its parent kind (``method``) so fragments
    of one oversized function share a single key.  Line numbers shift as
    code evolves and split points are a structural detail — identity is the
    stable ``file_path:kind:name`` portion.

    Unlike :func:`strip_line_range`, this also handles 3-part module ids
    ("file.py:1-8:module" → "file.py:module") and file paths containing a
    drive-letter colon.  Strings without a recognizable line-range component
    are returned with only path separators normalized.

    This is the **single owner** of dedup-key semantics.  Both the live
    search path and evaluation metrics must route here so that "one logical
    hit" means the same thing in production and in benchmarks.

    Examples:
        >>> dedup_key("search/filters.py:22-31:function:normalize_path")
        'search/filters.py:function:normalize_path'
        >>> dedup_key("graph/g.py:276-310:split_block:GraphIntegration.populate")
        'graph/g.py:method:GraphIntegration.populate'
        >>> dedup_key("merkle/__init__.py:1-8:module")
        'merkle/__init__.py:module'
    """
    parts = raw.split(":")
    # Locate the line-range component: normally parts[1], but later when the
    # file path itself contains a drive-letter colon ("F:/x/y.py:10-20:...").
    for i in range(1, len(parts) - 1):
        if _is_line_range(parts[i]):
            file_path = _canonical_path_sep(":".join(parts[:i]))
            kind = _KIND_COLLAPSE.get(parts[i + 1], parts[i + 1])
            rest = parts[i + 2 :]
            return ":".join([file_path, kind, *rest])
    return normalize(raw)


def derive_symbol_hint(raw: str) -> tuple[str, str] | None:
    """Best-effort recovery of (file_path, symbol_name) from a malformed chunk_id.

    Used when an exact chunk_id lookup misses — either the line range has drifted
    (incremental reindex moved the chunk) or the string is an agent-constructed
    shorthand like ``"file.py:symbol"`` instead of the full canonical form. Callers
    retry resolution by the derived symbol name, using the derived file path as a
    same-file preference hint (not a hard filter — the symbol may have moved files).

    Returns ``None`` when no symbol name can be derived: the last component is a
    line range (nothing but a path — see :func:`_is_line_range`) or a bare chunk
    kind with no trailing name (e.g. ``"merged"``), or the string has no colon at
    all (a bare symbol name — pass it via ``symbol_name=`` instead).

    Mirrors the drive-letter-aware line-range scan in :func:`dedup_key` so a path
    like ``"F:/proj/a.py"`` is not mistaken for two components.

    Examples:
        >>> derive_symbol_hint("tools/td_layout.py:score_layout")
        ('tools/td_layout.py', 'score_layout')
        >>> derive_symbol_hint("tools/td_layout.py:498-535:function:score_layout")
        ('tools/td_layout.py', 'score_layout')
        >>> derive_symbol_hint("F:/proj/a.py:10-20:function:foo")
        ('F:/proj/a.py', 'foo')
        >>> derive_symbol_hint("tools/td_layout.py:function:score_layout")
        ('tools/td_layout.py', 'score_layout')
        >>> derive_symbol_hint("src/timer.rs:Timer::start")
        ('src/timer.rs', 'Timer::start')
        >>> derive_symbol_hint("src/auth.py:10-20")  # last segment is a line range
        >>> derive_symbol_hint("src/foo.py:1-5:merged")  # nameless — kind, not a name
        >>> derive_symbol_hint("score_layout")  # no colon — use symbol_name= instead
    """
    parts = raw.split(":")
    if len(parts) < 2:
        return None
    last = parts[-1]
    if _is_line_range(last):
        # Nothing but a path + line range ("src/auth.py:10-20") — no symbol to derive.
        return None

    # Locate a line-range component, if present, so the path/kind/name split is
    # correct even when the path itself contains a colon (drive letter).
    for i in range(1, len(parts) - 1):
        if _is_line_range(parts[i]):
            file_path = _canonical_path_sep(":".join(parts[:i]))
            if i + 2 >= len(parts):
                # "path:range:kind" with nothing after — e.g. a nameless "merged"
                # chunk. The trailing component is a kind, not a symbol name.
                return None
            name = ":".join(parts[i + 2 :])
            return file_path, name

    # No line-range component anywhere: "path:symbol" or "path:kind:symbol"
    # shorthand — the last segment is the name, the rest (without a kind) the path.
    parts = _SINGLE_COLON.split(raw)
    name = parts.pop()
    if not parts or name in _CHUNK_KINDS:
        return None
    if len(parts) > 1 and parts[-1] in _CHUNK_KINDS:
        parts.pop()
    return _canonical_path_sep(":".join(parts)), name


def dedupe_results(results: list) -> list:
    """Collapse results sharing a :func:`dedup_key` to the first occurrence.

    *results* is any sequence of objects with a ``chunk_id`` attribute, already
    ordered by relevance (best first) — the surviving entry per key is therefore
    the best-ranked fragment.  Order of survivors is preserved.

    Used to keep split_block fragments of one oversized function from occupying
    multiple top-k slots; must run *before* truncation so freed slots backfill
    with distinct chunks.
    """
    seen: set[str] = set()
    survivors = []
    for result in results:
        key = dedup_key(result.chunk_id)
        if key not in seen:
            seen.add(key)
            survivors.append(result)
    return survivors


def build(
    file_path: str,
    line_start: int,
    line_end: int,
    kind: str,
    name: str | None = None,
) -> str:
    """Build a canonical chunk_id string.

    The ``:name`` suffix is omitted when *name* is falsy (``None`` or ``""``),
    replicating the conditional-suffix behaviour of the three hand-rolled copies
    in the chunker.  ``ChunkId.__str__()`` cannot be used here because it
    always appends ``:name`` even when empty.

    This is the **single forward builder** for the wire format owned by this
    module.  Route all new chunk_id construction through ``build()``; use
    ``ChunkId.parse()`` / ``normalize()`` for reading/normalising existing ids.

    Examples:
        >>> build("search/filters.py", 22, 31, "function", "normalize_path")
        'search/filters.py:22-31:function:normalize_path'
        >>> build("src/foo.py", 1, 5, "merged", None)
        'src/foo.py:1-5:merged'
        >>> build("src/foo.py", 1, 5, "merged", "Bar.foo")
        'src/foo.py:1-5:merged:Bar.foo'
        >>> build("src/foo.py", 1, 5, "merged", "")   # empty → omitted
        'src/foo.py:1-5:merged'
    """
    normalized = _canonical_path_sep(file_path)
    base = f"{normalized}:{line_start}-{line_end}:{kind}"
    return f"{base}:{name}" if name else base
