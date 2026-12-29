"""Tests for ModelLoader."""

import contextlib
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from embeddings.model_cache import ModelCacheManager
from embeddings.model_loader import ModelLoader, guard_stream_capture_query


class TestModelLoader:
    """Test suite for ModelLoader class."""

    @pytest.fixture
    def temp_cache_dir(self):
        """Create a temporary cache directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture
    def model_config_basic(self):
        """Basic model config."""
        return {
            "model_type": "bert",
            "architectures": ["BertModel"],
            "dimension": 768,
        }

    @pytest.fixture
    def cache_manager(self, temp_cache_dir, model_config_basic):
        """Create a mock cache manager for testing."""
        return ModelCacheManager(
            model_name="BAAI/bge-m3",
            cache_dir=str(temp_cache_dir),
            model_config_getter=lambda: model_config_basic,
        )

    @pytest.fixture
    def model_loader(self, temp_cache_dir, cache_manager, model_config_basic):
        """Create a basic model loader for testing."""
        loader = ModelLoader(
            model_name="BAAI/bge-m3",
            cache_dir=str(temp_cache_dir),
            device="auto",
            cache_manager=cache_manager,
            model_config_getter=lambda: model_config_basic,
        )
        return loader

    def test_initialization(self, temp_cache_dir, cache_manager, model_config_basic):
        """Test model loader initialization."""
        loader = ModelLoader(
            model_name="BAAI/bge-m3",
            cache_dir=str(temp_cache_dir),
            device="cuda",
            cache_manager=cache_manager,
            model_config_getter=lambda: model_config_basic,
        )
        assert loader.model_name == "BAAI/bge-m3"
        assert loader.cache_dir == str(temp_cache_dir)
        assert loader.device == "cuda"
        assert loader._cache_manager == cache_manager

    @patch("embeddings.model_loader.torch")
    def test_log_gpu_memory_no_cuda(self, mock_torch, model_loader, caplog):
        """Test GPU memory logging when CUDA not available."""
        caplog.set_level("INFO", logger="embeddings.model_loader")
        mock_torch.cuda.is_available.return_value = False
        model_loader.log_gpu_memory("TEST_STAGE")
        assert not any("TEST_STAGE" in record.message for record in caplog.records)

    @patch("embeddings.model_loader.torch")
    def test_log_gpu_memory_with_cuda(self, mock_torch, model_loader, caplog):
        """Test GPU memory logging with CUDA available."""
        # Set caplog to capture INFO level
        caplog.set_level("INFO", logger="embeddings.model_loader")

        mock_torch.cuda.is_available.return_value = True
        mock_torch.cuda.device_count.return_value = 1
        mock_torch.cuda.memory_allocated.return_value = 1024**3  # 1 GB
        mock_torch.cuda.memory_reserved.return_value = 2 * 1024**3  # 2 GB

        # Mock device properties
        mock_props = Mock()
        mock_props.total_memory = 8 * 1024**3  # 8 GB
        mock_torch.cuda.get_device_properties.return_value = mock_props

        model_loader.log_gpu_memory("TEST_STAGE")

        # Check that logging occurred
        assert "TEST_STAGE" in caplog.text
        assert "Allocated=1.00GB" in caplog.text

    @patch("embeddings.model_loader.torch", None)
    def test_get_torch_dtype_no_torch(self, model_loader):
        """Test dtype selection when torch not available."""
        dtype = model_loader.get_torch_dtype()
        assert dtype is None

    @patch("embeddings.model_loader.torch")
    @patch("embeddings.model_loader.get_search_config")
    def test_get_torch_dtype_cpu(self, mock_config_func, mock_torch, model_loader):
        """Test dtype selection for CPU."""
        mock_torch.cuda.is_available.return_value = False
        dtype = model_loader.get_torch_dtype()
        assert dtype is None

    @patch("embeddings.model_loader.torch")
    @patch("embeddings.model_loader.get_search_config")
    def test_get_torch_dtype_fp16_disabled(
        self, mock_config_func, mock_torch, model_loader
    ):
        """Test dtype selection when fp16 disabled."""
        mock_torch.cuda.is_available.return_value = True

        # Mock config with fp16 disabled
        mock_config = Mock()
        mock_config.performance.enable_fp16 = False
        mock_config_func.return_value = mock_config

        dtype = model_loader.get_torch_dtype()
        assert dtype is None

    @patch("embeddings.model_loader.torch")
    @patch("embeddings.model_loader.get_search_config")
    def test_get_torch_dtype_fp16_enabled(
        self, mock_config_func, mock_torch, model_loader
    ):
        """Test dtype selection when fp16 enabled."""
        mock_torch.cuda.is_available.return_value = True
        mock_torch.float16 = "mock_fp16"
        mock_torch.cuda.is_bf16_supported.return_value = False

        # Mock config with fp16 enabled, bf16 not preferred
        mock_config = Mock()
        mock_config.performance.enable_fp16 = True
        mock_config.performance.prefer_bf16 = False
        mock_config_func.return_value = mock_config

        dtype = model_loader.get_torch_dtype()
        assert dtype == "mock_fp16"

    @patch("embeddings.model_loader.torch")
    @patch("embeddings.model_loader.get_search_config")
    def test_get_torch_dtype_bf16_supported(
        self, mock_config_func, mock_torch, model_loader
    ):
        """Test dtype selection when bf16 supported."""
        mock_torch.cuda.is_available.return_value = True
        mock_torch.bfloat16 = "mock_bf16"
        mock_torch.cuda.is_bf16_supported.return_value = True

        # Mock config with fp16 enabled and bf16 preferred
        mock_config = Mock()
        mock_config.performance.enable_fp16 = True
        mock_config.performance.prefer_bf16 = True
        mock_config_func.return_value = mock_config

        dtype = model_loader.get_torch_dtype()
        assert dtype == "mock_bf16"

    @patch("embeddings.model_loader.torch", None)
    def test_resolve_device_no_torch(self, model_loader):
        """Test device resolution when torch not available."""
        device = model_loader.resolve_device("auto")
        assert device == "cpu"

    @patch("embeddings.model_loader.torch")
    def test_resolve_device_auto_cuda(self, mock_torch, model_loader):
        """Test device resolution auto selects CUDA."""
        mock_torch.cuda.is_available.return_value = True
        device = model_loader.resolve_device("auto")
        assert device == "cuda"

    @patch("embeddings.model_loader.torch")
    def test_resolve_device_auto_mps(self, mock_torch, model_loader):
        """Test device resolution auto selects MPS."""
        mock_torch.cuda.is_available.return_value = False
        mock_torch.backends.mps.is_available.return_value = True
        device = model_loader.resolve_device("auto")
        assert device == "mps"

    @patch("embeddings.model_loader.torch")
    def test_resolve_device_auto_cpu(self, mock_torch, model_loader):
        """Test device resolution auto selects CPU."""
        mock_torch.cuda.is_available.return_value = False
        # Mock MPS not available
        with contextlib.suppress(AttributeError):
            mock_torch.backends.mps.is_available.return_value = False
        device = model_loader.resolve_device("auto")
        assert device == "cpu"

    @patch("embeddings.model_loader.torch")
    def test_resolve_device_explicit_cuda_available(self, mock_torch, model_loader):
        """Test explicit CUDA device when available."""
        mock_torch.cuda.is_available.return_value = True
        device = model_loader.resolve_device("cuda")
        assert device == "cuda"

    @patch("embeddings.model_loader.torch")
    def test_resolve_device_explicit_cuda_unavailable(self, mock_torch, model_loader):
        """Test explicit CUDA device falls back to CPU when unavailable."""
        mock_torch.cuda.is_available.return_value = False
        device = model_loader.resolve_device("cuda")
        assert device == "cpu"

    @patch("embeddings.model_loader.torch")
    def test_resolve_device_explicit_mps_available(self, mock_torch, model_loader):
        """Test explicit MPS device when available."""
        mock_torch.backends.mps.is_available.return_value = True
        device = model_loader.resolve_device("mps")
        assert device == "mps"

    @patch("embeddings.model_loader.torch")
    def test_resolve_device_explicit_mps_unavailable(self, mock_torch, model_loader):
        """Test explicit MPS device falls back to CPU when unavailable."""
        # Mock MPS not available
        with contextlib.suppress(AttributeError):
            mock_torch.backends.mps.is_available.return_value = False
        device = model_loader.resolve_device("mps")
        assert device == "cpu"

    @patch("embeddings.model_loader.SentenceTransformer", None)
    def test_load_no_sentence_transformer(self, model_loader):
        """Test load raises ImportError when sentence-transformers not installed."""
        with pytest.raises(ImportError, match="sentence-transformers not found"):
            model_loader.load()

    @patch("embeddings.model_loader.SentenceTransformer")
    @patch("embeddings.model_loader.torch")
    def test_load_corrupted_cache_cleanup_success(
        self, mock_torch, mock_st, model_loader, temp_cache_dir, caplog
    ):
        """Test load with corrupted cache that's fixed by cleanup."""
        # Set caplog to capture INFO level
        caplog.set_level("INFO", logger="embeddings.model_loader")

        # Setup cache manager to report corrupted cache, then valid after cleanup
        model_loader._cache_manager.validate_cache = Mock(
            side_effect=[
                (False, "Incomplete downloads detected"),  # First call
                (True, "Valid after cleanup"),  # Second call after cleanup
            ]
        )
        model_loader._cache_manager.get_model_cache_path = Mock(
            return_value=temp_cache_dir / "models--BAAI--bge-m3"
        )
        model_loader._cache_manager.check_incomplete_downloads = Mock(
            return_value=(True, "Found 1 incomplete download")
        )
        model_loader._cache_manager.cleanup_incomplete_downloads = Mock(
            return_value=(1, ["blob123.incomplete"])
        )
        model_loader._cache_manager.find_local_model_dir = Mock(
            return_value=temp_cache_dir
            / "models--BAAI--bge-m3"
            / "snapshots"
            / "abc123"
        )
        model_loader._cache_manager.ensure_split_cache_symlink = Mock(return_value=True)

        # Create cache directory
        (temp_cache_dir / "models--BAAI--bge-m3").mkdir(parents=True, exist_ok=True)

        # Mock torch - disable CUDA and MPS for consistent device resolution
        mock_torch.cuda.is_available.return_value = False
        # Mock MPS not available
        with contextlib.suppress(AttributeError):
            mock_torch.backends.mps.is_available.return_value = False

        # Mock SentenceTransformer
        mock_model = Mock()
        mock_model.device = "cpu"
        mock_st.return_value = mock_model

        model, device = model_loader.load()

        assert model == mock_model
        assert device == "cpu"
        assert "[CLEANUP SUCCESS]" in caplog.text
        assert "[RECOVERY SUCCESS]" in caplog.text

    @patch("huggingface_hub.model_info")
    @patch("embeddings.model_loader.SentenceTransformer")
    @patch("embeddings.model_loader.torch")
    @patch("embeddings.model_loader.shutil")
    def test_load_corrupted_cache_delete_and_redownload(
        self,
        mock_shutil,
        mock_torch,
        mock_st,
        mock_model_info,
        model_loader,
        temp_cache_dir,
        caplog,
    ):
        """Test load with corrupted cache that requires deletion and redownload."""
        # cache_valid stays False after the (mocked) delete-and-redownload
        # recovery, so load() falls through to the HuggingFace-existence
        # check (Step 2). Stub huggingface_hub.model_info at its real
        # definition site -- model_loader.py imports it with a function-local
        # `from huggingface_hub import model_info`, which resolves this
        # attribute at call time -- so the test never reaches the real
        # network (see tests/conftest.py::_block_real_network).
        mock_model_info.return_value = Mock(
            modelId="BAAI/bge-m3", library_name="sentence-transformers"
        )

        # Setup cache manager to report corrupted cache
        cache_path = temp_cache_dir / "models--BAAI--bge-m3"
        model_loader._cache_manager.validate_cache = Mock(
            return_value=(False, "Missing config.json")
        )
        model_loader._cache_manager.get_model_cache_path = Mock(return_value=cache_path)
        model_loader._cache_manager.check_incomplete_downloads = Mock(
            return_value=(False, "No incomplete downloads")
        )
        model_loader._cache_manager.ensure_split_cache_symlink = Mock(return_value=True)

        # Create cache directory
        cache_path.mkdir(parents=True, exist_ok=True)

        # Mock torch - disable CUDA and MPS for consistent device resolution
        mock_torch.cuda.is_available.return_value = False
        # Mock MPS not available
        with contextlib.suppress(AttributeError):
            mock_torch.backends.mps.is_available.return_value = False

        # Mock SentenceTransformer
        mock_model = Mock()
        mock_model.device = "cpu"
        mock_st.return_value = mock_model

        model, device = model_loader.load()

        assert model == mock_model
        assert device == "cpu"
        # Verify cache was deleted
        mock_shutil.rmtree.assert_called_once_with(cache_path)
        assert "[CACHE CORRUPTED]" in caplog.text
        assert "[AUTO-RECOVERY]" in caplog.text

    @patch("embeddings.model_loader.SentenceTransformer")
    @patch("embeddings.model_loader.torch")
    def test_load_valid_cache(
        self, mock_torch, mock_st, model_loader, temp_cache_dir, caplog
    ):
        """Test load with valid cache."""
        # Set caplog to capture INFO level
        caplog.set_level("INFO", logger="embeddings.model_loader")

        # Setup cache manager to report valid cache
        snapshot_path = temp_cache_dir / "models--BAAI--bge-m3" / "snapshots" / "abc123"
        model_loader._cache_manager.validate_cache = Mock(
            return_value=(True, "Valid cache")
        )
        model_loader._cache_manager.find_local_model_dir = Mock(
            return_value=snapshot_path
        )
        model_loader._cache_manager.ensure_split_cache_symlink = Mock(return_value=True)

        # Mock torch - disable CUDA and MPS for consistent device resolution
        mock_torch.cuda.is_available.return_value = False
        # Mock MPS not available
        with contextlib.suppress(AttributeError):
            mock_torch.backends.mps.is_available.return_value = False

        # Mock SentenceTransformer
        mock_model = Mock()
        mock_model.device = "cpu"
        mock_st.return_value = mock_model

        model, device = model_loader.load()

        assert model == mock_model
        assert device == "cpu"
        # After #11: HF_HUB_OFFLINE env var (and its "[VALIDATED CACHE]" log) were
        # removed to prevent offline-mode leaking across model loads.  The loading
        # path now logs "Loading model from validated cache:" instead.
        assert "validated cache" in caplog.text.lower()

    @patch("embeddings.model_loader.SentenceTransformer")
    @patch("embeddings.model_loader.torch")
    def test_load_with_mrl_truncate_dim(
        self, mock_torch, mock_st, model_loader, caplog
    ):
        """Test load with Matryoshka MRL truncate_dim support."""
        # Set caplog to capture INFO level
        caplog.set_level("INFO", logger="embeddings.model_loader")

        # Setup model config with truncate_dim
        model_loader._get_model_config = lambda: {
            "dimension": 2560,
            "truncate_dim": 1024,
        }

        # Setup cache manager
        model_loader._cache_manager.validate_cache = Mock(
            return_value=(True, "Valid cache")
        )
        model_loader._cache_manager.find_local_model_dir = Mock(return_value=None)
        model_loader._cache_manager.ensure_split_cache_symlink = Mock(return_value=True)

        # Mock torch - disable CUDA and MPS for consistent device resolution
        mock_torch.cuda.is_available.return_value = False
        # Mock MPS not available
        with contextlib.suppress(AttributeError):
            mock_torch.backends.mps.is_available.return_value = False

        # Mock SentenceTransformer
        mock_model = Mock()
        mock_model.device = "cpu"
        mock_st.return_value = mock_model

        model, device = model_loader.load()

        assert model == mock_model
        assert (
            "Matryoshka MRL enabled: truncating output to 1024 dimensions"
            in caplog.text
        )
        # Verify truncate_dim was passed to constructor
        mock_st.assert_called_once()
        call_kwargs = mock_st.call_args[1]
        assert call_kwargs["truncate_dim"] == 1024

    @patch("embeddings.model_loader.SentenceTransformer")
    @patch("embeddings.model_loader.torch")
    def test_load_fallback_on_cache_load_failure(
        self, mock_torch, mock_st, model_loader, temp_cache_dir, caplog
    ):
        """Test load falls back to network download when cache load fails."""
        # Set caplog to capture INFO level
        caplog.set_level("INFO", logger="embeddings.model_loader")

        # Setup cache manager to report valid cache
        snapshot_path = temp_cache_dir / "models--BAAI--bge-m3" / "snapshots" / "abc123"
        model_loader._cache_manager.validate_cache = Mock(
            return_value=(True, "Valid cache")
        )
        model_loader._cache_manager.find_local_model_dir = Mock(
            return_value=snapshot_path
        )
        model_loader._cache_manager.ensure_split_cache_symlink = Mock(return_value=True)

        # Mock torch - disable CUDA and MPS for consistent device resolution
        mock_torch.cuda.is_available.return_value = False
        # Mock MPS not available
        with contextlib.suppress(AttributeError):
            mock_torch.backends.mps.is_available.return_value = False

        # Mock SentenceTransformer to fail on first call, succeed on second
        mock_model = Mock()
        mock_model.device = "cpu"
        mock_st.side_effect = [
            RuntimeError("Cache load failed"),
            mock_model,  # Fallback succeeds
        ]

        model, device = model_loader.load()

        assert model == mock_model
        assert device == "cpu"
        assert "[CACHE LOAD FAILED]" in caplog.text
        assert "[FALLBACK SUCCESS]" in caplog.text

    @patch("huggingface_hub.model_info")
    @patch("embeddings.model_loader.SentenceTransformer")
    def test_load_raises_on_all_failures(self, mock_st, mock_model_info, model_loader):
        """Test load raises RuntimeError when all recovery attempts fail."""
        # cache_path_obj is None so the corrupted-cache branch is skipped
        # entirely, but cache_valid is still False, so load() still reaches
        # the HuggingFace-existence check (Step 2) before it ever gets to the
        # (mocked, failing) SentenceTransformer construction. Stub
        # huggingface_hub.model_info so that check never touches the real
        # network (see tests/conftest.py::_block_real_network).
        mock_model_info.return_value = Mock(
            modelId="BAAI/bge-m3", library_name="sentence-transformers"
        )

        # Setup cache manager to report invalid cache
        model_loader._cache_manager.validate_cache = Mock(
            return_value=(False, "Cache not found")
        )
        model_loader._cache_manager.get_model_cache_path = Mock(return_value=None)

        # Mock SentenceTransformer to always fail
        mock_st.side_effect = RuntimeError("Network download failed")

        with pytest.raises(RuntimeError, match="MODEL DOWNLOAD FAILED"):
            model_loader.load()

    @patch("embeddings.model_loader.time.sleep")
    @patch("huggingface_hub.model_info")
    @patch("embeddings.model_loader.SentenceTransformer")
    def test_load_retries_model_info_on_transient_error(
        self, mock_st, mock_model_info, mock_sleep, model_loader
    ):
        """A transient model_info() failure must be retried, not treated as
        "model not found" (a single HF Hub hiccup was observed failing both
        test_observability_e2e slow tests in CI -- see CHANGELOG)."""
        mock_model_info.side_effect = [
            ConnectionError("connection reset"),
            Mock(modelId="BAAI/bge-m3", library_name="sentence-transformers"),
        ]

        model_loader._cache_manager.validate_cache = Mock(
            return_value=(False, "Cache not found")
        )
        model_loader._cache_manager.get_model_cache_path = Mock(return_value=None)

        mock_model = Mock()
        mock_model.device = "cpu"
        mock_st.return_value = mock_model

        model, device = model_loader.load()

        assert model == mock_model
        assert mock_model_info.call_count == 2
        mock_sleep.assert_called_once_with(1)

    @patch("embeddings.model_loader.time.sleep")
    @patch("huggingface_hub.model_info")
    def test_load_raises_after_exhausting_retries(
        self, mock_model_info, mock_sleep, model_loader
    ):
        """When every attempt fails, load() still raises -- but only after
        retrying, not on the first hiccup -- with a message that points at
        connectivity/outage rather than claiming the model doesn't exist."""
        mock_model_info.side_effect = ConnectionError("connection reset")

        model_loader._cache_manager.validate_cache = Mock(
            return_value=(False, "Cache not found")
        )
        model_loader._cache_manager.get_model_cache_path = Mock(return_value=None)

        with pytest.raises(ValueError, match="Could not verify model"):
            model_loader.load()

        assert mock_model_info.call_count == 3
        assert mock_sleep.call_count == 2

    @patch("embeddings.model_loader.time.sleep")
    @patch("huggingface_hub.model_info")
    def test_load_does_not_retry_genuine_not_found(
        self, mock_model_info, mock_sleep, model_loader
    ):
        """A real 404 (RepositoryNotFoundError) must fail fast -- retrying a
        typo'd model name can't ever succeed."""
        from huggingface_hub.utils import RepositoryNotFoundError

        mock_model_info.side_effect = RepositoryNotFoundError(
            "no such repo", response=Mock()
        )

        model_loader._cache_manager.validate_cache = Mock(
            return_value=(False, "Cache not found")
        )
        model_loader._cache_manager.get_model_cache_path = Mock(return_value=None)

        with pytest.raises(ValueError, match="not found on HuggingFace Hub"):
            model_loader.load()

        assert mock_model_info.call_count == 1
        mock_sleep.assert_not_called()

    @patch("embeddings.model_loader.time.sleep")
    @patch("huggingface_hub.model_info")
    def test_load_does_not_retry_malformed_model_name(
        self, mock_model_info, mock_sleep, model_loader
    ):
        """A malformed repo id raises HFValidationError, which no amount of
        retrying can fix -- it must fail fast like a genuine 404."""
        from huggingface_hub.utils import HFValidationError

        mock_model_info.side_effect = HFValidationError("bad repo id")

        model_loader._cache_manager.validate_cache = Mock(
            return_value=(False, "Cache not found")
        )
        model_loader._cache_manager.get_model_cache_path = Mock(return_value=None)

        with pytest.raises(ValueError, match="not found on HuggingFace Hub"):
            model_loader.load()

        assert mock_model_info.call_count == 1
        mock_sleep.assert_not_called()

    def test_model_vram_usage_property(self, model_loader):
        """Test model_vram_usage property."""
        model_loader._model_vram_usage["test-model"] = 123.4
        assert model_loader.model_vram_usage == {"test-model": 123.4}


