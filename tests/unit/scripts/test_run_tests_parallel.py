"""scripts/test/run_tests.sh --parallel: worker count.

Regression (2026-12-10): ``--parallel`` passed ``-n auto``, which is 28 workers on the 28-CPU
dev box. Each worker that collects the full suite imports CUDA torch and commits about 7 GB, so
12 workers already reached the ~97 GB commit ceiling (RAM + the largest pagefile C: can hold):
workers died with WinError 1450/1455 and the controller hung. CI runs ``-n auto`` on a 4-vCPU
ubuntu runner, so a fixed ``-n 4`` is the CI-parity value.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.helpers.bash import find_bash


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "test" / "run_tests.sh"

BASH = find_bash()

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def _run(tmp_path: Path, *args: str, workers: str | None = None) -> str:
    fake = tmp_path / "fake_pytest"
    fake.write_text('#!/usr/bin/env bash\necho "ARGS: $*"\n', newline="\n")
    fake.chmod(0o755)
    env = {"PATH": os.environ["PATH"], "RUN_TESTS_PYTEST": fake.as_posix()}
    if workers is not None:
        env["RUN_TESTS_WORKERS"] = workers
    for key in ("SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE"):
        value = os.environ.get(key)
        if value:
            env[key] = value
    result = subprocess.run(
        [BASH, SCRIPT.as_posix(), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=True,
    )
    (line,) = [ln for ln in result.stdout.splitlines() if ln.startswith("ARGS: ")]
    return line


def test_parallel_defaults_to_four_workers(tmp_path):
    line = _run(tmp_path, "--parallel", "--no-sync-check", "tests/unit")
    assert line == "ARGS: -n 4 --dist loadfile tests/unit"


def test_parallel_worker_count_can_be_overridden(tmp_path):
    line = _run(tmp_path, "--parallel", "--no-sync-check", "tests/unit", workers="auto")
    assert line == "ARGS: -n auto --dist loadfile tests/unit"


def test_serial_by_default(tmp_path):
    line = _run(tmp_path, "--no-sync-check", "tests/unit", "-q")
    assert line == "ARGS: tests/unit -q"
