"""Model loading and device management for embedding models.

This module handles loading SentenceTransformer models with:
- Automatic cache corruption recovery
- Device resolution (CUDA/MPS/CPU)
- Precision selection (fp16/bf16/fp32)
- VRAM usage tracking
"""

import logging
import shutil
import time
from collections.abc import Callable
from typing import Any, Optional


try:
    import torch
except ImportError:
    torch = None

try:
    from sentence_transformers import SentenceTransformer
except ImportError:
    SentenceTransformer = None

from embeddings.model_cache import ModelCacheManager
from search.config import get_search_config


# Dummy text representative of a peak-length code chunk (~2017 tokens once
# repeated x32 below, not ~512 -- see the trailing comment on that line).
# Used during warmup activation measurement to estimate per-item VRAM cost.
# Confirmed still correctly peak-length-sized, not oversized, by the 2026-09-23
# diagnose loop (tmp/diag_activation_probe.py, plan log-1462-observed-happy-haven.md
# Item 2): probe tokens (2017) vs real composed-doc max tokens (1651) = 1.22x,
# under the 1.3x "probe is oversized" threshold.
_WARMUP_TEXT = (
    "def process_data(self, input_data: list[str], max_length: int = 512) -> list[str]:\n"
    '    """Process and filter input data."""\n'
    "    results = []\n"
    "    for item in input_data:\n"
    "        if len(item) <= max_length:\n"
    "            results.append(item.strip())\n"
    "    return results\n"
) * 32  # repeat to fill ~2048 tokens — matches t_eff in
# calculate_optimal_batch_size (#54/#46).
# The probe must reflect peak-length inputs so the measured per-item activation
# cost is representative of real indexing (code chunks regularly hit 1500+ tokens).


def guard_stream_capture_query() -> None:
    """Answer torch's CUDA graph-capture query without native code on a CPU host.

    transformers calls ``torch.cuda.is_current_stream_capturing()`` in every
    forward pass. With the cu130 torch wheel on a Windows host that has no
    NVIDIA driver, that call ends the process with an access violation (torch
    2.13.0; 2.11.0+cu128 raised an error that transformers catches). No
    ``try`` can catch it. Without CUDA there is no stream to capture, so the
    answer is False. A host with CUDA keeps the real function. Call this before
    a model runs.

    Remove it when the unguarded call no longer crashes on a driverless host:
    https://github.com/pytorch/pytorch/issues/211561
    """
    if torch is None or torch.cuda.is_available():
        return
    torch.cuda.is_current_stream_capturing = lambda: False


