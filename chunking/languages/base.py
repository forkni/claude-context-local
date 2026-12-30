"""Base classes for tree-sitter language chunkers.

This module contains the abstract base class and shared data structures
for all language-specific chunkers.
"""

from __future__ import annotations

import logging
from abc import ABC
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tree_sitter import Language, Parser

# Re-exported: chunking.repo_profiler, scripts/benchmark and tests import these from here.
from chunking.sizing import (
    SizePolicy,
    pack_by_size,
)
from chunking.sizing import (
    compute_adaptive_threshold as compute_adaptive_threshold,
)
from chunking.sizing import (
    estimate_characters as estimate_characters,
)


if TYPE_CHECKING:
    from chunking.repo_profiler import RepoProfile
    from search.config import ChunkingConfig

logger = logging.getLogger(__name__)


def merge_line_ranges(ranges: Iterable[tuple[int, int]]) -> list[list[int]]:
    """Sort and coalesce inclusive 1-based line spans.

    Adjacent spans coalesce too -- there is no line between N and N+1 to
    fall through. Shared by the parse-error report (`_uncovered_line_ranges`)
    and the preamble collector's coverage check.
    """
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def node_line_span(node: Any) -> tuple[int, int]:
    """1-based inclusive line span of a tree-sitter node.

    `end_point` is exclusive: a multi-line node ending at column 0 has no
    content on its end row (same rule as `_collect_error_line_ranges`).
    """
    start_row, (end_row, end_col) = node.start_point[0], node.end_point
    end_line = end_row if (end_col == 0 and end_row > start_row) else end_row + 1
    return start_row + 1, end_line


@dataclass
class TreeSitterChunk:
    """Represents a code chunk extracted using tree-sitter."""

    content: str
    start_line: int
    end_line: int
    node_type: str
    language: str
    metadata: dict[str, Any]
    chunk_id: str | None = None  # unique identifier for evaluation
    parent_class: str | None = None  # Enclosing class name for methods
    parent_chunk_id: str | None = None  # Enclosing class chunk_id for methods
    community_id: int | None = None  # Louvain community membership ID

    def to_dict(self) -> dict:
        """Convert to dictionary format compatible with existing system."""
        return {
            "content": self.content,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "type": self.node_type,
            "language": self.language,
            "metadata": self.metadata,
        }


