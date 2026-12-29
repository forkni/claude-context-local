"""Unit tests for NeuralReranker."""

import gc
from unittest.mock import MagicMock, patch

import pytest

from search.neural_reranker import (
    BaseReranker,
    GenerativeReranker,
    JinaRerankerV3,
    NeuralReranker,
)
from search.reranker import SearchResult


class TestNeuralReranker:
    """Tests for NeuralReranker class."""

    @pytest.fixture(autouse=True)
    def _no_gc_finalizers(self):
        """Keep other tests' leftover embedders from calling the patched empty_cache.

        CodeEmbedder.__del__ runs cleanup(), which calls torch.cuda.empty_cache().
        If the collector frees one while a test below has empty_cache patched,
        that test counts extra calls (seen 2026-12-10: 4 calls, expected 1).
        Collect now, before the patches apply, and pause the collector until
        the test ends.
        """
        gc.collect()
        gc.disable()
        yield
        gc.enable()

    def test_lazy_loading(self):
        """Model should not load until first use."""
        reranker = NeuralReranker()
        assert reranker._model is None
        assert not reranker.is_loaded()

    def test_rerank_empty_candidates(self):
        """Empty candidates should return empty list."""
        reranker = NeuralReranker()
        result = reranker.rerank("query", [])
        assert result == []

    @patch("sentence_transformers.CrossEncoder")
    def test_rerank_adds_score_metadata(self, mock_cross_encoder):
        """Reranking should add reranker_score to metadata."""
        # Setup mock
        mock_model = MagicMock()
        mock_model.predict.return_value = [0.9, 0.5, 0.7]
        mock_cross_encoder.return_value = mock_model

        reranker = NeuralReranker()
        candidates = [
            SearchResult(
                chunk_id="a", score=1.0, metadata={"content_preview": "code a"}
            ),
            SearchResult(
                chunk_id="b", score=0.8, metadata={"content_preview": "code b"}
            ),
            SearchResult(
                chunk_id="c", score=0.6, metadata={"content_preview": "code c"}
            ),
        ]

        results = reranker.rerank("find function", candidates, top_k=2)

        # top_k is unused for scoring (see rerank()'s docstring): model.predict()
        # already scores every candidate for free, so rerank() returns the full
        # ranked list and lets the caller (rerank_by_query) slice after
        # dedupe_split_blocks backfill — same contract as JinaRerankerV3.rerank().
        assert len(results) == 3
        assert results[0].chunk_id == "a"  # Highest score 0.9
        assert results[1].chunk_id == "c"  # Second highest 0.7
        assert results[2].chunk_id == "b"  # Third 0.5
        assert "reranker_score" in results[0].metadata
        assert results[0].metadata["reranker_score"] == 0.9
        assert results[1].metadata["reranker_score"] == 0.7
        assert results[2].metadata["reranker_score"] == 0.5

    def test_cleanup_releases_model(self):
        """Cleanup should release model reference."""
        reranker = NeuralReranker()
        reranker._model = MagicMock()  # Simulate loaded model
        reranker.cleanup()
        assert reranker._model is None
        assert not reranker.is_loaded()

    @patch("sentence_transformers.CrossEncoder")
    def test_rerank_uses_content_preview(self, mock_cross_encoder):
        """Reranking should use content_preview from metadata."""
        mock_model = MagicMock()
        mock_model.predict.return_value = [0.8]
        mock_cross_encoder.return_value = mock_model

        reranker = NeuralReranker()
        candidates = [
            SearchResult(
                chunk_id="test:1-10:function:foo",
                score=1.0,
                metadata={"content_preview": "def foo(): pass"},
            ),
        ]

        _ = reranker.rerank("function definition", candidates, top_k=1)

        # Verify content_preview was used
        call_args = mock_model.predict.call_args[0][0]
        assert call_args[0] == ("function definition", "def foo(): pass")

    @patch("sentence_transformers.CrossEncoder")
    def test_rerank_fallback_to_chunk_id(self, mock_cross_encoder):
        """Reranking should fallback to chunk_id if no content_preview."""
        mock_model = MagicMock()
        mock_model.predict.return_value = [0.8]
        mock_cross_encoder.return_value = mock_model

        reranker = NeuralReranker()
        candidates = [
            SearchResult(chunk_id="test:1-10:function:foo", score=1.0, metadata={}),
        ]

        _ = reranker.rerank("function", candidates, top_k=1)

        # Verify chunk_id was used as fallback
        call_args = mock_model.predict.call_args[0][0]
        assert call_args[0] == ("function", "test:1-10:function:foo")

    @patch("search.neural_reranker.torch")
    def test_get_vram_usage_no_gpu(self, mock_torch):
        """VRAM usage should return 0.0 if no GPU available."""
        mock_torch.cuda.is_available.return_value = False

        reranker = NeuralReranker()
        reranker._model = MagicMock()  # Model loaded but no GPU

        assert reranker.get_vram_usage() == 0.0

    @patch("search.neural_reranker.torch")
    def test_get_vram_usage_not_loaded(self, mock_torch):
        """VRAM usage should return 0.0 if model not loaded."""
        mock_torch.cuda.is_available.return_value = True

        reranker = NeuralReranker()
        assert reranker.get_vram_usage() == 0.0

    @patch("search.neural_reranker.torch")
    def test_device_auto_detection_cpu(self, mock_torch):
        """Device should default to CPU when no GPU available."""
        with mock_torch:
            mock_torch.cuda.is_available.return_value = False

            reranker = NeuralReranker()
            assert reranker.device == "cpu"

    @patch("search.neural_reranker.torch")
    def test_device_auto_detection_cuda(self, mock_torch):
        """Device should default to CUDA when GPU available."""
        with mock_torch:
            mock_torch.cuda.is_available.return_value = True

            reranker = NeuralReranker()
            assert reranker.device == "cuda"

    def test_device_manual_override(self):
        """Device can be manually set."""
        reranker = NeuralReranker(device="cpu")
        assert reranker.device == "cpu"

    @patch("sentence_transformers.CrossEncoder")
    def test_batch_size_parameter(self, mock_cross_encoder):
        """Batch size parameter should be passed to predict."""
        mock_model = MagicMock()
        mock_model.predict.return_value = [0.8]
        mock_cross_encoder.return_value = mock_model

        reranker = NeuralReranker(batch_size=32)
        candidates = [
            SearchResult(
                chunk_id="test", score=1.0, metadata={"content_preview": "code"}
            ),
        ]

        reranker.rerank("query", candidates, top_k=1)

        # Verify batch_size was used
        assert mock_model.predict.call_args[1]["batch_size"] == 32

    @patch("torch.cuda.is_available", return_value=True)
    @patch("torch.cuda.empty_cache")
    @patch("sentence_transformers.CrossEncoder")
    def test_rerank_releases_cuda_cache_on_success(
        self, mock_cross_encoder, mock_empty_cache, mock_is_available
    ):
        """Regression: successful rerank() must release cached allocator blocks.

        Pool-wide policy (measured evidence in JinaRerankerV3.rerank()): release
        cached-but-unused CUDA allocator blocks after every call, for every reranker
        class in the pool — not just Jina.
        """
        mock_model = MagicMock()
        mock_model.predict.return_value = [0.9]
        mock_cross_encoder.return_value = mock_model

        reranker = NeuralReranker()
        candidates = [
            SearchResult(
                chunk_id="a", score=1.0, metadata={"content_preview": "code a"}
            )
        ]
        reranker.rerank("query", candidates, top_k=1)

        mock_empty_cache.assert_called_once()

    @patch("torch.cuda.is_available", return_value=True)
    @patch("torch.cuda.empty_cache")
    @patch("sentence_transformers.CrossEncoder")
    def test_rerank_releases_cuda_cache_on_failure(
        self, mock_cross_encoder, mock_empty_cache, mock_is_available
    ):
        """Regression: a failed rerank() must still release cached blocks (finally)."""
        import pytest

        mock_model = MagicMock()
        mock_model.predict.side_effect = RuntimeError("inference failed")
        mock_cross_encoder.return_value = mock_model

        reranker = NeuralReranker()
        candidates = [
            SearchResult(
                chunk_id="a", score=1.0, metadata={"content_preview": "code a"}
            )
        ]

        with pytest.raises(RuntimeError, match="inference failed"):
            reranker.rerank("query", candidates, top_k=1)

        mock_empty_cache.assert_called_once()

    @patch("torch.cuda.is_available", return_value=True)
    @patch("torch.cuda.empty_cache")
    @patch("sentence_transformers.CrossEncoder")
    def test_rerank_batch_releases_cuda_cache_on_success(
        self, mock_cross_encoder, mock_empty_cache, mock_is_available
    ):
        """Regression: successful rerank_batch() must release cached allocator blocks."""
        mock_model = MagicMock()
        mock_model.predict.return_value = [0.9]
        mock_cross_encoder.return_value = mock_model

        reranker = NeuralReranker()
        candidates = [
            SearchResult(
                chunk_id="a", score=1.0, metadata={"content_preview": "code a"}
            )
        ]

        reranker.rerank_batch([("query", candidates)], top_k=1)

        mock_empty_cache.assert_called_once()

    @patch("torch.cuda.is_available", return_value=True)
    @patch("torch.cuda.empty_cache")
    @patch("sentence_transformers.CrossEncoder")
    def test_rerank_batch_releases_cuda_cache_on_failure(
        self, mock_cross_encoder, mock_empty_cache, mock_is_available
    ):
        """Regression: a failed rerank_batch() must still release cached blocks."""
        import pytest

        mock_model = MagicMock()
        mock_model.predict.side_effect = RuntimeError("inference failed")
        mock_cross_encoder.return_value = mock_model

        reranker = NeuralReranker()
        candidates = [
            SearchResult(
                chunk_id="a", score=1.0, metadata={"content_preview": "code a"}
            )
        ]

        with pytest.raises(RuntimeError, match="inference failed"):
            reranker.rerank_batch([("query", candidates)], top_k=1)

        mock_empty_cache.assert_called_once()