class ModelLoader:
    """Handles loading and device management for embedding models.

    Manages model loading with automatic recovery from cache corruption,
    device resolution, and precision selection for optimal performance.

    Example:
        >>> cache_manager = ModelCacheManager(...)
        >>> loader = ModelLoader(
        ...     model_name="BAAI/bge-m3",
        ...     cache_dir="/path/to/cache",
        ...     device="auto",
        ...     cache_manager=cache_manager,
        ...     model_config_getter=lambda: {...}
        ... )
        >>> model, device = loader.load()
    """

    def __init__(
        self,
        model_name: str,
        cache_dir: str,
        device: str,
        cache_manager: ModelCacheManager,
        model_config_getter: Callable[[], dict[str, Any]],
    ) -> None:
        """Initialize model loader.

        Args:
            model_name: Name of the model (e.g., "BAAI/bge-m3")
            cache_dir: Path to cache directory
            device: Target device ("auto", "cuda", "mps", or "cpu")
            cache_manager: ModelCacheManager instance for cache operations
            model_config_getter: Callback function that returns model config dict
        """
        self.model_name = model_name
        self.cache_dir = cache_dir
        self.device = device
        self._cache_manager = cache_manager
        self._get_model_config = model_config_getter
        self._logger = logging.getLogger(__name__)
        self._model_vram_usage: dict[str, float] = {}

    def log_gpu_memory(self, stage: str) -> None:
        """Log GPU memory usage at specific loading stages.

        Args:
            stage: Description of the loading stage (e.g., "BEFORE_LOAD", "AFTER_LOAD")
        """
        if torch is None or not torch.cuda.is_available():
            return

        try:
            for gpu_id in range(torch.cuda.device_count()):
                allocated = torch.cuda.memory_allocated(gpu_id) / 1024**3  # GB
                reserved = torch.cuda.memory_reserved(gpu_id) / 1024**3  # GB
                total = torch.cuda.get_device_properties(gpu_id).total_memory / 1024**3

                self._logger.info(
                    f"[GPU_{gpu_id}] {stage}: "
                    f"Allocated={allocated:.2f}GB, "
                    f"Reserved={reserved:.2f}GB, "
                    f"Total={total:.2f}GB "
                    f"({allocated / total * 100:.1f}% used)"
                )
        except Exception as e:  # noqa: BLE001 - resilience: diagnostic logging is non-critical
            self._logger.debug(f"GPU memory logging failed: {e}")

    def _measure_activation_per_item(
        self,
        model: Any,
        device: str,
        batch_size: int = 4,
    ) -> float:
        """Measure activation VRAM per batch item using a small warmup batch.

        Runs ``batch_size`` dummy inputs through the model and records the peak
        memory delta.  This captures allocator overhead, GEMM workspace buffers,
        and implementation-specific behaviour that analytical formulas miss.

        Stores the result on ``model._activation_gb_per_item`` and also returns it.

        Args:
            model: Loaded model (SentenceTransformer).
            device: Resolved device string ("cuda" or "cpu").
            batch_size: Warmup batch size for measurement (default: 4).

        Returns:
            Measured activation memory per item in GB, or 0.0 on failure.
        """
        if not str(device).startswith("cuda"):
            return 0.0
        if torch is None or not torch.cuda.is_available():
            return 0.0

        dummy_batch = [_WARMUP_TEXT] * batch_size
        try:
            # PyTorch: track peak allocated memory across the batch
            # pyrefly: ignore [missing-attribute]
            torch.cuda.reset_peak_memory_stats()
            # pyrefly: ignore [missing-attribute]
            pre_allocated = torch.cuda.memory_allocated()
            model.encode(
                dummy_batch,
                batch_size=batch_size,
                show_progress_bar=False,
                convert_to_numpy=True,
            )
            # pyrefly: ignore [missing-attribute]
            peak = torch.cuda.max_memory_allocated()
            delta_gb = max(0.0, (peak - pre_allocated) / (1024**3))

            # Per-item cost + 1.3× safety margin for real batches with longer sequences
            per_item = delta_gb / batch_size * 1.3
            model._activation_gb_per_item = per_item
            self._logger.info(
                f"[ACTIVATION_MEASURE] {self.model_name}: "
                f"batch={batch_size}, delta={delta_gb:.3f}GB, "
                f"per_item={per_item:.3f}GB (×1.3 safety)"
            )
            return per_item

        except Exception as e:  # noqa: BLE001 - resilience: activation measurement optional, fall back to 0.0
            self._logger.debug(
                f"[ACTIVATION_MEASURE] Measurement failed for {self.model_name}: {e}"
            )
            return 0.0

    # pyrefly: ignore [missing-attribute]
    def _resolve_dtype(self, *, log: bool) -> Optional["torch.dtype"]:
        """Resolve torch dtype based on config and GPU capability.

        Args:
            log: Emit the ``[PRECISION]`` INFO lines. ``describe_numerics()``
                passes False to avoid double-logging (and logging for a model
                that, on a 100%-hit cache run, is never actually loaded).

        Returns:
            torch dtype (fp16/bf16) for GPU, or None for fp32 default.

        Precision hierarchy:
            1. bf16 (bfloat16) - Ampere+ GPUs, better accuracy than fp16
            2. fp16 (float16) - All CUDA GPUs, fastest inference
            3. None (fp32) - CPU or fp16 disabled
        """
        if torch is None or not torch.cuda.is_available():
            return None  # CPU: use fp32 default

        config = get_search_config()

        if not config.performance.enable_fp16:
            return None  # fp16 disabled: use fp32

        # Check bf16 support (requires Ampere+ architecture)
        if config.performance.prefer_bf16:
            try:
                if torch.cuda.is_bf16_supported():
                    if log:
                        self._logger.info(
                            "[PRECISION] Using bfloat16 (bf16) for model inference (Ampere+ GPU detected)"
                        )
                    return torch.bfloat16
            except Exception as e:  # noqa: BLE001 - resilience: bf16 capability check optional, fall back to fp16
                self._logger.debug(f"bf16 check failed: {e}, falling back to fp16")

        # Fallback to fp16 for all CUDA GPUs
        if log:
            self._logger.info(
                "[PRECISION] Using float16 (fp16) for model inference (30-50% faster)"
            )
        return torch.float16

    # pyrefly: ignore [missing-attribute]
    def get_torch_dtype(self) -> Optional["torch.dtype"]:
        """Get torch dtype based on config and GPU capability.

        Returns:
            torch dtype (fp16/bf16) for GPU, or None for fp32 default.
        """
        return self._resolve_dtype(log=True)

    def describe_numerics(self) -> str:
        """Stable description of what numerics this loader will produce.

        Computed without loading the model — the 100%-hit chunk-embedding-cache
        path depends on that. Uses ``self.device`` (the *requested* value,
        never written back by ``load()``), NOT the caller's resolved device,
        so the string is identical before and after a model load in the same
        process (see ``ModelLoader.device`` vs. the ``resolved_device`` local
        in ``load()``).
        """
        device = self.resolve_device(self.device)
        dtype = self._resolve_dtype(log=False)
        dtype_name = "fp32" if dtype is None else str(dtype).removeprefix("torch.")
        return f"v1|device={device}|dtype={dtype_name}|backend=pytorch"

    def resolve_device(self, requested: str | None) -> str:
        """Resolve target device string.

        Args:
            requested: Requested device ("auto", "cuda", "mps", "cpu", or None)

        Returns:
            Resolved device string ("cuda", "mps", or "cpu")

        - "auto": prefer cuda, then mps, else cpu
        - explicit values are validated and coerced to available devices
        """
        req = (requested or "auto").lower()
        # If torch is not available, default to CPU
        if torch is None:
            return "cpu"
        if req in ("auto", "none", ""):
            if torch.cuda.is_available():
                return "cuda"
            # MPS for Apple Silicon
            try:
                if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                    return "mps"
            except (AttributeError, RuntimeError):
                pass
            return "cpu"
        # Validate explicit devices
        if req.startswith("cuda"):
            return "cuda" if torch.cuda.is_available() else "cpu"
        if req == "mps":
            try:
                return (
                    "mps"
                    if hasattr(torch.backends, "mps")
                    and torch.backends.mps.is_available()
                    else "cpu"
                )
            except RuntimeError:
                return "cpu"
        # Default fallback
        return "cpu"

    def _build_constructor_kwargs(
        self, resolved_device: str, model_kwargs_dict: dict, cache_valid: bool = False
    ) -> dict:
        """Build constructor kwargs for SentenceTransformer loading.

        Args:
            resolved_device: Resolved device string ("cuda", "mps", or "cpu")
            model_kwargs_dict: Model kwargs (e.g., dtype)
            cache_valid: Whether cache has been validated; enables local_files_only

        Returns:
            Dictionary of constructor kwargs for SentenceTransformer
        """
        model_config = self._get_model_config()
        trust_remote_code = model_config.get("trust_remote_code", True)

        if trust_remote_code:
            self._logger.debug(
                "trust_remote_code=True: model may execute custom code from HuggingFace"
            )

        kwargs = {
            "cache_folder": self.cache_dir,
            "device": resolved_device,
            "trust_remote_code": trust_remote_code,
        }

        if cache_valid:
            kwargs["local_files_only"] = True
            self._logger.debug("local_files_only=True (validated cache)")

        truncate_dim = model_config.get("truncate_dim")
        if truncate_dim is not None:
            kwargs["truncate_dim"] = truncate_dim
            self._logger.info(
                f"Matryoshka MRL enabled: truncating output to {truncate_dim} dimensions"
            )

        if model_kwargs_dict:
            kwargs["model_kwargs"] = model_kwargs_dict

        return kwargs

    def load(self) -> tuple[Any, str]:
        """Load model with automatic cache corruption recovery and fallback.

        Returns:
            Tuple of (loaded_model, resolved_device)

        Raises:
            ImportError: If sentence-transformers not installed
            ValueError: If model not found on HuggingFace Hub
            RuntimeError: If model loading fails after all recovery attempts
        """
        if SentenceTransformer is None:
            raise ImportError(
                "sentence-transformers not found. Install with: "
                "pip install sentence-transformers>=5.0.0"
            )

        self._logger.info(f"Loading model: {self.model_name}")

        # Step 1: Validate cache integrity (comprehensive checks)
        cache_valid, cache_reason = self._cache_manager.validate_cache()
        cache_path_obj = self._cache_manager.get_model_cache_path()

        # Check if cache directory exists but is corrupted
        if cache_path_obj and cache_path_obj.exists() and not cache_valid:
            # Step 1a: Check if corruption is due to incomplete downloads
            has_incomplete, incomplete_msg = (
                self._cache_manager.check_incomplete_downloads()
            )

            if has_incomplete and "Incomplete downloads detected" in cache_reason:
                # Corruption is due to incomplete downloads - try cleanup first
                self._logger.warning(
                    f"[INCOMPLETE DOWNLOADS] {incomplete_msg}\n"
                    f"[AUTO-CLEANUP] Removing incomplete files and retrying..."
                )

                # Clean up incomplete downloads
                removed_count, removed_files = (
                    self._cache_manager.cleanup_incomplete_downloads()
                )

                if removed_count > 0:
                    self._logger.info(
                        f"[CLEANUP SUCCESS] Removed {removed_count} incomplete file(s)"
                    )

                    # Re-validate cache after cleanup
                    cache_valid_retry, cache_reason_retry = (
                        self._cache_manager.validate_cache()
                    )

                    if cache_valid_retry:
                        # Cache is now valid after cleanup!
                        self._logger.info(
                            "[RECOVERY SUCCESS] Cache is now valid after incomplete download cleanup"
                        )
                        cache_valid = True
                        cache_reason = "Valid after cleanup"
                    else:
                        # Still corrupted after cleanup - proceed with full cache deletion
                        self._logger.warning(
                            f"[CLEANUP INSUFFICIENT] Cache still corrupted after cleanup: {cache_reason_retry}\n"
                            f"[AUTO-RECOVERY] Deleting entire cache and re-downloading..."
                        )
                else:
                    self._logger.warning(
                        "[CLEANUP FAILED] Could not remove incomplete files\n"
                        "[AUTO-RECOVERY] Proceeding with cache deletion..."
                    )

            # Step 1b: If still corrupted, delete cache and force re-download
            if not cache_valid:
                # Cache exists but is corrupted - attempt automatic recovery
                self._logger.warning(
                    f"[CACHE CORRUPTED] {cache_reason}\n"
                    f"[AUTO-RECOVERY] Deleting corrupted cache and re-downloading from HuggingFace..."
                )

                try:
                    # Delete corrupted cache directory
                    shutil.rmtree(cache_path_obj)
                    self._logger.info(f"[DELETED] Corrupted cache: {cache_path_obj}")
                    cache_valid = False  # Force re-download
                except Exception as e:
                    # Failed to delete corrupted cache - provide manual cleanup instructions
                    raise RuntimeError(
                        f"[CACHE CORRUPTION] Cache cannot be deleted automatically.\n"
                        f"Cache path: {cache_path_obj}\n"
                        f"Error: {e}\n\n"
                        f"Manual fix required:\n"
                        f"  1. Close all applications using the model\n"
                        f"  2. Delete directory: {cache_path_obj}\n"
                        f"  3. Re-run indexing to download fresh model\n\n"
                        f"Alternative: Use cleanup utility:\n"
                        f'  python tools/cleanup_model_cache.py --model "{self.model_name}"'
                    ) from e

        # Step 2: Validate model exists on HuggingFace (if no valid cache)
        if not cache_valid:
            # Model not cached or cache was corrupted - validate on HuggingFace Hub.
            # A single model_info() call is prone to transient failures (timeouts,
            # 5xx responses, connection resets) that have nothing to do with
            # whether the model actually exists. Retry a couple of times before
            # giving up, so a momentary HF Hub hiccup doesn't get misreported as
            # "model not found" (transient Hub errors observed failing CI's
            # test_observability_e2e slow tests -- see CHANGELOG).
            # Defined before the try so they're always bound in the except
            # blocks below, even if an import line itself raises something
            # other than ImportError (pyrefly: unbound-name otherwise).
            max_attempts = 3
            model_not_found = False
            try:
                from huggingface_hub import model_info
                from huggingface_hub.utils import (
                    HFValidationError,
                    RepositoryNotFoundError,
                )

                self._logger.info(
                    f"Checking if '{self.model_name}' exists on HuggingFace Hub..."
                )
                info = None
                last_error: Exception | None = None
                for attempt in range(1, max_attempts + 1):
                    try:
                        info = model_info(self.model_name)
                        last_error = None
                        break
                    except (RepositoryNotFoundError, HFValidationError):
                        # Genuine 404, or a repo id that's malformed on its face
                        # (HFValidationError). Neither can change between
                        # attempts, so fail immediately instead of burning the
                        # backoff budget on something retrying can't fix.
                        model_not_found = True
                        raise
                    except Exception as e:  # noqa: BLE001 - retry-then-reraise: transient HF Hub errors of every type get one retry before surfacing
                        last_error = e
                        if attempt < max_attempts:
                            self._logger.warning(
                                f"[HF HUB] Transient error checking "
                                f"'{self.model_name}' (attempt {attempt}/"
                                f"{max_attempts}): {e}. Retrying..."
                            )
                            time.sleep(attempt)  # 1s, then 2s backoff
                if last_error is not None:
                    raise last_error
                self._logger.info(
                    # pyrefly: ignore [missing-attribute]
                    f"Model found: {info.modelId} (library: {info.library_name or 'unknown'})"
                )
            except ImportError:
                self._logger.warning(
                    "huggingface_hub not available, skipping model existence check. "
                    "Install with: pip install huggingface_hub"
                )
            except Exception as e:
                from search.config import MODEL_REGISTRY

                available_models = list(MODEL_REGISTRY.keys())
                if model_not_found:
                    # Genuine 404, or a malformed repo id - either way the model
                    # name itself is the problem, not connectivity.
                    raise ValueError(
                        f"Model '{self.model_name}' not found on HuggingFace Hub!\n"
                        f"Error: {e}\n"
                        f"Available models in registry: {available_models}\n"
                        f"Please check:\n"
                        f"  1. Model name for typos (e.g., 'Qodo/Qodo-Embed-1-1.5B')\n"
                        f"  2. Model exists on https://huggingface.co/{self.model_name}\n"
                        f"  3. You have internet access to download the model"
                    ) from e
                # All retries exhausted on a non-404 error - most likely a sustained
                # network/Hub outage, not proof the model doesn't exist.
                raise ValueError(
                    f"Could not verify model '{self.model_name}' on HuggingFace Hub "
                    f"after {max_attempts} attempts!\n"
                    f"Last error: {e}\n"
                    f"Available models in registry: {available_models}\n"
                    f"Please check:\n"
                    f"  1. You have internet access to reach huggingface.co\n"
                    f"  2. HuggingFace Hub isn't experiencing an outage\n"
                    f"  3. Model exists on https://huggingface.co/{self.model_name}"
                ) from e

        # Step 3: Prepare for loading (find local cache dir if cache is valid)
        local_model_dir = None
        if cache_valid:
            # Only use cached path if validation passed.
            # Do NOT set HF_HUB_OFFLINE / TRANSFORMERS_OFFLINE as process-wide
            # env vars — they persist across model loads and break subsequent
            # downloads for uncached models (e.g. after a model switch) with a
            # misleading "not found on HuggingFace Hub" error (#11).
            # local_files_only=True (passed via constructor kwargs) scopes the
            # offline behaviour to this single load call, which is sufficient.
            try:
                local_model_dir = self._cache_manager.find_local_model_dir(
                    cache_valid=cache_valid
                )
                if local_model_dir:
                    self._logger.info(
                        f"Loading model from validated cache: {local_model_dir}"
                    )
            except Exception as _e:  # noqa: BLE001 - resilience: cache dir detection optional, proceed without it
                self._logger.debug(f"Cache dir detection skipped: {_e}")

        # Step 4: Load model with automatic fallback
        guard_stream_capture_query()
        resolved_device = self.resolve_device(self.device)
        self.log_gpu_memory("BEFORE_LOAD")

        # Track VRAM before loading model
        vram_before = 0
        if torch and torch.cuda.is_available():
            vram_before = torch.cuda.memory_allocated()

        # Determine precision (fp16/bf16) for GPU inference
        torch_dtype = self.get_torch_dtype()

        # Step 4a: Use PyTorch backend only
        model_source = str(local_model_dir) if local_model_dir else self.model_name
        model_kwargs_dict = {}

        # Add dtype for PyTorch backend (renamed from torch_dtype in sentence-transformers 5.x)
        if torch_dtype is not None:
            model_kwargs_dict["dtype"] = torch_dtype

        try:
            # Build constructor kwargs (deduplicated helper method)
            constructor_kwargs = self._build_constructor_kwargs(
                resolved_device, model_kwargs_dict, cache_valid=cache_valid
            )

            # Debug: Log constructor args
            self._logger.debug(
                f"SentenceTransformer constructor kwargs: {constructor_kwargs}"
            )

            model = SentenceTransformer(model_source, **constructor_kwargs)

            # Warmup + per-item activation measurement.
            # _measure_activation_per_item uses a representative ~2017-token batch
            # (peak-length by design, not the old 4-token "warm-up" string) so the
            # measurement reflects real peak-length workload and TorchDynamo
            # compiles for a realistic shape. Confirmed still correctly sized vs
            # real composed-doc peaks by the 2026-09-23 diagnose loop -- see
            # _WARMUP_TEXT's comment above.
            # Method is a no-op on CPU (returns 0.0 early).
            self._measure_activation_per_item(model, resolved_device, batch_size=4)

            # Build detailed info string
            precision_info = f" ({torch_dtype})" if torch_dtype else " (fp32 default)"

            self._logger.info(
                f"Model loaded successfully on device: {model.device} [backend=pytorch]{precision_info}"
            )
            self.log_gpu_memory("AFTER_LOAD")

            # Track VRAM usage for this model
            if torch and torch.cuda.is_available():
                vram_after = torch.cuda.memory_allocated()
                vram_used_mb = (vram_after - vram_before) / (1024 * 1024)
                # Clamp to 0 minimum (baseline delta can go slightly negative)
                vram_used_mb = max(0, vram_used_mb)
                self._model_vram_usage[self.model_name] = round(vram_used_mb, 1)
                self._logger.info(
                    f"Model VRAM usage: {vram_used_mb:.1f} MB ({self.model_name})"
                )

            # If cache was invalid (fresh download), ensure symlink for future loads
            if not cache_valid:
                self._cache_manager.ensure_split_cache_symlink()

            return model, resolved_device

        except Exception as e:
            # Step 5: Fallback - If loading from cache failed, try network download
            if local_model_dir:
                self._logger.warning(
                    f"[CACHE LOAD FAILED] {str(e)}\n"
                    f"[FALLBACK] Attempting network re-download..."
                )

                # (HF_HUB_OFFLINE / TRANSFORMERS_OFFLINE are no longer set
                #  by this code path, so no env cleanup needed here.)
                try:
                    # Build constructor kwargs for fallback (deduplicated)
                    fallback_kwargs = self._build_constructor_kwargs(
                        resolved_device, model_kwargs_dict
                    )

                    model = SentenceTransformer(
                        self.model_name,  # Use model name, not local path
                        **fallback_kwargs,
                    )
                    self._logger.info(
                        "[FALLBACK SUCCESS] Downloaded fresh model from HuggingFace"
                    )
                    self.log_gpu_memory("AFTER_FALLBACK_LOAD")

                    # Warmup + activation measurement (fallback path — same as primary).
                    self._measure_activation_per_item(
                        model, resolved_device, batch_size=4
                    )

                    # Track VRAM usage for this model (fallback path)
                    if torch and torch.cuda.is_available():
                        vram_after = torch.cuda.memory_allocated()
                        vram_used_mb = (vram_after - vram_before) / (1024 * 1024)
                        # Clamp to 0 minimum (baseline delta can go slightly negative)
                        vram_used_mb = max(0, vram_used_mb)
                        self._model_vram_usage[self.model_name] = round(vram_used_mb, 1)
                        self._logger.info(
                            f"Model VRAM usage: {vram_used_mb:.1f} MB ({self.model_name})"
                        )

                    return model, resolved_device

                except Exception as e2:
                    # Both cache and network download failed
                    raise RuntimeError(
                        f"[MODEL LOAD FAILED] All recovery attempts exhausted.\n\n"
                        f"Attempted:\n"
                        f"  ✓ Cache validation - {'PASSED' if cache_valid else 'FAILED (' + cache_reason + ')'}\n"
                        f"  ✓ Cache load - FAILED ({str(e)})\n"
                        f"  ✓ Network re-download - FAILED ({str(e2)})\n\n"
                        f"Possible causes:\n"
                        f"  1. Network connectivity issues\n"
                        f"  2. HuggingFace Hub access blocked\n"
                        f"  3. Model incompatible with sentence-transformers version\n"
                        f"  4. Insufficient disk space for download\n\n"
                        f"Manual fixes:\n"
                        f"  1. Check internet connection and retry\n"
                        f'  2. Clear cache: python tools/cleanup_model_cache.py --model "{self.model_name}"\n'
                        f"  3. Verify model exists: https://huggingface.co/{self.model_name}\n"
                        f"  4. Check disk space and permissions"
                    ) from e2
            else:
                # No cache to fall back from - this is a direct download failure
                raise RuntimeError(
                    f"[MODEL DOWNLOAD FAILED] {str(e)}\n\n"
                    f"Attempted:\n"
                    f"  ✓ Cache validation - {'PASSED' if cache_valid else 'FAILED (' + cache_reason + ')'}\n"
                    f"  ✓ Network download - FAILED\n\n"
                    f"Please check:\n"
                    f"  1. Internet connectivity\n"
                    f"  2. HuggingFace Hub access\n"
                    f"  3. Model name is correct: {self.model_name}\n"
                    f"  4. Sufficient disk space for download"
                ) from e

    @property
    def model_vram_usage(self) -> dict[str, float]:
        """Get VRAM usage tracking dictionary.

        Returns:
            Dictionary mapping model names to VRAM usage in MB
        """
        return self._model_vram_usage
