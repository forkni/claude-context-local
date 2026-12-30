"""Python-specific chunker using tree-sitter.

This is the tree-sitter based Python chunker, used for consistency with all
other supported languages. `chunking/python_ast_chunker.py` is not a
competing chunking path -- it holds only the shared `CodeChunk` dataclass.
"""

from dataclasses import replace
from typing import Any

from tree_sitter import Language

from chunking.sizing import SizePolicy, pack_by_size

from .base import LanguageChunker, TreeSitterChunk


# Node types that always add exactly one decision point to cyclomatic complexity.
# Module-level so _count_decision_points doesn't rebuild this set on every call.
_SIMPLE_DECISION_TYPES = frozenset(
    {
        "if_statement",  # if/elif
        "for_statement",  # for loop
        "while_statement",  # while loop
        "except_clause",  # except handler
        "case_clause",  # match/case clause (Python 3.10+)
        "boolean_operator",  # and, or
        "conditional_expression",  # ternary: x if cond else y
    }
)
# Comprehension types that add a decision point only when they have an if clause.
_COMPREHENSION_TYPES = frozenset(
    {"list_comprehension", "dictionary_comprehension", "set_comprehension"}
)

# The embedding holds 6,000 characters of a chunk, its header, imports and docstring
# included. A piece with more text than this is cut again.
_MAX_PIECE_CHARS = 5000
# Where the next branch of a large statement starts.
_BRANCH_NODE_TYPES = frozenset(
    {"elif_clause", "else_clause", "except_clause", "finally_clause", "case_clause"}
)