# ---------------------------------------------------------------------------
# Capture-query guard — every reranker loader calls it before it loads
# ---------------------------------------------------------------------------


class _GuardCalledError(Exception):
    """Raised by the patched guard, so that the loader stops at the call."""


@pytest.mark.parametrize(
    "load",
    [
        lambda: NeuralReranker(device="cpu").model,
        lambda: GenerativeReranker(device="cpu")._ensure_loaded(),
        lambda: JinaRerankerV3(device="cpu").model,
    ],
    ids=["cross-encoder", "generative", "jina"],
)
def test_loader_guards_stream_capture_query(load):
    with (
        # Stubbed so that a loader without the guard downloads nothing.
        patch("sentence_transformers.CrossEncoder") as cross_encoder,
        patch("transformers.AutoModelForCausalLM") as causal_lm,
        patch("transformers.AutoTokenizer") as tokenizer,
        patch("transformers.AutoConfig") as config,
        patch("transformers.AutoModel") as auto_model,
        patch("huggingface_hub.try_to_load_from_cache", return_value=None),
        patch(
            "embeddings.model_loader.guard_stream_capture_query",
            side_effect=_GuardCalledError,
        ),
        pytest.raises(_GuardCalledError),
    ):
        load()

    # The guard must run first: no model was loaded before it raised.
    loads = [cross_encoder] + [
        factory.from_pretrained
        for factory in (causal_lm, tokenizer, config, auto_model)
    ]
    assert [load_call.call_count for load_call in loads] == [0] * len(loads)


