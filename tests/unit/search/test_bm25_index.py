"""Tests for BM25 sparse index implementation."""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from rank_bm25 import BM25Okapi

from search.bm25_index import BM25Index, TextPreprocessor
from search.bm25_postings import BM25Postings


class TestTextPreprocessor:
    """Test text preprocessing functionality."""

    def test_basic_tokenization(self):
        """Test basic tokenization."""
        preprocessor = TextPreprocessor(use_stopwords=False)

        text = "Hello world! This is a test."
        tokens = preprocessor.tokenize(text)

        assert tokens == ["hello", "world", "this", "is", "a", "test"]

    def test_stopwords_filtering(self):
        """Test stopwords filtering."""
        preprocessor = TextPreprocessor(use_stopwords=True)

        text = "This is a test of the system"
        tokens = preprocessor.tokenize(text)

        # Should remove common stopwords
        assert "this" not in tokens
        assert "is" not in tokens
        assert "a" not in tokens
        assert "of" not in tokens
        assert "the" not in tokens
        assert "test" in tokens
        assert "system" in tokens

    def test_code_preprocessing(self):
        """Test code-specific preprocessing."""
        preprocessor = TextPreprocessor()

        code = "def getUserName(user_id): return user.name"
        processed = preprocessor.preprocess_code(code)

        # Should split camelCase and snake_case
        assert "get User Name" in processed
        assert "user id" in processed

    def test_empty_input(self):
        """Test handling of empty input."""
        preprocessor = TextPreprocessor()

        assert preprocessor.tokenize("") == []
        assert preprocessor.tokenize(None) == []
        assert preprocessor.preprocess_code("") == ""

    def test_special_characters(self):
        """Test handling of special characters."""
        preprocessor = TextPreprocessor()

        text = "test@example.com -> func() { return value; }"
        tokens = preprocessor.tokenize(text)

        # Should preserve some special chars useful for code
        assert any("example" in token for token in tokens)
        assert any("func" in token for token in tokens)

    def test_stemming_enabled(self):
        """Test that stemming normalizes word forms."""
        preprocessor = TextPreprocessor(use_stopwords=False, use_stemming=True)

        text = "indexing indexed indexes index"
        tokens = preprocessor.tokenize(text)

        # All forms should be stemmed to same root
        assert all(token == tokens[0] for token in tokens), (
            f"Expected all tokens to be same stem, got: {tokens}"
        )

    def test_stemming_disabled(self):
        """Test that stemming can be disabled."""
        preprocessor = TextPreprocessor(use_stopwords=False, use_stemming=False)

        text = "indexing indexed indexes index"
        tokens = preprocessor.tokenize(text)

        # Without stemming, should keep original forms
        assert len(set(tokens)) > 1, "Without stemming, tokens should differ"
        assert "indexing" in tokens
        assert "indexed" in tokens

    def test_stemming_verb_forms(self):
        """Test stemming of verb forms (crucial for code search)."""
        preprocessor = TextPreprocessor(use_stopwords=False, use_stemming=True)

        # Test cases from actual code queries
        test_cases = [
            (
                ["searching", "searches", "search"],
                1,
            ),  # Common verb - should all stem same
            (
                ["connecting", "connected", "connects"],
                1,
            ),  # -ing forms - should all stem same
            (
                ["indexing", "indexed", "indexes", "index"],
                1,
            ),  # All should stem to "index"
            (["managing", "managed", "manages"], 1),  # Verb forms should stem same
        ]

        for word_list, expected_unique_stems in test_cases:
            tokens = preprocessor.tokenize(" ".join(word_list))
            unique_stems = set(tokens)
            assert len(unique_stems) == expected_unique_stems, (
                f"Expected {expected_unique_stems} unique stem(s) for {word_list}, got {unique_stems}"
            )

    def test_invalid_tokenizer_rejected(self):
        """Unknown tokenizer names must fail fast at construction."""
        with pytest.raises(ValueError, match="Unknown tokenizer"):
            TextPreprocessor(tokenizer="bogus")

    def test_process_legacy_matches_manual_pipeline(self):
        """process() on the legacy variant must equal preprocess_code+tokenize."""
        preprocessor = TextPreprocessor(use_stopwords=True, use_stemming=True)

        code = "def getUserName(user_id): return user.name  # fetches the name"
        manual = preprocessor.tokenize(preprocessor.preprocess_code(code))
        assert preprocessor.process(code) == manual

    def test_whole_preserves_identifiers(self):
        """ "whole" keeps camelCase and snake_case identifiers intact."""
        preprocessor = TextPreprocessor(
            use_stopwords=False, use_stemming=False, tokenizer="whole"
        )

        tokens = preprocessor.process("def getUserName(user_id): pass")

        assert "getusername" in tokens
        assert "user_id" in tokens
        # Destructive parts must NOT appear on their own
        assert "user" not in tokens
        assert "name" not in tokens

    def test_whole_never_stems(self):
        """ "whole" ignores use_stemming — identifiers are never stemmed."""
        preprocessor = TextPreprocessor(
            use_stopwords=False, use_stemming=True, tokenizer="whole"
        )

        tokens = preprocessor.process("indexing documents")

        assert "indexing" in tokens
        assert "documents" in tokens

    def test_additive_emits_whole_and_parts(self):
        """ "additive" emits the whole identifier AND its sub-tokens."""
        preprocessor = TextPreprocessor(
            use_stopwords=False, use_stemming=False, tokenizer="additive"
        )

        tokens = preprocessor.process("def getUserName(user_id): pass")

        # Whole identifiers preserved
        assert "getusername" in tokens
        assert "user_id" in tokens
        # Sub-tokens additionally emitted
        assert "get" in tokens
        assert "user" in tokens
        assert "name" in tokens
        assert "id" in tokens

    def test_additive_acronym_splitting(self):
        """ "additive" splits uppercase acronym runs (HTMLParser → html, parser)."""
        preprocessor = TextPreprocessor(
            use_stopwords=False, use_stemming=False, tokenizer="additive"
        )

        tokens = preprocessor.process("class HTMLParser: pass")

        assert "htmlparser" in tokens
        assert "html" in tokens
        assert "parser" in tokens

    @pytest.mark.parametrize(
        ("text", "expected", "absent"),
        [
            ("HTMLParser", {"htmlparser", "html", "parser"}, set()),
            ("getUserName", {"getusername", "get", "user", "name"}, set()),
            ("get_user_name", {"get_user_name"}, {"get", "user", "name"}),
            ("TOP", {"top"}, set()),
            ("textDAT", {"textdat", "text", "dat"}, set()),
            ("get_userName", {"get_username", "get", "user", "name"}, set()),
        ],
        ids=[
            "pascal-acronym",
            "camel",
            "snake-not-split",
            "all-caps",
            "camel-suffix-acronym",
            "mixed-snake-camel",
        ],
    )
    def test_case_gated_splits_only_on_case_transition(self, text, expected, absent):
        """ "case_gated" emits sub-tokens only for identifiers with a case change."""
        preprocessor = TextPreprocessor(
            use_stopwords=False, use_stemming=False, tokenizer="case_gated"
        )

        tokens = preprocessor.process(text)

        assert expected <= set(tokens)
        assert not (absent & set(tokens))
        if text in ("get_user_name", "TOP"):
            assert tokens == [text.lower()]

    def test_code_variant_stopword_filtering(self):
        """Stopwords are filtered from whole tokens and sub-tokens alike."""
        preprocessor = TextPreprocessor(
            use_stopwords=True, use_stemming=False, tokenizer="additive"
        )

        tokens = preprocessor.process("this is the get_or_else helper")

        assert "this" not in tokens
        assert "is" not in tokens
        assert "the" not in tokens
        assert "or" not in tokens  # sub-token of get_or_else is a stopword
        assert "get_or_else" in tokens
        assert "helper" in tokens

    def test_code_variant_empty_input(self):
        """Code variants handle empty/None input like the legacy path."""
        preprocessor = TextPreprocessor(tokenizer="whole")

        assert preprocessor.process("") == []
        assert preprocessor.process(None) == []

    def test_code_stemming(self):
        """Test stemming on code-specific terms."""
        preprocessor = TextPreprocessor(use_stopwords=False, use_stemming=True)

        # Code with verb forms
        code = "def getUserName(user_id): # Get user by getting their name"
        processed = preprocessor.preprocess_code(code)
        tokens = preprocessor.tokenize(processed)

        # Should contain stems
        assert any("user" in token for token in tokens)
        assert any("name" in token for token in tokens)
        # "getting" and "get" should stem to similar form
        get_tokens = [t for t in tokens if t.startswith("get")]
        assert len(get_tokens) > 0, "Should find 'get' related tokens"


