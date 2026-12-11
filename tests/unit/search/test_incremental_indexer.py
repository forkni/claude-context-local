"""Tests for incremental indexing functionality."""

import dataclasses
import tempfile
import time
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from embeddings.chunk_cache import PassKind
from graph.graph_storage import CodeGraphStorage
from merkle.change_detector import FileChanges
from merkle.merkle_dag import MerkleNode
from search.call_edge_injection import InjectionStats
from search.filters import PathFilter
from search.incremental_indexer import IncrementalIndexer, IncrementalIndexResult
from search.index_write_lock import IndexFilesInUseError, files_in_use_error
from search.resource_refresh import NullResourceRefresher
from tests.fixtures.lock_errors import lock_violation


class _SwappingRefresher:
    """Test double: returns a pre-built fresh (embedder, indexer) pair,
    simulating a real refresh swapping stale test doubles for fresh ones."""

    def __init__(self, embedder, indexer):
        self._embedder = embedder
        self._indexer = indexer

    def refresh_before_full_index(self, project_path, embedder, indexer):
        return self._embedder, self._indexer

    def invalidate_searcher_cache(self) -> None:
        return None


class TestIncrementalIndexResult:
    """Test IncrementalIndexResult dataclass."""

    def test_result_creation(self):
        """Test creating IncrementalIndexResult."""
        result = IncrementalIndexResult(
            files_added=5,
            files_removed=2,
            files_modified=3,
            chunks_added=50,
            chunks_removed=20,
            time_taken=1.5,
            success=True,
        )

        assert result.files_added == 5
        assert result.files_removed == 2
        assert result.files_modified == 3
        assert result.chunks_added == 50
        assert result.chunks_removed == 20
        assert result.time_taken == 1.5
        assert result.success is True
        assert result.error is None

    def test_result_to_dict(self):
        """Test converting result to dictionary."""
        result = IncrementalIndexResult(
            files_added=5,
            files_removed=2,
            files_modified=3,
            chunks_added=50,
            chunks_removed=20,
            time_taken=1.5,
            success=True,
            error="Test error",
            bm25_resynced=True,
            bm25_resync_count=100,
        )

        result_dict = result.to_dict()

        # Subset validation, not exact equality: to_dict() is asdict(self), so its
        # keys track whatever fields IncrementalIndexResult currently declares (e.g.
        # in-flight call-graph injection fields not yet present on every branch).
        # See tests/TESTING_GUIDE.md "Use subset validation for metadata".
        expected_subset = {
            "files_added": 5,
            "files_removed": 2,
            "files_modified": 3,
            "chunks_added": 50,
            "chunks_removed": 20,
            "time_taken": 1.5,
            "success": True,
            "error": "Test error",
            "bm25_resynced": True,
            "bm25_resync_count": 100,
        }
        for key, value in expected_subset.items():
            assert result_dict[key] == value

        # Completeness check: to_dict() must still surface every dataclass field
        # (catches a field silently dropped from the asdict() conversion).
        field_names = {f.name for f in dataclasses.fields(IncrementalIndexResult)}
        assert result_dict.keys() == field_names

    def test_error_result(self):
        """Test creating error result."""
        result = IncrementalIndexResult(
            files_added=0,
            files_removed=0,
            files_modified=0,
            chunks_added=0,
            chunks_removed=0,
            time_taken=0.1,
            success=False,
            error="Test error message",
        )

        assert result.success is False
        assert result.error == "Test error message"


