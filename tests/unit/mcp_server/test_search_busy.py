"""Busy reply and background auto-reindex in SearchOrchestrator.run().

ADR-0008 amendment 2026-12-10: a search waits for the project's reindex lock
(and for an auto-reindex it started) only up to MCP_SEARCH_BUSY_WAIT_SECONDS,
then returns the busy reply with the server activity. Uses a real
ApplicationState, so the real _AsyncRWLock is exercised.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from unittest.mock import Mock, patch

import pytest

from mcp_server.state import ApplicationState
from mcp_server.tools import search_orchestrator as so
from mcp_server.tools.job_registry import get_job_registry
from search.config import SearchConfig
from search.exceptions import DimensionMismatchError
from search.hybrid_searcher import HybridSearcher
from utils.activity import get_activity


PROJECT = "/busy-project"
ARGS = {
    "query": "q",
    "auto_reindex": True,
    "max_age_minutes": 5.0,
    "max_context_tokens": 0,
}


def _ready_searcher():
    s = Mock(spec=HybridSearcher)
    s.is_ready = True
    s.index_manager = None
    s.bm25_weight = 0.35
    s.dense_weight = 0.65
    s.dense_index = Mock()
    s.dense_index.index = Mock()
    s.dense_index.index.ntotal = 1000
    s.dense_index.graph_storage = None
    s.search = Mock(return_value=[])
    return s


@contextlib.contextmanager
def _env(state, *, stale, check):
    searcher = _ready_searcher()
    with (
        patch("mcp_server.tools.search_orchestrator.get_state", return_value=state),
        patch(
            "mcp_server.tools.search_orchestrator.get_search_config",
            return_value=SearchConfig(),
        ),
        patch("mcp_server.tools.search_orchestrator.get_config_manager") as mock_cm,
        patch("mcp_server.tools.search_orchestrator.get_config") as mock_cfg,
        patch(
            "mcp_server.tools.search_orchestrator.get_searcher", new=lambda: searcher
        ),
        patch(
            "mcp_server.tools.search_orchestrator.is_index_write_locked",
            return_value=False,
        ),
        patch("mcp_server.tools.search_handlers._is_index_stale", return_value=stale),
        patch(
            "mcp_server.tools.search_handlers._check_auto_reindex", side_effect=check
        ) as mock_check,
    ):
        mock_cm.return_value.get_search_mode_for_query.return_value = "hybrid"
        mock_cfg.return_value.performance.use_parallel_search = False
        mock_cfg.return_value.intent.enabled = False
        yield mock_check


@pytest.fixture
def state():
    s = ApplicationState()
    s.current_project = PROJECT
    yield s
    assert so._AUTO_REINDEX_RUNS == {}


@pytest.fixture
def short_wait(monkeypatch):
    monkeypatch.setenv(so.BUSY_WAIT_ENV, "0.05")


class TestBusyWaitSetting:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, 5.0),
            ("2.5", 2.5),
            ("0", 0.0),
            ("abc", 5.0),
            ("-1", 5.0),
            ("nan", 5.0),
        ],
        ids=["unset", "float", "zero", "not-a-number", "negative", "nan"],
    )
    def test_env_parsing(self, monkeypatch, raw, expected):
        if raw is None:
            monkeypatch.delenv(so.BUSY_WAIT_ENV, raising=False)
        else:
            monkeypatch.setenv(so.BUSY_WAIT_ENV, raw)
        assert so._busy_wait_seconds() == expected


class TestBusyReply:
    @pytest.mark.asyncio
    async def test_manual_index_holding_lock_gives_busy_reply(self, state, short_wait):
        release = asyncio.Event()
        entered = asyncio.Event()

        async def manual_index():
            with get_activity().operation(
                "index", project=PROJECT, job_id="index_directory-9"
            ):
                get_activity().set_phase("embedding", total=100)
                get_activity().advance(40)
                async with state.get_reindex_rwlock(PROJECT).write():
                    entered.set()
                    await release.wait()

        holder = asyncio.create_task(manual_index())
        await entered.wait()
        with _env(state, stale=False, check=lambda *a: (False, None)):
            result = await so.SearchOrchestrator().run(dict(ARGS))
        release.set()
        await holder

        assert result["status"] == "busy"
        assert result["error"] == "Server busy"
        assert result["job_id"] == "index_directory-9"
        (op,) = result["server_activity"]
        assert (op["kind"], op["phase"], op["done"], op["total"]) == (
            "index",
            "embedding",
            40,
            100,
        )
        assert 5 <= result["retry_after_seconds"] <= 60
        assert "Indexing /busy-project: embedding 40/100" in result["message"]

    @pytest.mark.asyncio
    async def test_stale_search_skips_own_reindex_while_writer_active(
        self, state, short_wait
    ):
        """D4: no second reindex behind a running one; busy reply instead."""
        release = asyncio.Event()
        entered = asyncio.Event()

        async def hold():
            async with state.get_reindex_rwlock(PROJECT).write():
                entered.set()
                await release.wait()

        holder = asyncio.create_task(hold())
        await entered.wait()
        with _env(state, stale=True, check=lambda *a: (True, None)) as mock_check:
            result = await so.SearchOrchestrator().run(dict(ARGS))
        release.set()
        await holder

        assert result["status"] == "busy"
        assert "Another index operation holds the lock" in result["message"]
        mock_check.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_writer_returns_results(self, state, short_wait):
        with _env(state, stale=False, check=lambda *a: (False, None)):
            result = await so.SearchOrchestrator().run(dict(ARGS))
        assert "results" in result
        assert "status" not in result


class TestBackgroundAutoReindex:
    @pytest.mark.asyncio
    async def test_fast_reindex_returns_results(self, state, short_wait, monkeypatch):
        monkeypatch.setenv(so.BUSY_WAIT_ENV, "5")
        with _env(state, stale=True, check=lambda *a: (True, None)):
            result = await so.SearchOrchestrator().run(dict(ARGS))
        assert result.get("index_refreshed") is True
        job = await get_job_registry().latest_for_target(PROJECT)
        assert job is not None and job.kind == "auto_reindex"
        assert job.status == "done"

    @pytest.mark.asyncio
    async def test_slow_reindex_gives_busy_with_job_then_finishes(
        self, state, short_wait
    ):
        done = threading.Event()

        def slow_check(*_a):
            done.wait(5)
            return True, None

        with _env(state, stale=True, check=slow_check) as mock_check:
            first = await so.SearchOrchestrator().run(dict(ARGS))
            # A second stale search while the job runs: same job, no second reindex.
            second = await so.SearchOrchestrator().run(dict(ARGS))
            assert first["status"] == "busy"
            assert first["job_id"].startswith("auto_reindex-")
            assert second["status"] == "busy"
            assert second["job_id"] == first["job_id"]
            (op,) = first["server_activity"]
            assert op["kind"] == "auto_reindex"
            assert op["job_id"] == first["job_id"]

            done.set()
            run = so._AUTO_REINDEX_RUNS.get(PROJECT)
            if run is not None:
                await run.task
            assert mock_check.call_count == 1

            job = await get_job_registry().get(first["job_id"])
            assert job.status == "done"
            assert job.result == {"project": PROJECT, "reindexed": True}

            third = await so.SearchOrchestrator().run(dict(ARGS, auto_reindex=False))
            assert "results" in third

    @pytest.mark.asyncio
    async def test_zero_wait_busy_reply_names_the_new_job(self, state, monkeypatch):
        """Busy before the job's task first runs: the reply still names the job."""
        monkeypatch.setenv(so.BUSY_WAIT_ENV, "0")
        release = threading.Event()

        def slow_check(*_a):
            release.wait(5)
            return False, None

        with _env(state, stale=True, check=slow_check):
            result = await so.SearchOrchestrator().run(dict(ARGS))
            assert result["status"] == "busy"
            assert result["job_id"].startswith("auto_reindex-")
            assert result["server_activity"][0]["job_id"] == result["job_id"]
            assert "Another index operation" not in result["message"]
            release.set()
            await so._AUTO_REINDEX_RUNS[PROJECT].task

    @pytest.mark.asyncio
    async def test_cancelled_job_is_marked_error(self, state, monkeypatch):
        monkeypatch.setenv(so.BUSY_WAIT_ENV, "0")
        entered = threading.Event()
        release = threading.Event()

        def slow_check(*_a):
            entered.set()
            release.wait(5)
            return False, None

        with _env(state, stale=True, check=slow_check):
            result = await so.SearchOrchestrator().run(dict(ARGS))
            task = so._AUTO_REINDEX_RUNS[PROJECT].task
            assert await asyncio.to_thread(entered.wait, 5)  # task is in the thread
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
        job = await get_job_registry().get(result["job_id"])
        assert (job.status, job.error) == ("error", "cancelled")

    @pytest.mark.asyncio
    async def test_dimension_mismatch_in_time_keeps_existing_reply(
        self, state, monkeypatch
    ):
        monkeypatch.setenv(so.BUSY_WAIT_ENV, "5")
        err = DimensionMismatchError(
            "dim 512 != 1024",
            embedder_dim=512,
            index_dim=1024,
            embedder_model="a",
            index_model="b",
        )

        def boom(*_a):
            raise err

        with _env(state, stale=True, check=boom):
            result = await so.SearchOrchestrator().run(dict(ARGS))
        assert result["error"] == "Dimension mismatch"
        job = await get_job_registry().latest_for_target(PROJECT)
        assert job.status == "error"

    @pytest.mark.asyncio
    async def test_other_error_in_time_propagates(self, state, monkeypatch):
        monkeypatch.setenv(so.BUSY_WAIT_ENV, "5")

        def boom(*_a):
            raise RuntimeError("disk full")

        with (
            _env(state, stale=True, check=boom),
            pytest.raises(RuntimeError, match="disk full"),
        ):
            await so.SearchOrchestrator().run(dict(ARGS))