class TestTextPreprocessorRound5aEquivalence:
    """Round 5a: hoisting the tokenizer probe to __init__ and memoizing the
    stemmer must not change tokenize()'s output versus the original
    per-document try/except + unmemoized stem() behavior."""

    @staticmethod
    def _naive_tokenize(preprocessor: TextPreprocessor, text: str) -> list[str]:
        """Reference reimplementation of tokenize() before Round 5a: probes
        word_tokenize with a try/except on every call and re-stems every
        token with no cache."""
        import search.bm25_index as bm25_module

        if not text or not isinstance(text, str):
            return []

        if bm25_module.word_tokenize:
            try:
                tokens = bm25_module.word_tokenize(text.lower())
            except (LookupError, RuntimeError):
                tokens = text.lower().split()
        else:
            tokens = text.lower().split()

        tokens = [preprocessor._clean_token(t) for t in tokens if t and not t.isspace()]
        tokens = [
            t
            for t in tokens
            if t
            and (not preprocessor.use_stopwords or t not in preprocessor._stop_words)
        ]

        if preprocessor.use_stemming and preprocessor._stemmer:
            tokens = [preprocessor._stemmer.stem(t) for t in tokens]

        return tokens

    def test_matches_naive_per_call_tokenization(self):
        """tokenize() output must be byte-identical to the naive reference
        across a variety of inputs (code, prose, punctuation, empty/blank)."""
        preprocessor = TextPreprocessor(use_stopwords=True, use_stemming=True)

        documents = [
            "def calculate_sum(a, b): return a + b",
            "class UserManager: def __init__(self): pass",
            "function processData(data) { return data.map(x => x * 2); }",
            "SELECT * FROM users WHERE age > 18",
            "def find_user(user_id): return database.get(user_id)",
            "indexing indexed indexes index managed managing manages",
            "test@example.com -> func() { return value; }",
            "",
            "   ",
            "!@#$%^&*()",
            "123 456 789",
        ]

        for doc in documents:
            preprocessed = preprocessor.preprocess_code(doc)
            expected = self._naive_tokenize(preprocessor, preprocessed)
            actual = preprocessor.tokenize(preprocessed)
            assert actual == expected, f"Mismatch for {doc!r}: {actual} != {expected}"

    def test_tokenizer_probe_falls_back_and_does_not_reprobe(self):
        """When word_tokenize can't run, the fallback decision is made once
        at construction — later tokenize() calls must not retry it."""
        import search.bm25_index as bm25_module

        call_log = []

        def always_raises(text, *_args, **_kwargs):
            call_log.append(text)
            raise LookupError("punkt_tab not found")

        with patch.object(bm25_module, "word_tokenize", always_raises):
            preprocessor = TextPreprocessor(use_stopwords=False, use_stemming=False)
            assert call_log == ["probe"]
            assert preprocessor._tokenize_words is str.split

            for doc in ["hello world", "foo bar", "alpha beta gamma"]:
                preprocessor.tokenize(doc)

            assert call_log == ["probe"], (
                "word_tokenize must not be retried per document once the "
                "fallback has been resolved at init"
            )

    def test_stem_cache_is_bounded(self):
        """The stemmer memo must evict the least-recently-used entry once
        past its cap, not grow unbounded."""
        preprocessor = TextPreprocessor(use_stopwords=False, use_stemming=True)
        preprocessor._STEM_CACHE_MAX_SIZE = 3

        for token in ["alpha", "beta", "gamma", "delta"]:
            preprocessor._stem_token(token)

        assert len(preprocessor._stem_cache) <= 3
        assert "alpha" not in preprocessor._stem_cache
        assert "delta" in preprocessor._stem_cache

    def test_stem_cache_lru_touch_order(self):
        """Re-accessing a cached token must count as a use, protecting it
        from eviction ahead of entries that haven't been touched since."""
        preprocessor = TextPreprocessor(use_stopwords=False, use_stemming=True)
        preprocessor._STEM_CACHE_MAX_SIZE = 2

        preprocessor._stem_token("alpha")
        preprocessor._stem_token("beta")
        preprocessor._stem_token("alpha")  # touch -> now most-recently-used
        preprocessor._stem_token("gamma")  # must evict "beta", not "alpha"

        assert "alpha" in preprocessor._stem_cache
        assert "beta" not in preprocessor._stem_cache
        assert "gamma" in preprocessor._stem_cache