class PythonChunker(LanguageChunker):
    """Python-specific chunker using tree-sitter."""

    def __init__(self, language: Language | None = None) -> None:
        super().__init__("python", language)

    def _get_block_boundary_types(self) -> set[str]:
        """Python-specific block boundary types for splitting large functions.

        These node types represent logical split points in Python code.

        Returns:
            Set of Python tree-sitter node types
        """
        return {
            "for_statement",  # for loops
            "if_statement",  # if/elif/else blocks
            "while_statement",  # while loops
            "try_statement",  # try/except/finally blocks
            "with_statement",  # context managers
            "match_statement",  # match/case (Python 3.10+)
        }

    def _split_large_node(
        self,
        node: Any,
        source_bytes: bytes,
        parent_info: dict[str, Any] | None,
        policy: SizePolicy,
    ) -> list[TreeSitterChunk]:
        """Mark the first piece, which stands for the function (ADR-0098)."""
        return self._mark_first_piece(
            super()._split_large_node(node, source_bytes, parent_info, policy)
        )

    def _split_groups(
        self, body: Any, signature: str, source_bytes: bytes, policy: SizePolicy
    ) -> list[list[Any]]:
        """Cut before a top-level block, and again where the embedding needs it.

        A piece that the embedding holds stays as it is: smaller pieces for every
        function would change the ranking of all searches.
        """
        # Each piece repeats the signature, however long it is.
        room = max(_MAX_PIECE_CHARS - len(signature), _MAX_PIECE_CHARS // 2)
        pieces: list[list[Any]] = []
        for group in super()._split_groups(body, signature, source_bytes, policy):
            size = group[-1].end_byte - group[0].start_byte
            if size <= room:
                pieces.append(group)
                continue
            # The policy does not count spaces, and an inner block has many.
            fits = room * policy.measure(group, source_bytes) // size
            inner = replace(policy, threshold=min(policy.threshold, fits))
            pieces.extend(
                pack_by_size(
                    self._parts_of_large_nodes(group, source_bytes, inner),
                    source_bytes,
                    inner,
                    lambda _prev, child: self._starts_a_statement(child),
                )
            )
        return pieces

    def _starts_a_statement(self, node: Any) -> bool:
        """Whether a branch, or a statement of a block, starts at *node* and its line.

        A comment stays with the statement under it. The first statement of a
        block stays with the line above the block.
        """
        while node.prev_sibling is None and node.parent is not None:
            node = node.parent
            if node.type == "block":
                return False
        above = node.prev_sibling
        if above is None or self._last_row(above) >= node.start_point[0]:
            return False
        if node.type in _BRANCH_NODE_TYPES:
            return True
        return node.parent.type == "block" and not (
            above.type == "comment" and self._starts_its_line(above)
        )

    def _starts_its_line(self, node: Any) -> bool:
        """Whether nothing stands before *node* on its line."""
        above = node.prev_sibling
        return above is None or self._last_row(above) < node.start_point[0]

    def _container_traversal_root(self, node: Any) -> Any | None:
        """A decorated class is a container; a decorated function is not.

        Returns the *inner* class node so `traverse` descends straight into
        the class body: the `decorated_definition` wrapper is still chunked
        (its chunk_id is load-bearing for golden references) and the inner
        `class_definition` is skipped, which is what prevents the duplicate
        self-parented chunk recorded in ADR-0038.
        """
        if node.type == "decorated_definition":
            for child in node.children:
                if child.type in self._CONTAINER_NODE_TYPES:
                    return child
            return None
        return super()._container_traversal_root(node)

    def get_node_complexity(self, node: Any) -> int:
        """Get cyclomatic complexity for a Python function node.

        Overrides the base class default (returns 1) by calling the existing
        _calculate_complexity() implementation.

        Args:
            node: Tree-sitter node (function_definition or decorated_definition)

        Returns:
            Cyclomatic complexity (minimum 1)
        """
        if node.type in ("function_definition", "decorated_definition"):
            return self._calculate_complexity(node)
        return 1

    def _extract_signature(self, node: Any, source_bytes: bytes) -> str:
        """Extract Python function signature including decorators.

        Handles:
        - Simple functions: def foo(args):
        - Decorated functions: @decorator\\ndef foo(args):
        - Async functions: async def foo(args):

        Args:
            node: function_definition or decorated_definition node
            source_bytes: Source code bytes

        Returns:
            Complete signature string
        """
        content = self.get_node_text(node, source_bytes)
        lines = content.split("\n")

        sig_lines = []
        seen_def = False
        for line in lines:
            sig_lines.append(line)
            stripped = line.strip()

            # Track if we've seen the def line
            if stripped.startswith(("def ", "async def ")):
                seen_def = True

            # Stop after finding a line ending with ':' (after seeing def)
            if seen_def and stripped.endswith(":"):
                break

        return "\n".join(sig_lines)

    def extract_metadata(self, node: Any, source: bytes) -> dict[str, Any]:
        """Extract Python-specific metadata."""
        metadata = {"node_type": node.type}

        # Extract function/class name
        for child in node.children:
            if child.type == "identifier":
                metadata["name"] = self.get_node_text(child, source)
                break

        # Extract decorators if present
        if node.type == "decorated_definition":
            decorators = []
            for child in node.children:
                if child.type == "decorator":
                    decorators.append(self.get_node_text(child, source))
            metadata["decorators"] = decorators

            # Get the actual definition node
            for child in node.children:
                if child.type in ["function_definition", "class_definition"]:
                    # Get name from the actual definition
                    for subchild in child.children:
                        if subchild.type == "identifier":
                            metadata["name"] = self.get_node_text(subchild, source)
                            break

        # Extract docstring for functions and classes
        docstring = self._extract_docstring(node, source)
        if docstring:
            metadata["docstring"] = docstring

        # Count parameters for functions
        if node.type == "function_definition" or (
            node.type == "decorated_definition"
            and any(c.type == "function_definition" for c in node.children)
        ):
            for child in node.children:
                if child.type == "parameters":
                    # Count parameter nodes
                    param_count = sum(
                        1
                        for c in child.children
                        if c.type
                        in ["identifier", "typed_parameter", "default_parameter"]
                    )
                    metadata["param_count"] = param_count
                    break

        # Calculate cyclomatic complexity for functions
        if node.type == "function_definition" or (
            node.type == "decorated_definition"
            and any(c.type == "function_definition" for c in node.children)
        ):
            complexity = self._calculate_complexity(node)
            metadata["complexity_score"] = complexity

        return metadata

    def _extract_docstring(self, node: Any, source: bytes) -> str | None:
        """Extract docstring from function or class definition."""
        # Find the body/block of the function or class
        body_node = None
        for child in node.children:
            if child.type == "block":
                body_node = child
                break
            elif child.type in ["function_definition", "class_definition"]:
                # Handle decorated definitions
                for subchild in child.children:
                    if subchild.type == "block":
                        body_node = subchild
                        break

        if not body_node or not body_node.children:
            return None

        # Check if the first statement in the body is a string literal
        first_statement = body_node.children[0]
        if first_statement.type == "expression_statement":
            # Check if it contains a string literal
            for child in first_statement.children:
                if child.type == "string":
                    docstring_text = self.get_node_text(child, source)
                    # Clean up the docstring - remove quotes and normalize whitespace.
                    # Strip optional string prefix (r, b, rb, br, u, …) before
                    # matching the quote style so r"""...""" is handled (#42).
                    _inner = docstring_text.lstrip("rRbBuU")
                    if _inner.startswith('"""') or _inner.startswith("'''"):
                        docstring_text = _inner[3:-3]
                    elif _inner.startswith('"') or _inner.startswith("'"):
                        docstring_text = _inner[1:-1]
                    return docstring_text.strip()

        return None

    def _calculate_complexity(self, node: Any) -> int:
        """Calculate cyclomatic complexity for a function.

        Cyclomatic complexity measures the number of linearly independent paths
        through a program's source code.

        Formula: CC = E - N + 2P
        Simplified for single method: CC = decision_points + 1

        Decision points in Python:
        - if/elif statements (+1 each)
        - for/while loops (+1 each)
        - except handlers (+1 each)
        - boolean operators: and, or (+1 each)
        - conditional expressions (ternary): x if cond else y (+1)
        - match/case statements (+1 per case)
        - list/dict/set comprehensions with if clause (+1)

        Args:
            node: function_definition or decorated_definition tree-sitter node

        Returns:
            Cyclomatic complexity score (minimum 1)

        Examples:
            def simple():        # CC = 1 (no branches)
                return 1

            def with_if(x):      # CC = 2 (1 if)
                if x > 0:
                    return x
                return 0

            def complex(x, y):   # CC = 4 (2 if + 1 for + 1 and)
                if x > 0:
                    for i in range(y):
                        if i % 2 == 0 and i > 10:
                            return i
                return 0
        """
        # Base complexity for the function itself
        complexity = 1

        # Find the function body
        body_node = None
        if node.type == "decorated_definition":
            # Find the function_definition child
            for child in node.children:
                if child.type == "function_definition":
                    node = child
                    break

        # Get the block (body) of the function
        for child in node.children:
            if child.type == "block":
                body_node = child
                break

        if not body_node:
            return complexity  # No body, return base complexity

        # Recursively count decision points in the function body
        complexity += self._count_decision_points(body_node)

        return complexity

    def _count_decision_points(self, node: Any) -> int:
        """Count decision points in an AST node's subtree.

        Walks the subtree iteratively (explicit stack) instead of recursing —
        one Python function call per subtree node was measurably expensive on
        large functions/repos. Semantics are unchanged from the original
        recursive implementation: every node in the subtree (including `node`
        itself) is inspected once, and counting is order-independent, so an
        iterative traversal produces the identical total.

        Args:
            node: Tree-sitter node to analyze

        Returns:
            Number of decision points found
        """
        count = 0
        stack = [node]
        while stack:
            current = stack.pop()
            node_type = current.type

            # if/elif/for/while/except/case/boolean-op/ternary: +1 each
            if node_type in _SIMPLE_DECISION_TYPES:
                count += 1

            if node_type == "if_statement":
                # Count elif clauses (each elif is an additional decision point)
                for child in current.children:
                    if child.type == "elif_clause":
                        count += 1
            elif node_type in _COMPREHENSION_TYPES:
                # List/dict/set comprehensions: +1 only if they have an if clause
                for child in current.children:
                    if child.type == "if_clause":
                        count += 1

            stack.extend(current.children)

        return count
