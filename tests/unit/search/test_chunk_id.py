"""Unit tests for search.chunk_id — the single owner of the chunk_id wire format."""

import pytest

from search.chunk_id import (
    MIN_CHUNK_ID_COLONS,
    ChunkId,
    build,
    dedup_key,
    dedupe_results,
    derive_symbol_hint,
    extract_line_count,
    extract_name,
    is_chunk_id,
    normalize,
    strip_line_range,
)


# ---------------------------------------------------------------------------
# is_chunk_id
# ---------------------------------------------------------------------------


@pytest.mark.smoke
class TestIsChunkId:
    def test_valid_function(self):
        assert is_chunk_id("search/filters.py:22-31:function:normalize_path") is True

    def test_valid_method(self):
        assert (
            is_chunk_id("search/searcher.py:37-52:method:IntelligentSearcher.__init__")
            is True
        )

    def test_valid_split_block(self):
        assert (
            is_chunk_id(
                "search/hybrid_searcher.py:100-200:split_block:HybridSearcher.__init__"
            )
            is True
        )

    def test_bare_symbol(self):
        assert is_chunk_id("login") is False

    def test_exception_name(self):
        assert is_chunk_id("Exception") is False

    def test_two_colons(self):
        assert is_chunk_id("a:b:c") is False

    def test_exactly_three_colons(self):
        assert is_chunk_id("a:b:c:d") is True

    def test_min_colon_constant(self):
        assert MIN_CHUNK_ID_COLONS == 3


# ---------------------------------------------------------------------------
# ChunkId.parse
# ---------------------------------------------------------------------------


class TestChunkIdParse:
    def test_parse_function(self):
        cid = ChunkId.parse("search/filters.py:22-31:function:normalize_path")
        assert cid is not None
        assert cid.file_path == "search/filters.py"
        assert cid.line_start == 22
        assert cid.line_end == 31
        assert cid.kind == "function"
        assert cid.name == "normalize_path"

    def test_parse_qualified_name(self):
        cid = ChunkId.parse(
            "search/searcher.py:37-52:method:IntelligentSearcher.__init__"
        )
        assert cid is not None
        assert cid.name == "IntelligentSearcher.__init__"
        assert cid.kind == "method"

    def test_parse_windows_backslash(self):
        """File path with Windows backslashes must be normalized."""
        cid = ChunkId.parse("search\\reranker.py:36-137:method:rerank")
        assert cid is not None
        assert cid.file_path == "search/reranker.py"
        assert cid.name == "rerank"

    def test_parse_bare_symbol_returns_none(self):
        assert ChunkId.parse("login") is None

    def test_parse_exception_returns_none(self):
        assert ChunkId.parse("Exception") is None

    def test_parse_garbled_line_range_returns_none(self):
        assert ChunkId.parse("search/foo.py:abc-xyz:function:bar") is None

    def test_parse_missing_line_range_returns_none(self):
        assert ChunkId.parse("search/foo.py:function:bar") is None

    def test_parse_large_range(self):
        cid = ChunkId.parse("embeddings/embedder.py:276-1330:class:CodeEmbedder")
        assert cid is not None
        assert cid.line_start == 276
        assert cid.line_end == 1330


# ---------------------------------------------------------------------------
# ChunkId properties / methods
# ---------------------------------------------------------------------------