class TestIncrementalIndexer:
    """Test incremental indexer functionality."""

    def setup_method(self):
        """Set up test fixtures."""
        self.temp_dir = tempfile.mkdtemp()
        self.project_path = Path(self.temp_dir) / "test_project"
        self.project_path.mkdir(parents=True, exist_ok=True)

        # Create test files
        self.test_files = {
            "main.py": "def main(): print('Hello, World!')",
            "utils.py": "def utility_function(): return True",
            "config.py": "CONFIG = {'debug': True}",
        }

        for filename, content in self.test_files.items():
            (self.project_path / filename).write_text(content)

        # Mock components
        self.mock_indexer = Mock()
        self.mock_indexer.resync_if_desynced.return_value = (False, 0)
        # Default to a clean bill of health: _full_index (and the incremental
        # batch-removal path) now unconditionally consult validate_index_consistency
        # via _consistency_target(), and a bare Mock()'s auto-created attribute
        # returns an unconfigured Mock() that can't be unpacked into (is_valid,
        # issues). Tests that specifically exercise the failure path override this.
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))
        self.mock_embedder = Mock()
        self.mock_chunker = Mock()
        self.mock_snapshot_manager = Mock()

    def test_initialization(self):
        """Test incremental indexer initialization."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        assert indexer.indexer == self.mock_indexer
        assert indexer.embedder == self.mock_embedder
        assert indexer.chunker == self.mock_chunker
        assert indexer.snapshot_manager == self.mock_snapshot_manager
        assert indexer.change_detector is not None

    def test_initialization_with_defaults(self, tmp_path):
        """Test initialization with default components."""
        with (
            patch("search.incremental_indexer.Indexer") as mock_indexer_class,
            patch("search.incremental_indexer.CodeEmbedder") as mock_embedder_class,
            patch(
                "search.incremental_indexer.MultiLanguageChunker"
            ) as mock_chunker_class,
            patch("search.incremental_indexer.SnapshotManager") as mock_snapshot_class,
        ):
            # Mock SnapshotManager to use temp directory
            mock_snapshot_instance = Mock()
            mock_snapshot_instance.storage_dir = tmp_path / "merkle"
            mock_snapshot_class.return_value = mock_snapshot_instance

            # Pass explicit snapshot_manager to avoid production pollution
            IncrementalIndexer(snapshot_manager=mock_snapshot_instance)

            mock_indexer_class.assert_called_once()
            mock_embedder_class.assert_called_once()
            mock_chunker_class.assert_called_once_with(
                include_dirs=None,
                exclude_dirs=None,
                enable_entity_tracking=ANY,
                include_exclusive=False,
            )
            # SnapshotManager not called when passed explicitly
            mock_snapshot_class.assert_not_called()

    def test_detect_changes(self):
        """Test change detection."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock change detector
        mock_changes = Mock()
        mock_dag = Mock()
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )

        changes, dag = indexer.detect_changes(str(self.project_path))

        assert changes == mock_changes
        assert dag == mock_dag
        indexer.change_detector.detect_changes_from_snapshot.assert_called_once_with(
            str(self.project_path)
        )

    def test_full_index_no_snapshot(self):
        """Test full indexing when no snapshot exists."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

        # Mock no snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = False

        # Mock components for full index
        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["main.py", "utils.py", "config.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag.nodes = {}
            mock_dag_class.return_value = mock_dag

            # Mock chunker
            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.is_supported.return_value = True
            self.mock_chunker.chunk_file.return_value = [mock_chunk]

            # Mock embedder — return one result per input chunk (1:1,
            # order-preserved), matching the real embed_chunks contract.
            # index_write_stage.py now zips the input chunks against this
            # return value with strict=True, so a fixed-length mock here
            # (e.g. always 1 result) would raise instead of silently
            # truncating.
            self.mock_embedder.embed_chunks.side_effect = lambda chunks, **kwargs: [
                Mock(metadata={}) for _ in chunks
            ]

            result = indexer.incremental_index(str(self.project_path), "test_project")

            assert result.success is True
            assert result.files_added == 3
            assert (
                result.chunks_added == 3
            )  # one embed_chunks result per chunk (3 files -> 3 chunks)
            assert result.files_removed == 0
            assert result.files_modified == 0

            # Verify components were called. embed_chunks itself is a stub
            # supplying data -- chunks_added == 3 above already proves it ran
            # and its output was consumed; no separate interaction assertion.
            self.mock_indexer.clear_index.assert_called_once()
            self.mock_indexer.add_embeddings.assert_called_once()
            self.mock_indexer.save_indices.assert_called_once()

    def test_incremental_update_no_changes(self):
        """Test incremental update when no changes detected."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = True

        # Mock no changes
        mock_changes = Mock()
        mock_changes.has_changes.return_value = False
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = []  # Mock get_all_files to return empty list
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )

        result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        assert result.files_added == 0
        assert result.files_removed == 0
        assert result.files_modified == 0
        assert result.chunks_added == 0
        assert result.chunks_removed == 0

    def test_incremental_update_with_changes(self):
        """Test incremental update with detected changes."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = True

        # Mock changes
        mock_changes = Mock()
        mock_changes.has_changes.return_value = True
        mock_changes.added = ["new_file.py"]
        mock_changes.removed = ["old_file.py"]
        mock_changes.modified = ["changed_file.py"]
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = [
            "new_file.py",
            "old_file.py",
            "changed_file.py",
        ]
        mock_dag.path_filter = PathFilter(None, None, self.project_path)

        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )
        indexer.change_detector.get_files_to_remove = Mock(
            return_value=["old_file.py", "changed_file.py"]
        )
        indexer.change_detector.get_files_to_reindex = Mock(
            return_value=["new_file.py", "changed_file.py"]
        )

        # Mock batch removal (now enabled by default)
        self.mock_indexer.remove_files = Mock(return_value=10)  # 2 files * 5 chunks

        # Mock successful validation
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))

        # Mock adding new chunks
        mock_chunk = Mock()
        mock_chunk.content = "test content"
        self.mock_chunker.is_supported.return_value = True
        self.mock_chunker.chunk_file.return_value = [mock_chunk]

        first = Mock(chunk_id="a.py:1-2:function:f", metadata={})
        repeat = Mock(chunk_id="a.py:1-2:function:f", metadata={})
        # The write seam drops a repeated chunk id; it is not counted as added.
        self.mock_embedder.embed_chunks.return_value = [first, repeat]

        result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        assert result.files_added == 1
        assert result.files_removed == 1
        assert result.files_modified == 1
        assert result.chunks_removed == 10  # 2 files * 5 chunks each
        assert result.chunks_added == 1

    def test_add_new_chunks_passes_partial_pass_cache_to_embedder(self, tmp_path):
        """_add_new_chunks must resolve the chunk cache and forward pass_kind=INCREMENTAL.

        Regression guard for Fix 3: this embed site previously ran cold every
        time. PassKind.INCREMENTAL matters because a full-pass eviction cap
        here would wrongly collapse a cache built by prior full indexes down
        to this run's handful of live keys — see ChunkEmbeddingCache._evict.

        The embed call now runs through IndexWriteStage.embed_and_attach_metadata
        (shared with the full-index path), so resolve_chunk_cache is patched at
        its call site in search.index_write_stage, not search.incremental_indexer.

        storage_dir must be a real, writable directory: incremental_index now
        takes index_write_lock(storage_dir) around its whole body (H1), which
        mkdir()s it -- a literal "/fake/..." path is unwritable on Linux CI
        (filesystem root) even though it happened to succeed on Windows.
        """
        fake_storage_dir = str(tmp_path / "fake_storage_dir")
        self.mock_indexer.storage_dir = fake_storage_dir
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.has_snapshot.return_value = True

        mock_changes = Mock()
        mock_changes.has_changes.return_value = True
        mock_changes.added = ["new_file.py"]
        mock_changes.removed = []
        mock_changes.modified = []
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = ["new_file.py"]
        mock_dag.path_filter = PathFilter(None, None, self.project_path)

        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )
        indexer.change_detector.get_files_to_remove = Mock(return_value=[])
        indexer.change_detector.get_files_to_reindex = Mock(
            return_value=["new_file.py"]
        )

        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))

        mock_chunk = Mock()
        mock_chunk.content = "test content"
        self.mock_chunker.is_supported.return_value = True
        self.mock_chunker.chunk_file.return_value = [mock_chunk]

        mock_embedding_result = Mock()
        mock_embedding_result.metadata = {}
        self.mock_embedder.embed_chunks.return_value = [mock_embedding_result]

        sentinel_cache = Mock()
        with patch(
            "search.index_write_stage.resolve_chunk_cache",
            return_value=sentinel_cache,
        ) as mock_resolve:
            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        mock_resolve.assert_called_once_with(
            fake_storage_dir, self.mock_embedder, self.mock_indexer
        )
        call_kwargs = self.mock_embedder.embed_chunks.call_args.kwargs
        assert call_kwargs["cache"] is sentinel_cache
        assert call_kwargs["pass_kind"] is PassKind.INCREMENTAL

    def test_error_handling_full_index(self):
        """Test error handling during full index."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

        # Mock no snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = False

        # Mock error during DAG building
        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag_class.side_effect = Exception("DAG build failed")

            result = indexer.incremental_index(str(self.project_path), "test_project")

            assert result.success is False
            assert result.error == "DAG build failed"
            assert result.chunks_added == 0

    def test_error_handling_incremental_update(self):
        """Test error handling during incremental update."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = True

        # Mock error during change detection
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            side_effect=Exception("Change detection failed")
        )

        # Mock recovery also fails
        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag_class.side_effect = Exception("Recovery also failed")

            result = indexer.incremental_index(str(self.project_path), "test_project")

            assert result.success is False
            assert (
                "Change detection failed" in result.error
                or "Recovery also failed" in result.error
            )

    def test_get_indexing_stats(self):
        """Test getting indexing statistics."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock metadata
        mock_metadata = {"project_name": "test_project", "chunks_indexed": 100}
        self.mock_snapshot_manager.load_metadata.return_value = mock_metadata
        self.mock_snapshot_manager.get_snapshot_age.return_value = 300  # 5 minutes
        self.mock_indexer.get_index_size.return_value = 95

        stats = indexer.get_indexing_stats(str(self.project_path))

        assert stats["project_name"] == "test_project"
        assert stats["chunks_indexed"] == 100
        assert stats["current_chunks"] == 95
        assert stats["snapshot_age"] == 300

    def test_get_indexing_stats_no_metadata(self):
        """Test getting stats when no metadata exists."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.load_metadata.return_value = None

        stats = indexer.get_indexing_stats(str(self.project_path))
        assert stats is None

    def test_needs_reindex_no_snapshot(self):
        """Test needs_reindex when no snapshot exists."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.has_snapshot.return_value = False

        assert indexer.needs_reindex(str(self.project_path)) is True

    def test_needs_reindex_old_unchanged_snapshot(self):
        """An old snapshot of an unchanged tree needs no reindex (content-only)."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.has_snapshot.return_value = True
        self.mock_snapshot_manager.get_snapshot_age.return_value = 600  # 10 minutes
        indexer.change_detector.quick_check = Mock(return_value=False)

        assert indexer.needs_reindex(str(self.project_path), max_age_minutes=5) is False

    def test_needs_reindex_fresh_snapshot(self):
        """Test needs_reindex when snapshot is fresh but has changes."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.has_snapshot.return_value = True
        self.mock_snapshot_manager.get_snapshot_age.return_value = 120  # 2 minutes
        indexer.change_detector.quick_check = Mock(return_value=True)

        assert indexer.needs_reindex(str(self.project_path), max_age_minutes=5) is True

    def test_needs_reindex_no_changes(self):
        """Test needs_reindex when no reindexing is needed."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.has_snapshot.return_value = True
        self.mock_snapshot_manager.get_snapshot_age.return_value = 120  # 2 minutes
        indexer.change_detector.quick_check = Mock(return_value=False)

        assert indexer.needs_reindex(str(self.project_path), max_age_minutes=5) is False

    def test_auto_reindex_if_needed_runs_incremental_index(self):
        """auto_reindex_if_needed goes straight to incremental_index.

        Callers reach it only after ``_is_index_stale`` found a change, and
        incremental_index re-detects changes under the write lock (a racing
        writer's reindex makes it a no-op), so a pre-check here would only
        walk the tree a second time.
        """
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        indexer.needs_reindex = Mock(return_value=True)
        indexer.change_detector.quick_check = Mock(return_value=True)

        # Mock successful incremental index
        mock_result = IncrementalIndexResult(
            files_added=5,
            files_removed=0,
            files_modified=0,
            chunks_added=50,
            chunks_removed=0,
            time_taken=1.0,
            success=True,
        )
        indexer.incremental_index = Mock(return_value=mock_result)

        result = indexer.auto_reindex_if_needed(str(self.project_path))

        assert result == mock_result
        indexer.incremental_index.assert_called_once_with(str(self.project_path), None)
        # No duplicate tree walk before the one under the write lock.
        indexer.needs_reindex.assert_not_called()
        indexer.change_detector.quick_check.assert_not_called()

    def test_auto_reindex_if_needed_unchanged_tree_is_noop(self):
        """With nothing changed, the result is the zero result of incremental_index."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        zero = IncrementalIndexResult(
            files_added=0,
            files_removed=0,
            files_modified=0,
            chunks_added=0,
            chunks_removed=0,
            time_taken=0.0,
            success=True,
        )
        indexer.incremental_index = Mock(return_value=zero)

        result = indexer.auto_reindex_if_needed(str(self.project_path))

        assert result.success is True
        assert result.files_added == 0
        assert result.chunks_added == 0

    def test_force_full_reindex(self):
        """Test force full reindex functionality."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

        # Mock components for full index
        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["main.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag_class.return_value = mock_dag

            self.mock_chunker.is_supported.return_value = True
            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.chunk_file.return_value = [mock_chunk]

            mock_embedding_result = Mock()
            mock_embedding_result.metadata = {}
            self.mock_embedder.embed_chunks.return_value = [mock_embedding_result]

            result = indexer.incremental_index(
                str(self.project_path), "test_project", force_full=True
            )

            assert result.success is True
            self.mock_indexer.clear_index.assert_called_once()

    def test_chunking_error_handling(self):
        """Test handling of chunking errors."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

        # Mock no snapshot exists (triggers full index)
        self.mock_snapshot_manager.has_snapshot.return_value = False

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["error_file.py", "good_file.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag.nodes = {}
            mock_dag_class.return_value = mock_dag

            # Mock chunker - one file fails, one succeeds
            def chunker_side_effect(file_path):
                if "error_file" in file_path:
                    raise Exception("Chunking failed")
                else:
                    mock_chunk = Mock()
                    mock_chunk.content = "test content"
                    return [mock_chunk]

            self.mock_chunker.is_supported.return_value = True
            self.mock_chunker.chunk_file.side_effect = chunker_side_effect

            mock_embedding_result = Mock()
            mock_embedding_result.metadata = {}
            self.mock_embedder.embed_chunks.return_value = [mock_embedding_result]

            result = indexer.incremental_index(str(self.project_path), "test_project")

            # Should succeed despite one file failing
            assert result.success is True
            assert result.chunks_added == 1  # Only one file succeeded

    def test_embedding_error_handling(self):
        """Test handling of embedding errors."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

        # Mock no snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = False

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["test_file.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag_class.return_value = mock_dag

            self.mock_chunker.is_supported.return_value = True
            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.chunk_file.return_value = [mock_chunk]

            # Mock embedding failure
            self.mock_embedder.embed_chunks.side_effect = Exception("Embedding failed")

            result = indexer.incremental_index(str(self.project_path), "test_project")

            # Embedding failure is reported as a hard failure — no bogus snapshot
            assert result.success is False
            assert result.error is not None
            assert "Embedding failed" in result.error
            assert result.chunks_added == 0
            self.mock_snapshot_manager.save_snapshot.assert_not_called()

    def test_batch_removal_with_validation(self):
        """Test batch removal with index consistency validation."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = True

        # Mock changes with file removals
        mock_changes = Mock()
        mock_changes.has_changes.return_value = True
        mock_changes.added = []
        mock_changes.removed = ["old_file1.py", "old_file2.py"]
        mock_changes.modified = []
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = ["old_file1.py", "old_file2.py"]
        mock_dag.path_filter = PathFilter(None, None, self.project_path)

        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )
        indexer.change_detector.get_files_to_remove = Mock(
            return_value=["old_file1.py", "old_file2.py"]
        )
        indexer.change_detector.get_files_to_reindex = Mock(return_value=[])

        # Mock batch removal
        self.mock_indexer.remove_files = Mock(return_value=10)  # 2 files * 5 chunks

        # Mock successful validation
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))

        result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        assert result.files_removed == 2
        assert result.chunks_removed == 10  # 2 files * 5 chunks each
        # Verify validation was called
        self.mock_indexer.validate_index_consistency.assert_called_once()

    def test_batch_removal_validation_failure_triggers_full_reindex(self):
        """Test that validation failure triggers full re-index recovery."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

        # Mock snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = True

        # Mock changes with file removals
        mock_changes = Mock()
        mock_changes.has_changes.return_value = True
        mock_changes.added = []
        mock_changes.removed = ["file1.py"]
        mock_changes.modified = []
        mock_dag = Mock()
        mock_dag.path_filter = PathFilter(None, None, self.project_path)

        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )
        indexer.change_detector.get_files_to_remove = Mock(return_value=["file1.py"])
        indexer.change_detector.get_files_to_reindex = Mock(return_value=[])

        # Mock file removal
        self.mock_indexer.remove_files = Mock(return_value=5)

        # Mock FAILED validation on the incremental batch-removal check (index
        # corrupted), then a clean bill of health on the second call -- made by
        # _full_index's own tail check once recovery's clear_index() + reindex
        # has actually rebuilt things. Fix 2/3 wire _full_index's completion to
        # re-validate, so a mock that stayed permanently broken would (correctly)
        # make recovery itself report success=False; this test is about recovery
        # being *triggered* and *succeeding*, not about recovery being unable to
        # fix a still-broken index.
        self.mock_indexer.validate_index_consistency = Mock(
            side_effect=[
                (False, ["FAISS index size mismatch"]),
                (True, []),
            ]
        )

        # Mock full re-index components
        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_full_dag = Mock()
            mock_full_dag.get_all_files.return_value = ["remaining_file.py"]
            mock_full_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag_class.return_value = mock_full_dag

            self.mock_chunker.is_supported.return_value = True
            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.chunk_file.return_value = [mock_chunk]

            mock_embedding_result = Mock()
            mock_embedding_result.metadata = {}
            self.mock_embedder.embed_chunks.return_value = [mock_embedding_result]

            result = indexer.incremental_index(str(self.project_path), "test_project")

            # Should succeed via full re-index recovery
            assert result.success is True
            # Verify clear_index was called (recovery)
            self.mock_indexer.clear_index.assert_called()
            # Verify validation was attempted twice: once by the incremental
            # batch-removal check (which fails and triggers recovery), and once
            # more by _full_index's own tail check once recovery completes.
            assert self.mock_indexer.validate_index_consistency.call_count == 2

    def test_error_recovery_via_full_reindex(self):
        """Test that errors during incremental indexing trigger full re-index recovery."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

        # Mock snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = True

        # Mock change detection that will fail
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            side_effect=RuntimeError("Index corruption detected")
        )

        # Mock successful full re-index
        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["file.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag_class.return_value = mock_dag

            self.mock_chunker.is_supported.return_value = True
            mock_chunk = Mock()
            mock_chunk.content = "test"
            self.mock_chunker.chunk_file.return_value = [mock_chunk]

            mock_embedding_result = Mock()
            mock_embedding_result.metadata = {}
            self.mock_embedder.embed_chunks.return_value = [mock_embedding_result]

            result = indexer.incremental_index(str(self.project_path), "test_project")

            # Should succeed via recovery
            assert result.success is True
            assert result.chunks_added == 1
            # Verify clear_index was called during recovery
            self.mock_indexer.clear_index.assert_called()

    def test_batch_removal_with_multiple_files(self):
        """Test batch removal handles multiple file deletions correctly."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = True

        # Mock changes with many file removals
        files_to_remove = [f"file{i}.py" for i in range(10)]
        mock_changes = Mock()
        mock_changes.has_changes.return_value = True
        mock_changes.added = []
        mock_changes.removed = files_to_remove
        mock_changes.modified = []
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = files_to_remove
        mock_dag.path_filter = PathFilter(None, None, self.project_path)

        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )
        indexer.change_detector.get_files_to_remove = Mock(return_value=files_to_remove)
        indexer.change_detector.get_files_to_reindex = Mock(return_value=[])

        # Mock batch removal returns 30 chunks total (10 files * 3 chunks each)
        self.mock_indexer.remove_files = Mock(return_value=30)

        # Mock successful validation
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))

        result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        assert result.files_removed == 10
        assert result.chunks_removed == 30  # 10 files * 3 chunks each
        # Verify batch removal was called once with all files
        self.mock_indexer.remove_files.assert_called_once_with(
            set(files_to_remove), "test_project"
        )

    def test_recovery_failure_returns_error(self):
        """Test that recovery failure is properly reported."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock snapshot exists
        self.mock_snapshot_manager.has_snapshot.return_value = True

        # Mock incremental indexing failure
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            side_effect=RuntimeError("Original error")
        )

        # Mock full re-index also fails
        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag_class.side_effect = Exception("Recovery failed")

            result = indexer.incremental_index(str(self.project_path), "test_project")

            # Should fail with recovery error (since _full_index catches and returns its own error)
            assert result.success is False
            # The error message will be from _full_index, which returns "Recovery failed"
            assert "Recovery failed" in result.error or "failed" in result.error.lower()

    def test_auto_sync_triggered_when_desync_exceeds_threshold(self):
        """Test auto-sync triggered when desync > 10%."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Mock snapshot exists with changes so auto-sync code is reached
        self.mock_snapshot_manager.has_snapshot.return_value = True

        mock_changes = Mock()
        mock_changes.has_changes.return_value = True
        mock_changes.added = []
        mock_changes.removed = []
        mock_changes.modified = ["modified.py"]  # At least one change
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = ["modified.py"]
        mock_dag.path_filter = PathFilter(None, None, self.project_path)
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )

        # Mock chunking and embedding
        self.mock_chunker.is_supported.return_value = True
        mock_chunk = Mock()
        mock_chunk.content = "test content"
        self.mock_chunker.chunk_file.return_value = [mock_chunk]

        mock_embedding_result = Mock()
        mock_embedding_result.metadata = {}
        self.mock_embedder.embed_chunks.return_value = [mock_embedding_result]

        # Mock resync_if_desynced to report significant desync (>10%)
        self.mock_indexer.resync_if_desynced.return_value = (True, 100)
        # Prevent the incremental path from failing at index consistency check
        self.mock_indexer.validate_index_consistency.return_value = (True, [])

        result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        assert result.bm25_resynced is True
        assert result.bm25_resync_count == 100
        self.mock_indexer.resync_if_desynced.assert_called_once_with("INCREMENTAL")

    def test_auto_sync_not_triggered_when_desync_below_threshold(self):
        """Test auto-sync NOT triggered when desync < 10%."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.has_snapshot.return_value = True

        mock_changes = Mock()
        mock_changes.has_changes.return_value = False
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = []
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )

        # setUp default: resync_if_desynced returns (False, 0); no changes → early-exit

        result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        assert result.bm25_resynced is False
        assert result.bm25_resync_count == 0
        self.mock_indexer.resync_if_desynced.assert_not_called()

    def test_auto_sync_not_triggered_when_counts_equal(self):
        """Test auto-sync NOT triggered when BM25 and dense counts are equal."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.has_snapshot.return_value = True

        mock_changes = Mock()
        mock_changes.has_changes.return_value = False
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = []
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )

        # setUp default: resync_if_desynced returns (False, 0); no changes → early-exit

        result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        assert result.bm25_resynced is False
        assert result.bm25_resync_count == 0
        self.mock_indexer.resync_if_desynced.assert_not_called()

    def test_filter_persistence_in_full_index(self):
        """Test that filters are preserved when _full_index is triggered."""
        # Create indexer WITH filters
        include_dirs = ["src/", "lib/"]
        exclude_dirs = ["tests/", "benchmarks/"]
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            include_dirs=include_dirs,
            exclude_dirs=exclude_dirs,
            resource_refresher=NullResourceRefresher(),
        )

        # Real files under the include targets. MerkleDAG is NOT mocked in
        # this test (it exercises the real DAG's directory_filter), and the
        # PathFilter hard-fail (all_includes_unmatched) now aborts full
        # indexing if every include pattern matches zero real files — so at
        # least one file per pattern must exist on disk for the walk to find.
        (self.project_path / "src").mkdir(parents=True)
        (self.project_path / "src" / "main.py").write_text("x = 1")
        (self.project_path / "lib").mkdir(parents=True)
        (self.project_path / "lib" / "utils.py").write_text("y = 2")

        # Mock that no snapshot exists (triggers full index path)
        self.mock_snapshot_manager.has_snapshot.return_value = False

        # Mock chunker/embedder so the real MerkleDAG's discovered files can
        # be "chunked" and "embedded" without touching real file contents.
        self.mock_chunker.is_supported.return_value = True
        mock_chunk = Mock()
        mock_chunk.content = "test content"
        self.mock_chunker.chunk_file.return_value = [mock_chunk]
        self.mock_embedder.embed_chunks.side_effect = lambda chunks, **kwargs: [
            Mock(metadata={}) for _ in chunks
        ]

        # Mock save_snapshot to verify filters are saved
        saved_dag = None

        def capture_dag(dag, metadata):
            nonlocal saved_dag
            saved_dag = dag

        self.mock_snapshot_manager.save_snapshot = Mock(side_effect=capture_dag)

        # Trigger full index via incremental_index
        result = indexer.incremental_index(str(self.project_path), "test_project")

        # Verify operation succeeded
        assert result.success is True

        # Verify the indexer retained filters
        assert indexer.include_dirs == include_dirs
        assert indexer.exclude_dirs == exclude_dirs

        # Verify the DAG was created with filters
        assert saved_dag is not None
        assert saved_dag.directory_filter is not None
        assert saved_dag.directory_filter.include_dirs == include_dirs
        assert saved_dag.directory_filter.exclude_dirs == exclude_dirs

    def test_filter_recovery_from_snapshot_in_full_index(self):
        """Test that filters are recovered from snapshot if not passed to indexer."""
        from search.filters import DirectoryFilter

        # Create indexer WITHOUT filters
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            include_dirs=None,  # No filters passed!
            exclude_dirs=None,
            resource_refresher=NullResourceRefresher(),
        )

        # Create a mock snapshot WITH filters
        include_dirs = ["src/", "lib/"]
        exclude_dirs = ["tests/"]
        mock_dag = Mock()
        mock_dag.directory_filter = DirectoryFilter(include_dirs, exclude_dirs)

        self.mock_snapshot_manager.load_snapshot.return_value = mock_dag
        self.mock_snapshot_manager.has_snapshot.return_value = (
            False  # Triggers full index
        )

        # Real files under the recovered include targets. The NEW DAG built
        # by _full_index (after recovering include_dirs/exclude_dirs from
        # the mock snapshot above) is a real, unmocked MerkleDAG — the
        # PathFilter hard-fail (all_includes_unmatched) aborts full indexing
        # if every include pattern matches zero real files.
        (self.project_path / "src").mkdir(parents=True)
        (self.project_path / "src" / "main.py").write_text("x = 1")
        (self.project_path / "lib").mkdir(parents=True)
        (self.project_path / "lib" / "utils.py").write_text("y = 2")

        self.mock_chunker.is_supported.return_value = True
        mock_chunk = Mock()
        mock_chunk.content = "test content"
        self.mock_chunker.chunk_file.return_value = [mock_chunk]
        self.mock_embedder.embed_chunks.side_effect = lambda chunks, **kwargs: [
            Mock(metadata={}) for _ in chunks
        ]

        # Mock save_snapshot
        saved_dag = None

        def capture_dag(dag, metadata):
            nonlocal saved_dag
            saved_dag = dag

        self.mock_snapshot_manager.save_snapshot = Mock(side_effect=capture_dag)

        # Trigger full index
        result = indexer.incremental_index(str(self.project_path), "test_project")

        # Verify operation succeeded
        assert result.success is True

        # Verify filters were recovered from snapshot
        assert indexer.include_dirs == include_dirs
        assert indexer.exclude_dirs == exclude_dirs

        # Verify the new DAG was created with recovered filters
        assert saved_dag is not None
        assert saved_dag.directory_filter is not None
        assert saved_dag.directory_filter.include_dirs == include_dirs
        assert saved_dag.directory_filter.exclude_dirs == exclude_dirs

    def _mock_dependency_only_path_filter(
        self,
        only_dependency_paths_matched: bool,
        all_includes_unmatched: bool = False,
        dependency_segments=None,
    ) -> Mock:
        """Build a Mock standing in for dag.path_filter, configured for the
        _full_index guard-precedence tests below. Mocking the predicate
        methods directly (rather than exercising a real PathFilter) tests
        the guard's *wiring* into _full_index -- the predicates' own logic
        is covered by test_dir_patterns.py::TestPatternClassification."""
        mock_path_filter = Mock()
        mock_path_filter.unmatched_patterns.return_value = []
        mock_path_filter.all_includes_unmatched.return_value = all_includes_unmatched
        mock_path_filter.should_index_file.return_value = True
        mock_path_filter.only_dependency_paths_matched.return_value = (
            only_dependency_paths_matched
        )
        mock_path_filter.dependency_segments.return_value = (
            dependency_segments
            if dependency_segments is not None
            else ["venv", "site-packages"]
        )
        return mock_path_filter

    def test_full_index_aborts_when_only_dependency_paths_matched(self):
        """Backstop guard: a narrowing include list (or include_exclusive)
        that resolves entirely inside a dependency tree must hard-abort
        _full_index BEFORE delete_snapshot/clear_index run -- this is the
        survival property the guard exists for (see incremental_indexer.py
        _full_index, between the all_includes_unmatched check and
        delete_snapshot)."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            include_dirs=["site-packages/torch"],
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = False

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = [
                "venv/Lib/site-packages/torch/mod.py"
            ]
            mock_dag.path_filter = self._mock_dependency_only_path_filter(
                only_dependency_paths_matched=True,
                dependency_segments=["venv", "site-packages"],
            )
            mock_dag_class.return_value = mock_dag
            self.mock_chunker.is_supported.return_value = True

            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is False
        assert "dependency tree" in result.error
        assert "include_exclusive=True" in result.error
        self.mock_snapshot_manager.delete_snapshot.assert_not_called()
        self.mock_indexer.clear_index.assert_not_called()

    def test_full_index_locked_metadata_keeps_snapshot_and_logs_no_traceback(
        self, caplog
    ):
        """A locked metadata.db aborts the clear as a no-op, so the old Merkle
        snapshot must still exist afterwards (delete_snapshot runs only once
        clear_index has succeeded), and the failure is reported as one clean
        error line -- no traceback -- with the message passed through verbatim.
        """
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = False
        message = "Cannot rebuild the index: metadata.db is open in another process."
        self.mock_indexer.clear_index.side_effect = IndexFilesInUseError(message)

        with (
            patch("search.incremental_indexer.MerkleDAG") as mock_dag_class,
            caplog.at_level("ERROR", logger="search.incremental_indexer"),
        ):
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["a.py"]
            mock_dag.path_filter = self._mock_dependency_only_path_filter(
                only_dependency_paths_matched=False
            )
            mock_dag_class.return_value = mock_dag
            self.mock_chunker.is_supported.return_value = True

            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is False
        assert result.error == message
        self.mock_snapshot_manager.delete_snapshot.assert_not_called()
        failure_records = [r for r in caplog.records if message in r.getMessage()]
        assert failure_records, "the clear failure must be logged"
        assert all(r.exc_info is None for r in failure_records), (
            "a known, user-actionable condition must not dump a traceback"
        )

    def test_full_index_partial_clear_lock_drops_snapshot(self):
        """A lock hit after part of the index was deleted leaves an incomplete
        index. The old Merkle snapshot must go too, or the next run diffs
        against it, finds no changes and reports success on that index."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = False
        self.mock_indexer.clear_index.side_effect = files_in_use_error(
            self.project_path / "metadata.db", index_changed=True
        )

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["a.py"]
            mock_dag.path_filter = self._mock_dependency_only_path_filter(
                only_dependency_paths_matched=False
            )
            mock_dag_class.return_value = mock_dag
            self.mock_chunker.is_supported.return_value = True

            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is False
        assert "The index is now incomplete." in result.error
        self.mock_snapshot_manager.delete_snapshot.assert_called_once_with(
            str(self.project_path)
        )

    def test_full_index_deletes_snapshot_only_after_clear_succeeds(self):
        """Order guard for the reorder above: on the success path the snapshot
        is still deleted, and only after clear_index has run."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = False
        order: list[str] = []
        self.mock_indexer.clear_index.side_effect = lambda: order.append("clear")
        self.mock_snapshot_manager.delete_snapshot.side_effect = lambda *_a, **_k: (
            order.append("delete_snapshot")
        )

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["a.py"]
            mock_dag.path_filter = self._mock_dependency_only_path_filter(
                only_dependency_paths_matched=False
            )
            mock_dag_class.return_value = mock_dag
            self.mock_chunker.is_supported.return_value = True

            indexer.incremental_index(str(self.project_path), "test_project")

        assert order[:2] == ["clear", "delete_snapshot"]

    def test_full_index_snapshot_delete_failure_reports_incomplete_index(self, caplog):
        """The snapshot is deleted AFTER clear_index. If that delete fails, the
        index is already empty while the old snapshot stays, and a later
        normal run would find "no changes" on an empty index. The failure must
        therefore say the index is incomplete and name a force reindex."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = False
        self.mock_snapshot_manager.get_snapshot_path.return_value = Path(
            "snapshots/proj_snapshot.json"
        )
        self.mock_snapshot_manager.delete_snapshot.side_effect = lock_violation(
            "snapshots/proj_snapshot.json"
        )

        with (
            patch("search.incremental_indexer.MerkleDAG") as mock_dag_class,
            caplog.at_level("ERROR", logger="search.incremental_indexer"),
        ):
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["a.py"]
            mock_dag.path_filter = self._mock_dependency_only_path_filter(
                only_dependency_paths_matched=False
            )
            mock_dag_class.return_value = mock_dag
            self.mock_chunker.is_supported.return_value = True

            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is False
        assert "proj_snapshot.json" in result.error
        assert "incomplete" in result.error
        assert "force reindex" in result.error
        self.mock_indexer.clear_index.assert_called_once()
        assert "Traceback" not in caplog.text
        assert all(r.exc_info is None for r in caplog.records)

    def test_full_index_all_includes_unmatched_takes_precedence(self):
        """all_includes_unmatched (a typo'd/absent pattern) is checked first
        and gives a more specific error than the dependency-only guard --
        the guard must not even be consulted once that abort has already
        fired."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            include_dirs=["nonexistent_dir"],
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = False

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = []
            mock_dag.path_filter = self._mock_dependency_only_path_filter(
                only_dependency_paths_matched=True,
                all_includes_unmatched=True,
            )
            mock_dag_class.return_value = mock_dag
            self.mock_chunker.is_supported.return_value = True

            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is False
        assert "matched 0 files" in result.error
        assert "dependency tree" not in result.error
        mock_dag.path_filter.only_dependency_paths_matched.assert_not_called()
        self.mock_snapshot_manager.delete_snapshot.assert_not_called()
        self.mock_indexer.clear_index.assert_not_called()

    def test_full_index_include_exclusive_downgrades_guard_to_warning(self):
        """include_exclusive=True is the deliberate override: the guard must
        still fire (log a warning) but let indexing proceed rather than
        aborting."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            include_dirs=["site-packages/torch"],
            include_exclusive=True,
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = False

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = [
                "venv/Lib/site-packages/torch/mod.py"
            ]
            mock_dag.path_filter = self._mock_dependency_only_path_filter(
                only_dependency_paths_matched=True,
                dependency_segments=["venv", "site-packages"],
            )
            mock_dag_class.return_value = mock_dag
            self.mock_chunker.is_supported.return_value = True
            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.chunk_file.return_value = [mock_chunk]
            self.mock_embedder.embed_chunks.side_effect = lambda chunks, **kwargs: [
                Mock(metadata={}) for _ in chunks
            ]

            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        self.mock_snapshot_manager.delete_snapshot.assert_called_once_with(
            str(self.project_path)
        )
        self.mock_indexer.clear_index.assert_called_once()

    def test_incremental_path_never_applies_dependency_only_guard(self):
        """The guard lives in _full_index only -- _add_new_chunks (the
        incremental path) legitimately sees dependency-only file sets after
        e.g. a `pip install`, and must never consult
        only_dependency_paths_matched at all."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        self.mock_snapshot_manager.has_snapshot.return_value = True

        mock_changes = Mock()
        mock_changes.has_changes.return_value = True
        mock_changes.added = ["venv/Lib/site-packages/torch/mod.py"]
        mock_changes.removed = []
        mock_changes.modified = []
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = ["venv/Lib/site-packages/torch/mod.py"]
        mock_dag.path_filter = self._mock_dependency_only_path_filter(
            only_dependency_paths_matched=True,
        )

        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )
        indexer.change_detector.get_files_to_remove = Mock(return_value=[])
        indexer.change_detector.get_files_to_reindex = Mock(
            return_value=["venv/Lib/site-packages/torch/mod.py"]
        )

        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))

        mock_chunk = Mock()
        mock_chunk.content = "test content"
        self.mock_chunker.is_supported.return_value = True
        self.mock_chunker.chunk_file.return_value = [mock_chunk]

        mock_embedding_result = Mock()
        mock_embedding_result.metadata = {}
        self.mock_embedder.embed_chunks.return_value = [mock_embedding_result]

        result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        mock_dag.path_filter.only_dependency_paths_matched.assert_not_called()

    def test_write_pipeline_rebound_after_resource_refresh(self):
        """IndexWriteStage must use the freshly acquired embedder/indexer after
        the resource refresher swaps them in — not the original stale ones."""
        fresh_embedder = Mock()
        fresh_embedding_result = Mock()
        fresh_embedding_result.metadata = {}
        fresh_embedder.embed_chunks.return_value = [fresh_embedding_result]
        fresh_indexer = Mock()
        fresh_indexer.resync_if_desynced.return_value = (False, 0)
        # _full_index's tail consults self.indexer (the fresh one, post-swap) via
        # _consistency_target() -- give it the same clean default as self.mock_indexer.
        fresh_indexer.validate_index_consistency = Mock(return_value=(True, []))

        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=_SwappingRefresher(fresh_embedder, fresh_indexer),
        )

        self.mock_snapshot_manager.has_snapshot.return_value = False

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["main.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag_class.return_value = mock_dag

            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.is_supported.return_value = True
            self.mock_chunker.chunk_file.return_value = [mock_chunk]

            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        # Fresh embedder must have been used — stale one must NOT
        fresh_embedder.embed_chunks.assert_called()
        self.mock_embedder.embed_chunks.assert_not_called()
        # Fresh indexer received the embeddings — stale one must NOT
        fresh_indexer.add_embeddings.assert_called()
        self.mock_indexer.add_embeddings.assert_not_called()

    def teardown_method(self):
        """Clean up test fixtures."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)


class TestConsistencyTarget:
    """_consistency_target() resolution and its wiring into _full_index.

    Regression coverage for the bug found while diagnosing the community-summary
    chunk_id collision: self.indexer is declared CodeIndexManager in type hints
    but is a HybridSearcher in production (mcp_server/tools/index_handlers.py),
    which has no validate_index_consistency method — only its .dense_index
    (a CodeIndexManager) does. The old unguarded call site was dead code on
    every production path; _consistency_target() resolves the right object.
    """

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.project_path = Path(self.temp_dir) / "test_project"
        self.project_path.mkdir(parents=True, exist_ok=True)
        (self.project_path / "main.py").write_text("def main(): pass")

        self.mock_indexer = Mock()
        self.mock_indexer.resync_if_desynced.return_value = (False, 0)
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))
        self.mock_embedder = Mock()
        self.mock_chunker = Mock()
        self.mock_snapshot_manager = Mock()

    def teardown_method(self):
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_consistency_target_resolves_through_hybrid_searcher_shaped_indexer(self):
        """Locks down the original bug. A plain MagicMock/Mock would NOT catch a
        regression here, because hasattr() is unconditionally True on one — that
        is exactly how the dead branch stayed invisible in every prior test.
        spec=HybridSearcher makes the attribute that's genuinely absent in
        production genuinely absent here too."""
        from search.hybrid_searcher import HybridSearcher
        from search.indexer import CodeIndexManager

        hybrid_like = Mock(spec=HybridSearcher)
        hybrid_like.dense_index = Mock(spec=CodeIndexManager)
        hybrid_like.dense_index.validate_index_consistency = Mock(
            return_value=(True, [])
        )

        indexer = IncrementalIndexer(
            indexer=hybrid_like,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        # Sanity check the fixture actually shapes like production: HybridSearcher
        # itself has no validate_index_consistency, only dense_index does.
        assert not hasattr(hybrid_like, "validate_index_consistency")
        assert hasattr(hybrid_like.dense_index, "validate_index_consistency")

        target = indexer._consistency_target()

        assert target is hybrid_like.dense_index

    def test_consistency_target_uses_indexer_directly_when_it_has_the_method(self):
        """Under most existing tests self.indexer is a bare CodeIndexManager
        stand-in (has validate_index_consistency itself) -- _consistency_target
        must not detour through .dense_index in that case."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        target = indexer._consistency_target()

        assert target is self.mock_indexer

    def test_full_index_validation_failure_marks_result_failed(self):
        """Fix 2: _full_index's tail now actually re-validates. Before this fix
        the check was dead code (hasattr false on the real HybridSearcher shape)
        so a corrupted index would still come back success=True."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

        self.mock_snapshot_manager.has_snapshot.return_value = False
        # Production wording (indexer.py's validate_index_consistency, check 1):
        # a prior version of this mock used "metadata rows (10) != ..." here,
        # a string no production code ever emits — so this test was green
        # while exercising zero characters of the real check-4 orphan-surplus
        # path. Using the FAISS-size-mismatch form (check 1, never prunable)
        # keeps this test about "validation failure fails the run", while
        # TestFullIndexOrphanSelfHeal below covers the actual check-4 wording
        # and its self-heal prune path.
        self.mock_indexer.validate_index_consistency = Mock(
            return_value=(False, ["FAISS index size (10) != chunk_ids length (11)"])
        )

        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["main.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag_class.return_value = mock_dag

            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.is_supported.return_value = True
            self.mock_chunker.chunk_file.return_value = [mock_chunk]

            mock_embedding_result = Mock()
            mock_embedding_result.metadata = {}
            self.mock_embedder.embed_chunks.return_value = [mock_embedding_result]

            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is False
        assert result.error is not None
        assert "FAISS index size (10) != chunk_ids length (11)" in result.error


class TestFullIndexOrphanSelfHeal:
    """Regression tests for the full-index self-heal prune (docs/adr/0025's
    2026-08-31 amendment): after a full index, metadata must equal chunk_ids
    by construction, so if check 4's metadata-surplus message is the *only*
    consistency issue, checks 1-3 have already proven the FAISS/chunk_ids
    side intact and the surplus rows are provably stale debris from a prior
    generation surviving a clear (the voro-engine incident: 148 pre-rename
    cito_* rows survived a reported-successful force-full clear).

    Exercises the guard predicate and the prune-and-revalidate helper
    directly against a real CodeIndexManager (real metadata store, real
    FAISS index) — the smallest seam that touches genuine storage state
    without driving the full chunk/embed/write pipeline.
    """

    @staticmethod
    def _make_indexer_with(manager):
        return IncrementalIndexer(
            indexer=manager,
            embedder=Mock(),
            chunker=Mock(),
            snapshot_manager=Mock(),
        )

    def test_sole_orphan_surplus_issue_is_recognized(self):
        issues = [
            "Metadata database size (602) != chunk_ids length (454); "
            "148 orphaned row(s) across 1 file(s): a.py:1-2:function:f"
        ]
        assert IncrementalIndexer._is_sole_orphan_surplus_issue(issues)

    def test_non_surplus_or_multiple_issues_are_not_treated_as_prunable(self):
        # Check 1's wording, never prunable.
        assert not IncrementalIndexer._is_sole_orphan_surplus_issue(
            ["FAISS index size (10) != chunk_ids length (11)"]
        )
        # Surplus present, but not the *only* issue — checks 1-3 have not
        # proven the FAISS/chunk_ids side intact, so pruning must decline.
        assert not IncrementalIndexer._is_sole_orphan_surplus_issue(
            [
                "FAISS index size (10) != chunk_ids length (11)",
                "Metadata database size (12) != chunk_ids length (11); "
                "1 orphaned row(s) across 1 file(s): x.py:1-1:function:g",
            ]
        )

    def test_prune_and_revalidate_clears_orphans_and_succeeds(self, tmp_path):
        import numpy as np

        from search.indexer import CodeIndexManager

        storage_dir = tmp_path / "index"
        storage_dir.mkdir()
        manager = CodeIndexManager(storage_dir=str(storage_dir))

        embeddings = np.random.RandomState(0).randn(1, 8).astype(np.float32)
        manager._faiss_index.create(8)
        manager._faiss_index.add(embeddings, ["a.py:1-2:function:f"])
        manager.metadata_store.set("a.py:1-2:function:f", 0, {"relative_path": "a.py"})
        # Orphan from a previous generation — no corresponding chunk_id,
        # mirroring the pre-rename cito_* rows found in the real incident.
        manager.metadata_store.set(
            "old.py:1-2:function:cito_old", 99, {"relative_path": "old.py"}
        )
        manager.metadata_store.commit()

        is_valid, issues = manager.validate_index_consistency()
        assert not is_valid
        assert IncrementalIndexer._is_sole_orphan_surplus_issue(issues)

        indexer = self._make_indexer_with(manager)
        is_valid, issues = indexer._prune_orphaned_metadata_and_revalidate(manager)

        assert is_valid, issues
        assert len(manager.metadata_store) == 1
        assert manager.metadata_store.get("old.py:1-2:function:cito_old") is None
        assert manager.metadata_store.get("a.py:1-2:function:f") is not None

    def test_prune_guard_declines_when_faiss_side_also_broken(self, tmp_path):
        import numpy as np

        from search.indexer import CodeIndexManager

        storage_dir = tmp_path / "index"
        storage_dir.mkdir()
        manager = CodeIndexManager(storage_dir=str(storage_dir))

        embeddings = np.random.RandomState(0).randn(2, 8).astype(np.float32)
        manager._faiss_index.create(8)
        manager._faiss_index.add(
            embeddings, ["a.py:1-2:function:f", "b.py:1-2:function:g"]
        )
        manager.metadata_store.set("a.py:1-2:function:f", 0, {"relative_path": "a.py"})
        manager.metadata_store.set("b.py:1-2:function:g", 1, {"relative_path": "b.py"})
        # Also a surplus orphan, so check 4 fires too.
        manager.metadata_store.set(
            "old.py:1-2:function:cito_old", 99, {"relative_path": "old.py"}
        )
        manager.metadata_store.commit()
        # White-box: desync chunk_ids from the FAISS vectors that were just
        # added, so check 1 also fires alongside check 4's surplus.
        manager._faiss_index._chunk_ids = ["a.py:1-2:function:f"]

        is_valid, issues = manager.validate_index_consistency()
        assert not is_valid
        assert len(issues) > 1
        assert not IncrementalIndexer._is_sole_orphan_surplus_issue(issues), (
            "must not attempt pruning when checks 1-3 have not already "
            "proven the FAISS/chunk_ids side intact"
        )
        assert len(manager.metadata_store) == 3, "nothing pruned"


class TestBoundedRecovery:
    """_attempt_recovery is bounded by an on-disk marker file, not an instance
    counter, because IncrementalIndexer is constructed fresh per MCP request
    (see _recovery_marker_path's docstring) — a counter on self would reset
    every call and never trip. This is the regression coverage for the "62
    consecutive recovery attempts" incident: once a recovery attempt itself
    fails, further automatic recovery must stop and name cleanup_resources
    instead of retrying against the same held file handle forever.
    """

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.project_path = Path(self.temp_dir) / "test_project"
        self.project_path.mkdir(parents=True, exist_ok=True)
        self.storage_dir = Path(self.temp_dir) / "index"
        self.storage_dir.mkdir(parents=True, exist_ok=True)

        self.mock_indexer = Mock()
        self.mock_indexer.storage_dir = str(self.storage_dir)
        self.mock_indexer.resync_if_desynced.return_value = (False, 0)
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))
        self.mock_embedder = Mock()
        self.mock_chunker = Mock()
        self.mock_snapshot_manager = Mock()

    def teardown_method(self):
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @property
    def marker_path(self) -> Path:
        return self.storage_dir / "index_recovery_failed.marker"

    def test_recovery_failure_writes_marker_and_names_cleanup_resources(self):
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )
        self.mock_indexer.clear_index = Mock(
            side_effect=PermissionError("metadata.db locked")
        )

        result = indexer._attempt_recovery(
            "original failure",
            str(self.project_path),
            "test_project",
            time.time(),
        )

        assert result.success is False
        assert "cleanup_resources" in result.error
        assert self.marker_path.exists(), (
            "a failed recovery attempt must leave a durable marker — an "
            "in-memory counter would reset on the next request"
        )

    def test_recovery_lock_error_is_one_clean_message_and_still_writes_marker(
        self, caplog
    ):
        """A locked index file during recovery is reported as the lock
        message itself -- not wrapped in "Original: ..., Recovery: ..." -- with
        no traceback in the log. The marker is still written so the next
        request does not retry against the same lock."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )
        message = "Cannot rebuild the index: metadata.db is open in another process."
        self.mock_indexer.clear_index = Mock(side_effect=IndexFilesInUseError(message))

        with caplog.at_level("ERROR", logger="search.incremental_indexer"):
            result = indexer._attempt_recovery(
                "original failure",
                str(self.project_path),
                "test_project",
                time.time(),
            )

        assert result.success is False
        assert result.error == message
        assert "Original:" not in result.error
        assert self.marker_path.exists()
        assert "Traceback" not in caplog.text
        assert all(r.exc_info is None for r in caplog.records)

    def test_incremental_run_lock_error_skips_recovery(self, caplog):
        """The incremental path used to answer any failure by clearing the
        index and re-running it as a full index. A locked file would hit the
        same lock again, so it returns the lock message and skips recovery."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = True
        message = "Cannot rebuild the index: metadata.db is open in another process."

        with (
            patch.object(
                IncrementalIndexer,
                "detect_changes",
                side_effect=IndexFilesInUseError(message),
            ),
            patch.object(IncrementalIndexer, "_attempt_recovery") as mock_recovery,
            caplog.at_level("ERROR", logger="search.incremental_indexer"),
        ):
            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is False
        assert result.error == message
        mock_recovery.assert_not_called()
        assert "Traceback" not in caplog.text

    def _incremental_run_hitting(self, error: IndexFilesInUseError):
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )
        self.mock_snapshot_manager.has_snapshot.return_value = True
        with patch.object(IncrementalIndexer, "detect_changes", side_effect=error):
            return indexer.incremental_index(str(self.project_path), "test_project")

    def test_incremental_run_partial_clear_lock_drops_snapshot(self):
        """Same partial-clear rule on the incremental path: a lock error that
        left part of the index deleted also drops the Merkle snapshot."""
        result = self._incremental_run_hitting(
            files_in_use_error(self.project_path / "bm25", index_changed=True)
        )

        assert result.success is False
        self.mock_snapshot_manager.delete_snapshot.assert_called_once_with(
            str(self.project_path)
        )

    def test_incremental_run_unchanged_index_lock_keeps_snapshot(self):
        """A lock error before anything was deleted leaves the index whole, so
        its snapshot is still accurate and must stay."""
        result = self._incremental_run_hitting(
            files_in_use_error(self.project_path / "metadata.db", index_changed=False)
        )

        assert result.success is False
        self.mock_snapshot_manager.delete_snapshot.assert_not_called()

    def _recovery_hitting(self, error: IndexFilesInUseError):
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )
        self.mock_indexer.clear_index = Mock(side_effect=error)
        return indexer._attempt_recovery(
            "original failure", str(self.project_path), "test_project", time.time()
        )

    def test_recovery_partial_clear_lock_drops_snapshot(self):
        """Recovery clears the index first; a lock hit part-way through that
        clear drops the Merkle snapshot as well."""
        result = self._recovery_hitting(
            files_in_use_error(self.project_path / "bm25", index_changed=True)
        )

        assert result.success is False
        self.mock_snapshot_manager.delete_snapshot.assert_called_once_with(
            str(self.project_path)
        )

    def test_recovery_unchanged_index_lock_keeps_snapshot(self):
        result = self._recovery_hitting(
            files_in_use_error(self.project_path / "metadata.db", index_changed=False)
        )

        assert result.success is False
        self.mock_snapshot_manager.delete_snapshot.assert_not_called()

    def _run_full_index(self, *, success: bool, error: str | None = None):
        """Drive the real _full_index to its return with the write stage mocked.

        The stage class is patched, not the instance attribute: _full_index
        calls _build_write_pipeline() again after the resource refresher, which
        would replace an instance attribute set here.
        """
        self.mock_snapshot_manager.has_snapshot.return_value = False
        stage_result = IncrementalIndexResult(
            success=success,
            error=error,
            files_added=0,
            files_removed=0,
            files_modified=0,
            chunks_added=0,
            chunks_removed=0,
            time_taken=0.0,
        )
        with (
            patch("search.incremental_indexer.IndexWriteStage") as mock_stage_class,
            patch("search.incremental_indexer.MerkleDAG") as mock_dag_class,
            patch.object(IncrementalIndexer, "_chunk_files_parallel", return_value=[]),
        ):
            mock_stage_class.return_value.run.return_value = stage_result
            indexer = IncrementalIndexer(
                indexer=self.mock_indexer,
                embedder=self.mock_embedder,
                chunker=self.mock_chunker,
                snapshot_manager=self.mock_snapshot_manager,
                resource_refresher=NullResourceRefresher(),
            )
            indexer._summary_stage = Mock()
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["main.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag.nodes = {}
            mock_dag_class.return_value = mock_dag
            self.mock_chunker.is_supported.return_value = True

            return indexer.incremental_index(str(self.project_path), "test_project")

    def test_successful_full_index_clears_the_recovery_marker(self):
        """The marker blocks automatic recovery while a file is held. A full
        index that succeeds proves the hold is gone, so it must remove the
        marker; nothing else can (recovery is skipped while it exists)."""
        self.marker_path.write_text("Original: x\nRecovery: y\nTimestamp: 0\n")

        result = self._run_full_index(success=True)

        assert result.success is True
        assert not self.marker_path.exists()

    def test_failed_full_index_keeps_the_recovery_marker(self):
        self.marker_path.write_text("Original: x\nRecovery: y\nTimestamp: 0\n")

        result = self._run_full_index(success=False, error="embedding failed")

        assert result.success is False
        assert self.marker_path.exists(), (
            "a full index that failed proves nothing about the lock, so the "
            "marker must stay"
        )

    def test_recovery_short_circuits_when_marker_already_present(self):
        self.marker_path.write_text("Original: x\nRecovery: y\nTimestamp: 0\n")
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )
        self.mock_indexer.clear_index = Mock()

        result = indexer._attempt_recovery(
            "original failure",
            str(self.project_path),
            "test_project",
            time.time(),
        )

        assert result.success is False
        assert "cleanup_resources" in result.error
        # The fix named must be one that works: recovery is skipped while the
        # marker exists, so it can never be what removes the marker.
        assert "force reindex" in result.error
        assert "successful recovery removes" not in result.error
        # a prior marker must block retrying clear_index() against the same
        # held handle, not just report the same error after retrying
        self.mock_indexer.clear_index.assert_not_called()

    def test_successful_recovery_clears_a_marker_left_by_the_attempt(self):
        """Defensive cleanup: _attempt_recovery clears any marker present
        after a successful clear_index()/_full_index() pair, even though the
        normal case never sees one appear mid-attempt (the top-of-method
        check already short-circuits a pre-existing marker). Simulates the
        marker being (re)written during the attempt to lock down that the
        success path still sweeps it."""
        indexer = IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

        def _clear_index_and_leave_a_marker():
            self.marker_path.write_text("stale from a concurrent attempt")

        self.mock_indexer.clear_index = Mock(
            side_effect=_clear_index_and_leave_a_marker
        )
        successful_result = IncrementalIndexResult(
            success=True,
            files_added=0,
            files_removed=0,
            files_modified=0,
            chunks_added=0,
            chunks_removed=0,
            time_taken=0.0,
        )
        with patch.object(
            IncrementalIndexer, "_full_index", return_value=successful_result
        ):
            result = indexer._attempt_recovery(
                "original failure",
                str(self.project_path),
                "test_project",
                time.time(),
            )

        assert result.success is True
        assert not self.marker_path.exists(), (
            "a successful recovery must clear the marker so a future "
            "genuine failure can retry once, not stay permanently blocked"
        )


class TestParallelChunking:
    """Test parallel file chunking functionality."""

    def setup_method(self):
        """Set up test fixtures."""
        self.temp_dir = tempfile.mkdtemp()
        self.project_path = Path(self.temp_dir) / "test_project"
        self.project_path.mkdir(parents=True, exist_ok=True)

        # Create multiple test files
        self.test_files = {
            "file1.py": "def func1(): pass",
            "file2.py": "def func2(): pass",
            "file3.py": "def func3(): pass",
            "file4.py": "def func4(): pass",
            "file5.py": "def func5(): pass",
        }

        for filename, content in self.test_files.items():
            (self.project_path / filename).write_text(content)

    def test_chunk_files_parallel_enabled(self):
        """Test parallel chunking when enabled."""
        # Create indexer with mocked components
        mock_indexer = Mock()
        mock_embedder = Mock()
        mock_snapshot_manager = Mock()

        indexer = IncrementalIndexer(
            indexer=mock_indexer,
            embedder=mock_embedder,
            chunker=None,  # Use real chunker
            snapshot_manager=mock_snapshot_manager,
        )
        indexer.enable_parallel_chunking = True
        indexer.max_chunking_workers = 2

        file_paths = list(self.test_files.keys())

        # Chunk files
        chunks = indexer._chunk_files_parallel(str(self.project_path), file_paths)

        # Verify all files were chunked
        assert len(chunks) >= len(file_paths)
        assert all(isinstance(chunk, object) for chunk in chunks)

    def test_chunk_files_parallel_disabled(self):
        """Test sequential chunking when parallel is disabled."""
        # Create indexer with mocked components
        indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=None,  # Use real chunker
            snapshot_manager=Mock(),
        )
        indexer.enable_parallel_chunking = False

        file_paths = list(self.test_files.keys())

        # Chunk files
        chunks = indexer._chunk_files_parallel(str(self.project_path), file_paths)

        # Verify all files were chunked
        assert len(chunks) >= len(file_paths)

    def test_chunk_files_single_file_fallback(self):
        """Test that single file falls back to sequential processing."""
        indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=None,  # Use real chunker
            snapshot_manager=Mock(),
        )
        indexer.enable_parallel_chunking = True
        indexer.max_chunking_workers = 4

        # Single file - should fall back to sequential
        file_paths = ["file1.py"]

        chunks = indexer._chunk_files_parallel(str(self.project_path), file_paths)

        # Should still work
        assert len(chunks) >= 1

    def test_chunk_files_error_handling(self):
        """Test error handling in parallel chunking."""
        indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=None,  # Use real chunker
            snapshot_manager=Mock(),
        )
        indexer.enable_parallel_chunking = True
        indexer.max_chunking_workers = 2

        # Include a non-existent file
        file_paths = list(self.test_files.keys()) + ["nonexistent.py"]

        # Should handle error gracefully
        chunks = indexer._chunk_files_parallel(str(self.project_path), file_paths)

        # Should still get chunks from valid files
        assert len(chunks) >= len(self.test_files)

    def test_parallel_vs_sequential_same_results(self):
        """Test that parallel and sequential produce same results."""
        indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=None,  # Use real chunker
            snapshot_manager=Mock(),
        )
        file_paths = list(self.test_files.keys())

        # Get results with parallel enabled
        indexer.enable_parallel_chunking = True
        indexer.max_chunking_workers = 2
        parallel_chunks = indexer._chunk_files_parallel(
            str(self.project_path), file_paths
        )

        # Get results with parallel disabled
        indexer.enable_parallel_chunking = False
        sequential_chunks = indexer._chunk_files_parallel(
            str(self.project_path), file_paths
        )

        # Should produce same number of chunks
        assert len(parallel_chunks) == len(sequential_chunks)

        # Sort chunks by file path and content for comparison
        parallel_sorted = sorted(
            parallel_chunks, key=lambda c: (c.file_path, c.content)
        )
        sequential_sorted = sorted(
            sequential_chunks, key=lambda c: (c.file_path, c.content)
        )

        # Verify same chunks produced
        for p_chunk, s_chunk in zip(parallel_sorted, sequential_sorted, strict=False):
            assert p_chunk.content == s_chunk.content
            assert p_chunk.file_path == s_chunk.file_path

    def test_configuration_loading(self):
        """Test that parallel chunking configuration is loaded from config."""
        with patch("search.incremental_indexer.get_search_config") as mock_config:
            mock_config_obj = Mock()
            mock_config_obj.performance.enable_parallel_chunking = False
            mock_config_obj.performance.max_chunking_workers = 8
            mock_config.return_value = mock_config_obj

            indexer = IncrementalIndexer(
                indexer=Mock(),
                embedder=Mock(),
                chunker=None,
                snapshot_manager=Mock(),
            )

            assert indexer.enable_parallel_chunking is False
            assert indexer.max_chunking_workers == 8

    def test_max_workers_configuration(self):
        """Test different worker configurations."""
        indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=None,  # Use real chunker
            snapshot_manager=Mock(),
        )
        file_paths = list(self.test_files.keys())

        # Test with different worker counts
        for workers in [1, 2, 4]:
            indexer.enable_parallel_chunking = True
            indexer.max_chunking_workers = workers

            chunks = indexer._chunk_files_parallel(str(self.project_path), file_paths)

            # Should work with any worker count
            assert len(chunks) >= len(self.test_files)

    def teardown_method(self):
        """Clean up test fixtures."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Direct tests for the three private helpers extracted from incremental_index
# ---------------------------------------------------------------------------


class TestZeroResult:
    """Direct tests for IncrementalIndexer._zero_result static helper."""

    def test_success_result_has_all_zero_counts(self):
        """_zero_result(success=True) returns all-zero file/chunk counts and no error."""
        import time

        before = time.time()
        result = IncrementalIndexer._zero_result(before, success=True)

        assert result.success is True
        assert result.error is None
        assert result.files_added == 0
        assert result.files_removed == 0
        assert result.files_modified == 0
        assert result.chunks_added == 0
        assert result.chunks_removed == 0
        assert result.bm25_resynced is False
        assert result.bm25_resync_count == 0
        assert result.time_taken >= 0

    def test_failure_result_carries_error_string(self):
        """_zero_result(success=False, error=...) propagates the error message."""
        import time

        result = IncrementalIndexer._zero_result(
            time.time(), success=False, error="something went wrong"
        )

        assert result.success is False
        assert result.error == "something went wrong"
        assert result.files_added == 0

    def test_no_error_by_default(self):
        """error defaults to None when not supplied."""
        import time

        result = IncrementalIndexer._zero_result(time.time(), success=True)
        assert result.error is None


class TestRestoreRepoProfile:
    """Direct tests for IncrementalIndexer._restore_repo_profile."""

    def _make_indexer(self):
        indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=Mock(),
            snapshot_manager=Mock(),
        )
        # Set up parallel_chunker mock hierarchy
        indexer._parallel_chunker = Mock()
        return indexer

    def test_no_op_when_sizing_mode_not_adaptive(self):
        """Does not call load_metadata when sizing_mode != 'adaptive'."""
        indexer = self._make_indexer()

        with patch("search.incremental_indexer.get_search_config") as mock_cfg:
            mock_cfg.return_value.chunking.sizing_mode = "fixed"
            indexer._restore_repo_profile("/some/project")

        indexer.snapshot_manager.load_metadata.assert_not_called()

    def test_no_op_when_no_repo_profile_in_metadata(self):
        """Does not assign repo_profile when snapshot metadata lacks 'repo_profile'."""
        indexer = self._make_indexer()
        indexer.snapshot_manager.load_metadata.return_value = {"supported_files": 10}

        with patch("search.incremental_indexer.get_search_config") as mock_cfg:
            mock_cfg.return_value.chunking.sizing_mode = "adaptive"
            # Should not raise; repo_profile on the mock is not set to a RepoProfile
            indexer._restore_repo_profile("/some/project")

        # The mock's tree_sitter_chunker.repo_profile was not called with a RepoProfile
        # (it remains a MagicMock auto-attribute, not a RepoProfile instance)
        from chunking.repo_profiler import RepoProfile

        assigned = indexer._parallel_chunker.chunker.tree_sitter_chunker.repo_profile
        assert not isinstance(assigned, RepoProfile)

    def test_sets_repo_profile_when_present(self):
        """Sets the chunker repo_profile from snapshot metadata when adaptive."""
        indexer = self._make_indexer()
        indexer.snapshot_manager.load_metadata.return_value = {
            "repo_profile": {
                "function_count": 42,
                "p25_chars": 100,
                "p50_chars": 200,
                "p75_chars": 500,
                "p90_chars": 800,
                "mean_chars": 250,
                "max_complexity": 15,
            }
        }

        with patch("search.incremental_indexer.get_search_config") as mock_cfg:
            mock_cfg.return_value.chunking.sizing_mode = "adaptive"
            indexer._restore_repo_profile("/some/project")

        assigned = indexer._parallel_chunker.chunker.tree_sitter_chunker.repo_profile
        assert assigned.p75_chars == 500
        assert assigned.max_complexity == 15


class TestProbeWiring:
    """Auto-tuning probe pass 1 wiring in _full_index (ADR-0014).

    The probe must run exactly once per full reindex (when an active project
    storage dir is set), never on incremental passes, and a probe failure
    must never break indexing.
    """

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.project_path = Path(self.temp_dir) / "test_project"
        self.project_path.mkdir(parents=True, exist_ok=True)
        for filename in ("main.py", "utils.py"):
            (self.project_path / filename).write_text("def f(): return 1")

        self.mock_indexer = Mock()
        self.mock_indexer.resync_if_desynced.return_value = (False, 0)
        # See TestIncrementalIndexer.setup_method for why this default is needed.
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))
        self.mock_embedder = Mock()
        self.mock_embedder.model_name = "BAAI/bge-m3"
        self.mock_chunker = Mock()
        self.mock_snapshot_manager = Mock()

    def _make_indexer(self) -> IncrementalIndexer:
        return IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

    def _run_full_index(self, indexer: IncrementalIndexer) -> IncrementalIndexResult:
        """Drive a full index with the same mock scaffolding as
        test_full_index_no_snapshot."""
        self.mock_snapshot_manager.has_snapshot.return_value = False
        with patch("search.incremental_indexer.MerkleDAG") as mock_dag_class:
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["main.py", "utils.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag.nodes = {}
            mock_dag_class.return_value = mock_dag

            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.is_supported.return_value = True
            self.mock_chunker.chunk_file.return_value = [mock_chunk]
            self.mock_embedder.embed_chunks.side_effect = lambda chunks, **kwargs: [
                Mock(metadata={}) for _ in chunks
            ]

            return indexer.incremental_index(str(self.project_path), "test_project")

    def test_full_index_calls_probe_once_and_attaches_summary(self):
        sentinel_summary = {"stage": "pre_chunking", "override_keys": ["x"]}
        indexer = self._make_indexer()

        with (
            patch(
                "search.incremental_indexer.get_active_project_storage_dir",
                return_value=self.temp_dir,
            ),
            patch(
                "search.index_probe.probe_pre_chunking",
                return_value=sentinel_summary,
            ) as mock_probe,
        ):
            result = self._run_full_index(indexer)

        assert result.success is True
        mock_probe.assert_called_once()
        args, kwargs = mock_probe.call_args
        assert args[0] == self.temp_dir  # project storage dir
        assert sorted(args[1]) == ["main.py", "utils.py"]  # supported files
        assert kwargs["embedding_model"] == "BAAI/bge-m3"
        assert result.probe_summary == sentinel_summary
        assert result.to_dict()["probe_summary"] == sentinel_summary

    def test_full_index_without_active_storage_dir_skips_probe(self):
        indexer = self._make_indexer()
        with (
            patch(
                "search.incremental_indexer.get_active_project_storage_dir",
                return_value=None,
            ),
            patch("search.index_probe.probe_pre_chunking") as mock_probe,
        ):
            result = self._run_full_index(indexer)

        assert result.success is True
        mock_probe.assert_not_called()
        assert result.probe_summary is None

    def test_incremental_pass_never_probes(self):
        indexer = self._make_indexer()
        self.mock_snapshot_manager.has_snapshot.return_value = True
        mock_changes = Mock()
        mock_changes.has_changes.return_value = False
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = []
        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )

        with (
            patch(
                "search.incremental_indexer.get_active_project_storage_dir",
                return_value=self.temp_dir,
            ),
            patch("search.index_probe.probe_pre_chunking") as mock_probe,
        ):
            result = indexer.incremental_index(str(self.project_path), "test_project")

        assert result.success is True
        mock_probe.assert_not_called()
        assert result.probe_summary is None

    def test_probe_failure_never_breaks_indexing(self):
        indexer = self._make_indexer()
        with (
            patch(
                "search.incremental_indexer.get_active_project_storage_dir",
                return_value=self.temp_dir,
            ),
            patch(
                "search.index_probe.probe_pre_chunking",
                side_effect=RuntimeError("probe exploded"),
            ),
        ):
            result = self._run_full_index(indexer)

        assert result.success is True
        assert result.probe_summary is None