class TestBM25Index:
    """Test BM25 index functionality."""

    def setup_method(self):
        """Set up test fixtures."""
        self.temp_dir = tempfile.mkdtemp()
        self.index = BM25Index(self.temp_dir)

        # Sample documents
        self.documents = [
            "def calculate_sum(a, b): return a + b",
            "class UserManager: def __init__(self): pass",
            "function processData(data) { return data.map(x => x * 2); }",
            "SELECT * FROM users WHERE age > 18",
            "def find_user(user_id): return database.get(user_id)",
        ]
        self.doc_ids = ["doc1", "doc2", "doc3", "doc4", "doc5"]

    def test_index_creation(self):
        """Test basic index creation."""
        assert self.index.is_empty
        assert self.index.size == 0

        # Index documents
        self.index.index_documents(self.documents, self.doc_ids)

        assert not self.index.is_empty
        assert self.index.size == len(self.documents)

    def test_search_functionality(self):
        """Test search functionality."""
        self.index.index_documents(self.documents, self.doc_ids)

        # Search for function-related content
        results = self.index.search("function", k=3)

        assert len(results) > 0
        assert all(isinstance(result, tuple) for result in results)
        assert all(len(result) == 3 for result in results)  # (id, score, metadata)

        # Search for specific terms
        results = self.index.search("user", k=5)
        user_docs = [r[0] for r in results]

        # Should find documents with "user" content
        assert any(doc_id in user_docs for doc_id in ["doc2", "doc4", "doc5"])

    def test_empty_query(self):
        """Test handling of empty queries."""
        self.index.index_documents(self.documents, self.doc_ids)

        results = self.index.search("", k=5)
        assert results == []

        results = self.index.search("   ", k=5)
        assert results == []

    def test_no_results_query(self):
        """Test queries that return no results."""
        self.index.index_documents(self.documents, self.doc_ids)

        results = self.index.search("nonexistent_term_xyz123", k=5)

        # BM25Index.search has no true "no match" case for a non-empty index: an
        # out-of-vocabulary query still falls back to the top-k documents by score,
        # all scoring exactly 0.0. Assert that behavior directly rather than
        # skipping the check whenever `results` happens to be empty.
        assert len(results) == min(5, self.index.size), (
            f"Expected top-{min(5, self.index.size)} fallback results for an "
            f"out-of-vocabulary query; got {len(results)}"
        )
        assert all(score == 0.0 for _, score, _ in results), (
            "Out-of-vocabulary query should score every document 0.0"
        )

    def test_document_removal(self):
        """Test document removal."""
        self.index.index_documents(self.documents, self.doc_ids)
        original_size = self.index.size

        # Remove some documents
        removed = self.index.remove_documents(["doc1", "doc3"])

        assert removed == 2
        assert self.index.size == original_size - 2

        # Search should not return removed documents
        results = self.index.search("calculate", k=5)
        result_ids = [r[0] for r in results]
        assert "doc1" not in result_ids

    def test_get_document_by_id(self):
        """Test retrieving documents by ID."""
        self.index.index_documents(self.documents, self.doc_ids)

        # Test existing document
        doc = self.index.get_document_by_id("doc1")
        assert doc == self.documents[0]

        # Test non-existing document
        doc = self.index.get_document_by_id("nonexistent")
        assert doc is None

    def test_save_and_load(self):
        """Test saving and loading index."""
        # Index documents
        metadata = {
            "doc1": {"type": "function", "language": "python"},
            "doc2": {"type": "class", "language": "python"},
        }
        self.index.index_documents(self.documents, self.doc_ids, metadata)

        # Save index
        self.index.save()

        # Create new index and load
        new_index = BM25Index(self.temp_dir)
        assert new_index.is_empty

        success = new_index.load()
        assert success
        assert not new_index.is_empty
        assert new_index.size == len(self.documents)

        # Test search works after loading
        results = new_index.search("function", k=3)
        assert len(results) > 0

    def test_metadata_handling(self):
        """Test metadata storage and retrieval."""
        metadata = {
            "doc1": {"type": "function", "language": "python", "lines": 1},
            "doc2": {"type": "class", "language": "python", "lines": 2},
            "doc3": {"type": "function", "language": "javascript", "lines": 1},
        }

        self.index.index_documents(self.documents, self.doc_ids, metadata)

        # Search and check metadata
        results = self.index.search("function", k=5)

        assert results, (
            "Precondition failed: search returned no results — test is vacuous"
        )
        assert any(doc_id in metadata for doc_id, _score, _meta in results), (
            "Precondition failed: none of the returned docs carry test metadata — "
            "test no longer exercises the metadata-passthrough path"
        )

        for doc_id, _score, meta in results:
            if doc_id in metadata:
                expected = metadata[doc_id]
                # Check that all expected metadata fields are present and match
                # (BM25 index may add additional fields like 'content')
                for key, value in expected.items():
                    assert key in meta, f"Expected key '{key}' not found in metadata"
                    assert meta[key] == value, (
                        f"Metadata mismatch for '{key}': {meta[key]} != {value}"
                    )

    def test_index_statistics(self):
        """Test index statistics."""
        self.index.index_documents(self.documents, self.doc_ids)

        stats = self.index.get_stats()

        assert "total_documents" in stats
        assert stats["total_documents"] == len(self.documents)
        assert "has_index" in stats
        assert stats["has_index"] is True
        assert "vocabulary_size" in stats
        assert stats["vocabulary_size"] > 0

    def test_score_ordering(self):
        """Test that results are ordered by relevance score."""
        self.index.index_documents(self.documents, self.doc_ids)

        results = self.index.search("function def", k=5)

        assert len(results) > 1, (
            f"Precondition failed: got {len(results)} results — "
            "test no longer exercises score ordering"
        )
        scores = [score for _, score, _ in results]
        # Scores should be in descending order
        assert scores == sorted(scores, reverse=True)

    def test_minimum_score_threshold(self):
        """Test minimum score threshold filtering."""
        self.index.index_documents(self.documents, self.doc_ids)

        # Search with no threshold
        all_results = self.index.search("user", k=10, min_score=0.0)

        # Search with high threshold
        filtered_results = self.index.search("user", k=10, min_score=1.0)

        # Filtered results should be subset of all results
        assert len(filtered_results) <= len(all_results)

    def test_concurrent_operations(self):
        """Test thread safety of operations."""
        import threading
        import time

        self.index.index_documents(self.documents, self.doc_ids)

        results_list = []

        def search_worker():
            for _ in range(10):
                results = self.index.search("function", k=3)
                results_list.append(len(results))
                time.sleep(0.01)

        # Run multiple search threads
        threads = [threading.Thread(target=search_worker) for _ in range(3)]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        # All searches should return same number of results
        assert len(set(results_list)) <= 2  # Allow some variation

    def test_missing_dependencies(self):
        """Test that importing bm25_index raises ImportError when rank_bm25 is unavailable."""
        import importlib
        import sys

        # Temporarily hide rank_bm25 to simulate missing dependency
        original_rank_bm25 = sys.modules.pop("rank_bm25", None)
        # Save the *original* bm25_index module object (not just re-import a fresh
        # one afterwards) — a fresh import_module() call creates a brand-new module
        # object with its own TextPreprocessor/BM25Index classes, distinct from the
        # ones this test file (and every other test module) already imported at
        # collection time via `from search.bm25_index import ...`. Swapping in a new
        # object left those bindings stale, so patches applied through a freshly
        # re-imported `bm25_module` alias (e.g. in the tokenizer-probe test below)
        # silently missed the class actually in use.
        original_bm25_index = sys.modules.get("search.bm25_index")
        sys.modules["rank_bm25"] = None  # type: ignore[assignment]
        try:
            # Force re-import of bm25_index module (removing cached version)
            sys.modules.pop("search.bm25_index", None)
            with pytest.raises(ImportError, match="rank_bm25 package is required"):
                importlib.import_module("search.bm25_index")
        finally:
            # Restore original state
            if original_rank_bm25 is not None:
                sys.modules["rank_bm25"] = original_rank_bm25
            else:
                sys.modules.pop("rank_bm25", None)
            if original_bm25_index is not None:
                sys.modules["search.bm25_index"] = original_bm25_index
            else:
                sys.modules.pop("search.bm25_index", None)
                importlib.import_module("search.bm25_index")

    def test_large_document_handling(self):
        """Test handling of large documents."""
        # Create a large document with unique terms
        large_doc = "unique_function_name " * 10000
        large_docs = [large_doc]
        large_ids = ["large_doc"]

        self.index.index_documents(large_docs, large_ids)

        # Should still work
        results = self.index.search("unique_function_name", k=1)
        assert len(results) >= 0  # Should handle without crashing
        if results:  # If we get results, verify they're correct
            assert results[0][0] == "large_doc"

    def test_special_document_content(self):
        """Test handling of documents with special content."""
        special_docs = [
            "",  # Empty document
            "   ",  # Whitespace only
            "!@#$%^&*()",  # Special characters only
            "123 456 789",  # Numbers only
            "a" * 1000,  # Repeated character
        ]
        special_ids = [f"special_{i}" for i in range(len(special_docs))]

        # Should handle without crashing
        self.index.index_documents(special_docs, special_ids)

        # Should be able to search
        results = self.index.search("123", k=5)
        # Results depend on preprocessing, but shouldn't crash
        assert isinstance(results, list)
        assert len(self.index.doc_ids) == len(special_docs)

    def test_stemming_configuration(self):
        """Test that stemming configuration is properly applied."""
        # Create index with stemming enabled, disable stopwords for clearer testing
        stemmed_index = BM25Index(self.temp_dir, use_stopwords=False, use_stemming=True)

        docs = [
            "def search_users(): pass",
            "class UserSearcher: pass",
            "# Searching for user records in database",
        ]
        ids = ["doc1", "doc2", "doc3"]
        stemmed_index.index_documents(docs, ids)

        # Query with different verb form - should match due to stemming
        # "searching" in doc3 should match "search" in query
        results = stemmed_index.search("search", k=3, min_score=0.0)
        assert len(results) > 0, "Stemming should help match different verb forms"

        # At least one document should be found (they all contain search-related terms)
        result_ids = [r[0] for r in results]
        assert len(result_ids) >= 1, (
            "Should find at least one document with 'search' terms"
        )

        # Create index without stemming for comparison
        import shutil
        import tempfile

        unstemmed_dir = tempfile.mkdtemp()
        try:
            unstemmed_index = BM25Index(
                unstemmed_dir, use_stopwords=False, use_stemming=False
            )
            unstemmed_index.index_documents(docs, ids)

            # Same query - both should work but with different matching
            unstemmed_results = unstemmed_index.search("search", k=3, min_score=0.0)
            assert isinstance(unstemmed_results, list)  # Should not crash
            assert len(unstemmed_results) > 0, (
                "Should also find results without stemming"
            )
        finally:
            shutil.rmtree(unstemmed_dir, ignore_errors=True)

    def test_version_tracking_in_metadata(self):
        """Test that index version and config are saved in metadata."""
        self.index.index_documents(self.documents, self.doc_ids)
        self.index.save()

        # Check that metadata file contains version info
        import json

        with open(self.index.metadata_path) as f:
            metadata = json.load(f)

        assert "index_version" in metadata, "Metadata should contain index_version"
        assert metadata["index_version"] == BM25Index.INDEX_VERSION
        assert "use_stemming" in metadata, "Metadata should contain use_stemming flag"
        assert "use_stopwords" in metadata, "Metadata should contain use_stopwords flag"
        assert metadata.get("tokenizer") == "legacy", (
            "Metadata should record the tokenizer variant"
        )

    def test_config_mismatch_detection(self):
        """Test detection of stemming configuration mismatches."""
        # Index with stemming enabled
        self.index = BM25Index(self.temp_dir, use_stemming=True)
        self.index.index_documents(self.documents, self.doc_ids)
        self.index.save()

        # Load with different stemming config - should warn but not fail
        new_index = BM25Index(self.temp_dir, use_stemming=False)

        # Capture log warnings

        with patch("logging.Logger.warning") as mock_warning:
            success = new_index.load()

            # Should still load successfully
            assert success, "Index should load despite config mismatch"

            # Should have logged a warning
            assert mock_warning.called, "Should warn about config mismatch"
            warning_msg = str(mock_warning.call_args)
            assert "mismatch" in warning_msg.lower(), (
                "Warning should mention configuration mismatch"
            )

    def test_tokenizer_mismatch_detection(self):
        """Loading an index built with a different tokenizer variant warns."""
        self.index = BM25Index(self.temp_dir, tokenizer="legacy")
        self.index.index_documents(self.documents, self.doc_ids)
        self.index.save()

        new_index = BM25Index(self.temp_dir, tokenizer="whole")

        with patch("logging.Logger.warning") as mock_warning:
            success = new_index.load()

            assert success, "Index should load despite tokenizer mismatch"
            assert mock_warning.called, "Should warn about tokenizer mismatch"
            all_warnings = " ".join(str(c) for c in mock_warning.call_args_list)
            assert "tokenizer mismatch" in all_warnings.lower(), (
                "Warning should mention tokenizer mismatch"
            )

    def test_whole_tokenizer_end_to_end_search(self):
        """A "whole"-tokenizer index matches exact identifiers."""
        whole_index = BM25Index(
            self.temp_dir, use_stopwords=False, use_stemming=False, tokenizer="whole"
        )
        # Three docs so a df=1 term has positive IDF (with N=2, df=1 the
        # BM25 IDF is ln((2-1+0.5)/(1+0.5)) = 0 and every score ties at 0).
        docs = [
            "def get_user_name(user_id): return name",
            "class PaymentProcessor: pass",
            "def send_email(recipient): pass",
        ]
        ids = ["doc1", "doc2", "doc3"]
        whole_index.index_documents(docs, ids)

        results = whole_index.search("get_user_name", k=2)
        assert results, "Whole-identifier query should match"
        assert results[0][0] == "doc1"

    def teardown_method(self):
        """Clean up test fixtures."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)


class TestBM25IndexClear:
    """clear() resets the index to a fresh, empty state in place (ADR-0025)."""

    def setup_method(self):
        """Set up test fixtures."""
        self.temp_dir = tempfile.mkdtemp()

    def teardown_method(self):
        """Clean up test fixtures."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_clear_resets_corpus_fields(self):
        """clear() empties the corpus and drops the fitted BM25Okapi model."""
        index = BM25Index(self.temp_dir)
        index.index_documents(["def foo(): pass", "class Bar: pass"], ["doc1", "doc2"])
        assert not index.is_empty

        index.clear()

        assert index.is_empty
        assert index.size == 0
        assert index._bm25 is None
        assert index._documents == []
        assert index._doc_ids == []
        assert index._tokenized_docs == []
        assert index._metadata == {}

    def test_clear_preserves_config_fields(self):
        """clear() must not touch configuration -- callers that used to
        construct a fresh BM25Index(**same_config) relied on getting the
        same k1/b/tokenizer/paths back.
        """
        index = BM25Index(
            self.temp_dir,
            use_stopwords=False,
            use_stemming=True,
            tokenizer="whole",
            k1=1.2,
            b=0.8,
        )
        index.index_documents(["def foo(): pass"], ["doc1"])

        index.clear()

        assert index.storage_dir == Path(self.temp_dir)
        assert index.use_stopwords is False
        assert index.use_stemming is True
        assert index.tokenizer == "whole"
        assert index.k1 == 1.2
        assert index.b == 0.8

    def test_clear_recreates_storage_directory(self):
        """clear() recreates storage_dir on disk, taking over the
        shutil.rmtree the old IndexSynchronizer.clear_index used to do at
        its call site.
        """
        index = BM25Index(self.temp_dir)
        index.index_documents(["def foo(): pass"], ["doc1"])
        index.save()
        assert index.storage_dir.exists()

        index.clear()

        assert index.storage_dir.exists()
        assert list(index.storage_dir.iterdir()) == []

    def test_clear_field_completeness_against_fresh_instance(self):
        """Highest-value regression test in the ADR-0025 plan: a future field
        added to __init__ but forgotten in clear() must fail this test
        immediately, instead of silently reintroducing the stale-state class
        of bug ADR-0025 closed.

        Compares the *set* of instance fields (not raw equality), because
        `preprocessor` is a fresh TextPreprocessor object each construction
        and has no __eq__ -- two functionally-identical instances are never
        `==` to each other. The property under test is "no field was left
        out of clear()", not "the objects are interchangeable".
        """
        fresh = BM25Index(self.temp_dir)
        cleared = BM25Index(self.temp_dir)
        cleared.index_documents(["def foo(): pass"], ["doc1"])

        cleared.clear()

        assert vars(fresh).keys() == vars(cleared).keys()

        # Every field except the two non-comparable derived objects
        # (preprocessor, _logger) must be genuinely equal, not just present.
        skip = {"preprocessor", "_logger"}
        for field in vars(fresh):
            if field in skip:
                continue
            assert vars(fresh)[field] == vars(cleared)[field], (
                f"clear() left field {field!r} in a different state than a "
                f"fresh instance would have"
            )


