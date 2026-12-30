"""A large Rust function is stored in pieces that search can see (ADR-0098)."""

import pytest

from chunking.file_summarizer import collect_symbol_summary
from chunking.languages.rust import RustChunker
from chunking.multi_language_chunker import MultiLanguageChunker
from search.config import ChunkingConfig


_STATEMENTS = "".join(
    f"    if value > {i} {{ value -= {i} * value; }}\n" for i in range(200)
)
_PLAIN = f"fn big(mut value: i64) -> i64 {{\n{_STATEMENTS}    value\n}}\n"
_ONE_MATCH = (
    "fn big(mut value: i64) {\n    match value {\n"
    + "".join(
        f"        {i} => {{\n            value -= {i} * value;\n        }}\n"
        for i in range(200)
    )
    + "        _ => {}\n    }\n}\n"
)
_ONE_ELSE_IF_CHAIN = (
    "fn big(mut value: i64) {\n    "
    + " else ".join(
        f"if value == {i} {{\n        value -= {i} * value;\n    }}" for i in range(200)
    )
    + "\n}\n"
)


def _wrapped(before, after):
    return f"fn big(mut value: i64) {{\n    {before}\n{_STATEMENTS}    {after}\n}}\n"


def _pieces(source):
    chunks = RustChunker().chunk_code(source, ChunkingConfig())
    return [c for c in chunks if c.node_type == "split_block"]


@pytest.mark.parametrize(
    "source",
    [
        _PLAIN,
        _ONE_MATCH,
        _ONE_ELSE_IF_CHAIN,
        _wrapped("loop {", "}"),
        _wrapped("unsafe {", "}"),
        _wrapped("spawn(async move {", "});"),
        _wrapped("let work = || {", "};"),
    ],
    ids=["plain", "match", "else-if-chain", "loop", "unsafe", "async-block", "closure"],
)
def test_pieces_are_small_and_hold_every_statement(source):
    pieces = _pieces(source)

    assert len(pieces) > 1
    # The limit is 3,000 characters without spaces; a piece ends at the next cut.
    assert max(len("".join(p.content.split())) for p in pieces) < 6000
    text = "\n".join(p.content for p in pieces)
    assert [i for i in range(200) if text.count(f"value -= {i} * value;") != 1] == []


def test_docs_and_attributes_are_on_the_first_piece():
    first, *others = _pieces(f"/// Says what it does.\n#[inline]\n{_PLAIN}")

    assert first.start_line == 1
    assert first.content.startswith("/// Says what it does.\n#[inline]\nfn big(")
    assert others
    assert all(p.content.startswith("fn big(mut value: i64) -> i64\n") for p in others)


@pytest.mark.parametrize(
    "above",
    ['#[cfg(feature = "f{i}")]', "// Step {i}.", '#[cfg(feature = "f{i}")] // Why.'],
    ids=["attribute", "comment", "attribute-with-a-comment"],
)
def test_what_is_above_a_statement_stays_with_it(above):
    body = "".join(
        f"    {above.format(i=i)}\n    if value > {i} {{ value -= {i}; }}\n"
        for i in range(200)
    )
    _, *others = _pieces(f"fn big(mut value: i64) {{\n{body}}}\n")

    assert others
    marker = above[:4]
    assert all(p.content.split("\n")[2].strip().startswith(marker) for p in others)


def test_a_comment_at_the_end_of_a_line_stays_with_that_line():
    body = "".join(f"    value -= {i} * value; // Step {i}.\n" for i in range(400))
    _, *others = _pieces(f"fn big(mut value: i64) {{\n{body}}}\n")

    assert others
    assert all(p.content.split("\n")[2].startswith("value -=") for p in others)


def test_pieces_do_not_share_their_lines():
    """The lines are in the chunk id. Generated code can have a very long line."""
    long_line = "".join(f" if value > {i} {{ value -= {i}; }}" for i in range(900))
    pieces = _pieces(
        f"fn big(mut value: i64) {{\n{_STATEMENTS}{long_line}\n{_STATEMENTS}}}\n"
    )

    lines = [(p.start_line, p.end_line) for p in pieces]
    assert len(lines) > 2
    assert len(set(lines)) == len(lines)


def test_a_short_function_stays_whole():
    assert _pieces("fn small(value: i64) -> i64 {\n    value\n}\n") == []


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        (_PLAIN, "function"),
        (f"mod m {{\n{_PLAIN}}}\n", "function"),
        (f"struct S;\nimpl S {{\n{_PLAIN}}}\n", "method"),
    ],
    ids=["free-function", "in-a-module", "in-an-impl"],
)
def test_the_first_piece_says_what_was_split(tmp_path, source, kind):
    (tmp_path / "big.rs").write_text(source)
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "big.rs")
    )
    parts = [c.split_part for c in chunks if c.chunk_type == "split_block"]

    assert parts == [kind] + ["rest"] * (len(parts) - 1)
    assert len(parts) > 1


def test_the_file_summary_names_a_large_function_once(tmp_path):
    (tmp_path / "big.rs").write_text(
        f"{_PLAIN}struct S;\nimpl S {{\n{_PLAIN.replace('big', 'grow')}}}\n"
    )
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "big.rs")
    )

    summary = collect_symbol_summary(chunks)
    assert (summary.functions, summary.methods) == (["big"], ["S.grow"])