class TestChunkIdProperties:
    def test_line_count(self):
        cid = ChunkId.parse("search/filters.py:22-31:function:normalize_path")
        assert cid.line_count == 10  # 31 - 22 + 1

    def test_line_count_single_line(self):
        cid = ChunkId.parse("search/x.py:5-5:function:noop")
        assert cid.line_count == 1

    def test_without_line_range(self):
        cid = ChunkId.parse("search/filters.py:22-31:function:normalize_path")
        assert cid.without_line_range() == "search/filters.py:function:normalize_path"

    def test_str_round_trip(self):
        raw = "search/filters.py:22-31:function:normalize_path"
        cid = ChunkId.parse(raw)
        assert str(cid) == raw

    def test_str_round_trip_qualified(self):
        raw = "search/searcher.py:37-52:method:IntelligentSearcher.__init__"
        cid = ChunkId.parse(raw)
        assert str(cid) == raw

    def test_frozen_immutable(self):
        cid = ChunkId.parse("search/filters.py:22-31:function:normalize_path")
        with pytest.raises((AttributeError, TypeError)):
            cid.name = "other"  # type: ignore[misc]

    def test_split_block_dedup_same_function(self):
        """Two split_block pieces of the same function share without_line_range()."""
        cid1 = ChunkId.parse(
            "search/hybrid_searcher.py:50-200:split_block:HybridSearcher.__init__"
        )
        cid2 = ChunkId.parse(
            "search/hybrid_searcher.py:201-350:split_block:HybridSearcher.__init__"
        )
        assert cid1 is not None and cid2 is not None
        assert cid1.without_line_range() == cid2.without_line_range()


# ---------------------------------------------------------------------------
# normalize
# ---------------------------------------------------------------------------


class TestNormalize:
    def test_forward_slashes_unchanged(self):
        raw = "search/reranker.py:36-137:method:rerank"
        assert normalize(raw) == raw

    def test_windows_backslash(self):
        raw = "search\\reranker.py:36-137:method:rerank"
        assert normalize(raw) == "search/reranker.py:36-137:method:rerank"

    def test_deep_path(self):
        raw = "chunking\\relationships\\call_graph_extractor.py:10-50:class:Foo"
        assert (
            normalize(raw)
            == "chunking/relationships/call_graph_extractor.py:10-50:class:Foo"
        )

    def test_short_string_passthrough(self):
        # Less than 4 components: normalizes whole string as path
        raw = "login"
        assert normalize(raw) == "login"

    def test_double_escaped_backslash(self):
        """Double-escaped backslash (JSON transport bug) → single forward slash."""
        raw = "search\\\\reranker.py:36-137:method:rerank"
        assert normalize(raw) == "search/reranker.py:36-137:method:rerank"

    def test_collapses_double_slash(self):
        """Double slash produced by naive backslash→slash conversion is collapsed."""
        raw = "search//reranker.py:36-137:method:rerank"
        assert normalize(raw) == "search/reranker.py:36-137:method:rerank"

    def test_idempotent_forward_slash(self):
        """normalize(normalize(x)) == normalize(x) for canonical input."""
        canonical = "search/reranker.py:36-137:method:rerank"
        assert normalize(normalize(canonical)) == normalize(canonical)

    def test_idempotent_backslash(self):
        """normalize(normalize(x)) == normalize(x) for backslash input."""
        raw = "search\\reranker.py:36-137:method:rerank"
        assert normalize(normalize(raw)) == normalize(raw)

    def test_idempotent_double_escape(self):
        """normalize(normalize(x)) == normalize(x) for double-escaped input."""
        raw = "search\\\\reranker.py:36-137:method:rerank"
        assert normalize(normalize(raw)) == normalize(raw)


# ---------------------------------------------------------------------------
# extract_name
# ---------------------------------------------------------------------------


class TestExtractName:
    def test_function(self):
        assert (
            extract_name("search/filters.py:22-31:function:normalize_path")
            == "normalize_path"
        )

    def test_qualified_method(self):
        assert (
            extract_name("search/searcher.py:37-52:method:IntelligentSearcher.__init__")
            == "IntelligentSearcher.__init__"
        )

    def test_bare_symbol_returns_empty(self):
        assert extract_name("login") == ""

    def test_three_colons_no_name_returns_empty(self):
        # Only 3 components: "a", "b", "c" — no 4th part
        assert extract_name("a:b:c") == ""


# ---------------------------------------------------------------------------
# extract_line_count
# ---------------------------------------------------------------------------


