"""Tests for the session-wide write-tracking guards installed by tests/conftest.py.

_install_real_storage_write_ledger (autouse, session-scoped) wraps builtins.open,
os.replace, os.rename, and Path.mkdir for the whole test session to attribute any
write under the real ~/.claude_code_search to its call site. Because it patches
builtins.open globally, every write-mode open() in the process — including ones
made by the standard library, not just this repo's code — passes through
_record_if_real_storage. These tests cover call shapes that guard has previously
mishandled.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_importing_conftest_drops_the_git_hook_variables(tmp_path):
    """A hook's GIT_DIR would point every `git init` of a test at the real repo."""
    names = (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
    )
    code = (
        "import os, tests.conftest\n"
        f"print('left=' + ','.join(n for n in {names!r} if n in os.environ))\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, **dict.fromkeys(names, str(tmp_path))},
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "left="


def test_write_ledger_tolerates_integer_file_descriptor(tmp_path):
    """open(fd, "wb") on an int must not raise inside the wrapped open().

    multiprocessing's Windows spawn implementation opens the child process's
    pipe via `open(wfd, "wb", closefd=True)`, where wfd is a raw integer file
    descriptor, not a path. Before this test was added, the wrapped open()
    unconditionally called Path(target).resolve() on the fd, raising
    `TypeError: expected str, bytes or os.PathLike object, not int` — which
    escaped ProcessPoolExecutor.submit() and broke every process-pool resolver
    (pyan, libcst) under pytest on Windows, both locally and in CI (nightly run
    30986597353, job 92242674117).
    """
    target = tmp_path / "child_pipe.bin"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT)
    with open(fd, "wb", closefd=True) as fh:  # goes through the session-wide wrapper
        fh.write(b"x")

    assert target.read_bytes() == b"x"


def test_write_ledger_still_records_real_path_writes(tmp_path, monkeypatch):
    """Sanity check: the isinstance guard must not swallow legitimate path writes.

    Redirects the real-storage root to tmp_path so a normal path-based write is
    still recorded by the ledger, proving the fd guard only skips non-path
    targets rather than disabling the ledger outright.
    """
    import tests.conftest as conftest_module

    monkeypatch.setattr(conftest_module, "_REAL_STORAGE_ROOT", tmp_path)
    conftest_module._real_storage_write_ledger.clear()

    target = tmp_path / "some_file.json"
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("{}")

    recorded_paths = [
        entry["path"] for entry in conftest_module._real_storage_write_ledger
    ]
    assert str(target.resolve()) in recorded_paths

    conftest_module._real_storage_write_ledger.clear()


def test_nltk_stopwords_are_there_before_the_network_guard_runs():
    """A test that imports search.bm25_index first must not need the network.

    search/bm25_index.py downloads the NLTK ``stopwords`` corpus the first time
    it is imported, if the corpus is missing. The per-test network guard turns
    that download into "Blocked outbound network connection". The full suite
    only got past it because some other module imported bm25_index at
    collection time, before the guard exists. A subset of the suite on a clean
    machine (one file, a fresh CI runner) imported it inside a test and failed:
    test_consistency_target_resolves_through_hybrid_searcher_shaped_indexer in
    tests/unit/search/test_incremental_indexer.py. The session fixture
    _provision_nltk_stopwords now fetches the corpus at session start; this test
    runs with the guard active and fails if it did not.
    """
    nltk = pytest.importorskip("nltk")

    found = nltk.data.find("corpora/stopwords")

    assert "stopwords" in str(found)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
