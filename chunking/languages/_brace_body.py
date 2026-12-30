"""Large-function splitting for languages with a `{ ... }` function body."""

from __future__ import annotations

from typing import Any

from .base import LanguageChunker


class BraceBodyChunker(LanguageChunker):
    """The body, signature and comment hooks of `_split_large_node` for GLSL and C.

    The base hooks read Python: a `block` body, and a signature that ends at a
    line ending in `:`. No line of a brace language ends that signature, so each
    piece would start with the whole function. A subclass turns splitting on
    with its own `_get_block_boundary_types`.
    """

    def _find_body_node(self, node: Any) -> Any | None:
        """Find the compound_statement body of a function_definition."""
        for child in node.children:
            if child.type == "compound_statement":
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