# ---------------------------------------------------------------------------
# guard_stream_capture_query — driverless hosts (CUDA torch, no NVIDIA driver)
# ---------------------------------------------------------------------------


class TestStreamCaptureQueryGuard:
    """torch.cuda.is_current_stream_capturing() must not run without CUDA."""

    @patch("embeddings.model_loader.SentenceTransformer")
    @patch("embeddings.model_loader.torch")
    def test_load_answers_query_without_cuda(self, mock_torch, mock_st, tmp_path):
        """A model that makes the query while loading never reaches native code."""
        mock_torch.cuda.is_available.return_value = False
        mock_torch.backends.mps.is_available.return_value = False
        native = Mock(side_effect=AssertionError("native query called"))
        mock_torch.cuda.is_current_stream_capturing = native

        cache = ModelCacheManager(
            model_name="BAAI/bge-m3",
            cache_dir=str(tmp_path),
            model_config_getter=lambda: {},
        )
        cache.validate_cache = Mock(return_value=(True, "Valid cache"))
        cache.find_local_model_dir = Mock(return_value=tmp_path)
        loader = ModelLoader(
            model_name="BAAI/bge-m3",
            cache_dir=str(tmp_path),
            device="auto",
            cache_manager=cache,
            model_config_getter=lambda: {},
        )

        answers = []

        def build_model(*args, **kwargs):
            answers.append(mock_torch.cuda.is_current_stream_capturing())
            model = Mock()
            model.device = "cpu"
            return model

        mock_st.side_effect = build_model

        loader.load()

        assert answers == [False]
        native.assert_not_called()

    def test_keeps_real_query_with_cuda(self, monkeypatch):
        """A host with a GPU keeps torch's own function."""
        torch = pytest.importorskip("torch")
        original = Mock()
        monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
        monkeypatch.setattr(torch.cuda, "is_current_stream_capturing", original)

        guard_stream_capture_query()

        assert torch.cuda.is_current_stream_capturing is original

    def test_real_query_does_not_end_the_process(self):
        """The guarded query returns False with the real torch of this host.

        In a subprocess, because the failure is a native access violation. On a
        driverless CI runner this is the real check; on a GPU host it passes
        without the guard doing anything.
        """
        pytest.importorskip("torch")
        code = (
            "import torch\n"
            "from embeddings.model_loader import guard_stream_capture_query\n"
            "guard_stream_capture_query()\n"
            "print(torch.cuda.is_current_stream_capturing())\n"
        )

        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parents[3],
            capture_output=True,
            text=True,
            timeout=120,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.split()[-1] == "False"