class TestExtractLineCount:
    def test_normal_range(self):
        assert (
            extract_line_count("embeddings/embedder.py:276-1330:class:CodeEmbedder")
            == 1055
        )

    def test_small_range(self):
        assert (
            extract_line_count("search/filters.py:22-31:function:normalize_path") == 10
        )

    def test_single_line(self):
        assert extract_line_count("search/x.py:5-5:function:noop") == 1

    def test_malformed_no_range(self):
        assert extract_line_count("invalid:format") == 0

    def test_malformed_non_numeric(self):
        assert extract_line_count("search/foo.py:abc-xyz:function:bar") == 0

    def test_too_few_parts(self):
        assert extract_line_count("only_one_part") == 0


# ---------------------------------------------------------------------------
# strip_line_range
# ---------------------------------------------------------------------------


class TestStripLineRange:
    def test_strips_range(self):
        assert (
            strip_line_range("search/filters.py:22-31:function:normalize_path")
            == "search/filters.py:function:normalize_path"
        )

    def test_qualified_name_preserved(self):
        assert (
            strip_line_range(
                "search/searcher.py:37-52:method:IntelligentSearcher.__init__"
            )
            == "search/searcher.py:method:IntelligentSearcher.__init__"
        )

    def test_short_string_passthrough(self):
        assert strip_line_range("login") == "login"

    def test_split_block_dedup(self):
        """Two split_block pieces strip to the same string."""
        s1 = strip_line_range(
            "search/hybrid_searcher.py:50-200:split_block:HybridSearcher.__init__"
        )
        s2 = strip_line_range(
            "search/hybrid_searcher.py:201-350:split_block:HybridSearcher.__init__"
        )
        assert s1 == s2


# ---------------------------------------------------------------------------
# build  (P5: forward builder with conditional name suffix)
# ---------------------------------------------------------------------------


class TestBuild:
    """build() is the canonical forward builder for the wire format.

    Omits the ``:name`` suffix when name is falsy, unlike ChunkId.__str__()
    which always appends it.
    """

    def test_with_name(self):
        assert (
            build("search/filters.py", 22, 31, "function", "normalize_path")
            == "search/filters.py:22-31:function:normalize_path"
        )

    def test_without_name_none(self):
        assert build("src/foo.py", 1, 5, "merged", None) == "src/foo.py:1-5:merged"

    def test_without_name_empty_string(self):
        """Empty string is treated as falsy — suffix is omitted."""
        assert build("src/foo.py", 1, 5, "merged", "") == "src/foo.py:1-5:merged"

    def test_qualified_name(self):
        assert (
            build("src/foo.py", 10, 20, "method", "MyClass.my_method")
            == "src/foo.py:10-20:method:MyClass.my_method"
        )

    def test_round_trips_with_parse(self):
        """build() → ChunkId.parse() → build() is lossless when name is present."""
        raw = build("a/b.py", 5, 15, "function", "do_thing")
        parsed = ChunkId.parse(raw)
        assert parsed is not None
        assert str(parsed) == raw

    def test_path_normalized_forward_slashes(self):
        """Windows backslashes are normalized to forward slashes."""
        result = build("search\\filters.py", 22, 31, "function", "normalize_path")
        assert result == "search/filters.py:22-31:function:normalize_path"

    def test_no_name_suffix_absent(self):
        """The wire format has exactly 3 components (no trailing colon) when nameless."""
        result = build("a.py", 1, 10, "class", None)
        assert result.count(":") == 2  # file:range:kind
        assert not result.endswith(":")

    def test_replicate_assign_community_ids_qualified(self):
        """Replicates _assign_community_ids's qualified-name branch: parent.name."""
        parent, name = "MyClass", "my_method"
        qualified = f"{parent}.{name}"
        result = build("src/a.py", 10, 20, "method", qualified)
        assert result == "src/a.py:10-20:method:MyClass.my_method"

    def test_replicate_from_treesitter_chunks_merged_no_name(self):
        """Replicates _from_treesitter_chunks merged path with no qualified name."""
        result = build("src/a.py", 5, 40, "merged", None)
        assert "merged" in result
        assert result == "src/a.py:5-40:merged"


