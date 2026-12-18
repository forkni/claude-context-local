"""Unit tests for index_handlers — file accessibility + pre-clear path guard."""

import asyncio
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tests.fixtures.lock_errors import lock_violation


class TestCheckFileAccessibility:
    """Test _check_file_accessibility() function for pre-index file checks."""

    def test_all_files_accessible(self, tmp_path):
        """Test when all sampled files are accessible."""
        from mcp_server.tools.index_handlers import _check_file_accessibility

        # Create test files
        files = [tmp_path / f"file{i}.py" for i in range(5)]
        for f in files:
            f.write_text("pass")

        inaccessible = _check_file_accessibility(files, sample_size=5)

        assert len(inaccessible) == 0

    def test_empty_file_list(self):
        """Test with empty file list."""
        from mcp_server.tools.index_handlers import _check_file_accessibility

        inaccessible = _check_file_accessibility([], sample_size=10)

        assert inaccessible == []

    def test_permission_error_detected(self, tmp_path):
        """Test that PermissionError files are detected."""
        from mcp_server.tools.index_handlers import _check_file_accessibility

        test_file = tmp_path / "locked.py"
        test_file.write_text("pass")

        with patch("builtins.open", side_effect=PermissionError("Access denied")):
            inaccessible = _check_file_accessibility([test_file], sample_size=1)

        assert len(inaccessible) == 1
        assert test_file in inaccessible

    def test_io_error_detected(self, tmp_path):
        """Test that IOError files are detected."""
        from mcp_server.tools.index_handlers import _check_file_accessibility

        test_file = tmp_path / "broken.py"
        test_file.write_text("pass")

        with patch("builtins.open", side_effect=OSError("Read error")):
            inaccessible = _check_file_accessibility([test_file], sample_size=1)

        assert len(inaccessible) == 1

    def test_sample_size_limits_checks(self, tmp_path):
        """Test that only sample_size files are checked."""
        from mcp_server.tools.index_handlers import _check_file_accessibility

        # Create 100 test files
        files = [tmp_path / f"file{i}.py" for i in range(100)]
        for f in files:
            f.write_text("pass")

        # Track how many files are opened
        original_open = open
        open_count = [0]

        def counting_open(*args, **kwargs):
            open_count[0] += 1
            return original_open(*args, **kwargs)

        with patch("builtins.open", side_effect=counting_open):
            _check_file_accessibility(files, sample_size=10)

        assert open_count[0] <= 10
        assert open_count[0] > 0


# ---------------------------------------------------------------------------
# _purge_index_dir — path-safety assertion
#
# This guard used to live only on _clear_index_files_before_create, a helper
# that had zero production callers (its sole call site was removed as
# collateral damage in an unrelated multi-model-routing refactor) and so
# never actually protected anything. It has been migrated down to
# _purge_index_dir itself — the real destructive path (shutil.rmtree of
# bm25/, unlink of a parent-directory glob) — which had no path-containment
# guard at all until now.
# ---------------------------------------------------------------------------


class TestPurgeIndexDirStorageRootGuard:
    """Verify the storage-root assertion in _purge_index_dir."""

    def test_path_inside_storage_accepted(self, tmp_path: Path) -> None:
        from mcp_server.tools.index_handlers import _purge_index_dir

        index_dir = tmp_path / "storage" / "projects" / "proj_abc_bge_512d" / "index"
        index_dir.mkdir(parents=True)

        # Patch the name as bound in index_handlers' own namespace (module-level
        # `from mcp_server.storage_manager import get_storage_dir`), not the
        # origin module — the local binding is what _purge_index_dir calls.
        with patch(
            "mcp_server.tools.index_handlers.get_storage_dir",
            return_value=tmp_path / "storage",
        ):
            deleted, failed = _purge_index_dir(index_dir, keep_chunk_cache=True)
            assert failed == {}

    def test_path_outside_storage_raises(self, tmp_path: Path) -> None:
        from mcp_server.tools.index_handlers import _purge_index_dir

        storage = tmp_path / "storage"
        storage.mkdir()
        bogus = tmp_path / "some_other_directory" / "index"
        bogus.mkdir(parents=True)

        with (
            patch(
                "mcp_server.tools.index_handlers.get_storage_dir",
                return_value=storage,
            ),
            pytest.raises(ValueError, match="_purge_index_dir refused"),
        ):
            _purge_index_dir(bogus, keep_chunk_cache=True)