class TestModuleSummaryInjection:
    """Module-summary generation is called directly from _full_index(),
    not routed through CommunityStage.run() (relocated ahead of its removal).
    """

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.project_path = Path(self.temp_dir) / "test_project"
        self.project_path.mkdir(parents=True, exist_ok=True)
        for filename in ("main.py", "utils.py"):
            (self.project_path / filename).write_text("def f(): return 1")

        self.mock_indexer = Mock()
        self.mock_indexer.resync_if_desynced.return_value = (False, 0)
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))
        self.mock_embedder = Mock()
        self.mock_embedder.model_name = "BAAI/bge-m3"
        self.mock_chunker = Mock()
        self.mock_snapshot_manager = Mock()

    def _make_indexer(self) -> IncrementalIndexer:
        return IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
            resource_refresher=NullResourceRefresher(),
        )

    def _run_full_index(
        self,
        indexer: IncrementalIndexer,
        enable_file_summaries: bool,
        chunker_supported: bool = True,
    ) -> IncrementalIndexResult:
        """Drive a full index with the same mock scaffolding as
        TestProbeWiring._run_full_index, with enable_file_summaries controlled."""
        self.mock_snapshot_manager.has_snapshot.return_value = False
        mock_config = Mock()
        mock_config.chunking.enable_file_summaries = enable_file_summaries

        with (
            patch("search.incremental_indexer.MerkleDAG") as mock_dag_class,
            patch(
                "search.incremental_indexer.get_active_project_storage_dir",
                return_value=None,
            ),
            patch(
                "search.incremental_indexer.get_search_config",
                return_value=mock_config,
            ),
            # The enable_file_summaries gate is read inside SummaryStage.
            patch(
                "search.summary_stage.get_search_config",
                return_value=mock_config,
            ),
        ):
            mock_dag = Mock()
            mock_dag.get_all_files.return_value = ["main.py", "utils.py"]
            mock_dag.path_filter = PathFilter(None, None, self.project_path)
            mock_dag.nodes = {}
            mock_dag_class.return_value = mock_dag

            mock_chunk = Mock()
            mock_chunk.content = "test content"
            self.mock_chunker.is_supported.return_value = chunker_supported
            self.mock_chunker.chunk_file.return_value = [mock_chunk]
            self.mock_embedder.embed_chunks.side_effect = lambda chunks, **kwargs: [
                Mock(metadata={}) for _ in chunks
            ]

            return indexer.incremental_index(str(self.project_path), "test_project")

    def test_generates_and_appends_module_summaries(self):
        indexer = self._make_indexer()
        sentinel_summary = Mock()
        with patch.object(
            indexer._summary_stage,
            "generate_module_summaries",
            return_value=[sentinel_summary],
        ) as mock_generate:
            result = self._run_full_index(indexer, enable_file_summaries=True)

        assert result.success is True
        mock_generate.assert_called_once()
        embedded_chunks = self.mock_embedder.embed_chunks.call_args.args[0]
        assert sentinel_summary in embedded_chunks

    def test_disabled_by_config_skips_generation(self):
        indexer = self._make_indexer()
        with patch.object(
            indexer._summary_stage, "generate_module_summaries"
        ) as mock_generate:
            result = self._run_full_index(indexer, enable_file_summaries=False)

        assert result.success is True
        mock_generate.assert_not_called()

    def test_no_chunks_skips_generation(self):
        indexer = self._make_indexer()
        with patch.object(
            indexer._summary_stage, "generate_module_summaries"
        ) as mock_generate:
            result = self._run_full_index(
                indexer, enable_file_summaries=True, chunker_supported=False
            )

        assert result.success is True
        mock_generate.assert_not_called()