# ---------------------------------------------------------------------------
# dedup_key
# ---------------------------------------------------------------------------


class TestDedupKey:
    def test_strips_line_range(self):
        assert (
            dedup_key("search/filters.py:22-31:function:normalize_path")
            == "search/filters.py:function:normalize_path"
        )

    def test_split_block_collapses_to_method(self):
        assert (
            dedup_key(
                "graph/graph_integration.py:276-310:split_block:GraphIntegration.populate_from_embeddings"
            )
            == "graph/graph_integration.py:method:GraphIntegration.populate_from_embeddings"
        )

    def test_split_block_fragments_share_key(self):
        a = dedup_key("src/big.py:10-40:split_block:Cls.long_method")
        b = dedup_key("src/big.py:41-80:split_block:Cls.long_method")
        parent = dedup_key("src/big.py:10-80:method:Cls.long_method")
        assert a == b == parent

    def test_module_id_three_parts(self):
        assert dedup_key("merkle/__init__.py:1-8:module") == "merkle/__init__.py:module"

    def test_windows_backslash_normalized(self):
        assert (
            dedup_key("search\\reranker.py:36-137:method:rerank")
            == "search/reranker.py:method:rerank"
        )

    def test_drive_letter_path(self):
        assert (
            dedup_key("F:/proj/src/a.py:10-20:function:fn")
            == "F:/proj/src/a.py:function:fn"
        )

    def test_bare_symbol_passthrough(self):
        assert dedup_key("login") == "login"

    def test_no_kind_after_range_passthrough(self):
        # ":10-20" with nothing after it is not a strippable chunk_id
        assert dedup_key("file.py:10-20") == "file.py:10-20"

    def test_non_numeric_range_passthrough(self):
        assert dedup_key("file.py:a-b:function:fn") == "file.py:a-b:function:fn"

    def test_idempotent(self):
        raw = "src/big.py:10-40:split_block:Cls.long_method"
        assert dedup_key(dedup_key(raw)) == dedup_key(raw)

    def test_other_kinds_not_collapsed(self):
        assert (
            dedup_key("search/config.py:148-161:decorated_definition:EmbeddingConfig")
            == "search/config.py:decorated_definition:EmbeddingConfig"
        )


class _Result:
    """Minimal stand-in for SearchResult (only .chunk_id is read)."""

    def __init__(self, chunk_id: str) -> None:
        self.chunk_id = chunk_id


class TestDedupeResults:
    """dedupe_results(): split_block-aware result-list deduplication."""

    def test_split_block_fragments_collapse_to_first(self):
        results = [
            _Result("src/big.py:10-40:split_block:Cls.long_method"),
            _Result("src/big.py:41-80:split_block:Cls.long_method"),
            _Result("src/other.py:5-15:function:helper"),
        ]
        survivors = dedupe_results(results)
        assert [r.chunk_id for r in survivors] == [
            "src/big.py:10-40:split_block:Cls.long_method",
            "src/other.py:5-15:function:helper",
        ]

    def test_fragment_and_parent_method_share_slot(self):
        # A split_block fragment and the parent method chunk are one logical hit.
        results = [
            _Result("src/big.py:10-80:method:Cls.long_method"),
            _Result("src/big.py:41-80:split_block:Cls.long_method"),
        ]
        survivors = dedupe_results(results)
        assert [r.chunk_id for r in survivors] == [
            "src/big.py:10-80:method:Cls.long_method"
        ]

    def test_order_preserved_and_first_kept(self):
        # First occurrence (best-ranked) survives; survivor order unchanged.
        results = [
            _Result("a.py:1-5:split_block:Cls.f"),
            _Result("b.py:1-5:function:g"),
            _Result("a.py:6-9:split_block:Cls.f"),
        ]
        survivors = dedupe_results(results)
        assert [r.chunk_id for r in survivors] == [
            "a.py:1-5:split_block:Cls.f",
            "b.py:1-5:function:g",
        ]

    def test_distinct_results_untouched(self):
        results = [
            _Result("a.py:1-5:function:f"),
            _Result("b.py:1-5:function:g"),
        ]
        assert dedupe_results(results) == results

    def test_empty_list(self):
        assert dedupe_results([]) == []

    def test_windows_backslash_variants_are_one_hit(self):
        results = [
            _Result("search\\reranker.py:36-137:method:rerank"),
            _Result("search/reranker.py:36-137:method:rerank"),
        ]
        survivors = dedupe_results(results)
        assert len(survivors) == 1


