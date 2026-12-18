"""CChunker names a ``type_definition`` chunk by the type it introduces.

Real tree-sitter parses. Each form reaches a different path of the typedef-name
lookup: one trailing identifier, two direct identifiers (the new name is the last),
an anonymous struct, and a nested declarator (function-pointer typedef).
"""

from __future__ import annotations

import pytest

from chunking.languages.c import CChunker


def _typedef_names(source: str) -> list[str | None]:
    chunks = CChunker().chunk_code(source)
    return [c.metadata.get("name") for c in chunks if c.node_type == "type_definition"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("typedef int Count;\n", "Count"),
        ("typedef Foo Bar;\n", "Bar"),
        ("typedef struct { int r; int g; } Color;\n", "Color"),
        ("typedef void (*Callback)(int);\n", "Callback"),
    ],
    ids=[
        "one-identifier",
        "alias-of-named-type",
        "anonymous-struct",
        "function-pointer",
    ],
)
def test_typedef_chunk_is_named_by_the_new_type(source, expected):
    assert _typedef_names(source) == [expected]


def test_each_typedef_in_a_file_keeps_its_own_name():
    source = "typedef int Count;\ntypedef Foo Bar;\ntypedef void (*Callback)(int);\n"

    assert _typedef_names(source) == ["Count", "Bar", "Callback"]