# ---------------------------------------------------------------------------
# _measure_activation_per_item — device-string acceptance
# ---------------------------------------------------------------------------


class TestMeasureActivationPerItem:
    """Verify _measure_activation_per_item handles cuda:N device strings correctly."""

    def _make_loader(self, tmp_path):
        cache = ModelCacheManager(
            model_name="BAAI/bge-m3",
            cache_dir=str(tmp_path),
            model_config_getter=lambda: {},
        )
        loader = ModelLoader(
            model_name="BAAI/bge-m3",
            cache_dir=str(tmp_path),
            device="auto",
            cache_manager=cache,
            model_config_getter=lambda: {},
        )
        return loader

    def test_cpu_device_returns_zero(self, tmp_path):
        loader = self._make_loader(tmp_path)
        mock_model = Mock()
        result = loader._measure_activation_per_item(mock_model, "cpu", batch_size=2)
        assert result == 0.0
        mock_model.encode.assert_not_called()

    @pytest.mark.parametrize("device", ["cuda", "cuda:0", "cuda:1"])
    def test_pytorch_path_accepts_cuda_index(self, tmp_path, device):
        """cuda, cuda:0, and cuda:1 must all pass the device gate for the PyTorch path."""
        loader = self._make_loader(tmp_path)
        mock_model = Mock()
        mock_model.encode.return_value = None

        with (
            patch("embeddings.model_loader.torch") as mock_torch,
        ):
            mock_torch.cuda.is_available.return_value = True
            mock_torch.cuda.reset_peak_memory_stats.return_value = None
            # Simulate 50 MB activation delta
            mock_torch.cuda.memory_allocated.return_value = 100_000_000
            mock_torch.cuda.max_memory_allocated.return_value = 150_000_000

            result = loader._measure_activation_per_item(
                mock_model, device, batch_size=2
            )

        assert result > 0.0, f"Expected activation measurement for device={device!r}"
        mock_model.encode.assert_called_once()