class TestIncrementalCallEdgeInjection:
    """The incremental path delegates call-edge re-injection to
    `IndexWriteStage.inject_call_edges_if_enabled`, which owns the
    `inject_on_incremental` gate — gate on/off correctness is covered in
    test_index_write_stage.py's TestInjectCallEdgesIfEnabled; here we only
    pin the delegation and the stats threading into the result.
    """

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.project_path = Path(self.temp_dir) / "test_project"
        self.project_path.mkdir(parents=True, exist_ok=True)

        self.mock_indexer = Mock()
        self.mock_indexer.resync_if_desynced.return_value = (False, 0)
        self.mock_indexer.validate_index_consistency = Mock(return_value=(True, []))
        self.mock_embedder = Mock()
        self.mock_chunker = Mock()
        self.mock_snapshot_manager = Mock()

    def _make_indexer(self) -> IncrementalIndexer:
        return IncrementalIndexer(
            indexer=self.mock_indexer,
            embedder=self.mock_embedder,
            chunker=self.mock_chunker,
            snapshot_manager=self.mock_snapshot_manager,
        )

    def _run_incremental_with_changes(
        self, indexer: IncrementalIndexer
    ) -> IncrementalIndexResult:
        self.mock_snapshot_manager.has_snapshot.return_value = True

        mock_changes = Mock()
        mock_changes.has_changes.return_value = True
        mock_changes.added = ["new_file.py"]
        mock_changes.removed = ["old_file.py"]
        mock_changes.modified = ["changed_file.py"]
        mock_dag = Mock()
        mock_dag.get_all_files.return_value = [
            "new_file.py",
            "old_file.py",
            "changed_file.py",
        ]
        mock_dag.path_filter = PathFilter(None, None, self.project_path)

        indexer.change_detector.detect_changes_from_snapshot = Mock(
            return_value=(mock_changes, mock_dag)
        )
        indexer.change_detector.get_files_to_remove = Mock(
            return_value=["old_file.py", "changed_file.py"]
        )
        indexer.change_detector.get_files_to_reindex = Mock(
            return_value=["new_file.py", "changed_file.py"]
        )

        self.mock_indexer.remove_files = Mock(return_value=10)

        mock_chunk = Mock()
        mock_chunk.content = "test content"
        self.mock_chunker.is_supported.return_value = True
        self.mock_chunker.chunk_file.return_value = [mock_chunk]

        mock_embedding_result = Mock()
        mock_embedding_result.metadata = {}
        self.mock_embedder.embed_chunks.return_value = [
            mock_embedding_result,
            mock_embedding_result,
        ]

        return indexer.incremental_index(str(self.project_path), "test_project")

    def test_delegates_to_write_stage_and_forwards_stats(self):
        indexer = self._make_indexer()
        sentinel_stats = InjectionStats(injected=7, resolvers_run=("pyan", "libcst"))
        with patch.object(
            indexer._index_write_stage,
            "inject_call_edges_if_enabled",
            return_value=sentinel_stats,
        ) as mock_inject:
            result = self._run_incremental_with_changes(indexer)

        assert result.success is True
        mock_inject.assert_called_once_with(str(self.project_path))
        assert result.call_edges_injected == 7
        assert result.call_edge_resolvers == ("pyan", "libcst")

    def test_retargets_td_script_edges_after_adding_chunks(self):
        """The TD ``scripted_by``/``via=file`` post-pass runs on every
        incremental pass, after the new chunks land and independently of the
        ``inject_on_incremental`` gate (ADR-0062 C6): ``remove_file_nodes``
        parks a retargeted edge back on its module phantom, and only this hook
        moves it onto the re-indexed file's new first chunk."""
        indexer = self._make_indexer()
        stage = indexer._index_write_stage
        call_order: list[str] = []
        real_add = indexer._add_new_chunks

        def _add(*args, **kwargs):
            call_order.append("add")
            return real_add(*args, **kwargs)

        with (
            patch.object(indexer, "_add_new_chunks", side_effect=_add),
            patch.object(
                stage,
                "retarget_td_script_edges",
                side_effect=lambda: call_order.append("retarget") or 0,
            ) as mock_retarget,
            patch.object(
                stage,
                "inject_call_edges_if_enabled",
                side_effect=lambda *a, **kw: (
                    call_order.append("inject") or InjectionStats()
                ),
            ),
        ):
            result = self._run_incremental_with_changes(indexer)

        assert result.success is True
        mock_retarget.assert_called_once_with()
        assert call_order == ["add", "retarget", "inject"]