# ---------------------------------------------------------------------------
# derive_symbol_hint
# ---------------------------------------------------------------------------


class TestDeriveSymbolHint:
    """derive_symbol_hint(): (path, symbol) recovery from a malformed chunk_id."""

    def test_shorthand_file_and_symbol(self):
        assert derive_symbol_hint("tools/td_layout.py:score_layout") == (
            "tools/td_layout.py",
            "score_layout",
        )

    def test_stale_canonical_id_recovers_path_and_name(self):
        assert derive_symbol_hint(
            "tools/td_layout.py:498-535:function:score_layout"
        ) == ("tools/td_layout.py", "score_layout")

    def test_drive_letter_path_is_safe(self):
        assert derive_symbol_hint("F:/proj/a.py:10-20:function:foo") == (
            "F:/proj/a.py",
            "foo",
        )

    def test_trailing_line_range_yields_no_symbol(self):
        # Last segment is a line range — nothing but a path, genuinely no
        # symbol to recover (mirrors the existing pinning test's fixture).
        assert derive_symbol_hint("src/auth.py:10-20") is None

    def test_nameless_kind_only_chunk_yields_no_symbol(self):
        # Trailing component after the line range is a kind ("merged"), not a name.
        assert derive_symbol_hint("src/foo.py:1-5:merged") is None

    def test_bare_symbol_no_colon_yields_none(self):
        assert derive_symbol_hint("score_layout") is None

    def test_class_qualified_shorthand_name_preserved(self):
        # A dotted/qualified name after the last colon is kept whole, not split.
        assert derive_symbol_hint("tools/td_layout.py:Layout.score") == (
            "tools/td_layout.py",
            "Layout.score",
        )

    def test_windows_backslash_path_normalized(self):
        path, name = derive_symbol_hint("search\\reranker.py:36-137:method:rerank")
        assert path == "search/reranker.py"
        assert name == "rerank"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("tools/b.py:function:main", ("tools/b.py", "main")),
            ("F:/proj/a.py:method:Cls.run", ("F:/proj/a.py", "Cls.run")),
            ("F:/proj/a.py:main", ("F:/proj/a.py", "main")),
            ("src/a.cs:constructor:Foo.Foo", ("src/a.cs", "Foo.Foo")),
            ("tools/b.py:function:template", ("tools/b.py", "template")),
            ("tools/b.py:type", ("tools/b.py", "type")),
            ("tools/b.py:module_preamble", None),
            ("src/a.rs:Timer::start", ("src/a.rs", "Timer::start")),
            ("src/a.rs:method:Timer::start", ("src/a.rs", "Timer::start")),
        ],
        ids=[
            "kind",
            "kind-drive-letter",
            "drive-letter",
            "csharp-kind",
            "name-like-a-kind-after-kind",
            "name-like-a-kind",
            "nameless-kind",
            "double-colon",
            "kind-double-colon",
        ],
    )
    def test_shorthand_without_line_range(self, raw, expected):
        assert derive_symbol_hint(raw) == expected