class LanguageChunker(ABC):  # noqa: B024 — abstract by documentation; _extra_metadata is an intentional no-op hook
    """Abstract base class for language-specific chunkers."""

    def __init__(self, language_name: str, language: Language | None = None) -> None:
        """Initialize language chunker.

        Args:
            language_name: Programming language name
            language: Tree-sitter Language object (optional, will auto-load if not provided)
        """
        self.language_name = language_name
        if language is None:
            language = self._load_language()
        self.language = language
        self.parser = Parser(language)
        self.splittable_node_types = self._get_splittable_node_types()

    def _load_language(self) -> Language:
        """Load the tree-sitter language binding from the LANGUAGE_SPECS table.

        Reads the grammar spec for ``self.language_name`` from
        ``chunking.language_registry.LANGUAGE_SPECS`` and delegates to
        ``LanguageSpec.load_grammar()``.  Subclasses that need custom loading
        (e.g. TypeScriptChunker's tsx/non-tsx branching) can still override
        this method — but most leaves no longer need to.

        Returns:
            Language object

        Raises:
            ValueError: If the language spec or grammar package is not available.
        """
        from chunking.language_registry import LANGUAGE_SPECS  # avoid circular import

        spec = LANGUAGE_SPECS.get(self.language_name)
        if spec is None:
            raise ValueError(
                f"No LanguageSpec registered for {self.language_name!r}. "
                f"Add an entry to LANGUAGE_SPECS in chunking/language_registry.py."
            )
        return spec.load_grammar()  # type: ignore[return-value]

    def _get_splittable_node_types(self) -> set[str]:
        """Get node types that should be split into chunks.

        Reads ``splittable_node_types`` from the LANGUAGE_SPECS entry for
        ``self.language_name``.  Subclasses may still override this method
        if they need dynamic or context-sensitive node-type selection, but
        most leaves can rely on this default.

        Returns:
            Set of node type names

        Raises:
            ValueError: If no spec is registered for this language.
        """
        from chunking.language_registry import LANGUAGE_SPECS  # avoid circular import

        spec = LANGUAGE_SPECS.get(self.language_name)
        if spec is None:
            raise ValueError(
                f"No LanguageSpec registered for {self.language_name!r}. "
                f"Add an entry to LANGUAGE_SPECS in chunking/language_registry.py."
            )
        return set(spec.splittable_node_types)  # defensive copy

    #: AST node types that represent class/struct-like containers, not
    #: functions -- excluded from `function_node_types`'s default derivation
    #: below. Single source of truth for chunking.repo_profiler's own
    #: class-vs-function traversal split too (`_get_class_node_types`
    #: delegates here) so the blacklist isn't maintained in two places.
    _CLASS_LEVEL_NODE_TYPES: frozenset[str] = frozenset(
        {
            "class_definition",  # Python
            "class_declaration",  # JavaScript, TypeScript, C#
            "class_specifier",  # C++
            "impl_item",  # Rust (impl block)
            "struct_item",  # Rust
            "interface_declaration",  # Go, TypeScript, C#
            "struct_declaration",  # Go, C#
            "struct_specifier",  # C, C++, GLSL
        }
    )

    #: AST node types whose traversal should *continue* into their children
    #: (to pick up methods/members as separate chunks) instead of stopping,
    #: the way every other chunked node does. Distinct from
    #: `_CLASS_LEVEL_NODE_TYPES` above — that seam is consumed by the
    #: adaptive-sizing profiler's function-vs-class split; this one gates the
    #: traverse() early-return in `chunk_parsed`. Default matches the
    #: pre-v0.24 hardcoded check byte-for-byte, so every existing language's
    #: parity snapshot is unaffected. Override in a leaf chunker (e.g.
    #: CppChunker, for `namespace_definition`/`struct_specifier`/
    #: `union_specifier`) to widen it.
    _CONTAINER_NODE_TYPES: frozenset[str] = frozenset(
        {"class_definition", "class_declaration"}
    )

    #: Node types ``chunk_parsed`` may split at block boundaries when the node
    #: exceeds ``ChunkingConfig.max_chunk_lines``. Default is Python's function
    #: shapes, so JS/Go/Rust/C# functions are not split today. Override in a leaf
    #: chunker to opt it in. Distinct from ``splittable_node_types``, which is
    #: the LanguageSpec-owned set of node types that become chunks at all.
    _BLOCK_SPLIT_NODE_TYPES: frozenset[str] = frozenset(
        {"function_definition", "decorated_definition"}
    )

    def _container_traversal_root(self, node: Any) -> Any | None:
        """Return the node whose children are container members, or None.

        Default: a node is its own traversal root iff its type is in
        `_CONTAINER_NODE_TYPES`. Overriding leaves can return a *different*
        node -- see PythonChunker, which returns the inner class of a
        decorated class so neither the wrapper nor the inner node is
        re-chunked.
        """
        if node.type in self._CONTAINER_NODE_TYPES:
            return node
        return None

    def _leading_item_nodes(self, node: Any) -> list[Any]:
        """Siblings directly above `node` that belong to its chunk, top first.

        For grammars that put an item's attributes and doc comments beside it
        instead of inside it (Rust, ADR-0095). The chunk then starts at the
        first of these nodes, and they leave the preamble run above it.
        Default: none, so a chunk starts at its own node.
        """
        return []

    @property
    def function_node_types(self) -> frozenset[str]:
        """AST node types that represent a measurable function/method.

        Consumed by the adaptive-sizing profiler
        (``chunking/repo_profiler.py::profile_parsed``) to decide which
        nodes to measure for the project's function-size distribution.

        Defaults to :attr:`splittable_node_types` minus
        :attr:`_CLASS_LEVEL_NODE_TYPES` -- the derivation the profiler used
        to recompute ad hoc for every chunker. Override this in a leaf
        whose *splittable* set (chunkable-unit granularity) is broader than
        its *function* set (what should count as a "function" for sizing
        purposes) -- e.g. GLSLChunker, whose splittable set also includes
        top-level declarations and preprocessor directives that would
        otherwise be measured as if they were functions.
        """
        return frozenset(
            t
            for t in self.splittable_node_types
            if t not in self._CLASS_LEVEL_NODE_TYPES
        )

    #: Tuple of tree-sitter node type strings used by the default
    #: :meth:`extract_metadata` template to identify the name child.
    #: Defaults to ``("identifier",)`` — suitable for JS, Go, C#.
    #: Override to ``("identifier", "type_identifier")`` in leaves whose
    #: grammar uses ``type_identifier`` for type/struct names (Rust, TS).
    _NAME_ID_TYPES: tuple[str, ...] = ("identifier",)

    def extract_metadata(self, node: Any, source: bytes) -> dict[str, Any]:
        """Extract metadata from a node.

        Default template-method implementation:

        1. Seeds *metadata* with ``{"node_type": node.type}``.
        2. Finds the node name via :meth:`_extract_name` using
           :attr:`_NAME_ID_TYPES`.
        3. Delegates language-specific extras to :meth:`_extra_metadata`.
        4. Returns *metadata*.

        Complex leaves (C, C++, GLSL, Python) that need declarator-aware
        name logic override this method entirely.  Simple leaves (JS, TS,
        Go, Rust, C#) implement only :meth:`_extra_metadata`.

        Args:
            node: Tree-sitter node
            source: Source code bytes

        Returns:
            Metadata dictionary
        """
        metadata: dict[str, Any] = {"node_type": node.type}
        name = self._extract_name(node, source, id_types=self._NAME_ID_TYPES)
        if name is not None:
            metadata["name"] = name
        self._extra_metadata(node, source, metadata)
        return metadata

    def _extra_metadata(  # noqa: B027 — intentional no-op hook; complex leaves override extract_metadata instead
        self,
        node: Any,
        source: bytes,
        metadata: dict[str, Any],
    ) -> None:
        """Language-specific extras hook called by the template :meth:`extract_metadata`.

        Simple leaf chunkers implement this instead of overriding
        :meth:`extract_metadata` directly.  The *metadata* dict already
        contains ``node_type`` and ``name`` when this hook fires; add any
        additional keys in-place.

        Complex leaves that override :meth:`extract_metadata` entirely never
        call this hook — the default no-op body is never executed for them.

        Args:
            node: Tree-sitter node.
            source: Source code bytes.
            metadata: Mutable metadata dict to update in-place.
        """

    def get_node_complexity(self, node: Any) -> int:
        """Get cyclomatic complexity for a node.

        Default implementation returns 1 (no complexity info — treated as linear code).
        Override in language-specific chunkers that support complexity analysis.

        Args:
            node: Tree-sitter node (function_definition or similar)

        Returns:
            Cyclomatic complexity (minimum 1). Used by adaptive sizing to modulate
            chunk size thresholds — higher CC → smaller chunks.
        """
        return 1

    def _apply_complexity_score(self, node: Any, metadata: dict[str, Any]) -> None:
        """Populate ``metadata["complexity_score"]`` for function-like nodes.

        `get_node_complexity` is correct and already overridden by chunkers
        that support it (Python, GLSL), but was previously consumed only by
        adaptive sizing (`chunk_parsed` below, `repo_profiler.py`) — live
        under the default `sizing_mode="adaptive"` — and never written into the
        chunk's own metadata, so `CodeChunk.complexity_score`
        (`multi_language_chunker.py`, read from
        `tchunk.metadata["complexity_score"]`) silently stayed 0 for every
        non-Python language. `PythonChunker.extract_metadata` sets the key
        itself, so the ``"complexity_score" not in metadata`` guard is a
        no-op there and this is purely additive for the rest.

        Scoped to `function_definition`/`decorated_definition` — the same
        node types the large-node-splitting gate uses (see `chunk_parsed`)
        and the only ones Python's own extract_metadata scores — so struct/
        declaration/preproc chunks stay unscored rather than getting a
        misleading flat 1 from the base `get_node_complexity` default.

        Args:
            node: Tree-sitter node just passed to `extract_metadata`.
            metadata: The metadata dict `extract_metadata` returned; mutated
                in place.
        """
        if "complexity_score" in metadata:
            return
        if node.type in ("function_definition", "decorated_definition"):
            metadata["complexity_score"] = self.get_node_complexity(node)

    def preprocess_source_for_parse(self, source_bytes: bytes) -> bytes:
        """Optional per-language rewrite applied only to the parser's input.

        Default: identity (no rewrite). Override for grammars whose parser
        hard-errors on a construct that can be neutralized without changing
        total byte length or any newline position — see
        `GLSLChunker.preprocess_source_for_parse` for the motivating case
        (an anonymous layout qualifier that otherwise swallows every
        function defined after it into one ERROR node).

        The result is fed to `self.parser.parse(...)` only. The caller
        (`TreeSitterChunker.parse_file`) keeps the original, un-rewritten
        text as `ParsedSource.content` — the source chunk content is sliced
        from — so a rewrite must preserve byte length and line positions
        exactly, or downstream node byte offsets will point at the wrong
        text.

        Args:
            source_bytes: UTF-8-encoded original source.

        Returns:
            Bytes to feed the parser. Identical in total length and
            newline positions to `source_bytes` unless overridden.
        """
        return source_bytes

    def should_chunk_node(self, node: Any) -> bool:
        """Check if a node should be chunked.

        Args:
            node: Tree-sitter node

        Returns:
            True if node should be chunked
        """
        return node.type in self.splittable_node_types

    def get_node_text(self, node: Any, source: bytes) -> str:
        """Get text content of a node.

        Args:
            node: Tree-sitter node
            source: Source code bytes

        Returns:
            Text content
        """
        return source[node.start_byte : node.end_byte].decode("utf-8")

    def _extract_name(
        self,
        node: Any,
        source: bytes,
        *,
        id_types: tuple[str, ...] = ("identifier",),
    ) -> str | None:
        """Find the first child whose type is in *id_types* and return its text.

        This is the shared name-finding loop used by simple leaf chunkers:
        walk ``node.children``, match the first child whose ``.type`` is in
        *id_types*, and return its decoded text.

        Complex leaves (C, C++, GLSL, Python) that need declarator-aware or
        typedef/template traversal should keep their own name logic instead of
        calling this helper.

        Args:
            node: Tree-sitter node whose children to search.
            source: Source code bytes.
            id_types: Tuple of tree-sitter node type strings to match.
                Defaults to ``("identifier",)`` (Pattern 1 — JS, Go, C#).
                Pass ``("identifier", "type_identifier")`` for Pattern 2 — Rust, TS.

        Returns:
            Decoded text of the first matching child, or ``None`` if not found.
        """
        for child in node.children:
            if child.type in id_types:
                return self.get_node_text(child, source)
        return None

    # ------------------------------------------------------------------
    # Sibling-comment attachment (opt-in helpers for non-Python leaves)
    # ------------------------------------------------------------------
    # Python attaches a docstring *inside* the node it documents (a leading
    # string-literal statement — see PythonChunker._extract_docstring). Every
    # other grammar in this repo has no such convention: an explanatory
    # comment is an ordinary root-level *sibling* of the node it documents,
    # either directly above it or trailing on the same line. These helpers
    # are the reusable, language-agnostic answer to that gap. They are
    # opt-in: the base extract_metadata template never calls them, so a leaf
    # adopts sibling-comment docstrings by calling
    # _extract_sibling_comment_docstring explicitly (GLSLChunker is the
    # first; C/C++/Go/Rust can follow the same pattern later).

    def _has_leading_comment_sibling(self, node: Any) -> bool:
        """Cheap structural check: does node have a genuine leading comment?

        A "genuine" leading comment is node's immediate `prev_sibling`, is
        `comment`-typed, and is line-adjacent to node (no blank-line gap).
        A comment that itself shares a line with an *earlier* sibling is
        that sibling's trailing comment, not node's leading comment — this
        excludes it so a single same-line comment never attaches to both
        neighbours at once (mirrors the first-iteration accept condition of
        `_leading_comment_sibling_run`, without walking the full run, since
        this is called from `should_chunk_node` on every node visited).

        Args:
            node: Tree-sitter node to check.

        Returns:
            True if node has an attached leading comment.
        """
        prev = node.prev_sibling
        if prev is None or prev.type != "comment":
            return False
        if self._last_row(prev) < node.start_point[0] - 1:
            return False
        earlier = prev.prev_sibling
        return not (
            earlier is not None and self._last_row(earlier) == prev.start_point[0]
        )

    def _leading_comment_sibling_run(self, node: Any) -> list[Any]:
        """Collect node's leading-comment sibling run, oldest first.

        Walks `prev_sibling`, accepting `comment` nodes as long as each is
        line-adjacent to the run accepted so far (no blank-line gap) and
        isn't itself an earlier sibling's trailing comment (see
        `_has_leading_comment_sibling`). Stops at the first non-comment
        sibling, the first blank-line gap, or the first comment already
        claimed as a trailing comment.

        Args:
            node: Tree-sitter node to look for a leading comment run above.

        Returns:
            Comment nodes in source order (topmost first); empty if node
            has no adjacent leading comment.
        """
        run: list[Any] = []
        boundary_line = node.start_point[0]
        current = node.prev_sibling
        while current is not None and current.type == "comment":
            if self._last_row(current) < boundary_line - 1:
                break  # blank-line gap - the run stops here
            earlier = current.prev_sibling
            if (
                earlier is not None
                and self._last_row(earlier) == current.start_point[0]
            ):
                break  # claimed as `earlier`'s trailing comment instead
            run.append(current)
            boundary_line = current.start_point[0]
            current = current.prev_sibling
        run.reverse()
        return run

    def _trailing_comment_sibling(self, node: Any) -> Any | None:
        """Return node's same-line trailing comment sibling, if any.

        A trailing comment (`uniform vec4 x; // RGBA border color`) is
        node's `next_sibling` whose `start_point[0]` equals node's
        `_last_row` — it starts on the same source line node ends on.

        Args:
            node: Tree-sitter node to look for a trailing comment after.

        Returns:
            The comment node, or None if the next sibling isn't a same-line
            comment.
        """
        nxt = node.next_sibling
        if (
            nxt is not None
            and nxt.type == "comment"
            and nxt.start_point[0] == self._last_row(node)
        ):
            return nxt
        return None

    def _has_attached_comment_sibling(self, node: Any) -> bool:
        """True if node has a leading and/or trailing comment sibling.

        Purely structural (sibling type + line-position checks) — needs no
        source bytes, so it is safe to call from `should_chunk_node`, which
        receives only the node.

        Args:
            node: Tree-sitter node to check.

        Returns:
            True if a leading comment run or a trailing same-line comment
            is attached to node.
        """
        return (
            self._has_leading_comment_sibling(node)
            or self._trailing_comment_sibling(node) is not None
        )

    def _clean_comment_text(self, comment_node: Any, source: bytes) -> str:
        """Decode a comment node's text and strip its comment markers.

        Strips `//`/`/* */` delimiters and CRLF artifacts — Windows-authored
        sources (e.g. TouchDesigner's `.glsl` export) carry CRLF line
        endings; `parse_file` normalizes the source handed to the parser,
        but individual comment node text can still carry a trailing `\r`.

        Args:
            comment_node: A `comment`-typed tree-sitter node.
            source: Source code bytes.

        Returns:
            Cleaned comment text with markers and CRLF noise removed.
        """
        text = self.get_node_text(comment_node, source)
        text = text.replace("\r\n", "\n").replace("\r", "")
        stripped = text.strip()
        if stripped.startswith("//"):
            return stripped[2:].strip()
        if stripped.startswith("/*"):
            inner = stripped[2:]
            if inner.endswith("*/"):
                inner = inner[:-2]
            lines = [ln.strip().lstrip("*").strip() for ln in inner.splitlines()]
            lines = [ln for ln in lines if ln]
            return "\n".join(lines) if lines else inner.strip()
        return stripped

    def _extract_sibling_comment_docstring(
        self, node: Any, source: bytes
    ) -> str | None:
        """Fold node's leading and/or trailing comment siblings into one docstring.

        The reusable, opt-in analogue of `PythonChunker._extract_docstring`
        for grammars where doc comments are root-level siblings rather than
        a leading string-literal statement inside the node. Call this
        explicitly from a leaf's `extract_metadata` to populate the same
        `CodeChunk.docstring` channel Python uses.

        Args:
            node: Tree-sitter node to collect attached comments for.
            source: Source code bytes.

        Returns:
            Combined, cleaned comment text (leading run, then trailing
            line, newline-joined), or None if no attached comment exists.
        """
        parts = []
        leading = self._leading_comment_sibling_run(node)
        if leading:
            parts.append(
                "\n".join(self._clean_comment_text(c, source) for c in leading)
            )
        trailing = self._trailing_comment_sibling(node)
        if trailing is not None:
            parts.append(self._clean_comment_text(trailing, source))
        return "\n".join(parts) if parts else None

    def get_line_numbers(self, node: Any) -> tuple[int, int]:
        """Get start and end line numbers for a node.

        Args:
            node: Tree-sitter node

        Returns:
            Tuple of (start_line, end_line)
        """
        # Tree-sitter uses 0-based indexing, convert to 1-based
        return node.start_point[0] + 1, node.end_point[0] + 1

    def _last_row(self, node: Any) -> int:
        """0-based row of node's last line, as `get_line_numbers` counts it.

        The sibling-comment helpers and preamble builders compare rows
        through this, not `end_point[0]`, so a language whose nodes can end
        at column 0 of the next row (C-family preprocessor directives own
        their newline) decides adjacency on the line the node really ends
        on. Equal to `end_point[0]` wherever `get_line_numbers` is not
        overridden.
        """
        return self.get_line_numbers(node)[1] - 1

    def _get_block_boundary_types(self) -> set[str]:
        """Get node types that are valid split boundaries.

        Override in language-specific chunkers for language-appropriate boundaries.
        Default returns empty set (no splitting).

        Returns:
            Set of node type names that can be split points
        """
        return set()

    def _extract_signature(self, node: Any, source_bytes: bytes) -> str:
        """Extract function/method signature from a node.

        Override in language-specific chunkers for proper signature extraction.
        Default returns first line(s) until colon.

        Args:
            node: Tree-sitter node (function_definition, decorated_definition, etc.)
            source_bytes: Source code bytes

        Returns:
            Signature string including decorators, def line, and opening colon
        """
        content = self.get_node_text(node, source_bytes)
        lines = content.split("\n")
        sig_lines = []
        for line in lines:
            sig_lines.append(line)
            if line.rstrip().endswith(":"):
                break
        return "\n".join(sig_lines)

    def _find_body_node(self, node: Any) -> Any | None:
        """Find the body/block child node of a function definition.

        Args:
            node: Function definition node

        Returns:
            Body block node or None
        """
        for child in node.children:
            if child.type == "block":
                return child
            # Handle decorated_definition: need to find the inner function first
            if child.type in ("function_definition", "class_definition"):
                return self._find_body_node(child)
        return None

    def _split_units(
        self, body: Any, source_bytes: bytes, policy: SizePolicy
    ) -> list[Any]:
        """The nodes of a large function's body to pack into pieces, in order."""
        return body.children

    @staticmethod
    def _parts_of_large_nodes(
        nodes: list[Any], source_bytes: bytes, policy: SizePolicy
    ) -> list[Any]:
        """*nodes*, with each one that is too large replaced by its parts.

        A main loop, a `try` or a lambda can hold a whole function of thousands
        of lines. The parts cover the same text in the same order.
        """
        units: list[Any] = []
        stack = list(reversed(nodes))
        while stack:
            node = stack.pop()
            if (
                node.children
                and policy.measure([node], source_bytes) >= policy.threshold
            ):
                stack.extend(reversed(node.children))
            else:
                units.append(node)
        return units

    @staticmethod
    def _mark_first_piece(pieces: list[TreeSitterChunk]) -> list[TreeSitterChunk]:
        """Mark the first piece, which stands for the function in the call graph.

        Two pieces of one line would have one chunk id, and a full reindex fails
        on that: such a function stays whole.
        """
        if len({(p.start_line, p.end_line) for p in pieces}) < len(pieces):
            return []
        for index, piece in enumerate(pieces):
            piece.metadata["split_first"] = index == 0
        return pieces

    def _may_cut_before(self, node: Any, split_types: set[str]) -> bool:
        """Whether a piece of a large function may start with this node."""
        return node.type in split_types

    def _split_groups(
        self, body: Any, signature: str, source_bytes: bytes, policy: SizePolicy
    ) -> list[list[Any]]:
        """The nodes of each piece of a large function."""
        split_types = self._get_block_boundary_types()
        return pack_by_size(
            self._split_units(body, source_bytes, policy),
            source_bytes,
            policy,
            lambda _prev, child: self._may_cut_before(child, split_types),
        )

    def _split_block_marker(self) -> str:
        """Comment-syntax marker inserted between a split chunk's signature and body.

        Default is Python's `#` line comment. Override for languages whose
        comment syntax differs — see GLSLChunker._split_block_marker (`//`).

        Returns:
            A single marker line (no trailing newline).
        """
        return "    # ... (split block)"

    def _create_split_chunk(
        self,
        signature: str,
        nodes: list[Any],
        source_bytes: bytes,
        original_node: Any,
        parent_info: dict[str, Any] | None,
    ) -> TreeSitterChunk:
        """Create a single split chunk with signature prefix.

        Args:
            signature: Function signature to prefix
            nodes: List of AST nodes in this chunk
            source_bytes: Source code bytes
            original_node: Original function node (for metadata)
            parent_info: Parent class info

        Returns:
            TreeSitterChunk with prefixed content
        """
        # Get content from nodes
        start_byte = nodes[0].start_byte
        end_byte = nodes[-1].end_byte
        body_content = source_bytes[start_byte:end_byte].decode("utf-8")

        # Prefix with signature and docstring marker
        content = f"{signature}\n{self._split_block_marker()}\n{body_content}"

        # Calculate lines
        start_line = nodes[0].start_point[0] + 1
        end_line = self._last_row(nodes[-1]) + 1

        # Build metadata
        metadata = self.extract_metadata(original_node, source_bytes)
        self._apply_complexity_score(original_node, metadata)
        metadata["split_block"] = True
        if parent_info:
            metadata.update(parent_info)

        parent_class_name = parent_info.get("parent_name") if parent_info else None

        return TreeSitterChunk(
            content=content,
            start_line=start_line,
            end_line=end_line,
            node_type="split_block",
            language=self.language_name,
            metadata=metadata,
            parent_class=parent_class_name,
        )

    def _split_large_node(
        self,
        node: Any,
        source_bytes: bytes,
        parent_info: dict[str, Any] | None,
        policy: SizePolicy,
    ) -> list[TreeSitterChunk]:
        """Split a large function node at logical AST boundaries with size-based accumulation.

        Algorithm:
        1. Extract function signature for context prefix
        2. Find the function body block
        3. Accumulate nodes until size threshold reached
        4. Then split at nearest AST boundary
        5. Create chunks with signature prefix + accumulated statements

        Args:
            node: Tree-sitter node exceeding size threshold
            source_bytes: Source code bytes
            parent_info: Parent class information for methods
            policy: Size threshold and unit deciding where to cut

        Returns:
            List of TreeSitterChunk objects with split content,
            or empty list if splitting not applicable
        """
        if not self._get_block_boundary_types():
            # No split types defined, return empty list
            return []

        # Extract signature and body
        signature = self._extract_signature(node, source_bytes)
        body_node = self._find_body_node(node)

        if not body_node:
            return []  # No body found, use default

        groups = self._split_groups(body_node, signature, source_bytes, policy)

        chunks = [
            self._create_split_chunk(signature, group, source_bytes, node, parent_info)
            for group in groups
        ]

        # Only split if actually multiple chunks
        return chunks if len(chunks) > 1 else []

    def chunk_code(
        self,
        source_code: str,
        config: ChunkingConfig | None = None,
        repo_profile: RepoProfile | None = None,
    ) -> list[TreeSitterChunk]:
        """Chunk source code into semantic units.

        Back-compat adapter: parses `source_code` and delegates to
        `chunk_parsed`. Callers that already hold a parsed tree (e.g. the
        repo-profiling pass, via TreeSitterChunker.parse_file) should call
        `chunk_parsed` directly to avoid re-parsing the same source.

        Routes the parse through `self.preprocess_source_for_parse` -- the
        same seam `TreeSitterChunker.parse_file` uses -- so a C/C++ caller
        of this adapter gets the same conditional-neutralization/error-
        recovery behavior as the live indexing path, instead of silently
        bypassing it. `chunk_parsed` still receives the original,
        un-rewritten `source_code` for chunk text and name slicing.

        Args:
            source_code: Source code string
            config: Optional ChunkingConfig for merge settings.
                    If None, uses ServiceLocator to get global config.
            repo_profile: Optional RepoProfile for adaptive chunk sizing.
                    When provided and config.sizing_mode == "adaptive", chunk size
                    thresholds are adjusted per-function based on P75 baseline and
                    cyclomatic complexity.

        Returns:
            List of TreeSitterChunk objects (may include merged chunks)
        """
        source_bytes = bytes(source_code, "utf-8")
        tree = self.parser.parse(self.preprocess_source_for_parse(source_bytes))
        return self.chunk_parsed(
            tree, source_code, config=config, repo_profile=repo_profile
        )

    def chunk_parsed(
        self,
        tree: Any,
        source_code: str,
        config: ChunkingConfig | None = None,
        repo_profile: RepoProfile | None = None,
    ) -> list[TreeSitterChunk]:
        """Chunk an already-parsed tree into semantic units.

        Same behavior as `chunk_code`, but takes a pre-parsed tree-sitter
        `Tree` instead of parsing `source_code` itself — lets callers that
        already produced a tree (e.g. via TreeSitterChunker.parse_file) skip
        the redundant parse.

        Args:
            tree: tree_sitter.Tree parsed from `source_code` by this chunker's
                    `self.parser` (must be produced on the current thread —
                    tree-sitter Tree/Node objects are not thread-safe).
            source_code: The source code string `tree` was parsed from.
            config: Optional ChunkingConfig for merge settings.
                    If None, uses ServiceLocator to get global config.
            repo_profile: Optional RepoProfile for adaptive chunk sizing.
                    When provided and config.sizing_mode == "adaptive", chunk size
                    thresholds are adjusted per-function based on P75 baseline and
                    cyclomatic complexity.

        Returns:
            List of TreeSitterChunk objects (may include merged chunks)
        """
        source_bytes = bytes(source_code, "utf-8")
        chunks = []
        first_of_id: dict[tuple[Any, ...], tuple[TreeSitterChunk, int, int]] = {}

        # Get config BEFORE traverse (needed for splitting decision in closure)
        if config is None:
            config = self._get_chunking_config()

        def traverse(
            node: Any, depth: int = 0, parent_info: dict | None = None
        ) -> None:
            """Recursively traverse the tree and extract chunks."""
            if self.should_chunk_node(node):
                start_line, end_line = self.get_line_numbers(node)
                node_lines = end_line - start_line + 1

                # Check if large node splitting is enabled and node exceeds threshold
                if (
                    config
                    and config.enable_large_node_splitting
                    and node_lines > config.max_chunk_lines
                    and node.type in self._BLOCK_SPLIT_NODE_TYPES
                    and self._container_traversal_root(node) is None
                ):
                    policy = SizePolicy.for_function(
                        config, repo_profile, lambda: self.get_node_complexity(node)
                    )
                    split_chunks = self._split_large_node(
                        node, source_bytes, parent_info, policy
                    )
                    if split_chunks:
                        chunks.extend(split_chunks)
                        return  # Don't create regular chunk or traverse children

                content = self.get_node_text(node, source_bytes)
                chunk_start_byte = node.start_byte
                leading = self._leading_item_nodes(node)
                if leading:
                    start_line = self.get_line_numbers(leading[0])[0]
                    chunk_start_byte = leading[0].start_byte
                    content = source_bytes[chunk_start_byte : node.end_byte].decode(
                        "utf-8"
                    )
                metadata = self.extract_metadata(node, source_bytes)
                self._apply_complexity_score(node, metadata)

                # Add parent information if available
                if parent_info:
                    metadata.update(parent_info)

                # Extract parent class from parent_info if available
                parent_class_name = (
                    parent_info.get("parent_name") if parent_info else None
                )

                # Chunks sharing span, node type, name and parent share a
                # chunk id, and a full reindex fails on a repeated id. Two
                # same-name overloads on one line (`A() {} A(const A&) {}`)
                # therefore fold into the first chunk, which then spans both
                # and carries both nodes' call and relationship edges.
                id_key = (
                    start_line,
                    end_line,
                    node.type,
                    metadata.get("name"),
                    parent_class_name,
                    metadata.get("parent_type"),
                )
                folded = first_of_id.get(id_key)
                if folded is not None:
                    chunk, start_byte, end_byte = folded
                    # A repeat nested inside the first node ends before it.
                    end_byte = max(end_byte, node.end_byte)
                    chunk.content = source_bytes[start_byte:end_byte].decode("utf-8")
                    first_of_id[id_key] = (chunk, start_byte, end_byte)
                    for key in ("calls", "relationships"):
                        if metadata.get(key):
                            chunk.metadata.setdefault(key, []).extend(metadata[key])
                else:
                    chunk = TreeSitterChunk(
                        content=content,
                        start_line=start_line,
                        end_line=end_line,
                        node_type=node.type,
                        language=self.language_name,
                        metadata=metadata,
                        parent_class=parent_class_name,
                    )
                    chunks.append(chunk)
                    first_of_id[id_key] = (chunk, chunk_start_byte, node.end_byte)

                # For containers (classes and, in overriding leaves,
                # namespaces/structs/unions), continue traversing to find
                # members. For other chunked nodes, stop traversal.
                # `_container_traversal_root` may return a *different* node
                # than `node` itself (e.g. PythonChunker returns the inner
                # class of a decorated class) -- traverse that node's
                # children, not `node`'s, so the wrapper is chunked once and
                # its container body is not re-chunked as a duplicate.
                container_root = self._container_traversal_root(node)
                if container_root is not None:
                    class_info = {
                        "parent_name": metadata.get("name"),
                        "parent_type": (
                            "namespace"
                            # C++'s namespace_definition and Rust's mod_item
                            # (RustChunker._CONTAINER_NODE_TYPES) are both
                            # namespace-like: a free function inside either
                            # must stay chunk_type "function" rather than
                            # being promoted to "method" by
                            # MultiLanguageChunker._map_node_type, which
                            # promotes whenever parent_type in (None, "class").
                            # impl_item/trait_item correctly fall through to
                            # "class" -- their members *are* methods.
                            if container_root.type
                            in ("namespace_definition", "mod_item")
                            else "class"
                        ),
                    }
                    for child in container_root.children:
                        traverse(child, depth + 1, class_info)
                return

            # Traverse children, passing along parent info
            for child in node.children:
                traverse(child, depth + 1, parent_info)

        traverse(tree.root_node)

        # Fix A: top-of-file executable statements (import-time side effects,
        # module constants, `if __name__ == "__main__":` guards, etc.) sit
        # between chunked def/class nodes at the root level and would
        # otherwise never be emitted as a chunk — only `should_chunk_node`
        # types are chunkable, so bare statements are invisible to semantic
        # search even though the synthetic file-summary chunk never contains
        # their actual text (see chunking/file_summarizer.py). Collect
        # contiguous root-level runs of such statements as real, line-numbered
        # chunks, distinct from the synthetic "module" summary type so they
        # are never subject to synthetic-chunk demotion/exclusion logic
        # (search/graph_scoring_stage.py, search/centrality_ranker.py, etc.).
        chunks.extend(
            self._collect_module_preamble_chunks(
                tree.root_node,
                source_bytes,
                config,
                chunk_spans=[(c.start_line, c.end_line) for c in chunks],
            )
        )

        # If no chunks found, create a single module-level chunk
        if not chunks and source_code.strip():
            chunks.append(
                TreeSitterChunk(
                    content=source_code,
                    start_line=1,
                    end_line=len(source_code.split("\n")),
                    node_type="module",
                    language=self.language_name,
                    metadata={"type": "module"},
                )
            )

        # No greedy merge - raw AST chunks returned

        return chunks

    # Node types that make a root-level statement run boilerplate-only (safe to
    # skip) when they're the *entire* run — imports carry no side effects and
    # are already surfaced via the file-summary chunk's import list. A run
    # containing anything else (assignments, calls, control flow, side-effecting
    # expressions) is emitted as a real chunk.
    _PREAMBLE_BOILERPLATE_TYPES = frozenset(
        {
            "comment",
            "import_statement",
            "import_from_statement",
            "future_import_statement",
        }
    )

    def _collect_module_preamble_chunks(
        self,
        root_node: Any,
        source_bytes: bytes,
        config: ChunkingConfig | None = None,
        chunk_spans: Iterable[tuple[int, int]] = (),
    ) -> list[TreeSitterChunk]:
        """Collect contiguous root-level statement runs not covered by
        function/class/decorated_definition chunking (Fix A).

        Bare top-of-file statements (import-time side effects, module
        constants, `if __name__ == "__main__":` guards, ...) sit between
        chunked def/class nodes but have no chunkable ancestor type, so
        ``traverse`` never emits them. This collects them as distinct,
        line-numbered ``module_preamble`` chunks.

        Only inspects *direct* children of the module root — non-chunkable
        code nested inside e.g. an `if TYPE_CHECKING:` guard is out of scope;
        the reported gap was specifically top-of-file statements. The one
        exception is opt-in per language: a root child that holds a chunk but
        is not one itself is descended when `_preamble_descend_children`
        returns its children (C-family `extern "C" {}` blocks, declarations
        wrapping a chunked struct, root ERROR nodes; ADR-0087). Runs never
        cross into or out of a descended node, and a descended child whose
        lines another chunk already covers is not collected again.

        No two preamble chunks share a line. They are unnamed, so their chunk
        ids would collide and fail a full reindex; a group starting on the
        line the previous preamble ends on is folded into that preamble.

        Two duplication/loss failure modes, both measured on a real GLSL
        file and fixed here:

        - A comment already folded into a *following* chunked sibling's own
          leading-docstring walk (`_leading_comment_sibling_run`) must not
          also survive as preamble content, or it is emitted twice — trimmed
          by `_trim_claimed_trailing_comments` before a run is classified.
        - A comment already folded into a *preceding* chunked sibling's
          trailing-docstring (`_trailing_comment_sibling`) must not start
          the next run either — filtered out via
          `_is_trailing_comment_of_chunked_sibling` before it ever enters
          `run_nodes`.

        After trimming, only the file's very first run gets a further
        rescue: an all-comment run that survives trimming there (e.g. a
        file-header comment separated from the first chunk by a blank line)
        has no chunk anywhere in the file to claim it, so it is emitted
        rather than dropped as boilerplate. Every later comment-only run is
        left boilerplate-skippable exactly as before — this only recovers
        the one orphan case with no other owner, without changing chunk
        counts for the many-comments-mid-file shape.

        Nodes that `_leading_item_nodes` gives to the next chunk leave the run
        after it is classified: a section comment kept only because of the
        attribute below it must not become droppable when that attribute goes.

        Args:
            root_node: The tree-sitter root node (whole file).
            source_bytes: UTF-8-encoded source, for verbatim byte-range slicing.
            config: Optional ChunkingConfig. When
                ``config.split_oversized_preamble`` is on and a run exceeds
                ``config.max_chunk_lines``, the run is packed into
                size-bounded pieces at sibling boundaries (see
                ``_preamble_groups``) instead of emitted as one chunk.
            chunk_spans: Line spans of the chunks ``traverse`` already
                emitted; consulted only inside descended nodes.

        Returns:
            One chunk per contiguous run that contains more than
            imports/comments/docstring text (plus the rescued file-header
            comment, if any); empty list if every run is boilerplate-only
            (e.g. an imports-only file).
        """
        preamble_chunks: list[TreeSitterChunk] = []
        run_nodes: list[Any] = []
        seen_chunk = False
        covered = merge_line_ranges(chunk_spans)
        covered_starts = [start for start, _ in covered]

        def fully_covered(node: Any) -> bool:
            start, end = node_line_span(node)
            i = bisect_right(covered_starts, start) - 1
            return i >= 0 and covered[i][1] >= end

        last_group: list[Any] = []  # the nodes of preamble_chunks[-1]

        def emit(group: list[Any]) -> None:
            # Unnamed preambles on one line would share a chunk id, so a
            # group starting on the line the previous preamble ends on is
            # folded into it; only that line lies between the two.
            if (
                last_group
                and group[0].start_point[0] + 1 <= preamble_chunks[-1].end_line
            ):
                preamble_chunks.pop()
                group = [last_group[0], *group]
            emitted = len(preamble_chunks)
            self._append_preamble_chunk(group, source_bytes, preamble_chunks)
            if len(preamble_chunks) > emitted:
                last_group[:] = group

        def flush(next_node: Any | None) -> None:
            if not run_nodes:
                return
            trimmed = self._trim_claimed_trailing_comments(run_nodes, next_node)
            if trimmed and (
                (not seen_chunk and self._is_comment_only_run(trimmed))
                or not self._is_boilerplate_run(trimmed)
            ):
                if next_node is not None and self.should_chunk_node(next_node):
                    claimed = {n.id for n in self._leading_item_nodes(next_node)}
                    trimmed = [n for n in trimmed if n.id not in claimed]
                    if not trimmed:
                        run_nodes.clear()
                        return
                for group in self._preamble_groups(trimmed, source_bytes, config):
                    emit(group)
            run_nodes.clear()

        def collect(children: list[Any], descended: bool) -> None:
            nonlocal seen_chunk
            for child in children:
                if self._child_is_chunked(child):
                    inner = self._preamble_descend_children(child)
                    if inner is None:
                        flush(child)
                        seen_chunk = True
                    else:
                        # Nothing claims the comments above a descended node:
                        # it is never a chunk itself.
                        flush(None)
                        collect(inner, True)
                        flush(None)
                    continue
                if self._is_trailing_comment_of_chunked_sibling(child):
                    continue
                if descended and fully_covered(child):
                    # e.g. the `static` before a chunked struct: a run must
                    # not span it, or its byte slice re-emits that chunk.
                    flush(None)
                    continue
                run_nodes.append(child)

        collect(root_node.children, False)
        flush(None)

        return preamble_chunks

    def _preamble_descend_children(self, node: Any) -> list[Any] | None:
        """Children to collect preamble runs from inside a chunk-holding node.

        Called for a node that holds a chunk (`_child_is_chunked`). None --
        the default for every language -- keeps it opaque, as before: the
        collector flushes at it and moves on. A language returning a list
        opts that node into descent (see `_collect_module_preamble_chunks`).
        """
        return None

    def _preamble_groups(
        self,
        nodes: list[Any],
        source_bytes: bytes,
        config: ChunkingConfig | None,
    ) -> list[list[Any]]:
        """Split an oversized preamble run into size-bounded pieces.

        Gated identically to the function-split path: needs
        ``config.enable_large_node_splitting`` on, the new
        ``config.split_oversized_preamble`` opt-in on, and the run to exceed
        ``config.max_chunk_lines``. Otherwise returns ``[nodes]`` unchanged
        -- the pre-Card-B behavior of one verbatim chunk per run.

        Uses the shared ``pack_by_size`` packer with ``SizePolicy.for_preamble``
        (the *static* ``max_split_chars`` threshold, never the adaptive one;
        see Card B plan). Cuts are vetoed between a leading comment and the statement
        it documents (``_preamble_may_cut_before``).
        """
        if (
            config is None
            or not config.enable_large_node_splitting
            or not config.split_oversized_preamble
        ):
            return [nodes]
        start_line = nodes[0].start_point[0] + 1
        end_line = self._last_row(nodes[-1]) + 1
        if end_line - start_line + 1 <= config.max_chunk_lines:
            return [nodes]
        return pack_by_size(
            nodes,
            source_bytes,
            SizePolicy.for_preamble(config),
            self._preamble_may_cut_before,
        )

    def _preamble_may_cut_before(self, prev: Any, node: Any) -> bool:
        """Veto a cut between a leading comment and the statement it documents.

        Grammar-agnostic (mirrors ``_is_boilerplate_run``'s ``"comment" in
        prev.type`` check): true unless ``prev`` is a comment node
        line-adjacent to ``node`` (no blank line between them), in which
        case the comment stays attached to what it leads.
        """
        if "comment" not in prev.type:
            return True
        return node.start_point[0] > self._last_row(prev) + 1

    def _append_preamble_chunk(
        self,
        nodes: list[Any],
        source_bytes: bytes,
        out: list[TreeSitterChunk],
    ) -> None:
        """Build one `module_preamble` chunk spanning `nodes` and append it to `out`.

        No-op for a punctuation-only leftover (e.g. an orphan trailing `;`
        after a struct/typedef declaration whose body was already chunked
        separately) — nothing worth indexing.
        """
        start_line = nodes[0].start_point[0] + 1
        end_line = self._last_row(nodes[-1]) + 1
        content = source_bytes[nodes[0].start_byte : nodes[-1].end_byte].decode(
            "utf-8", errors="replace"
        )
        if not any(ch.isalnum() for ch in content):
            return
        out.append(
            TreeSitterChunk(
                content=content,
                start_line=start_line,
                end_line=end_line,
                node_type="module_preamble",
                language=self.language_name,
                metadata={"type": "module_preamble"},
            )
        )

    def _is_comment_only_run(self, nodes: list[Any]) -> bool:
        """True if every node in `nodes` is `comment`-typed.

        Distinguishes a pure comment run — whose orphaned instances are
        rescued by `_collect_module_preamble_chunks` — from a mixed or
        import-only boilerplate run, which stays unconditionally skippable:
        imports carry no comment-docstring channel to fall back to and are
        already surfaced via the file-summary chunk's import list.
        """
        return all(node.type == "comment" for node in nodes)

    def _trim_claimed_trailing_comments(
        self, nodes: list[Any], next_node: Any | None
    ) -> list[Any]:
        """Drop a trailing comment-only tail already claimed by `next_node`.

        Mirrors `_leading_comment_sibling_run`'s own blank-line-gap stopping
        rule so the two mechanisms agree on where a comment block "belongs":
        a `comment` node line-adjacent to a following chunked node is that
        node's own leading-docstring sibling and must not also survive here
        as preamble content. Only the tail is trimmed — an earlier comment
        in the same run, separated from it by a blank line, is unclaimed and
        stays.

        Args:
            nodes: The run about to be flushed.
            next_node: The chunked child that triggered this flush, or None
                at end-of-file (nothing follows to claim anything).

        Returns:
            `nodes` with any claimed trailing comments removed (a new list;
            `nodes` itself is left untouched).
        """
        if next_node is None:
            return nodes
        trimmed = list(nodes)
        boundary_line = next_node.start_point[0]
        while trimmed and trimmed[-1].type == "comment":
            candidate = trimmed[-1]
            if self._last_row(candidate) < boundary_line - 1:
                break  # blank-line gap — not claimed by next_node
            trimmed.pop()
            boundary_line = candidate.start_point[0]
        return trimmed

    def _is_trailing_comment_of_chunked_sibling(self, node: Any) -> bool:
        """True if `node` is the same-line trailing comment of the chunked
        root sibling immediately before it.

        `_collect_module_preamble_chunks` walks root children independently
        of `_trailing_comment_sibling`; without this check, a trailing
        comment already folded into the *previous* chunk's docstring is
        re-collected as the first node of the *following* preamble run,
        duplicating its text (measured: a `module_preamble` chunk whose
        content began with the immediately preceding declaration's own
        trailing comment).

        Args:
            node: Candidate root-level child.

        Returns:
            True if node is a comment already claimed as trailing docstring
            content by the previous, already-chunked sibling.
        """
        if node.type != "comment":
            return False
        prev = node.prev_sibling
        return (
            prev is not None
            and node.start_point[0] == self._last_row(prev)
            and self._child_is_chunked(prev)
        )

    def _child_is_chunked(self, node: Any) -> bool:
        """True if `traverse()` would emit a chunk for `node` or a descendant.

        Mirrors `traverse()`'s recursive fall-through: a root child that is
        itself non-chunkable (e.g. TS/JS `export_statement`) still has its
        children visited, so its wrapped `function_declaration`/
        `class_declaration` gets chunked independently. Without this check,
        the preamble collector would re-capture that already-chunked content
        verbatim as a duplicate `module_preamble` chunk (observed for the TS
        fixture: the whole file re-appeared as one giant preamble chunk on
        top of its already-correct per-symbol chunks).
        """
        if self.should_chunk_node(node):
            return True
        return any(self._child_is_chunked(child) for child in node.children)

    def _is_boilerplate_run(self, nodes: list[Any]) -> bool:
        """True if a root-level statement run is only imports/comments/docstring.

        Such runs carry no side effects worth indexing separately as a
        preamble chunk — imports are already surfaced via the file-summary
        chunk's import list, and a bare docstring-only ``expression_statement``
        (a lone ``string`` child) has no executable content.
        """
        for node in nodes:
            # Comment node type names vary by grammar (Python/JS/TS/C/C++/Go/
            # GLSL/C# all use "comment"; Rust splits it into "line_comment"/
            # "block_comment") — substring match instead of an exhaustive enum.
            if "comment" in node.type:
                continue
            if node.type in self._PREAMBLE_BOILERPLATE_TYPES:
                continue
            if (
                node.type == "expression_statement"
                and len(node.children) == 1
                and node.children[0].type == "string"
            ):
                continue  # bare docstring/comment-as-string
            return False
        return True

    def _get_chunking_config(self) -> ChunkingConfig | None:
        """Get ChunkingConfig from the current search config, or None if unavailable."""
        from search.config import get_chunking_config

        return get_chunking_config()