class TestRunIndexingSuccessPropagation:
    """A caught indexing exception (or a zero-chunk full reindex) must surface
    as a hard failure instead of being reported as success — the exact
    "half-purged index, reported OK" defect this guards against.
    """

    @staticmethod
    def _fake_result(**overrides):
        result = MagicMock()
        result.files_added = 0
        result.files_modified = 0
        result.files_removed = 0
        result.chunks_added = 0
        result.success = True
        result.error = None
        for key, value in overrides.items():
            setattr(result, key, value)
        return result

    def test_run_indexing_propagates_success_and_error_fields(self, tmp_path):
        """_run_indexing must carry result.success/result.error into its dict
        (as indexing_succeeded/indexing_error — see the note at the call site
        on why these aren't literally named success/error), not just the
        counts (the original defect: they were dropped on the floor).
        """
        from mcp_server.tools.index_handlers import _run_indexing

        fake_indexer = MagicMock()
        fake_indexer.incremental_index.return_value = self._fake_result(
            success=False, error="PermissionError: [WinError 32]"
        )

        result = _run_indexing(
            fake_indexer,
            directory_path=str(tmp_path),
            incremental=False,
        )

        assert result["indexing_succeeded"] is False
        assert result["indexing_error"] == "PermissionError: [WinError 32]"

    def test_build_index_response_reports_failure_on_caught_exception(self):
        """_build_index_response turns a caught-exception result into a hard
        failure response instead of the previous unconditional success=True."""
        from mcp_server.tools.index_handlers import _build_index_response

        r = {
            "files_added": 0,
            "files_modified": 0,
            "files_removed": 0,
            "chunks_added": 0,
            "time_taken": 0.52,
            "indexing_succeeded": False,
            "indexing_error": "PermissionError: [WinError 32]",
        }

        response = _build_index_response([r], "/some/project", incremental=False)

        assert "error" in response
        assert "PermissionError" in response["error"]
        assert response.get("success") is not True

    def test_build_index_response_reports_failure_on_zero_chunk_full_reindex(self):
        """A full (non-incremental) reindex that added 0 chunks is never a
        legitimate outcome and must be reported as a hard failure even when
        no exception was raised (success=True but chunks_added=0)."""
        from mcp_server.tools.index_handlers import _build_index_response

        r = {
            "files_added": 0,
            "files_modified": 0,
            "files_removed": 0,
            "chunks_added": 0,
            "time_taken": 0.52,
            "indexing_succeeded": True,
            "indexing_error": None,
        }

        response = _build_index_response([r], "/some/project", incremental=False)

        assert "error" in response
        assert response.get("success") is not True

    def test_build_index_response_incremental_zero_chunks_stays_success(self):
        """An incremental run legitimately adds 0 chunks when nothing changed —
        that must stay a success (only a *full* reindex with 0 chunks is
        suspicious)."""
        from mcp_server.tools.index_handlers import _build_index_response

        r = {
            "files_added": 0,
            "files_modified": 0,
            "files_removed": 0,
            "chunks_added": 0,
            "time_taken": 0.05,
            "indexing_succeeded": True,
            "indexing_error": None,
        }

        response = _build_index_response([r], "/some/project", incremental=True)

        assert response.get("success") is True
        assert "error" not in response

    def test_build_index_response_surfaces_effective_filters(self):
        """include_dirs/exclude_dirs passed through are surfaced in the
        response so an unexpected corpus size is visible without re-deriving
        which filter was actually used."""
        from mcp_server.tools.index_handlers import _build_index_response

        r = {
            "files_added": 5,
            "files_modified": 0,
            "files_removed": 0,
            "chunks_added": 42,
            "time_taken": 1.0,
            "indexing_succeeded": True,
            "indexing_error": None,
        }

        response = _build_index_response(
            [r],
            "/some/project",
            incremental=False,
            include_dirs=None,
            exclude_dirs=["_archive", "tests"],
        )

        assert response.get("success") is True
        assert response.get("exclude_dirs") == ["_archive", "tests"]
        assert response.get("include_dirs") is None

    def test_build_index_response_surfaces_probe_summary(self):
        """A probed full reindex threads the pass-1/pass-2 probe summary
        through to the MCP response so the caller can see what was
        auto-tuned without opening search_overrides.json."""
        from mcp_server.tools.index_handlers import _build_index_response

        probe_summary = {
            "stage": "pre_chunking",
            "probe_version": "1",
            "override_keys": ["embedding.batch_size"],
            "reasons": {"embedding.batch_size": "vram_total_gb=24.0 -> 256"},
            "observation_keys": [],
        }
        r = {
            "files_added": 5,
            "files_modified": 0,
            "files_removed": 0,
            "chunks_added": 42,
            "time_taken": 1.0,
            "indexing_succeeded": True,
            "indexing_error": None,
            "probe_summary": probe_summary,
        }

        response = _build_index_response([r], "/some/project", incremental=False)

        assert response.get("success") is True
        assert response.get("probe_summary") == probe_summary

    def test_build_index_response_omits_probe_summary_when_absent(self):
        """Incremental runs (and probe-disabled runs) carry no probe_summary —
        responses.ok drops the None so the field never appears at all."""
        from mcp_server.tools.index_handlers import _build_index_response

        r = {
            "files_added": 0,
            "files_modified": 0,
            "files_removed": 0,
            "chunks_added": 0,
            "time_taken": 0.05,
            "indexing_succeeded": True,
            "indexing_error": None,
            "probe_summary": None,
        }

        response = _build_index_response([r], "/some/project", incremental=True)

        assert response.get("success") is True
        assert "probe_summary" not in response


