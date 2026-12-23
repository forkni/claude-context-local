"""Rust attributes and doc comments belong to the item's chunk (ADR-0095)."""

import pytest

from chunking.languages.rust import RustChunker


def _chunks(source: str) -> list:
    return RustChunker().chunk_code(source)


def _item(chunks: list, name: str):
    return next(c for c in chunks if c.metadata.get("name") == name)


def _preambles(chunks: list) -> list[str]:
    return [c.content.strip() for c in chunks if c.node_type == "module_preamble"]


@pytest.mark.parametrize(
    "lead",
    [
        "#[test]\n",
        "#[inline]\n#[must_use]\n",
        "#[cfg(any(\n    unix,\n    windows,\n))]\n",
        "/// Doc.\n#[test]\n",
        "#[test]\n/// Doc.\n",
        "/// One.\n/// Two.\n",
        "/** Block doc. */\n",
        "// plain\n",
        "#[test]\n\n",
        "#[test]\n\n// note\n\n",
        "/// Doc.\n#[test]\n\n/// More.\n\n",
        "#[test] // why\n",
        "#[test] ",
    ],
    ids=[
        "attribute",
        "stacked-attributes",
        "multi-line-attribute",
        "comment-above-attribute",
        "attribute-above-comment",
        "doc-lines",
        "block-doc",
        "plain-comment",
        "blank-line-after-attribute",
        "loose-comment-after-attribute",
        "attribute-between-comments",
        "comment-beside-attribute",
        "same-line",
    ],
)
def test_lead_joins_the_item_and_is_stored_once(lead: str) -> None:
    source = f"use a::b;\n\n{lead}fn target() {{}}\n"
    chunks = _chunks(source)

    item = _item(chunks, "target")
    assert item.content == f"{lead}fn target() {{}}"
    assert item.start_line == 3
    assert item.end_line == source.count("\n")
    assert _preambles(chunks) == ["use a::b;"]


def test_comment_above_a_blank_line_stays_out() -> None:
    chunks = _chunks("use a::b;\n// ---- part ----\n\n/// Doc.\nfn target() {}\n")
    assert _item(chunks, "target").content == "/// Doc.\nfn target() {}"
    assert _preambles(chunks) == ["use a::b;\n// ---- part ----"]


def test_section_comment_above_an_attribute_is_not_lost() -> None:
    """The attribute kept this run alive before it moved to the item."""
    chunks = _chunks("fn first() {}\n\n// Section notes\n\n#[test]\nfn target() {}\n")
    assert _item(chunks, "target").content == "#[test]\nfn target() {}"
    assert _preambles(chunks) == ["// Section notes"]


def test_file_docs_and_inner_attributes_stay_with_the_file() -> None:
    chunks = _chunks("//! File doc.\n#![allow(dead_code)]\n#[test]\nfn target() {}\n")
    assert _item(chunks, "target").content == "#[test]\nfn target() {}"
    assert _preambles(chunks) == ["//! File doc.\n#![allow(dead_code)]"]


def test_inner_doc_directly_above_an_item_is_not_taken() -> None:
    chunks = _chunks("//! File doc.\n/// Item doc.\nfn target() {}\n")
    assert _item(chunks, "target").content == "/// Item doc.\nfn target() {}"


def test_trailing_comment_of_the_previous_item_is_not_taken() -> None:
    chunks = _chunks("fn first() {} // about first\nfn target() {}\n")
    assert _item(chunks, "target").content == "fn target() {}"


def test_const_keeps_its_preamble_when_an_attribute_follows() -> None:
    chunks = _chunks("const A: u8 = 1;\n#[cfg(test)]\nmod tests {}\n")
    assert _item(chunks, "tests").content == "#[cfg(test)]\nmod tests {}"
    assert _preambles(chunks) == ["const A: u8 = 1;"]


def test_attribute_of_an_unchunked_statement_stays_with_it() -> None:
    chunks = _chunks("#[cfg(unix)]\nuse a::b;\nfn target() {}\n")
    assert _item(chunks, "target").content == "fn target() {}"
    assert _preambles(chunks) == ["#[cfg(unix)]\nuse a::b;"]


@pytest.mark.parametrize("head", ["mod m", "impl S", "trait T"], ids=str)
def test_members_of_a_container_take_their_lead(head: str) -> None:
    source = f"{head} {{ // about the block\n    /// Doc.\n    #[inline]\n    fn target() {{}}\n}}\n"
    item = _item(_chunks(source), "target")
    assert item.content == "/// Doc.\n    #[inline]\n    fn target() {}"
    assert (item.start_line, item.end_line) == (2, 4)


def test_two_items_on_one_line_split_the_text() -> None:
    chunks = _chunks("#[a] fn first() {} #[b] fn target() {}\n")
    assert _item(chunks, "first").content == "#[a] fn first() {}"
    assert _item(chunks, "target").content == "#[b] fn target() {}"


def test_same_name_items_on_one_line_fold_with_their_lead() -> None:
    chunks = _chunks("/// Doc.\n#[a] fn target() {}\n")
    assert _item(chunks, "target").start_line == 1
    folded = _chunks("#[cfg(a)] fn target() {} #[cfg(b)] fn target() {}\n")
    assert [c.content for c in folded] == [
        "#[cfg(a)] fn target() {} #[cfg(b)] fn target() {}"
    ]


def test_crlf_source() -> None:
    chunks = _chunks("use a::b;\r\n\r\n/// Doc.\r\n#[test]\r\nfn target() {}\r\n")
    item = _item(chunks, "target")
    assert item.content == "/// Doc.\r\n#[test]\r\nfn target() {}"
    assert (item.start_line, item.end_line) == (3, 5)