class TestBM25ScoringParams:
    """Okapi k1/b scoring parameters: construction, persistence, load-override."""

    def setup_method(self):
        import tempfile

        self.temp_dir = tempfile.mkdtemp()
        self.documents = [
            "def authenticate_user(username, password): pass",
            "class DatabaseConnection: pass",
            "def send_notification(recipient, message): pass",
        ]
        self.doc_ids = ["doc1", "doc2", "doc3"]

    def teardown_method(self):
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_defaults_match_rank_bm25(self):
        """Default k1/b equal the rank_bm25 library defaults (behavior-neutral)."""
        index = BM25Index(self.temp_dir)
        assert index.k1 == 1.5
        assert index.b == 0.75
        index.index_documents(self.documents, self.doc_ids)
        assert index._bm25.k1 == 1.5
        assert index._bm25.b == 0.75

    def test_custom_params_reach_bm25okapi(self):
        """Custom k1/b propagate to the underlying BM25Okapi object."""
        index = BM25Index(self.temp_dir, k1=2.0, b=0.4)
        index.index_documents(self.documents, self.doc_ids)
        assert index._bm25.k1 == 2.0
        assert index._bm25.b == 0.4

    def test_params_persisted_in_metadata(self):
        """save() records k1/b in bm25_metadata.json."""
        import json

        index = BM25Index(self.temp_dir, k1=1.2, b=1.0)
        index.index_documents(self.documents, self.doc_ids)
        index.save()

        with open(index.metadata_path, encoding="utf-8") as f:
            metadata = json.load(f)
        assert metadata["k1"] == 1.2
        assert metadata["b"] == 1.0

    def test_load_applies_configured_params(self):
        """Configured k1/b override the pickled values on load (no re-index)."""
        index = BM25Index(self.temp_dir)  # defaults 1.5/0.75
        index.index_documents(self.documents, self.doc_ids)
        index.save()

        reloaded = BM25Index(self.temp_dir, k1=1.2, b=1.0)
        assert reloaded.load()
        assert reloaded._bm25.k1 == 1.2
        assert reloaded._bm25.b == 1.0

    def test_load_old_metadata_without_params(self):
        """Pre-k1/b metadata (no keys) loads fine and applies configured values."""
        import json

        index = BM25Index(self.temp_dir)
        index.index_documents(self.documents, self.doc_ids)
        index.save()

        with open(index.metadata_path, encoding="utf-8") as f:
            metadata = json.load(f)
        del metadata["k1"]
        del metadata["b"]
        with open(index.metadata_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f)

        reloaded = BM25Index(self.temp_dir, k1=2.0, b=0.4)
        assert reloaded.load()
        assert reloaded._bm25.k1 == 2.0
        assert reloaded._bm25.b == 0.4

    def test_b_changes_length_normalization(self):
        """b=0 vs b=1 produce different scores for docs of different lengths."""
        # The query term must appear in a strict subset of the corpus:
        # with df == N the Okapi IDF goes negative and every score falls
        # below the min_score cut, leaving both result sets empty.
        short_long_docs = [
            "def search_index(): pass",
            "def search_index_with_filters(query, filters, limits): "
            + "return filtered_results " * 20,
            "def unrelated_helper(value): return value",
        ]
        ids = ["short", "long", "other"]

        import tempfile

        dir_b0 = tempfile.mkdtemp()
        dir_b1 = tempfile.mkdtemp()
        try:
            idx_b0 = BM25Index(dir_b0, use_stopwords=False, b=0.0)
            idx_b0.index_documents(short_long_docs, ids)
            idx_b1 = BM25Index(dir_b1, use_stopwords=False, b=1.0)
            idx_b1.index_documents(short_long_docs, ids)

            scores_b0 = {r[0]: r[1] for r in idx_b0.search("search", k=3)}
            scores_b1 = {r[0]: r[1] for r in idx_b1.search("search", k=3)}
            assert scores_b0 and scores_b1, "expected non-empty BM25 results"
            assert scores_b0 != scores_b1, "b should change length-normalized scoring"
        finally:
            import shutil

            shutil.rmtree(dir_b0, ignore_errors=True)
            shutil.rmtree(dir_b1, ignore_errors=True)