class TestPurgeIndexDirFailureReporting:
    """_purge_index_dir must report undeletable files via its return value,
    not only a log warning — callers (handle_clear_index) need this to be
    able to turn a partial purge into a hard failure response.
    """

    def test_undeletable_file_reported_in_failed(self, tmp_path):
        from mcp_server.storage_manager import get_storage_dir
        from mcp_server.tools.index_handlers import _purge_index_dir

        # _purge_index_dir now asserts index_dir is under the storage root
        # (a guard migrated in from the dead _clear_index_files_before_create),
        # so build under the session-redirected storage dir rather than a raw
        # tmp_path sibling of it. That dir is session-scoped (get_storage_dir()
        # returns the same path every call), so re-running this exact test
        # in the same session -- e.g. under pytest-repeat's --count, which
        # found this -- must not assume a pristine directory: clear any
        # leftovers before mkdir instead of letting a bare mkdir(parents=True)
        # raise FileExistsError on the second invocation.
        index_dir = get_storage_dir() / "projects" / "proj_test" / "index"
        shutil.rmtree(index_dir, ignore_errors=True)
        index_dir.mkdir(parents=True)
        (index_dir / "code.index").write_text("data")
        (index_dir / "chunk_ids.pkl").write_text("data")

        original_unlink = Path.unlink

        def _flaky_unlink(self, *args, **kwargs):
            if self.name == "code.index":
                raise OSError("file in use by another process")
            return original_unlink(self, *args, **kwargs)

        with patch.object(Path, "unlink", _flaky_unlink):
            deleted, failed = _purge_index_dir(index_dir, keep_chunk_cache=True)

        assert "code.index" in failed
        assert "chunk_ids.pkl" in deleted
        assert "code.index" not in deleted

    def _purge_with_unlink_error(self, name: str, error: OSError) -> dict[str, str]:
        from mcp_server.storage_manager import get_storage_dir
        from mcp_server.tools.index_handlers import _purge_index_dir

        index_dir = get_storage_dir() / "projects" / f"proj_{name}" / "index"
        shutil.rmtree(index_dir, ignore_errors=True)
        index_dir.mkdir(parents=True)
        (index_dir / "metadata.db").write_text("data")

        def _failing_unlink(self, *args, **kwargs):
            raise error

        with patch.object(Path, "unlink", _failing_unlink):
            _deleted, failed = _purge_index_dir(index_dir, keep_chunk_cache=True)
        return failed

    def test_held_file_is_reported_as_locked(self):
        failed = self._purge_with_unlink_error("lock32", lock_violation(winerror=32))

        assert failed == {"metadata.db": "locked by another process"}

    def test_denied_file_is_reported_as_access_denied(self):
        """WinError 5 is not a lock; the reason must say what it is, without
        the raw "[WinError 5]" text."""
        failed = self._purge_with_unlink_error("deny5", lock_violation(winerror=5))

        assert failed == {"metadata.db": "access denied"}

    def test_other_os_error_keeps_its_reason_without_winerror_prefix(self):
        error = OSError(145, "The directory is not empty")
        error.winerror = 145

        failed = self._purge_with_unlink_error("other", error)

        assert failed == {"metadata.db": "The directory is not empty"}

    def test_locked_bm25_dir_is_reported_with_its_reason(self):
        from mcp_server.storage_manager import get_storage_dir
        from mcp_server.tools.index_handlers import _purge_index_dir

        index_dir = get_storage_dir() / "projects" / "proj_bm25lock" / "index"
        shutil.rmtree(index_dir, ignore_errors=True)
        (index_dir / "bm25").mkdir(parents=True)

        with patch("shutil.rmtree", side_effect=lock_violation(winerror=32)):
            _deleted, failed = _purge_index_dir(index_dir, keep_chunk_cache=True)

        assert failed == {"bm25/": "locked by another process"}

    def test_denied_call_graph_file_is_reported_by_bare_name(self):
        """Call-graph files live one level up and are reported by bare name."""
        from mcp_server.storage_manager import get_storage_dir
        from mcp_server.tools.index_handlers import _purge_index_dir

        model_dir = get_storage_dir() / "projects" / "proj_graphdeny"
        index_dir = model_dir / "index"
        shutil.rmtree(model_dir, ignore_errors=True)
        index_dir.mkdir(parents=True)
        (model_dir / "proj_call_graph.json").write_text("{}")

        def _denied_unlink(self, *args, **kwargs):
            raise lock_violation(str(self), winerror=5)

        with patch.object(Path, "unlink", _denied_unlink):
            _deleted, failed = _purge_index_dir(index_dir, keep_chunk_cache=True)

        assert failed == {"proj_call_graph.json": "access denied"}

    def test_all_files_deletable_reports_empty_failed(self, tmp_path):
        from mcp_server.storage_manager import get_storage_dir
        from mcp_server.tools.index_handlers import _purge_index_dir

        index_dir = get_storage_dir() / "projects" / "proj_test2" / "index"
        shutil.rmtree(index_dir, ignore_errors=True)
        index_dir.mkdir(parents=True)
        (index_dir / "code.index").write_text("data")

        deleted, failed = _purge_index_dir(index_dir, keep_chunk_cache=True)

        assert failed == {}
        assert "code.index" in deleted

    def test_held_chunk_cache_is_retried_until_free(self):
        """A borrower holding chunk_embeddings.bin open (ADR-0094) delays the
        clear instead of failing it; other files are not retried."""
        from mcp_server.storage_manager import get_storage_dir
        from mcp_server.tools.index_handlers import _purge_index_dir

        index_dir = get_storage_dir() / "projects" / "proj_cacheheld" / "index"
        shutil.rmtree(index_dir, ignore_errors=True)
        index_dir.mkdir(parents=True)
        (index_dir / "chunk_embeddings.bin").write_text("data")
        (index_dir / "code.index").write_text("data")

        original_unlink = Path.unlink
        calls: dict[str, int] = {}

        def _busy_unlink(self, *args, **kwargs):
            calls[self.name] = calls.get(self.name, 0) + 1
            if self.name == "chunk_embeddings.bin" and calls[self.name] < 3:
                raise PermissionError("held by a borrower")
            if self.name == "code.index":
                raise PermissionError("held")
            return original_unlink(self, *args, **kwargs)

        with (
            patch.object(Path, "unlink", _busy_unlink),
            patch("embeddings.chunk_cache.time.sleep"),
        ):
            deleted, failed = _purge_index_dir(index_dir, keep_chunk_cache=False)

        assert "chunk_embeddings.bin" in deleted
        assert calls["chunk_embeddings.bin"] == 3
        assert "code.index" in failed
        assert calls["code.index"] == 1


