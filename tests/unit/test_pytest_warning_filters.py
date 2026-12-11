"""Pin the scope of the CPU-only CUDA warning filter in pyproject.toml.

The filter exists for driverless CI runners (see the comment above it in
pyproject.toml). These tests make sure it ignores that one message and
does not widen to other CUDA initialization warnings.
"""

import tomllib
import warnings
from pathlib import Path

import pytest
from _pytest.config import parse_warning_filter


PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"

NOT_SUPPORTED_MSG = (
    "cudaGetDeviceCount() returned cudaErrorNotSupported, likely using older "
    "driver or on CPU machine (Triggered internally at CUDAFunctions.cpp:88.)"
)


def _warn_under_project_filters(message: str) -> list[warnings.WarningMessage]:
    """Emit a UserWarning with only the project's ini filters active.

    Returns the warnings that were recorded (an "ignore" leaves none); an
    "error" filter raises the warning instead.
    """
    with open(PYPROJECT, "rb") as fh:
        filters = tomllib.load(fh)["tool"]["pytest"]["ini_options"]["filterwarnings"]
    with warnings.catch_warnings(record=True) as caught:
        warnings.resetwarnings()
        # pytest applies ini filters top to bottom, each one prepended.
        for entry in filters:
            warnings.filterwarnings(*parse_warning_filter(entry, escape=False))
        warnings.warn(UserWarning(message), stacklevel=1)
    return caught


def test_cpu_only_cuda_warning_is_ignored() -> None:
    assert _warn_under_project_filters(NOT_SUPPORTED_MSG) == []


@pytest.mark.parametrize(
    "message",
    [
        "cudaGetDeviceCount() returned cudaErrorNoDevice",
        "cudaGetDeviceCount() returned cudaErrorInsufficientDriver",
        "CUDA initialization: Unexpected error from cudaGetDeviceCount()",
    ],
    ids=["no-device", "insufficient-driver", "cuda-init"],
)
def test_other_cuda_warnings_still_fail(message: str) -> None:
    with pytest.raises(UserWarning):
        _warn_under_project_filters(message)
