"""Fixtures for the slow integration tier."""

from collections.abc import Generator

import pytest
import torch


@pytest.fixture(scope="session", autouse=True)
def _no_stream_capture_without_cuda() -> Generator[None, None, None]:
    """Answer the CUDA graph-capture query without native code on a CPU host.

    transformers (seen with 5.23.0) calls
    ``torch.cuda.is_current_stream_capturing()`` in every forward pass. With
    the cu130 torch wheel on a Windows host that has no NVIDIA driver (the
    windows-2025 runner of weekly.yml) that native call ends the process with
    an access violation (exit 139, 2026-12-10), which its ``try`` cannot catch.
    With no CUDA device there is no stream to capture, so the answer is False.
    A host with a GPU keeps the real function.
    """
    with pytest.MonkeyPatch.context() as patch:
        if not torch.cuda.is_available():
            patch.setattr(torch.cuda, "is_current_stream_capturing", lambda: False)
        yield