class TestReleaseGpuMemory:
    """Direct tests for _release_gpu_memory module-level helper."""

    def test_calls_gc_collect(self):
        """gc.collect() is always called regardless of CUDA availability."""
        from mcp_server.tools.index_handlers import _release_gpu_memory

        with patch("search.gpu_monitor.gc") as mock_gc:
            with patch("search.gpu_monitor.torch") as mock_torch:
                mock_torch.cuda.is_available.return_value = False
                _release_gpu_memory()
            mock_gc.collect.assert_called_once()

    def test_no_error_when_torch_unavailable(self):
        """Survives gracefully when torch is not installed (ImportError)."""
        from mcp_server.tools.index_handlers import _release_gpu_memory

        with (
            patch("search.gpu_monitor.torch", None),
            patch("search.gpu_monitor.gc") as mock_gc,
        ):
            _release_gpu_memory()  # Must not raise
            mock_gc.collect.assert_called_once()


class TestHandlerChunkerOwnership:
    """Both handler sites must build their chunker via MultiLanguageChunker.for_project.

    These tests lock in the import-classification fix so it cannot silently regress
    (someone replacing .for_project(...) with the bare constructor would drop
    relation_filter and re-introduce the "unknown" import-category bug). Both
    sites now go through search_factory.build_incremental_indexer, whose own
    for_project use is pinned in test_search_factory.py.
    """

    def test_handle_index_directory_builds_via_factory(self, tmp_path: Path) -> None:
        """handle_index_directory builds its IncrementalIndexer (and so its
        chunker) via search_factory.build_incremental_indexer."""
        import asyncio
        from unittest.mock import AsyncMock, patch

        project_dir = tmp_path / "myproject"
        project_dir.mkdir()

        with (
            patch(
                "mcp_server.tools.index_handlers.build_incremental_indexer"
            ) as mock_build,
            patch("mcp_server.tools.index_handlers.get_embedder") as mock_emb,
            patch("mcp_server.tools.index_handlers.get_searcher"),
            patch("mcp_server.tools.index_handlers.get_index_manager") as mock_gim,
            patch(
                "mcp_server.tools.index_handlers._run_indexing",
                return_value={
                    "files_added": 0,
                    "files_modified": 0,
                    "files_removed": 0,
                    "chunks_added": 0,
                    "time_taken": 0.0,
                },
            ) as mock_run,
            # _cleanup_previous_resources is a lazy in-function import; patch at source
            patch("mcp_server.resource_manager._cleanup_previous_resources"),
            patch("mcp_server.tools.index_handlers.get_state") as mock_state,
            patch("mcp_server.tools.index_handlers.get_config") as mock_cfg,
            patch(
                "mcp_server.tools.index_handlers.get_canonical_project_info",
                return_value=None,
            ),
            patch(
                "mcp_server.tools.index_handlers.get_project_storage_dir"
            ) as mock_psd,
            patch("mcp_server.tools.index_handlers.set_current_project"),
            patch("mcp_server.tools.index_handlers.temporary_ram_fallback_off"),
            patch(
                "mcp_server.tools.index_handlers._build_index_response", return_value={}
            ),
            # update_project_filters calls storage_manager's own get_project_storage_dir
            # (unpatched module-level reference) — mock it to prevent real-storage writes.
            patch("mcp_server.tools.index_handlers.update_project_filters"),
            # TreeSitterChunker is used in the accessibility pre-check (lazy import)
            patch(
                "chunking.tree_sitter.TreeSitterChunker.get_supported_extensions",
                return_value=[],
            ),
        ):
            # Wire enough state for the handler to reach the chunker line
            mock_cfg.return_value.performance.enable_entity_tracking = False
            mock_cfg.return_value.search_mode.enable_hybrid = False
            lock_mock = AsyncMock()
            lock_mock.__aenter__ = AsyncMock(return_value=None)
            lock_mock.__aexit__ = AsyncMock(return_value=None)
            mock_state.return_value.get_reindex_rwlock.return_value.write.return_value = lock_mock
            proj_dir = tmp_path / "storage" / "proj"
            proj_dir.mkdir(parents=True)
            index_dir = proj_dir / "index"
            index_dir.mkdir()
            mock_psd.return_value = proj_dir

            from mcp_server.tools.index_handlers import handle_index_directory

            asyncio.run(handle_index_directory({"directory_path": str(project_dir)}))

        mock_build.assert_called_once()
        args, kwargs = mock_build.call_args
        assert args == (
            str(project_dir),
            mock_gim.return_value,
            mock_emb.return_value,
        )
        assert kwargs["config"] is mock_cfg.return_value
        assert kwargs["include_dirs"] is None
        mock_run.assert_called_once_with(
            mock_build.return_value, str(project_dir), True
        )

    def test_check_auto_reindex_uses_for_project(self, tmp_path: Path) -> None:
        """_check_auto_reindex builds its chunker via MultiLanguageChunker.for_project."""
        from unittest.mock import MagicMock, patch

        project_path = str(tmp_path / "myproject")
        Path(project_path).mkdir()

        with (
            patch(
                "chunking.multi_language_chunker.MultiLanguageChunker"
            ) as mock_chunker_cls,
            patch(
                "mcp_server.tools.search_handlers.get_project_storage_dir"
            ) as mock_psd,
            patch("mcp_server.tools.search_handlers.get_config") as mock_cfg,
            patch("mcp_server.tools.search_handlers.get_embedder") as mock_emb,
            patch("mcp_server.tools.search_handlers.get_index_manager"),
            patch("search.incremental_indexer.IncrementalIndexer") as mock_ii,
            patch("mcp_server.tools.search_handlers.temporary_ram_fallback_off"),
            # validate_embedder_index_compatibility is a lazy in-function import
            patch("search.dimension_validator.validate_embedder_index_compatibility"),
            # SnapshotManager and ChangeDetector are lazy in-function imports
            patch("merkle.snapshot_manager.SnapshotManager") as mock_snap_cls,
            patch("merkle.change_detector.ChangeDetector"),
            patch(
                "chunking.tree_sitter.TreeSitterChunker.get_supported_extensions",
                return_value=[],
            ),
        ):
            storage = tmp_path / "storage"
            storage.mkdir()
            mock_psd.return_value = storage
            (storage / "project_info.json").write_text("{}")

            snap_mock = MagicMock()
            snap_mock.has_snapshot.return_value = False
            mock_snap_cls.return_value = snap_mock

            cfg = MagicMock()
            cfg.search_mode.enable_hybrid = False
            cfg.performance.enable_entity_tracking = False
            mock_cfg.return_value = cfg

            mock_emb.return_value = MagicMock()
            mock_chunker_cls.for_project.return_value = MagicMock()
            ii_inst = MagicMock()
            ii_result = MagicMock()
            ii_result.files_modified = 0
            ii_result.files_added = 0
            ii_result.files_removed = 0
            ii_inst.auto_reindex_if_needed.return_value = ii_result
            mock_ii.return_value = ii_inst

            from mcp_server.tools.search_handlers import _check_auto_reindex

            _check_auto_reindex(project_path, max_age_minutes=60)

        mock_chunker_cls.for_project.assert_called_once()
        mock_chunker_cls.assert_not_called()


