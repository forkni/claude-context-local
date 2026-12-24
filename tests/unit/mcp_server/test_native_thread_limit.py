"""Value rules of ``mcp_server.server._limit_native_threads``.

That it runs before numpy loads needs a fresh interpreter; see
``tests/fast_integration/test_native_thread_limit.py``.
"""

from __future__ import annotations

import os

import pytest

from mcp_server import server


@pytest.mark.parametrize(
    ("cpu_count", "expected"),
    [
        pytest.param(28, "8", id="many-cpus-capped"),
        pytest.param(4, "4", id="few-cpus-use-all"),
        pytest.param(None, "8", id="unknown-cpu-count"),
    ],
)
def test_unset_variable_gets_the_cap(
    monkeypatch: pytest.MonkeyPatch, cpu_count: int | None, expected: str
) -> None:
    # setenv first: monkeypatch then restores the variable the function writes.
    monkeypatch.setenv("OMP_NUM_THREADS", "")
    monkeypatch.setattr(server.os, "cpu_count", lambda: cpu_count)

    server._limit_native_threads()

    assert os.environ["OMP_NUM_THREADS"] == expected


def test_user_value_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMP_NUM_THREADS", "16")

    server._limit_native_threads()

    assert os.environ["OMP_NUM_THREADS"] == "16"