# ---------------------------------------------------------------------------
# _WARMUP_TEXT — peak-length invariant (diagnose /diagnose Item 2, 2026-09-23)
# ---------------------------------------------------------------------------


class TestWarmupTextPeakLengthInvariant:
    """``_WARMUP_TEXT`` must stay at or above the real composed-document cap.

    The 2026-09-23 diagnose loop (``tmp/diag_activation_probe.py``, plan
    ``log-1462-observed-happy-haven.md`` Item 2) confirmed the probe is
    peak-length by design (ADR-0007 #54, not a bug): probe tokens (2017) vs
    real composed-doc max tokens (1651) = 1.22x, under the 1.3x
    "probe is oversized" threshold. This locks that invariant so a future
    edit can't silently shrink the probe below the real document cap and
    under-size the activation measurement, which would risk OOM on real
    peak-length chunks.
    """

    def test_warmup_text_at_least_as_long_as_compose_max_chars(self):
        import inspect

        from embeddings.document_composer import EmbeddingDocumentComposer
        from embeddings.model_loader import _WARMUP_TEXT

        max_chars_default = (
            inspect.signature(EmbeddingDocumentComposer.compose)
            .parameters["max_chars"]
            .default
        )

        assert len(_WARMUP_TEXT) >= max_chars_default, (
            f"_WARMUP_TEXT ({len(_WARMUP_TEXT)} chars) must stay >= the real "
            f"composed-document char cap ({max_chars_default} chars) -- "
            "trimming it shorter would under-size the activation probe below "
            "real peak-length documents."
        )