# ---------------------------------------------------------------------------
# T4 ownership gate — BaseReranker owns lifecycle, no per-class copies
# ---------------------------------------------------------------------------


class TestBaseRerankerOwnership:
    """AST-free ownership gate: lifecycle methods resolve to BaseReranker.

    If any concrete class re-defines is_loaded, get_vram_usage, or cleanup the
    assertion fails — they must inherit the single implementation from BaseReranker.
    """

    CONCRETE_CLASSES = [NeuralReranker, GenerativeReranker, JinaRerankerV3]
    LIFECYCLE_METHODS = ["is_loaded", "get_vram_usage", "cleanup"]

    def test_lifecycle_methods_owned_by_base(self):
        """All three lifecycle methods must resolve to BaseReranker, not concrete classes."""
        for cls in self.CONCRETE_CLASSES:
            for method_name in self.LIFECYCLE_METHODS:
                owner = vars(cls).get(method_name)
                assert owner is None, (
                    f"{cls.__name__}.{method_name} is defined directly on the class "
                    f"instead of being inherited from BaseReranker. "
                    f"Delete the copy from {cls.__name__}."
                )

    def test_all_concrete_classes_inherit_base(self):
        """All concrete reranker classes must be subclasses of BaseReranker."""
        for cls in self.CONCRETE_CLASSES:
            assert issubclass(cls, BaseReranker), (
                f"{cls.__name__} does not inherit from BaseReranker."
            )

    def test_is_loaded_returns_false_when_model_none(self):
        """is_loaded() returns False before model is loaded (base implementation)."""
        reranker = NeuralReranker()
        assert reranker._model is None
        assert reranker.is_loaded() is False

    def test_generative_cleanup_extra_clears_tokenizer(self):
        """GenerativeReranker._cleanup_extra deletes self._tokenizer."""
        reranker = GenerativeReranker()
        reranker._tokenizer = MagicMock()
        reranker._cleanup_extra()
        assert reranker._tokenizer is None

    def test_cleanup_log_msgs_are_distinct(self):
        """Each concrete class has a unique _CLEANUP_LOG_MSG."""
        msgs = {cls._CLEANUP_LOG_MSG for cls in self.CONCRETE_CLASSES}
        assert len(msgs) == len(self.CONCRETE_CLASSES), (
            "Duplicate _CLEANUP_LOG_MSG across concrete reranker classes."
        )
