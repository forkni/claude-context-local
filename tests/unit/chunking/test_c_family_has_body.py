"""A C-family function chunk says whether it has a body (ADR-0060).

The call resolver needs it to tell a declaration from a second function of the
same name. The flag must reach the stored chunk metadata.
"""

import pytest

from chunking.multi_language_chunker import MultiLanguageChunker
from embeddings.embedder import CodeEmbedder


@pytest.mark.parametrize(
    ("file", "source", "name", "expected"),
    [
        ("a.h", "int run(int v);\n", "run", False),
        # A `{` in a default argument is no body.
        ("a.h", "int run(std::string v = {});\n", "run", False),
        ("a.h", "int run(int v) { return v; }\n", "run", True),
        ("a.c", "int run(int v) { return v; }\n", "run", True),
        ("a.h", "struct S {\n    virtual int run() = 0;\n};\n", "run", False),
        ("a.h", "struct S {\n    S() = default;\n};\n", "S", True),
        ("a.h", "struct S {\n    S(int) = delete;\n};\n", "S", True),
        ("a.h", "template <class T>\nT run(T v) { return v; }\n", "run", True),
        ("a.h", "template <class T>\nT run(T v);\n", "run", False),
        ("a.h", "enum Run {\n    A,\n    B,\n};\n", "Run", None),
        ("a.py", "def run(v):\n    return v\n", "run", None),
    ],
    ids=[
        "prototype",
        "prototype-with-brace-default",
        "definition",
        "c-definition",
        "pure-virtual",
        "defaulted",
        "deleted",
        "template-definition",
        "template-prototype",
        "enum",
        "python",
    ],
)
def test_stored_metadata_says_if_a_function_has_a_body(
    tmp_path, file, source, name, expected
):
    (tmp_path / file).write_text(source)
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / file)
    )

    stored = [
        CodeEmbedder._build_chunk_metadata(c)
        for c in chunks
        if c.name == name and c.chunk_type != "struct"
    ]

    assert [m.get("has_body") for m in stored] == [expected]