class TestBM25FileRemovalAndConsistency:
    """Tests for BM25Index.remove_files and BM25Index.validate_index_consistency."""

    @pytest.fixture(autouse=True)
    def _setup_bm25(self, tmp_path: Path):
        self.temp_dir = tmp_path
        self.index = BM25Index(self.temp_dir)

    def test_remove_files_empty_and_no_match(self):
        """remove_files returns 0 when no docs, empty targets, or unmatched files."""
        # Non-empty index, empty targets
        assert self.index.remove_files(set()) == 0
        # Non-empty index, non-matching targets
        assert self.index.remove_files({"nonexistent_file.py"}) == 0
        # Empty index
        empty_index = BM25Index(self.temp_dir / "empty")
        assert empty_index.remove_files({"file1.py"}) == 0

    def test_remove_files_multi_and_rebuild(self):
        """remove_files removes matching chunks and rebuilds the BM25 model."""
        docs = [
            "def apple_fn(): return 'apple'",
            "def banana_fn(): return 'banana'",
            "def carrot_fn(): return 'carrot'",
            "def date_fn(): return 'date'",
            "def elderberry_fn(): return 'elderberry'",
        ]
        ids = [
            "src/a.py:1-5:function:apple_fn",
            "src/a.py:6-10:function:banana_fn",
            "src/b.py:1-5:function:carrot_fn",
            "src/c.py:1-5:function:date_fn",
            "src/d.py:1-5:function:elderberry_fn",
        ]
        self.index.index_documents(docs, ids)
        assert len(self.index.doc_ids) == 5

        # Remove src/a.py (2 chunks)
        removed = self.index.remove_files({"src/a.py"})
        assert removed == 2
        assert len(self.index.doc_ids) == 3
        assert "src/a.py:1-5:function:apple_fn" not in self.index.doc_ids
        assert "src/a.py:6-10:function:banana_fn" not in self.index.doc_ids
        # N=3 surviving docs ensures positive Okapi IDF for single-doc terms
        carrot_results = self.index.search("carrot", k=1)
        assert len(carrot_results) >= 1
        assert "carrot_fn" in carrot_results[0][0]
        assert carrot_results[0][1] > 0.0

        # Remove all remaining files in one batch
        removed_remaining = self.index.remove_files(
            {"src/b.py", "src/c.py", "src/d.py"}
        )
        assert removed_remaining == 3
        assert len(self.index.doc_ids) == 0
        assert self.index._bm25 is None
        assert self.index._documents == []

    def test_remove_files_cleans_metadata(self):
        """remove_files prunes metadata for removed chunks while preserving survivors."""
        docs = ["def foo(): pass", "def bar(): pass"]
        ids = ["mod_a.py:1-5:function:foo", "mod_b.py:1-5:function:bar"]
        self.index.index_documents(docs, ids)
        self.index._metadata["mod_a.py:1-5:function:foo"] = {"key": "val_a"}
        self.index._metadata["mod_b.py:1-5:function:bar"] = {"key": "val_b"}

        self.index.remove_files({"mod_a.py"})
        assert "mod_a.py:1-5:function:foo" not in self.index._metadata
        assert "mod_b.py:1-5:function:bar" in self.index._metadata

    def test_validate_index_consistency_valid(self):
        """validate_index_consistency reports valid on an aligned index."""
        docs = ["def run(): pass", "def stop(): pass"]
        ids = ["proc.py:1-5:function:run", "proc.py:6-10:function:stop"]
        self.index.index_documents(docs, ids)
        self.index._metadata[ids[0]] = {"file": "proc.py"}
        self.index._metadata[ids[1]] = {"file": "proc.py"}

        is_valid, issues = self.index.validate_index_consistency()
        assert is_valid is True
        assert issues == []

    def test_validate_index_consistency_detects_mismatches(self):
        """validate_index_consistency detects mismatched lengths, missing BM25, and missing metadata."""
        docs = ["def run(): pass"]
        ids = ["proc.py:1-5:function:run"]
        self.index.index_documents(docs, ids)
        self.index._metadata[ids[0]] = {"file": "proc.py"}

        # 1. Corrupt length mismatch
        self.index._doc_ids.append("orphan_id")
        is_valid, issues = self.index.validate_index_consistency()
        assert is_valid is False
        assert any("doc_ids length" in issue for issue in issues)

        # Revert
        self.index._doc_ids.pop()

        # 2. Corrupt BM25 model missing
        self.index._bm25 = None
        is_valid, issues = self.index.validate_index_consistency()
        assert is_valid is False
        assert any("BM25 index is None" in issue for issue in issues)

        # 3. Missing metadata
        self.index._bm25 = object()  # dummy to unblock check 2
        self.index._metadata.clear()
        is_valid, issues = self.index.validate_index_consistency()
        assert is_valid is False
        assert any("Missing metadata" in issue for issue in issues)