class TestIncludeExclusiveOmissionIsTriState:
    """include_exclusive must stay tri-state end to end: omitting it defers to
    the stored project value, while an explicit value can override a stored
    one and trip the filter-change path.

    Before tool_registry.py stopped publishing "default": False for this
    parameter, a conformant MCP client materializing schema defaults would
    send an explicit False on every call — indistinguishable here from a
    deliberate override, forcing a full reindex on every dependency-only
    index. This characterizes the handler-side resolution the schema fix
    depends on: update_project_filters must NOT fire when include_exclusive
    is omitted and the stored value is unchanged, and MUST fire when an
    explicit value disagrees with the stored one.
    """

    def _write_stored_project_info(self, tmp_path: Path) -> Path:
        import json

        from mcp_server.storage_manager import FILTER_SEMANTICS_VERSION

        info_file = tmp_path / "project_info.json"
        info_file.write_text(
            json.dumps(
                {
                    "user_included_dirs": None,
                    "user_excluded_dirs": None,
                    "include_exclusive": True,
                    "filter_semantics_version": FILTER_SEMANTICS_VERSION,
                }
            )
        )
        return info_file

    def _run(self, tmp_path: Path, arguments: dict) -> tuple[MagicMock, dict]:
        """Run handle_index_directory against a stored include_exclusive=True
        project and return (update_project_filters mock, result dict).
        """
        import asyncio
        from unittest.mock import AsyncMock

        project_dir = tmp_path / "myproject"
        project_dir.mkdir()
        info_file = self._write_stored_project_info(tmp_path)

        proj_dir = tmp_path / "storage" / "proj"
        (proj_dir / "index").mkdir(parents=True)

        async def fake_to_thread(func, *a, **kw):
            # _setup_and_run is the real indexing work (embeds/writes the
            # index) — short-circuit only that one. Everything else
            # (_cleanup_previous_resources, _run_accessibility_precheck,
            # the local _read_project_info closure) runs for real so the
            # stored include_exclusive value actually flows through.
            if getattr(func, "__name__", "") == "_setup_and_run":
                return {
                    "files_added": 0,
                    "files_modified": 0,
                    "files_removed": 0,
                    "chunks_added": 0,
                    "time_taken": 0.0,
                }
            return func(*a, **kw)

        with (
            patch(
                "chunking.multi_language_chunker.MultiLanguageChunker"
            ) as mock_chunker_cls,
            patch("mcp_server.resource_manager._cleanup_previous_resources"),
            patch("mcp_server.tools.index_handlers.get_state") as mock_state,
            patch("mcp_server.tools.index_handlers.get_config") as mock_cfg,
            patch(
                "mcp_server.tools.index_handlers.get_canonical_project_info",
                return_value=info_file,
            ),
            patch(
                "mcp_server.tools.index_handlers.get_project_storage_dir"
            ) as mock_psd,
            patch("mcp_server.tools.index_handlers.set_current_project"),
            patch("mcp_server.tools.index_handlers.temporary_ram_fallback_off"),
            patch(
                "mcp_server.tools.index_handlers._build_index_response", return_value={}
            ),
            patch(
                "mcp_server.tools.index_handlers.update_project_filters"
            ) as mock_update_filters,
            patch("asyncio.to_thread", AsyncMock(side_effect=fake_to_thread)),
            patch(
                "chunking.tree_sitter.TreeSitterChunker.get_supported_extensions",
                return_value=[],
            ),
        ):
            mock_cfg.return_value.performance.enable_entity_tracking = False
            mock_cfg.return_value.search_mode.enable_hybrid = False
            lock_mock = AsyncMock()
            lock_mock.__aenter__ = AsyncMock(return_value=None)
            lock_mock.__aexit__ = AsyncMock(return_value=None)
            mock_state.return_value.get_reindex_rwlock.return_value.write.return_value = lock_mock
            mock_psd.return_value = proj_dir
            mock_chunker_cls.for_project.return_value = MagicMock()

            from mcp_server.tools.index_handlers import handle_index_directory

            result = asyncio.run(handle_index_directory(arguments))

        return mock_update_filters, result

    def test_omitting_include_exclusive_leaves_stored_value_untouched(
        self, tmp_path: Path
    ) -> None:
        mock_update_filters, result = self._run(
            tmp_path, {"directory_path": str(tmp_path / "myproject")}
        )

        assert "error" not in result
        mock_update_filters.assert_not_called()

    def test_explicit_false_overrides_stored_true_and_updates_filters(
        self, tmp_path: Path
    ) -> None:
        mock_update_filters, result = self._run(
            tmp_path,
            {
                "directory_path": str(tmp_path / "myproject"),
                "include_exclusive": False,
            },
        )

        assert "error" not in result
        mock_update_filters.assert_called_once()
        _, kwargs = mock_update_filters.call_args
        assert kwargs["include_exclusive"] is False


