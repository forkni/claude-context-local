"""MultiLanguageChunker.chunk_directory: which files are chunked, and how failures are isolated.

Real tree-sitter chunking on small files in ``tmp_path``. The only substitute is a
wrapper that delegates to the real ``chunk_file`` and raises for one named file.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from chunking.multi_language_chunker import MultiLanguageChunker


def _write(root: Path, rel: str, name: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"def {name}():\n    return 1\n", encoding="utf-8")
    return path


def _files(chunks) -> set[str]:
    return {Path(c.relative_path).as_posix() for c in chunks}


def _names(chunks) -> set[str]:
    return {c.name for c in chunks if c.name}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    _write(tmp_path, "a.py", "alpha")
    _write(tmp_path, "pkg/b.py", "beta")
    (tmp_path / "notes.txt").write_text("def gamma():\n    pass\n", encoding="utf-8")
    return tmp_path


class TestWhichFilesAreChunked:
    def test_nested_supported_files_are_chunked_and_others_ignored(self, project):
        chunker = MultiLanguageChunker(str(project))

        chunks = chunker.chunk_directory(str(project))

        assert _files(chunks) == {"a.py", "pkg/b.py"}
        assert {"alpha", "beta"} <= _names(chunks)
        assert "gamma" not in _names(chunks)

    def test_extensions_narrow_the_scan(self, project):
        _write(project, "tool.js", "delta")
        chunker = MultiLanguageChunker(str(project))

        chunks = chunker.chunk_directory(str(project), extensions=[".js"])

        assert _files(chunks) == {"tool.js"}

    def test_an_unsupported_extension_matches_nothing(self, project):
        (project / "data.nope").write_text("def eps():\n    pass\n", encoding="utf-8")
        chunker = MultiLanguageChunker(str(project))

        assert chunker.chunk_directory(str(project), extensions=[".nope"]) == []

    def test_default_ignored_directory_is_skipped(self, project):
        _write(project, "node_modules/dep/index.py", "ignored_dep")
        chunker = MultiLanguageChunker(str(project))

        chunks = chunker.chunk_directory(str(project))

        assert "ignored_dep" not in _names(chunks)
        assert _files(chunks) == {"a.py", "pkg/b.py"}

    def test_exclude_dirs_are_skipped(self, project):
        chunker = MultiLanguageChunker(str(project), exclude_dirs=["pkg"])

        chunks = chunker.chunk_directory(str(project))

        assert _files(chunks) == {"a.py"}

    def test_scanning_a_subdirectory_resolves_filters_against_the_root(self, project):
        _write(project, "pkg/skip/c.py", "gamma_skip")
        chunker = MultiLanguageChunker(str(project), exclude_dirs=["pkg/skip"])

        chunks = chunker.chunk_directory(str(project / "pkg"))

        assert _files(chunks) == {"pkg/b.py"}


class TestMissingDirectory:
    def test_missing_path_gives_no_chunks_and_logs_an_error(self, tmp_path, caplog):
        chunker = MultiLanguageChunker(str(tmp_path))

        with caplog.at_level(logging.ERROR):
            assert chunker.chunk_directory(str(tmp_path / "absent")) == []

        assert "Directory does not exist" in caplog.text

    def test_a_file_path_is_not_a_directory(self, project, caplog):
        chunker = MultiLanguageChunker(str(project))

        with caplog.at_level(logging.ERROR):
            assert chunker.chunk_directory(str(project / "a.py")) == []

        assert "Directory does not exist" in caplog.text


class TestParallelAndSequentialAgree:
    def test_same_chunks_either_way(self, project):
        for i in range(4):
            _write(project, f"many/m{i}.py", f"fn_{i}")
        chunker = MultiLanguageChunker(str(project))

        parallel = chunker.chunk_directory(str(project), enable_parallel=True)
        sequential = chunker.chunk_directory(str(project), enable_parallel=False)

        def key(chunks):
            return sorted((Path(c.relative_path).as_posix(), c.name) for c in chunks)

        assert key(parallel) == key(sequential)
        assert {f"fn_{i}" for i in range(4)} <= _names(parallel)

    def test_a_single_file_is_chunked_without_a_pool(self, tmp_path):
        _write(tmp_path, "only.py", "solo")
        chunker = MultiLanguageChunker(str(tmp_path))

        chunks = chunker.chunk_directory(str(tmp_path), enable_parallel=True)

        assert _files(chunks) == {"only.py"}


class TestOneBadFileDoesNotAbortTheScan:
    @pytest.mark.parametrize(
        "enable_parallel", [True, False], ids=["parallel", "sequential"]
    )
    def test_other_files_still_chunked(self, project, caplog, enable_parallel):
        chunker = MultiLanguageChunker(str(project))
        real_chunk_file = chunker.chunk_file

        def flaky(path: str, *args, **kwargs):
            if Path(path).name == "a.py":
                raise RuntimeError("boom")
            return real_chunk_file(path, *args, **kwargs)

        chunker.chunk_file = flaky  # type: ignore[method-assign]

        with caplog.at_level(logging.WARNING):
            chunks = chunker.chunk_directory(
                str(project), enable_parallel=enable_parallel
            )

        assert _files(chunks) == {"pkg/b.py"}
        assert "Failed to chunk" in caplog.text
        assert "boom" in caplog.text
