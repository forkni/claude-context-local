"""Which bare Rust calls mean a local name, not a function of the project."""

from collections.abc import Callable, Iterator
from typing import Any


#: Nodes with a ``pattern`` field that binds names. A closure's bare parameters
#: (``|a, b|``) have no such node and are read from ``closure_parameters``.
_BINDING_TYPES: frozenset[str] = frozenset(
    {"parameter", "let_declaration", "let_condition", "match_arm", "for_expression"}
)

#: Pattern nodes that hold no binding. A path or a macro in a pattern names an
#: item; ``condition`` is a match guard, not a pattern.
_NO_BINDING_TYPES: frozenset[str] = frozenset(
    {"scoped_identifier", "macro_invocation", "const_block"}
)


def _bound_names(pattern: Any, get_text: Callable[[Any], str]) -> Iterator[str]:
    """The names that a pattern binds: ``Some(f)`` gives ``f``.

    An identifier that starts with a capital is a constant or a unit struct
    (``None``), which a pattern compares with and does not bind.
    """
    stack = [pattern]
    while stack:
        node = stack.pop()
        if node.type in ("identifier", "shorthand_field_identifier"):
            name = get_text(node)
            if not name[:1].isupper():
                yield name
        elif node.type not in _NO_BINDING_TYPES:
            skipped = [
                node.child_by_field_name(field) for field in ("type", "condition")
            ]
            stack.extend(c for c in node.named_children if c not in skipped)


def _enclosing(node: Any, *types: str) -> Any | None:
    while node is not None and node.type not in types:
        node = node.parent
    return node


def _scope_end(binding: Any) -> int | None:
    """The byte where the names of *binding* stop to exist."""
    if binding.type in ("match_arm", "for_expression"):
        return binding.end_byte
    if binding.type == "parameter":
        owner = _enclosing(binding, "function_item", "closure_expression")
    elif binding.type == "let_condition":
        owner = _enclosing(
            binding, "if_expression", "while_expression", "match_arm", "block"
        )
        if owner is not None and owner.type == "if_expression":
            # the else branch does not see them
            owner = owner.child_by_field_name("consequence")
    else:
        owner = binding.parent
    return owner.end_byte if owner is not None else None


class RustLocals:
    """The local variables, parameters and nested functions of one function or static.

    ``let round = |v| ..; round(x)`` calls the closure: a local name hides every
    function of that name. A name counts from the end of its declaration, so in
    ``let area = area(x);`` the call means the function.
    """

    def __init__(self, function: Any, get_text: Callable[[Any], str]) -> None:
        self._get_text = get_text
        # name -> (first byte, last byte, id of the function it belongs to or
        # None for a nested function, which the functions beside it see too)
        self._scopes: dict[str, list[tuple[int, int, int | None]]] = {}
        stack = [function]
        while stack:
            node = stack.pop()
            stack.extend(node.named_children)
            if node.type in _BINDING_TYPES:
                self._add_pattern(node)
            elif node.type == "closure_parameters":
                self._add_closure_parameters(node)
            elif (
                node.type == "function_item"
                and node != function
                # In a static, a nested function has its own chunk to link to.
                and function.type == "function_item"
            ):
                self._add_nested_function(node)

    def _add(
        self, names: Iterator[str], start: int, end: int | None, owner: Any
    ) -> None:
        if end is None:
            return
        for name in names:
            self._scopes.setdefault(name, []).append(
                (start, end, owner.id if owner is not None else None)
            )

    def _add_pattern(self, binding: Any) -> None:
        pattern = binding.child_by_field_name("pattern")
        if pattern is None:
            return
        # A guard (`Some(f) if f()`) is inside the pattern node.
        guard = pattern.child_by_field_name("condition")
        if binding.type in ("let_declaration", "let_condition"):
            start = binding.end_byte
        elif binding.type == "for_expression":
            # the value it loops over does not see them
            start = binding.child_by_field_name("body").start_byte
        else:
            start = guard.start_byte if guard is not None else pattern.end_byte
        self._add(
            _bound_names(pattern, self._get_text),
            start,
            _scope_end(binding),
            _enclosing(binding, "function_item"),
        )

    def _add_closure_parameters(self, parameters: Any) -> None:
        for pattern in parameters.named_children:
            if pattern.type != "parameter":
                self._add(
                    _bound_names(pattern, self._get_text),
                    parameters.end_byte,
                    parameters.parent.end_byte,
                    _enclosing(parameters, "function_item"),
                )

    def _add_nested_function(self, function: Any) -> None:
        name = function.child_by_field_name("name")
        block = function.parent
        if name is not None and block is not None and block.type == "block":
            self._add(
                iter([self._get_text(name)]), block.start_byte, block.end_byte, None
            )

    def hides(self, callee: Any) -> bool:
        """Whether the bare called name *callee* means one of these names."""
        scopes = self._scopes.get(self._get_text(callee))
        if not scopes:
            return False
        at = callee.start_byte
        owner = _enclosing(callee, "function_item")
        return any(
            start <= at < end and (of is None or (owner is not None and of == owner.id))
            for start, end, of in scopes
        )
