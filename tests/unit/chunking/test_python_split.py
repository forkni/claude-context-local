"""A large Python function is stored in pieces that search can see (ADR-0098)."""

import pytest

from chunking.file_summarizer import collect_symbol_summary
from chunking.languages.python import PythonChunker
from chunking.multi_language_chunker import MultiLanguageChunker
from embeddings.document_composer import (
    EmbeddingDocumentComposer,
    EmbeddingDocumentPolicy,
)
from search.config import ChunkingConfig


_COUNT = 200


def _statements(indent):
    return "".join(
        f"{indent}# Step {i}.\n{indent}value = value - {i} * other  # Why.\n"
        for i in range(_COUNT)
    )


def _branches(first, header, indent):
    return first + "".join(
        f"{indent}{header.format(i)}:\n"
        f"{indent}    value = value - {i} * other  # Why.\n"
        for i in range(_COUNT)
    )


_PLAIN = f"def big(value):\n{_statements('    ')}    return value\n"
_METHOD = f"    def grow(self, value):\n{_statements('        ')}        return value\n"


def _pieces(source):
    chunks = PythonChunker().chunk_code(source, ChunkingConfig())
    return [c for c in chunks if c.node_type == "split_block"]


@pytest.mark.parametrize(
    "source",
    [
        _PLAIN,
        f"def big(value):\n    with lock:\n{_statements('        ')}",
        f"def big(value):\n    try:\n{_statements('        ')}    finally:\n        end()\n",
        "def big(value):\n    for a in b:\n        if a:\n            while c:\n"
        + _statements("                "),
        _branches(
            "def big(value):\n    if not value:\n        pass\n",
            "elif value == {}",
            "    ",
        ),
        _branches("def big(value):\n    match value:\n", "case {}", "        "),
        f"def big(value):\n    def inner():\n{_statements('        ')}    return inner\n",
        f"@wrap(1)\nasync def big(value):\n    async with lock:\n{_statements('        ')}",
    ],
    ids=[
        "statements",
        "with",
        "try",
        "nested",
        "elif-chain",
        "match",
        "inner-function",
        "decorated-async",
    ],
)
def test_the_embedding_holds_every_piece_of_one_huge_statement(source):
    pieces = _pieces(source)

    assert len(pieces) > 1
    # The embedding holds 6,000 characters, with a header and the docstring.
    assert max(len(p.content) for p in pieces) < 5500
    text = "\n".join(p.content for p in pieces)
    assert [text.count(f" {i} * other  # Why.") for i in range(_COUNT)] == [1] * _COUNT


def test_the_embedding_text_has_every_statement(tmp_path):
    """The imports and the docstring take their share of the 6,000 characters."""
    path = tmp_path / "big.py"
    path.write_text(
        "import os\nimport sys\nfrom pathlib import Path\n\n\ndef big(value):\n"
        f'    """{"Say what it does. " * 30}"""\n'
        f"    with lock:\n{_statements('        ')}"
    )
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(str(path))
    composer = EmbeddingDocumentComposer()
    texts = [
        composer.compose(c, EmbeddingDocumentPolicy())
        for c in chunks
        if c.chunk_type == "split_block"
    ]

    assert len(texts) > 1
    assert all("from pathlib import Path" in text for text in texts)
    assert max(map(len, texts)) <= 6000
    text = "\n".join(texts)
    assert [text.count(f" {i} * other  # Why.") for i in range(_COUNT)] == [1] * _COUNT


def test_a_piece_is_measured_in_characters():
    """A letter that takes two bytes counts once, as it does in the embedding."""

    def lines(letter):
        # 150 lines of 30 characters: 4,500 characters, but 5,700 bytes with "é".
        loop = "".join(f"        value = '{letter * 8}{i:03}'\n" for i in range(150))
        source = f"def big(value):\n    with lock:\n{loop}"
        return [
            (c.start_line, c.end_line)
            for c in PythonChunker().chunk_code(source, ChunkingConfig())
        ]

    assert lines("é") == lines("e")


def test_a_comment_stays_with_the_statement_under_it():
    last_lines = [p.content.rstrip().splitlines()[-1].strip() for p in _pieces(_PLAIN)]

    assert not [line for line in last_lines if line.startswith("# Step")]


def test_pieces_do_not_share_their_lines():
    long_line = "; ".join(f"value -= {i}" for i in range(900))
    pieces = _pieces(
        f"def big(value):\n{_statements('    ')}    {long_line}\n{_statements('    ')}"
    )

    assert len(pieces) > 2
    assert all(
        a.end_line < b.start_line for a, b in zip(pieces, pieces[1:], strict=False)
    )


def test_a_piece_that_the_embedding_holds_is_not_cut_inside():
    """Smaller pieces for every function would change the ranking of all searches."""
    loop = "    for a in b:\n" + "".join(
        f"        value = value - {i}\n" for i in range(130)
    )
    pieces = _pieces(f"def big(value):\n{loop * 3}")

    first = [p.content.split("\n")[2].strip() for p in pieces]
    assert len(first) > 1
    assert set(first) == {"for a in b:"}


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        (_PLAIN, "function"),
        (f"@wrap\n{_PLAIN}", "function"),
        (f"class S:\n{_METHOD}", "method"),
        (f"class S:\n    @wrap\n{_METHOD}", "method"),
    ],
    ids=["function", "decorated-function", "method", "decorated-method"],
)
def test_the_first_piece_says_what_was_split(tmp_path, source, kind):
    (tmp_path / "big.py").write_text(source)
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "big.py")
    )
    parts = [c.split_part for c in chunks if c.chunk_type == "split_block"]

    assert len(parts) > 1
    assert parts == [kind] + ["rest"] * (len(parts) - 1)


def test_the_file_summary_names_a_large_function_once(tmp_path):
    (tmp_path / "big.py").write_text(f"{_PLAIN}\n\nclass S:\n{_METHOD}")
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "big.py")
    )

    summary = collect_symbol_summary(chunks)
    assert (summary.functions, summary.methods) == (["big"], ["S.grow"])