class _MissingCorpus:
    """Stands in for ``nltk.corpus.stopwords`` on a machine that never got the corpus."""

    @staticmethod
    def words(language):
        raise LookupError("Resource 'stopwords' not found.")


class TestStopwordsFlagDescribesWhatWasDone:
    """The saved ``use_stopwords`` flag must say how the documents were tokenized.

    TextPreprocessor switches stopword filtering off, with a warning, when the
    NLTK corpus cannot be loaded (a first run on a machine that is offline).
    The index used to save the *requested* setting, so an index built without
    filtering was labelled "stopwords on", and the mismatch warning at load time
    could never fire for it.
    """

    DOCS = ["the cat is on the mat", "a dog is in the yard"]
    IDS = ["doc-a", "doc-b"]

    @staticmethod
    def _saved_flag(index_dir):
        import json

        return json.loads((Path(index_dir) / "bm25_metadata.json").read_text())[
            "use_stopwords"
        ]

    def _build(self, index_dir, monkeypatch=None, *, corpus_missing):
        if corpus_missing:
            monkeypatch.setattr("search.bm25_index.stopwords", _MissingCorpus)
        index = BM25Index(str(index_dir), use_stopwords=True, use_stemming=False)
        index.index_documents(self.DOCS, self.IDS)
        index.save()
        return index

    def test_flag_is_false_when_the_corpus_was_missing_at_build_time(
        self, tmp_path, monkeypatch
    ):
        index = self._build(tmp_path, monkeypatch, corpus_missing=True)

        # Stopwords were kept, so the label must not claim they were removed.
        assert index.preprocessor.tokenize(self.DOCS[0])[:2] == ["the", "cat"]
        assert self._saved_flag(tmp_path) is False

    def test_flag_is_true_when_stopwords_were_removed(self, tmp_path):
        index = self._build(tmp_path, corpus_missing=False)

        assert index.preprocessor.tokenize(self.DOCS[0]) == ["cat", "mat"]
        assert self._saved_flag(tmp_path) is True

    def test_loading_warns_when_the_index_was_built_without_stopword_filtering(
        self, tmp_path, monkeypatch, caplog
    ):
        self._build(tmp_path, monkeypatch, corpus_missing=True)
        monkeypatch.undo()  # the corpus is available again
        fresh = BM25Index(str(tmp_path), use_stopwords=True, use_stemming=False)

        with caplog.at_level("WARNING", logger="search.bm25_index"):
            assert fresh.load()

        assert "Stopwords config mismatch" in caplog.text

    def test_loading_warns_when_the_corpus_is_missing_for_an_index_built_with_it(
        self, tmp_path, monkeypatch, caplog
    ):
        self._build(tmp_path, corpus_missing=False)
        monkeypatch.setattr("search.bm25_index.stopwords", _MissingCorpus)
        fresh = BM25Index(str(tmp_path), use_stopwords=True, use_stemming=False)

        with caplog.at_level("WARNING", logger="search.bm25_index"):
            assert fresh.load()

        assert "Stopwords config mismatch" in caplog.text

    def test_loading_does_not_warn_when_both_sides_filter_stopwords(
        self, tmp_path, caplog
    ):
        self._build(tmp_path, corpus_missing=False)
        fresh = BM25Index(str(tmp_path), use_stopwords=True, use_stemming=False)

        with caplog.at_level("WARNING", logger="search.bm25_index"):
            assert fresh.load()

        assert "Stopwords config mismatch" not in caplog.text


