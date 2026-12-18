"""evaluation.tracer.pytest_callgraph._check_guards: refuse runs that would corrupt the trace.

``pytest.Config`` is a boundary object, so a minimal stand-in supplies the three things
the guard reads: ``workerinput``, ``pluginmanager.hasplugin`` and ``getoption``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from evaluation.tracer.pytest_callgraph import _check_guards


def _config(
    *,
    plugins: tuple[str, ...] = (),
    options: dict | None = None,
    worker: bool = False,
):
    options = options or {}
    config = SimpleNamespace(
        pluginmanager=SimpleNamespace(hasplugin=lambda name: name in plugins),
        getoption=lambda name, default=None: options.get(name, default),
    )
    if worker:
        config.workerinput = {"workerid": "gw0"}
    return config


@pytest.fixture(autouse=True)
def fixed_hash_seed(monkeypatch):
    monkeypatch.setenv("PYTHONHASHSEED", "0")


class TestAcceptedRuns:
    def test_a_plain_serial_run_passes(self):
        _check_guards(_config())

    @pytest.mark.parametrize("numprocesses", [None, 0], ids=["unset", "zero"])
    def test_xdist_installed_but_not_used_passes(self, numprocesses):
        _check_guards(
            _config(plugins=("xdist",), options={"numprocesses": numprocesses})
        )

    def test_randomly_with_an_explicit_seed_passes(self):
        _check_guards(_config(plugins=("randomly",), options={"randomly_seed": 7}))

    def test_seed_zero_is_an_explicit_seed(self):
        _check_guards(_config(plugins=("randomly",), options={"randomly_seed": 0}))


class TestRefusedRuns:
    def test_an_xdist_worker_is_refused(self):
        with pytest.raises(pytest.UsageError, match="xdist worker"):
            _check_guards(_config(worker=True))

    def test_parallel_xdist_is_refused(self):
        with pytest.raises(pytest.UsageError, match="serial run"):
            _check_guards(_config(plugins=("xdist",), options={"numprocesses": 4}))

    @pytest.mark.parametrize(
        "seed", ["default", None, True, "7"], ids=["default", "unset", "bool", "str"]
    )
    def test_randomly_without_an_int_seed_is_refused(self, seed):
        with pytest.raises(pytest.UsageError, match="fixed test order"):
            _check_guards(
                _config(plugins=("randomly",), options={"randomly_seed": seed})
            )

    @pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
    def test_missing_hash_seed_is_refused(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("PYTHONHASHSEED", raising=False)
        else:
            monkeypatch.setenv("PYTHONHASHSEED", value)

        with pytest.raises(pytest.UsageError, match="PYTHONHASHSEED"):
            _check_guards(_config())
