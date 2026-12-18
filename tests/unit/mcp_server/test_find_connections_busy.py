"""find_connections: bounded wait, background job and time limit.

ADR-0008 amendment 2026-12-15: a find_connections call waits for its analysis
only up to MCP_FIND_CONNECTIONS_WAIT_SECONDS, then returns the busy reply with a
job_id. The analysis goes on as a job, identical calls share it, and a wall-clock
budget (MCP_FIND_CONNECTIONS_HARD_LIMIT_SECONDS) ends it with a partial report.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from unittest.mock import Mock, patch

import pytest

from mcp_server.tools import search_handlers as sh
from mcp_server.tools.job_registry import (
    env_seconds,
    get_job_registry,
    reset_job_registry,
)
from search.types import ImpactReport


PROJECT = "/fc-project"
ARGS = {"chunk_id": "src/t.py:1-5:function:target"}


def _report(truncated: bool = False) -> ImpactReport:
    return ImpactReport(
        symbol={"chunk_id": ARGS["chunk_id"]},
        chunk_id=ARGS["chunk_id"],
        direct_callers=[{"chunk_id": "a.py:1-2:function:a", "confidence": "exact"}],
        indirect_callers=[],
        similar_code=[],
        total_impacted=1,
        unique_files={"a.py"},
        dependency_graph={},
        truncated=truncated,
        depth_reached=1 if truncated else None,
    )


@contextlib.contextmanager
def _handler_env(analyze_impact):
    """Patch the handler's collaborators; *analyze_impact* is the analyzer's method."""
    state = Mock()
    state.current_project = PROJECT
    analyzer = Mock()
    analyzer.analyze_impact = analyze_impact
    with (
        patch("mcp_server.tools.search_handlers.get_searcher"),
        patch("mcp_server.tools.search_handlers.get_state", return_value=state),
        patch("mcp_server.tools.decorators.get_state", return_value=state),
        patch("mcp_server.tools.search_handlers.RelationshipAnalyzer") as cls,
    ):
        cls.from_searcher.return_value = analyzer
        yield


@pytest.fixture(autouse=True)
def _isolated_jobs():
    reset_job_registry()
    yield
    registry = get_job_registry()
    reset_job_registry()
    assert registry._runs == {}


@pytest.fixture
def short_wait(monkeypatch):
    monkeypatch.setenv(sh.FIND_CONNECTIONS_WAIT_ENV, "0.05")


@pytest.fixture
def gate():
    """A threading.Event the fake analysis blocks on; always released at teardown."""
    event = threading.Event()
    yield event
    event.set()


async def _job_status(job_id: str, until: str = "done", timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = await get_job_registry().get(job_id)
        if job is not None and job.status == until:
            return job.status
        await asyncio.sleep(0.01)
    job = await get_job_registry().get(job_id)
    return job.status if job is not None else "missing"


class TestWaitSetting:
    @pytest.mark.parametrize(
        ("raw", "allow_zero", "expected"),
        [
            (None, True, 7.0),
            ("2.5", True, 2.5),
            ("0", True, 0.0),
            ("0", False, 7.0),
            ("abc", True, 7.0),
            ("-1", True, 7.0),
            ("nan", True, 7.0),
        ],
        ids=[
            "unset",
            "float",
            "zero-ok",
            "zero-refused",
            "not-a-number",
            "negative",
            "nan",
        ],
    )
    def test_env_parsing(self, monkeypatch, raw, allow_zero, expected):
        if raw is None:
            monkeypatch.delenv("FC_TEST_SECONDS", raising=False)
        else:
            monkeypatch.setenv("FC_TEST_SECONDS", raw)
        assert env_seconds("FC_TEST_SECONDS", 7.0, allow_zero=allow_zero) == expected

    def test_defaults(self):
        assert sh.DEFAULT_FIND_CONNECTIONS_WAIT_SECONDS == 20.0
        assert sh.DEFAULT_FIND_CONNECTIONS_HARD_LIMIT_SECONDS == 120.0


@pytest.mark.asyncio
async def test_fast_analysis_returns_the_result_and_records_a_done_job():
    with _handler_env(Mock(return_value=_report())):
        result = await sh.handle_find_connections(dict(ARGS))

    assert [e["chunk_id"] for e in result["direct_callers"]] == ["a.py:1-2:function:a"]
    assert "status" not in result
    job = await get_job_registry().latest_for_target(PROJECT)
    assert job is not None
    assert job.kind == "find_connections"
    assert job.status == "done"
    assert job.result is not None
    assert job.result["direct_callers"] == result["direct_callers"]


@pytest.mark.asyncio
async def test_slow_analysis_returns_busy_reply_then_the_job_holds_the_result(
    short_wait, gate
):
    def slow(**_kwargs):
        gate.wait(5)
        return _report()

    with _handler_env(slow):
        reply = await sh.handle_find_connections(dict(ARGS))

        assert reply["status"] == "busy"
        assert reply["retry_after_seconds"] == sh._FIND_CONNECTIONS_RETRY_SECONDS
        assert reply["job_id"].startswith("find_connections-")
        assert "Tracing callers and callees" in reply["message"]
        assert reply["job_id"] in reply["message"]
        ops = [op for op in reply["server_activity"] if op["job_id"] == reply["job_id"]]
        assert ops and ops[0]["kind"] == "find_connections"

        gate.set()
        assert await _job_status(reply["job_id"]) == "done"

    job = await get_job_registry().get(reply["job_id"])
    assert job is not None
    assert job.result is not None
    assert [e["chunk_id"] for e in job.result["direct_callers"]] == [
        "a.py:1-2:function:a"
    ]


@pytest.mark.asyncio
async def test_identical_calls_share_one_analysis(short_wait, gate):
    analyze = Mock(side_effect=lambda **_kw: (gate.wait(5), _report())[1])

    with _handler_env(analyze):
        first, second = await asyncio.gather(
            sh.handle_find_connections(dict(ARGS)),
            sh.handle_find_connections(dict(ARGS)),
        )
        assert first["status"] == second["status"] == "busy"
        assert first["job_id"] == second["job_id"]

        gate.set()
        assert await _job_status(first["job_id"]) == "done"
        assert analyze.call_count == 1

        # A later identical call starts a new analysis: the first one is over.
        gate.set()
        again = await sh.handle_find_connections(dict(ARGS))
        assert "status" not in again
        assert analyze.call_count == 2


@pytest.mark.asyncio
async def test_different_arguments_do_not_share_an_analysis(short_wait, gate):
    analyze = Mock(side_effect=lambda **_kw: (gate.wait(5), _report())[1])

    with _handler_env(analyze):
        a = await sh.handle_find_connections({**ARGS, "max_depth": 1})
        b = await sh.handle_find_connections({**ARGS, "max_depth": 2})
        assert a["job_id"] != b["job_id"]
        gate.set()
        assert await _job_status(a["job_id"]) == "done"
        assert await _job_status(b["job_id"]) == "done"
        assert analyze.call_count == 2


@pytest.mark.asyncio
async def test_truncated_report_is_surfaced(monkeypatch):
    with _handler_env(Mock(return_value=_report(truncated=True))):
        result = await sh.handle_find_connections(dict(ARGS))

    assert result["truncated"] is True
    assert result["depth_reached"] == 1
    assert "Direct callers are complete" in result["truncation_message"]


@pytest.mark.asyncio
async def test_complete_report_has_no_truncation_keys():
    with _handler_env(Mock(return_value=_report())):
        result = await sh.handle_find_connections(dict(ARGS))

    assert not {"truncated", "depth_reached", "truncation_message"} & set(result)


@pytest.mark.asyncio
async def test_analysis_gets_a_budget_from_the_hard_limit_setting(monkeypatch):
    monkeypatch.setenv(sh.FIND_CONNECTIONS_HARD_LIMIT_ENV, "30")
    analyze = Mock(return_value=_report())
    before = time.monotonic()

    with _handler_env(analyze):
        await sh.handle_find_connections(dict(ARGS))

    budget = analyze.call_args.kwargs["budget"]
    assert before + 30 <= budget.deadline <= time.monotonic() + 30
    assert budget.exhausted is False


@pytest.mark.asyncio
async def test_failing_analysis_surfaces_the_error_and_marks_the_job():
    with _handler_env(Mock(side_effect=ValueError("boom"))):
        result = await sh.handle_find_connections(dict(ARGS))

    assert "error" in result
    assert "boom" in str(result)
    job = await get_job_registry().latest_for_target(PROJECT)
    assert job is not None
    assert job.status == "error"
    assert job.error == "boom"
