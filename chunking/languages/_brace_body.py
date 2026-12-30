"""Large-function splitting for languages with a `{ ... }` function body."""

from __future__ import annotations

from typing import Any

from chunking.sizing import SizePolicy

from .base import LanguageChunker, TreeSitterChunk


class BraceBodyChunker(LanguageChunker):
    """The body, signature and comment hooks of `_split_large_node` for GLSL and C.

    The base hooks read Python: a `block` body, and a signature that ends at a
    line ending in `:`. No line of a brace language ends that signature, so each
    piece would start with the whole function. A subclass turns splitting on
    with its own `_get_block_boundary_types`.
    """

    _BODY_NODE_TYPE = "compound_statement"

    def _find_body_node(self, node: Any) -> Any | None:
        """Find the `{ ... }` body of a function."""
        for child in node.children:
            if child.type == self._BODY_NODE_TYPE:
                return child
        return None

    def _extract_signature(self, node: Any, source_bytes: bytes) -> str:
        """Everything before the `{` of the body, a constructor's initializers too."""
        body = self._find_body_node(node)
        if body is None:
            return self.get_node_text(node, source_bytes)
        return (
            source_bytes[node.start_byte : body.start_byte]
            .decode("utf-8", errors="ignore")
            .rstrip()
        )

    def _split_block_marker(self) -> str:
        """`//` in place of Python's `#`."""
        return "    // ... (split block)"


class SplitFunctionChunker(BraceBodyChunker):
    """Splits a large function that stays one function in the call graph (ADR-0098).

    The first piece stands for the function: it is marked, and the others are
    `rest`. A statement that is itself too large is cut inside its blocks.
    """

    #: Nodes whose statements may start a piece.
    _BLOCK_NODE_TYPES: frozenset[str] = frozenset()
    #: Where the next branch of a large statement starts.
    _BRANCH_NODE_TYPES: frozenset[str] = frozenset()

    def _split_large_node(
        self,
        node: Any,
        source_bytes: bytes,
        parent_info: dict[str, Any] | None,
        policy: SizePolicy,
    ) -> list[TreeSitterChunk]:
        """Mark the first piece, which stands for the function in the call graph.

        Two pieces of one line would have one chunk id, and a full reindex fails
        on that: such a function stays whole.
        """
        pieces = super()._split_large_node(node, source_bytes, parent_info, policy)
        if len({(p.start_line, p.end_line) for p in pieces}) < len(pieces):
            return []
        for index, piece in enumerate(pieces):
            piece.metadata["split_first"] = index == 0
        return pieces

    def _split_units(
        self, body: Any, source_bytes: bytes, policy: SizePolicy
    ) -> list[Any]:
        """The body's nodes, with a statement that is too large replaced by its parts.

        A main loop, a `try` or a lambda can hold a whole function of thousands
        of lines. The parts cover the same text in the same order.
        """
        units: list[Any] = []
        stack = list(reversed(body.children))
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

    def _may_cut_before(self, node: Any, split_types: set[str]) -> bool:
        """Before a branch, or a statement of a block: not in a `for (...)` header.

        A statement must start its line. A branch may follow a `}`, but not on
        the line where the branch before it starts.
        """
        if node.type in self._BRANCH_NODE_TYPES:
            # The `else` token is the first node of its clause.
            above = node.prev_sibling or node.parent.prev_sibling
            return above is not None and above.start_point[0] < node.start_point[0]
        above = node.prev_sibling
        return (
            above is not None
            and super()._may_cut_before(node, split_types)
            and node.parent.type in self._BLOCK_NODE_TYPES
            and self._last_row(above) < node.start_point[0]
        )
