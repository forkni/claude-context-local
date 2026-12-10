"""Reporting an index rebuild that another process runs (tools/batch_index.py).

ADR-0008 amendment 2026-12-10: the in-process lock and tracker cannot see a
CLI indexer, so the server reads the index write lock's owner record.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from mcp_server.tools import external_writer, status_handlers
from utils.activity import get_activity


PROJECT = "/ext-project"


@pytest.fixture(autouse=True)
def _clean_seen():
    external_writer._seen.clear()
    yield
    external_writer._seen.clear()


@pytest.fixture
def probe(tmp_path):
    """Patch the storage lookup and the lock read; yield a setter for the record."""
    box: dict = {"record": None}
    with (
        patch.object(external_writer, "get_project_storage_dir", return_value=tmp_path),
        patch.object(
            external_writer, "read_index_writer", side_effect=lambda _d: box["record"]
        ),
    ):
        yield lambda record: box.__setitem__("record", record)


class TestExternalWriterActivity:
    def test_none_when_lock_free(self, probe):
        probe(None)
        assert external_writer.external_writer_activity(PROJECT) is None

    def test_none_when_this_process_holds_it(self, probe):
        probe({"pid": os.getpid(), "started_at": 1.0})
        assert external_writer.external_writer_activity(PROJECT) is None

    def test_unknown_holder_while_this_process_indexes_is_ours(self, probe):
        probe({"pid": None})
        with get_activity().operation("index", project=PROJECT):
            assert external_writer.external_writer_activity(PROJECT) is None

    def test_unknown_holder_otherwise_is_reported(self, probe):
        probe({"pid": None})
        assert external_writer.external_writer_activity(PROJECT) == {
            "kind": "index",
            "project": PROJECT,
            "external": True,
        }

    def test_record_with_progress(self, probe):
        probe(
            {
                "pid": 4242,
                "command": "batch_index.py",
                "started_at": 1.0,
                "elapsed_seconds": 30.0,
                "progress": {"phase": "embedding", "done": 3, "total": 10},
            }
        )
        assert external_writer.external_writer_activity(PROJECT) == {
            "kind": "index",
            "project": PROJECT,
            "external": True,
            "pid": 4242,
            "command": "batch_index.py",
            "elapsed_seconds": 30.0,
            "phase": "embedding",
            "done": 3,
            "total": 10,
        }

    def test_empty_command_is_dropped(self, probe):
        probe({"pid": 4242, "command": ""})
        assert "command" not in external_writer.external_writer_activity(PROJECT)


class TestFinishedWrite:
    def test_reported_once_after_a_write_was_seen(self, probe):
        probe({"pid": 4242})
        assert external_writer.external_writer_activity(PROJECT) is not None
        assert external_writer.take_finished_write(PROJECT) is True
        assert external_writer.take_finished_write(PROJECT) is False

    def test_not_reported_without_a_seen_write(self, probe):
        probe(None)
        assert external_writer.external_writer_activity(PROJECT) is None
        assert external_writer.take_finished_write(PROJECT) is False

    def test_own_process_write_is_not_marked(self, probe):
        probe({"pid": os.getpid()})
        external_writer.external_writer_activity(PROJECT)
        assert external_writer.take_finished_write(PROJECT) is False

    def test_paths_are_normalized(self):
        external_writer.mark_external_write("/work/sub/../proj")
        assert external_writer.take_finished_write("/work/proj") is True


class TestServerActivityShowsExternalWriter:
    @pytest.fixture
    def active_project(self):
        with patch.object(status_handlers, "get_state") as state:
            state.return_value.current_project = PROJECT
            yield

    def test_external_writer_listed_first(self, active_project):
        entry = {"kind": "index", "project": PROJECT, "external": True, "pid": 7}
        with patch.object(
            status_handlers, "external_writer_activity", return_value=entry
        ):
            assert status_handlers.server_activity() == {
                "state": "busy",
                "operations": [entry],
            }

    def test_idle_without_external_writer(self, active_project):
        with patch.object(
            status_handlers, "external_writer_activity", return_value=None
        ):
            assert status_handlers.server_activity() == {"state": "idle"}

    def test_probe_failure_reads_as_idle(self, active_project):
        with patch.object(
            status_handlers,
            "external_writer_activity",
            side_effect=OSError("storage unreadable"),
        ):
            assert status_handlers.server_activity() == {"state": "idle"}

    def test_no_active_project_skips_the_probe(self):
        with (
            patch.object(status_handlers, "get_state") as state,
            patch.object(status_handlers, "external_writer_activity") as ext,
        ):
            state.return_value.current_project = None
            assert status_handlers.server_activity() == {"state": "idle"}
        ext.assert_not_called()
