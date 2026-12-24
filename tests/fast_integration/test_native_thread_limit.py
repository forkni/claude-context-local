"""mcp_server.server caps the OpenMP/OpenBLAS pools before numpy loads.

The libraries read ``OMP_NUM_THREADS`` once, at load, so the order of the
imports is the behaviour under test. That needs a fresh interpreter: pytest's
own process has numpy loaded already.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]

# Prints OMP_NUM_THREADS as it stood when numpy was first looked up.
_PROBE = """
import os, sys

class NumpySpy:
    seen = []

    @classmethod
    def find_spec(cls, name, path=None, target=None):
        if name == "numpy":
            cls.seen.append(os.environ.get("OMP_NUM_THREADS"))

sys.meta_path.insert(0, NumpySpy)
import mcp_server.server
import numpy
print("SEEN", NumpySpy.seen[0])
"""


@pytest.mark.parametrize(
    ("user_value", "expected"),
    [
        pytest.param(None, str(min(8, os.cpu_count() or 8)), id="unset-gets-cap"),
        pytest.param("3", "3", id="user-value-kept"),
    ],
)
def test_thread_limit_is_set_before_numpy_loads(
    user_value: str | None, expected: str
) -> None:
    env = {k: v for k, v in os.environ.items() if k != "OMP_NUM_THREADS"}
    env["PYTHONPATH"] = str(REPO_ROOT)
    if user_value is not None:
        env["OMP_NUM_THREADS"] = user_value

    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f"SEEN {expected}" in result.stdout.splitlines()