class _BrokenStemmer:
    """Stands in for ``SnowballStemmer`` when the stemmer cannot start."""

    def __init__(self, language):
        raise LookupError("stemmer data missing")


class TestStemmingFlagDescribesWhatWasDone:
    """Same rule as the stopwords flag: the saved ``use_stemming`` says what happened."""

    @staticmethod
    def _saved_flag(index_dir):
        import json

        return json.loads((Path(index_dir) / "bm25_metadata.json").read_text())[
            "use_stemming"
        ]

    def test_flag_is_false_when_the_stemmer_could_not_start(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("search.bm25_index.SnowballStemmer", _BrokenStemmer)
        index = BM25Index(str(tmp_path), use_stopwords=False, use_stemming=True)
        index.index_documents(["indexing managed projects"], ["doc-a"])
        index.save()

        assert index.preprocessor.tokenize("indexing managed") == [
            "indexing",
            "managed",
        ]  # not stemmed
        assert self._saved_flag(tmp_path) is False

    def test_loading_warns_when_the_index_was_built_without_stemming(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setattr("search.bm25_index.SnowballStemmer", _BrokenStemmer)
        broken = BM25Index(str(tmp_path), use_stopwords=False, use_stemming=True)
        broken.index_documents(["indexing managed projects"], ["doc-a"])
        broken.save()
        monkeypatch.undo()  # the stemmer works again
        fresh = BM25Index(str(tmp_path), use_stopwords=False, use_stemming=True)

        with caplog.at_level("WARNING", logger="search.bm25_index"):
            assert fresh.load()

        assert "configuration mismatch" in caplog.text

    def test_loading_warns_when_the_stemmer_is_missing_for_an_index_built_with_it(
        self, tmp_path, monkeypatch, caplog
    ):
        built = BM25Index(str(tmp_path), use_stopwords=False, use_stemming=True)
        built.index_documents(["indexing managed projects"], ["doc-a"])
        built.save()
        monkeypatch.setattr("search.bm25_index.SnowballStemmer", _BrokenStemmer)
        fresh = BM25Index(str(tmp_path), use_stopwords=False, use_stemming=True)

        with caplog.at_level("WARNING", logger="search.bm25_index"):
            assert fresh.load()

        assert "configuration mismatch" in caplog.text


_WORDS = ["alpha", "beta", "gamma", "delta", "common", "rare"]
# The first document is never empty: BM25Okapi needs at least one token.
_DOCS = st.builds(
    lambda word, docs: [[word], *docs],
    st.sampled_from(_WORDS),
    st.lists(st.lists(st.sampled_from(_WORDS), max_size=8), max_size=10),
)


class TestBM25Postings:
    """BM25Postings must return BM25Okapi.get_scores bit for bit, NaN aside."""

    @given(
        corpus=_DOCS,
        query=st.lists(st.sampled_from([*_WORDS, "unknown"]), max_size=10),
        k1=st.floats(min_value=0.1, max_value=3.0),
        b=st.floats(min_value=0.0, max_value=1.0),
    )
    @example(corpus=[["alpha"], []], query=["alpha"], k1=1.5, b=1.0)
    def test_scores_are_bit_identical(self, corpus, query, k1, b):
        bm25 = BM25Okapi(corpus, k1=k1, b=b)
        # rank_bm25 computes 0/0 (NaN) for an empty document at b=1. That
        # document holds no query word, so the postings score it 0.
        with np.errstate(invalid="ignore"):
            expected = np.nan_to_num(bm25.get_scores(query))
        np.testing.assert_array_equal(BM25Postings(bm25).get_scores(query), expected)

    def test_reads_scoring_params_at_call_time(self):
        """load() overwrites k1/b on an existing object; the postings follow."""
        bm25 = BM25Okapi([["alpha", "beta"], ["alpha"], ["gamma"] * 9, ["delta"]])
        postings = BM25Postings(bm25)
        bm25.k1, bm25.b = 0.4, 0.1
        np.testing.assert_array_equal(
            postings.get_scores(["alpha"]), bm25.get_scores(["alpha"])
        )


class TestBM25PostingsCache:
    """The postings cache follows the BM25Okapi object it was built from."""

    DOCS = [
        "def authenticate_user(username, password): pass",
        "class DatabaseConnection: pass",
        "def send_notification(recipient, message): pass",
        "def close_connection(handle): pass",
    ]
    IDS = ["a.py:1", "b.py:1", "c.py:1", "d.py:1"]

    def _built(self, tmp_path):
        index = BM25Index(str(tmp_path), tokenizer="whole")
        index.index_documents(self.DOCS, self.IDS)
        return index

    def test_built_at_first_search_only(self, tmp_path):
        self._built(tmp_path).save()
        loaded = BM25Index(str(tmp_path), tokenizer="whole")
        assert loaded.load()
        assert loaded._postings is None
        assert loaded.search("password", k=1)[0][0] == "a.py:1"
        assert loaded._postings is not None
        assert loaded._postings.source is loaded._bm25

    def test_rebuilt_after_add(self, tmp_path):
        index = self._built(tmp_path)
        index.search("password", k=1)
        index.index_documents(["def rotate_secret(): pass"], ["e.py:1"])
        assert index.search("rotate_secret", k=1)[0][0] == "e.py:1"

    @pytest.mark.parametrize("remove", ["documents", "files"], ids=str)
    def test_rebuilt_after_removal(self, tmp_path, remove):
        index = self._built(tmp_path)
        index.search("password", k=1)
        if remove == "documents":
            index.remove_documents(["a.py:1"])
        else:
            index.remove_files({"a.py"})
        found = [doc_id for doc_id, _, _ in index.search("password pass", k=4)]
        assert "a.py:1" not in found
        assert index._postings.source is index._bm25

    def test_clear_leaves_no_results(self, tmp_path):
        index = self._built(tmp_path)
        index.search("password", k=1)
        index.clear()
        assert index.search("password", k=1) == []

    @pytest.mark.parametrize("change", ["add", "documents", "files", "clear"], ids=str)
    def test_released_when_the_corpus_changes(self, tmp_path, change):
        """Stale postings would keep the whole old corpus in memory."""
        index = self._built(tmp_path)
        index.search("password", k=1)
        if change == "add":
            index.index_documents(["def rotate_secret(): pass"], ["e.py:1"])
        elif change == "documents":
            index.remove_documents(["a.py:1"])
        elif change == "files":
            index.remove_files({"a.py"})
        else:
            index.clear()
        assert index._postings is None


class TestBM25UnstoredMetadata:
    """calls/relationships stay in the dense store, not in BM25 metadata."""

    META = {
        "relative_path": "a.py",
        "chunk_type": "function",
        "bm25_text": "def f(): g()",
        "calls": [{"callee_name": "g", "line_number": 1}],
        "relationships": [{"target_name": "g"}],
    }
    KEPT = {"relative_path", "chunk_type", "bm25_text"}

    def test_not_stored_and_caller_dict_untouched(self, tmp_path):
        meta = dict(self.META)
        index = BM25Index(str(tmp_path))
        index.index_documents(["def f(): g()"], ["a.py:1"], {"a.py:1": meta})
        assert set(index._metadata["a.py:1"]) == self.KEPT
        assert meta == self.META

    def test_dropped_from_an_old_format_file(self, tmp_path):
        index = BM25Index(str(tmp_path))
        index.index_documents(["def f(): g()"], ["a.py:1"], {"a.py:1": self.META})
        index.save()
        stored = json.loads(index.metadata_path.read_text(encoding="utf-8"))
        stored["doc_metadata"]["a.py:1"] = self.META
        index.metadata_path.write_text(json.dumps(stored), encoding="utf-8")

        loaded = BM25Index(str(tmp_path))
        assert loaded.load()
        assert set(loaded._metadata["a.py:1"]) == self.KEPT
        loaded.save()
        saved = json.loads(loaded.metadata_path.read_text(encoding="utf-8"))
        assert saved["doc_metadata"]["a.py:1"] == {
            key: self.META[key] for key in self.KEPT
        }