class TestIndexDirectoryAsyncJob:
    """P2-A: index_directory(wait=False) launches a background job and returns
    a job_id immediately instead of blocking for the full indexing run.
    """

    async def test_wait_true_default_still_returns_inline_result(self, tmp_path):
        """wait defaults to True: behavior is unchanged (no job_id, inline result)."""
        from mcp_server.tools import index_handlers

        async def _fake_run(_arguments):
            return {"success": True, "files_added": 1}

        with patch.object(index_handlers, "_run_index_directory", _fake_run):
            result = await index_handlers.handle_index_directory(
                {"directory_path": str(tmp_path)}
            )

        assert result == {"success": True, "files_added": 1}
        assert "job_id" not in result

    async def test_wait_true_acquires_the_real_mutation_lock(self, tmp_path):
        """Behavioural companion to the ``__mcp_guards__`` stamp
        (mcp_server/tools/decorators.py, docs/adr/0057): the stamp only
        proves handle_index_directory is *marked* as an internal locker, not
        that _run_index_directory's prologue actually acquires
        get_state().get_mutation_lock() at runtime. Drives the real handler
        end to end -- only the heavy post-lock indexing work
        (_setup_and_run, offloaded via asyncio.to_thread) is patched out --
        and spies on the mutation lock's __aenter__/__aexit__ to prove
        acquisition really happens, and that it releases before the reindex
        rwlock body begins (the lock-order contract documented on
        with_mutation_lock).
        """
        from unittest.mock import AsyncMock, Mock

        from mcp_server.tools import index_handlers

        project_dir = tmp_path / "myproject"
        project_dir.mkdir()

        proj_dir = tmp_path / "storage" / "proj"
        (proj_dir / "index").mkdir(parents=True)

        events: list[str] = []

        class _RecordingLockCM:
            async def __aenter__(self):
                events.append("mutation_lock_enter")

            async def __aexit__(self, *exc):
                events.append("mutation_lock_exit")
                return False

        async def fake_to_thread(func, *a, **kw):
            # _setup_and_run is the real embed/index work -- the only thing
            # this test must not run for real. Everything else in the
            # prologue (_cleanup_previous_resources, the accessibility
            # precheck, the local _read_project_info closure) runs for real
            # so the lock's own __aenter__ call site actually executes.
            if getattr(func, "__name__", "") == "_setup_and_run":
                events.append("heavy_indexing_work")
                return {
                    "files_added": 0,
                    "files_modified": 0,
                    "files_removed": 0,
                    "chunks_added": 0,
                    "time_taken": 0.0,
                }
            return func(*a, **kw)

        with (
            patch(
                "chunking.multi_language_chunker.MultiLanguageChunker"
            ) as mock_chunker_cls,
            patch("mcp_server.resource_manager._cleanup_previous_resources"),
            patch("mcp_server.resource_manager.bind_active_project_overrides"),
            patch.object(index_handlers, "get_state") as mock_state,
            patch.object(index_handlers, "get_config") as mock_cfg,
            patch.object(
                index_handlers, "get_canonical_project_info", return_value=None
            ),
            patch.object(
                index_handlers, "get_project_storage_dir", return_value=proj_dir
            ),
            patch.object(index_handlers, "set_current_project"),
            patch.object(index_handlers, "update_project_filters"),
            patch.object(index_handlers, "temporary_ram_fallback_off"),
            patch.object(index_handlers, "_build_index_response", return_value={}),
            patch("asyncio.to_thread", AsyncMock(side_effect=fake_to_thread)),
            patch(
                "chunking.tree_sitter.TreeSitterChunker.get_supported_extensions",
                return_value=[],
            ),
        ):
            mock_cfg.return_value.performance.enable_entity_tracking = False
            mock_cfg.return_value.search_mode.enable_hybrid = False
            mock_state.return_value.get_mutation_lock = Mock(
                return_value=_RecordingLockCM()
            )

            rwlock_cm = AsyncMock()
            rwlock_cm.__aenter__ = AsyncMock(
                side_effect=lambda: events.append("reindex_rwlock_enter")
            )
            rwlock_cm.__aexit__ = AsyncMock(
                side_effect=lambda *exc: events.append("reindex_rwlock_exit") or False
            )
            mock_state.return_value.get_reindex_rwlock.return_value.write.return_value = rwlock_cm
            mock_chunker_cls.for_project.return_value = MagicMock()

            result = await index_handlers.handle_index_directory(
                {"directory_path": str(project_dir)}
            )

        assert "error" not in result
        mock_state.return_value.get_mutation_lock.assert_called_once()
        # The lock releases before the reindex rwlock body starts (the
        # lock-order contract documented on with_mutation_lock), and the
        # heavy indexing work runs inside that rwlock, not the mutation lock.
        assert events == [
            "mutation_lock_enter",
            "mutation_lock_exit",
            "reindex_rwlock_enter",
            "heavy_indexing_work",
            "reindex_rwlock_exit",
        ]

    async def test_wait_false_returns_job_id_immediately_then_completes(self, tmp_path):
        from mcp_server.tools import index_handlers
        from mcp_server.tools.job_registry import (
            JobRegistry,
            get_job_registry,
        )

        captured_tasks = []
        original_track = JobRegistry.track_background_task

        def _capture(self, task):
            captured_tasks.append(task)
            return original_track(self, task)

        async def _fake_run(_arguments):
            return {"success": True, "files_added": 1}

        project_dir = tmp_path / "proj"
        project_dir.mkdir()

        with (
            patch.object(index_handlers, "_run_index_directory", _fake_run),
            patch.object(JobRegistry, "track_background_task", _capture),
        ):
            result = await index_handlers.handle_index_directory(
                {"directory_path": str(project_dir), "wait": False}
            )

            assert result["success"] is True
            assert result["status"] == "running"
            assert "job_id" in result

            # Await the background task while the patches are still active —
            # the task's coroutine looks up `_run_index_directory` as a module
            # global at *call* time, so it must run before the patch unwinds.
            assert captured_tasks, "background task was never tracked"
            await captured_tasks[0]

        job = await get_job_registry().get(result["job_id"])
        assert job is not None
        assert job.status == "done"
        assert job.result == {"success": True, "files_added": 1}

    async def test_wait_false_job_marks_error_on_exception(self, tmp_path):
        from mcp_server.tools import index_handlers
        from mcp_server.tools.job_registry import (
            JobRegistry,
            get_job_registry,
        )

        captured_tasks = []
        original_track = JobRegistry.track_background_task

        def _capture(self, task):
            captured_tasks.append(task)
            return original_track(self, task)

        async def _fake_run(_arguments):
            raise RuntimeError("disk full")

        project_dir = tmp_path / "proj"
        project_dir.mkdir()

        with (
            patch.object(index_handlers, "_run_index_directory", _fake_run),
            patch.object(JobRegistry, "track_background_task", _capture),
        ):
            result = await index_handlers.handle_index_directory(
                {"directory_path": str(project_dir), "wait": False}
            )
            await captured_tasks[0]

        job = await get_job_registry().get(result["job_id"])
        assert job.status == "error"
        assert "disk full" in job.error

    async def test_wait_false_job_marks_error_on_cancel(self, tmp_path):
        from mcp_server.tools import index_handlers
        from mcp_server.tools.job_registry import (
            JobRegistry,
            get_job_registry,
        )

        captured_tasks = []
        original_track = JobRegistry.track_background_task
        entered = asyncio.Event()

        def _capture(self, task):
            captured_tasks.append(task)
            return original_track(self, task)

        async def _fake_run(_arguments):
            entered.set()
            await asyncio.Event().wait()

        project_dir = tmp_path / "proj"
        project_dir.mkdir()

        with (
            patch.object(index_handlers, "_run_index_directory", _fake_run),
            patch.object(JobRegistry, "track_background_task", _capture),
        ):
            result = await index_handlers.handle_index_directory(
                {"directory_path": str(project_dir), "wait": False}
            )
            await entered.wait()
            captured_tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await captured_tasks[0]

        job = await get_job_registry().get(result["job_id"])
        assert (job.status, job.error) == ("error", "cancelled")

    async def test_wait_false_job_marks_error_on_error_response(self, tmp_path):
        """A non-raising error dict (responses.error(...)) also lands as job error."""
        from mcp_server.tools import index_handlers
        from mcp_server.tools.job_registry import (
            JobRegistry,
            get_job_registry,
        )

        captured_tasks = []
        original_track = JobRegistry.track_background_task

        def _capture(self, task):
            captured_tasks.append(task)
            return original_track(self, task)

        async def _fake_run(_arguments):
            return {"error": "Directory does not exist: /nope"}

        project_dir = tmp_path / "proj"
        project_dir.mkdir()

        with (
            patch.object(index_handlers, "_run_index_directory", _fake_run),
            patch.object(JobRegistry, "track_background_task", _capture),
        ):
            result = await index_handlers.handle_index_directory(
                {"directory_path": str(project_dir), "wait": False}
            )
            await captured_tasks[0]

        job = await get_job_registry().get(result["job_id"])
        assert job.status == "error"
        assert job.error == "Directory does not exist: /nope"