class TestDuplicateContentReporting:
    """Workstream B2 -- `_report_duplicate_content` byte-identical groups.

    Report-only, on purpose: no skip/alias. Chunk IDs embed relative_path
    and graph_storage.remove_file_nodes prunes by path prefix, so aliasing
    would orphan every alias when the canonical file is later deleted (see
    the method's own docstring). These tests call `_report_duplicate_content`
    directly with a hand-built `dag.nodes` map rather than driving the whole
    `_full_index` flow -- the method only reads `dag.nodes` and its
    `supported_files` argument, so a real MerkleDAG walk buys nothing here.
    """

    def setup_method(self):
        self.indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=Mock(),
            snapshot_manager=Mock(),
        )

    @staticmethod
    def _node(path: str, content_hash: str, size: int) -> MerkleNode:
        return MerkleNode(path=path, hash=content_hash, is_file=True, size=size)

    def test_duplicate_group_above_floor_is_logged(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        dag = Mock()
        dag.nodes = {
            "a.py": self._node("a.py", "hash1", 1000),
            "b.py": self._node("b.py", "hash1", 1000),
        }

        self.indexer._report_duplicate_content(dag, ["a.py", "b.py"])

        messages = [r.message for r in caplog.records]
        summary = [m for m in messages if "duplicate-content group(s)" in m]
        assert len(summary) == 1
        assert "1 duplicate-content group(s)" in summary[0]
        assert "1,000 redundant bytes" in summary[0]
        detail = [m for m in messages if " copies x " in m]
        assert len(detail) == 1
        assert "2 copies x 1,000B (1,000B wasted): a.py + 1 more (b.py)" in detail[0]

    def test_group_below_byte_floor_is_not_reported(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        dag = Mock()
        dag.nodes = {
            "a.py": self._node("a.py", "hash1", 100),
            "b.py": self._node("b.py", "hash1", 100),
        }

        self.indexer._report_duplicate_content(dag, ["a.py", "b.py"])

        assert not any(r.message.startswith("[DUP_CONTENT]") for r in caplog.records)

    def test_unsupported_file_with_coincidental_hash_not_counted(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        dag = Mock()
        # vendor/readme.txt shares a.py's content hash but is NOT a supported
        # file -- merkle_dag hashes unsupported extensions by name:size:mtime,
        # not content, so a coincidental match here is not a real duplicate
        # and must never surface, because it was never passed in
        # supported_files.
        dag.nodes = {
            "a.py": self._node("a.py", "hash1", 1000),
            "vendor/readme.txt": self._node("vendor/readme.txt", "hash1", 1000),
        }

        self.indexer._report_duplicate_content(dag, ["a.py"])

        assert not any(r.message.startswith("[DUP_CONTENT]") for r in caplog.records)

    def test_no_duplicates_logs_nothing(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        dag = Mock()
        dag.nodes = {
            "a.py": self._node("a.py", "hash1", 1000),
            "b.py": self._node("b.py", "hash2", 1000),
            "c.py": self._node("c.py", "hash3", 1000),
        }

        self.indexer._report_duplicate_content(dag, ["a.py", "b.py", "c.py"])

        assert not any(r.message.startswith("[DUP_CONTENT]") for r in caplog.records)

    def test_missing_or_non_file_nodes_skipped_without_error(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        dag = Mock()
        dag.nodes = {
            "a.py": self._node("a.py", "hash1", 1000),
            # "b.py" deliberately absent from dag.nodes.
            "dir_stub": MerkleNode(
                path="dir_stub", hash="hash1", is_file=False, size=0
            ),
        }

        # Must not raise even though "b.py" has no node and "dir_stub" is a
        # directory node that coincidentally shares a.py's hash.
        self.indexer._report_duplicate_content(dag, ["a.py", "b.py", "dir_stub"])

        assert not any(r.message.startswith("[DUP_CONTENT]") for r in caplog.records)

    def test_more_than_five_groups_logs_only_top_five_by_wasted_bytes(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        dag = Mock()
        nodes = {}
        supported_files = []
        # 6 groups, sizes 512..1012 in steps of 100 -- each group has exactly
        # 2 files, so wasted bytes == size, giving 6 distinct totals and a
        # deterministic top-5 cut. Group 0 (size 512, the floor) is the one
        # expected to sort out of the top 5.
        for i in range(6):
            size = 512 + i * 100
            path_a, path_b = f"dup_group_{i}/a.py", f"dup_group_{i}/b.py"
            nodes[path_a] = self._node(path_a, f"hash{i}", size)
            nodes[path_b] = self._node(path_b, f"hash{i}", size)
            supported_files.extend([path_a, path_b])
        dag.nodes = nodes

        self.indexer._report_duplicate_content(dag, supported_files)

        messages = [r.message for r in caplog.records]
        summary = [m for m in messages if "duplicate-content group(s)" in m]
        assert len(summary) == 1
        assert "6 duplicate-content group(s)" in summary[0]
        # Sum of ALL 6 groups' wasted bytes (512+612+712+812+912+1012=4,572),
        # not just the 5 that get a detail line.
        assert "4,572 redundant bytes" in summary[0]

        detail = [m for m in messages if " copies x " in m]
        assert len(detail) == 5
        assert not any("dup_group_0/" in m for m in detail)
        for i in range(1, 6):
            assert any(f"dup_group_{i}/a.py" in m for m in detail)


class TestExtensionSkipHistogram:
    """Workstream C3 -- `_report_extension_skip_histogram` per-extension
    diagnostics for files found but not indexed.

    This is the log line that would have made the `.cu`/`.cuh` registration
    gap (Workstream A3) self-evident without manual investigation: files in
    `all_files` but not in `supported_files` are unsupported by extension,
    and were previously invisible beyond the aggregate
    "Found N supported files out of M total files" count.
    """

    def setup_method(self):
        self.indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=Mock(),
            snapshot_manager=Mock(),
        )

    def test_skipped_extensions_counted_and_logged(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        all_files = ["a.py", "b.py", "readme.md", "notes.md", "logo.bin"]
        supported_files = ["a.py", "b.py"]

        self.indexer._report_extension_skip_histogram(all_files, supported_files)

        messages = [r.message for r in caplog.records]
        summary = [m for m in messages if m.startswith("[SKIP_HISTOGRAM] 3 file(s)")]
        assert len(summary) == 1
        assert "0 extensionless" in summary[0]
        detail = [m for m in messages if m.startswith("[SKIP_HISTOGRAM]   ")]
        assert any(".md: 2" in m for m in detail)
        assert any(".bin: 1" in m for m in detail)

    def test_extensionless_files_counted_explicitly(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        all_files = ["a.py", "LICENSE", "Makefile"]
        supported_files = ["a.py"]

        self.indexer._report_extension_skip_histogram(all_files, supported_files)

        messages = [r.message for r in caplog.records]
        summary = [m for m in messages if m.startswith("[SKIP_HISTOGRAM]")]
        assert any("2 file(s)" in m and "2 extensionless" in m for m in summary)
        # Extensionless files never appear as a per-extension detail line --
        # they're only reflected in the summary count.
        detail = [m for m in messages if m.startswith("[SKIP_HISTOGRAM]   ")]
        assert detail == []

    def test_no_skipped_files_logs_nothing(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        all_files = ["a.py", "b.py"]
        supported_files = ["a.py", "b.py"]

        self.indexer._report_extension_skip_histogram(all_files, supported_files)

        assert not any(r.message.startswith("[SKIP_HISTOGRAM]") for r in caplog.records)

    def test_only_top_15_extensions_logged_by_descending_count(self, caplog):
        caplog.set_level("INFO", logger="search.incremental_indexer")
        supported_files = ["a.py"]
        all_files = ["a.py"]
        # 20 distinct extensions, each with a distinct, deterministic count
        # (ext_00 has 1 file, ext_19 has 20 files) so the top-15 cut and its
        # ordering are unambiguous.
        for i in range(20):
            count = i + 1
            for j in range(count):
                all_files.append(f"file_{i}_{j}.ext{i:02d}")

        self.indexer._report_extension_skip_histogram(all_files, supported_files)

        messages = [r.message for r in caplog.records]
        detail = [m for m in messages if m.startswith("[SKIP_HISTOGRAM]   ")]
        assert len(detail) == 15
        # The 5 lowest-count extensions (ext00..ext04, counts 1..5) must be
        # dropped; the 15 highest-count ones (ext05..ext19) must all appear.
        for i in range(5):
            assert not any(f".ext{i:02d}:" in m for m in detail)
        for i in range(5, 20):
            assert any(f".ext{i:02d}:" in m for m in detail)


class TestRemoveOldChunksPrunesOrphanPhantoms:
    """Workstream D wiring gate (F3, ADR-0055).

    `prune_orphan_symbol_nodes` has 7 unit tests of its own
    (tests/unit/graph/test_graph_storage.py) but its single production call
    site, `_remove_old_chunks`, had zero coverage -- a refactor that dropped
    the call would leave every other test green while phantom placeholder
    nodes silently resumed accumulating across incremental reindexes.
    """

    def _make_indexer(self, graph_storage=None):
        indexer = IncrementalIndexer(
            indexer=Mock(),
            embedder=Mock(),
            chunker=Mock(),
            snapshot_manager=Mock(),
        )
        if graph_storage is not None:
            indexer.indexer.graph_storage = graph_storage
        indexer.indexer.remove_files = Mock(return_value=5)
        indexer.change_detector.get_files_to_remove = Mock(
            return_value=["a.py", "b.py"]
        )
        return indexer

    @staticmethod
    def _changes() -> FileChanges:
        return FileChanges(
            added=[], removed=["a.py", "b.py"], modified=[], unchanged=[]
        )

    def test_prune_called_after_remove_file_nodes_loop(self):
        graph_storage = Mock(spec=CodeGraphStorage)
        graph_storage.remove_file_nodes = Mock(return_value=0)
        graph_storage.prune_orphan_symbol_nodes = Mock(return_value=3)
        indexer = self._make_indexer(graph_storage)

        result = indexer._remove_old_chunks(self._changes(), "test_project")

        assert result == 5
        assert graph_storage.remove_file_nodes.call_count == 2
        graph_storage.remove_file_nodes.assert_any_call("a.py")
        graph_storage.remove_file_nodes.assert_any_call("b.py")
        graph_storage.prune_orphan_symbol_nodes.assert_called_once_with()
        # Ordering matters: a phantom's incident edges from the just-removed
        # files must already be gone before degree-0 pruning can see it —
        # mock_calls records child-mock calls in the order they happened.
        call_names = [c[0] for c in graph_storage.mock_calls]
        assert call_names == [
            "remove_file_nodes",
            "remove_file_nodes",
            "prune_orphan_symbol_nodes",
        ]

    def test_prune_not_called_when_no_files_removed(self):
        graph_storage = Mock(spec=CodeGraphStorage)
        graph_storage.remove_file_nodes = Mock(return_value=0)
        graph_storage.prune_orphan_symbol_nodes = Mock(return_value=0)
        indexer = self._make_indexer(graph_storage)
        indexer.change_detector.get_files_to_remove = Mock(return_value=[])
        indexer.indexer.remove_files = Mock(return_value=0)

        result = indexer._remove_old_chunks(self._changes(), "test_project")

        assert result == 0
        graph_storage.remove_file_nodes.assert_not_called()
        graph_storage.prune_orphan_symbol_nodes.assert_not_called()

    def test_prune_skipped_when_indexer_has_no_graph_storage(self):
        # No spec=CodeGraphStorage graph_storage set -- Mock() auto-vivifies
        # a plain Mock() for the attribute access, which fails the
        # isinstance(graph_storage, CodeGraphStorage) guard just like a real
        # indexer built without call-graph support.
        indexer = self._make_indexer()

        result = indexer._remove_old_chunks(self._changes(), "test_project")

        assert result == 5
