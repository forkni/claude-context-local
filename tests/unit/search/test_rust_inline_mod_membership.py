"""A documented inline module is not a member of its parent module (ADR-0095)."""

from pathlib import Path

from chunking.multi_language_chunker import MultiLanguageChunker
from embeddings.embedder import CodeEmbedder
from search.graph_integration import _chunk_line_span, _RustUsePass


SOURCE = """\
/// Helpers for foo.
#[allow(dead_code)]
mod foo {
    /// Inner.
    pub fn inner() {}
}

/// Runs foo.
fn foo() {}

fn caller() {
    foo();
    foo::inner();
}
"""


def _pass_over(
    tmp_path: Path,
) -> tuple[_RustUsePass, dict[str, list[str]], dict[str, str]]:
    (tmp_path / "src").mkdir()
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    lib = tmp_path / "src" / "lib.rs"
    lib.write_text(SOURCE, encoding="utf-8")

    rust_chunks, by_name, ids = {}, {}, {}
    for chunk in MultiLanguageChunker(str(tmp_path)).chunk_file(str(lib)):
        chunk_id = CodeEmbedder._build_chunk_id(chunk)
        span = _chunk_line_span(chunk_id)
        if not chunk.name or span is None:
            continue
        rust_chunks[chunk_id] = (str(lib), *span, chunk.chunk_type)
        by_name.setdefault(chunk.name, []).append(chunk_id)
        ids[f"{chunk.name}@{span[0]}"] = chunk_id
    return _RustUsePass(5, rust_chunks), by_name, ids


def test_call_links_to_the_function_not_the_module(tmp_path: Path) -> None:
    use_pass, by_name, ids = _pass_over(tmp_path)
    assert {"foo@1", "foo@8"} <= set(ids)  # both chunks start at their comment

    decision = use_pass.decide(
        str(tmp_path / "src" / "lib.rs"), 12, "foo", None, by_name
    )

    assert decision == ("rust_use", [ids["foo@8"]])


def test_member_of_the_inline_module_still_resolves(tmp_path: Path) -> None:
    use_pass, by_name, ids = _pass_over(tmp_path)

    decision = use_pass.decide(
        str(tmp_path / "src" / "lib.rs"), 13, "inner", "foo::inner", by_name
    )

    assert decision == ("rust_use", [ids["inner@4"]])
