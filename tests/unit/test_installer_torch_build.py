"""The Windows installer must install the PyTorch build that it names (issue #127).

``pyproject.toml`` pins torch to the cu130 index, so a plain ``uv sync`` installs
the CUDA build. ``scripts/batch/sync_dependencies.bat`` is where the installer and
the repair tool choose between that build and the CPU wheel.
"""

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "batch" / "sync_dependencies.bat"
INSTALLER = ROOT / "install-windows.cmd"
REPAIR = ROOT / "scripts" / "batch" / "repair_installation.bat"

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="runs a .bat file")

# Stands in for uv.exe: records its arguments, and fails the command in STUB_FAIL.
UV_STUB = (
    "@echo off\r\n"
    '>>"%~dp0calls.log" echo %*\r\n'
    'if "%~1"=="%STUB_FAIL%" exit /b 7\r\n'
    "exit /b 0\r\n"
)


def _label_body(script: Path, label: str) -> str:
    """Return the lines of a batch subroutine, up to its first ``goto :eof``."""
    text = script.read_text(encoding="ascii")
    match = re.search(rf"^:{label}\s*$(.*?)^goto :eof", text, re.M | re.S)
    assert match, f"{script.name} has no subroutine :{label}"
    return match.group(1)


def _run_helper(
    tmp_path: Path, *args: str, installed: str = "", fail: str = "", gpu: bool = True
):
    """Run a copy of the helper in a fake project; return (exit code, uv calls).

    A stub ``nvidia-smi`` stands in for the machine's GPU: ``gpu`` says if it lists one.
    """
    batch_dir = tmp_path / "scripts" / "batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(HELPER, batch_dir / HELPER.name)
    if installed:
        site = tmp_path / ".venv" / "Lib" / "site-packages"
        (site / f"torch-{installed}.dist-info").mkdir(parents=True, exist_ok=True)
    stub = tmp_path / "uv_stub.cmd"
    stub.write_bytes(UV_STUB.encode("ascii"))
    listing = "echo GPU 0: Stub GPU" if gpu else "exit /b 6"
    (tmp_path / "nvidia-smi.cmd").write_bytes(
        f"@echo off\r\n{listing}\r\n".encode("ascii")
    )
    search_path = os.pathsep.join([str(tmp_path), os.environ["PATH"]])

    result = subprocess.run(
        ["cmd", "/c", str(batch_dir / HELPER.name), *args],
        env={**os.environ, "PATH": search_path, "UV_BIN": str(stub), "STUB_FAIL": fail},
        capture_output=True,
        text=True,
        timeout=60,
    )
    log = tmp_path / "calls.log"
    calls = log.read_text().splitlines() if log.exists() else []
    log.unlink(missing_ok=True)
    return result.returncode, [call.strip() for call in calls]


def _locked_torch_versions() -> set[str]:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    return {
        package["version"].split("+")[0]
        for package in lock["package"]
        if package["name"] == "torch"
    }


@pytest.mark.parametrize(
    ("label", "flag"),
    [("install_cpu_mode", "--cpu"), ("install_cuda_mode", "--cuda")],
    ids=["cpu", "cuda"],
)
def test_install_mode_asks_for_its_torch_build(label, flag):
    assert f"TORCH_BUILD_FLAG={flag}" in _label_body(INSTALLER, label)


@pytest.mark.parametrize("script", [INSTALLER, REPAIR], ids=["installer", "repair"])
def test_script_syncs_through_the_helper(script):
    text = script.read_text(encoding="ascii")

    assert not re.search(r'uv\.exe"?\s+sync', text), "direct uv sync installs cu130"
    assert HELPER.name in text


def test_cpu_wheel_version_matches_the_lockfile():
    spec = re.search(
        r"TORCH_CPU_SPEC=torch==([\d.]+)\+cpu", HELPER.read_text(encoding="ascii")
    )

    assert spec, "the helper names no CPU wheel version"
    assert {spec.group(1)} == _locked_torch_versions()


@windows_only
def test_cpu_build_skips_the_locked_torch_and_installs_the_cpu_wheel(tmp_path):
    code, calls = _run_helper(tmp_path, "--cpu")

    version = _locked_torch_versions().pop()
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    assert code == 0
    assert calls == [
        "sync --no-install-package torch",
        f'pip install --python "{python}" --no-deps '
        "--index-url https://download.pytorch.org/whl/cpu "
        f'"torch=={version}+cpu"',
    ]


@windows_only
def test_cuda_build_is_a_plain_sync_even_over_a_cpu_venv(tmp_path):
    code, calls = _run_helper(tmp_path, "--cuda", installed="2.13.0+cpu")

    assert (code, calls) == (0, ["sync"])


@windows_only
@pytest.mark.parametrize(
    ("installed", "gpu", "uses_cpu_wheel"),
    [
        ("2.13.0+cpu", True, True),
        ("2.13.0+cu130", False, False),
        ("", True, False),
        ("", False, True),
    ],
    ids=["cpu-venv", "cuda-venv", "new-venv-gpu", "new-venv-no-gpu"],
)
def test_without_a_build_flag_the_installed_build_is_kept(
    tmp_path, installed, gpu, uses_cpu_wheel
):
    code, calls = _run_helper(tmp_path, installed=installed, gpu=gpu)

    assert code == 0
    assert any("whl/cpu" in call for call in calls) is uses_cpu_wheel


@windows_only
def test_sync_flags_are_passed_to_uv(tmp_path):
    _, calls = _run_helper(tmp_path, "--cpu", "--all-extras")

    assert calls[0] == "sync --all-extras --no-install-package torch"


@windows_only
@pytest.mark.parametrize(
    ("failing", "calls_made"), [("sync", 1), ("pip", 2)], ids=["sync", "pip"]
)
def test_a_failed_uv_command_fails_the_helper(tmp_path, failing, calls_made):
    code, calls = _run_helper(tmp_path, "--cpu", fail=failing)

    assert code == 7
    assert len(calls) == calls_made


def _fake_venv(tmp_path: Path) -> None:
    """The installer creates .venv before it calls the helper."""
    (tmp_path / ".venv" / "Lib" / "site-packages").mkdir(parents=True)


@windows_only
def test_a_failed_cpu_install_does_not_turn_into_the_cuda_build(tmp_path):
    _fake_venv(tmp_path)
    failed, _ = _run_helper(tmp_path, "--cpu", fail="pip")

    code, calls = _run_helper(tmp_path)

    assert (failed, code) == (7, 0)
    assert any("whl/cpu" in call for call in calls)


@windows_only
@pytest.mark.parametrize(
    ("last_choice", "installed"),
    [("--cpu", "2.13.0+cu130"), ("--cuda", "")],
    ids=["installed-build-wins", "cuda-choice-replaces-cpu"],
)
def test_an_old_cpu_choice_does_not_override(tmp_path, last_choice, installed):
    _fake_venv(tmp_path)
    _run_helper(tmp_path, "--cpu")
    _run_helper(tmp_path, last_choice)

    _, calls = _run_helper(tmp_path, installed=installed)

    assert calls == ["sync"]


def _installer_menu(tmp_path: Path, smi_body: str) -> str:
    """Show the real installer's menu with a stub nvidia-smi, then exit."""
    shutil.copy(INSTALLER, tmp_path / INSTALLER.name)
    (tmp_path / "nvidia-smi.cmd").write_bytes(
        ("@echo off\r\n" + smi_body).encode("ascii")
    )
    search_path = os.pathsep.join(
        [str(tmp_path), str(Path(sys.executable).parent), os.environ["PATH"]]
    )
    result = subprocess.run(
        ["cmd", "/c", str(tmp_path / INSTALLER.name)],
        env={**os.environ, "PATH": search_path},
        input="7\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.stdout


@windows_only
def test_nvidia_smi_that_lists_no_gpu_means_the_cpu_build(tmp_path):
    menu = _installer_menu(tmp_path, "echo No devices were found\r\nexit /b 6\r\n")

    assert "[1] Auto-Install (Recommended - CPU-Only)" in menu


@windows_only
def test_a_listed_gpu_means_the_cuda_build_and_shows_its_name(tmp_path):
    # Like the real tool, the stub refuses a query whose "=" and "," were lost:
    # cmd turns both into spaces inside for /f unless they are escaped.
    menu = _installer_menu(
        tmp_path,
        'if "%~1"=="-L" echo GPU 0: Stub GPU\r\n'
        'if "%~1"=="-L" exit /b 0\r\n'
        'if "%*"=="--query-gpu=gpu_name --format=csv,noheader" echo Stub GPU\r\n'
        'if not "%*"=="--query-gpu=gpu_name --format=csv,noheader" echo ERROR: bad query\r\n',
    )

    assert "[1] Auto-Install (Recommended - PyTorch CUDA 13.0 build)" in menu
    assert "GPU: Stub GPU" in menu


@pytest.mark.parametrize(
    "hint_file",
    [
        "scripts/powershell/hf_auth.ps1",
        "scripts/verify_hf_auth.py",
        "docs/INSTALLATION_GUIDE.md",
    ],
    ids=["hf-auth", "verify-hf-auth", "guide"],
)
def test_uv_run_hints_do_not_resync_the_venv(hint_file):
    text = (ROOT / hint_file).read_text(encoding="utf-8")

    resyncing = re.findall(r"uv\.exe run (?!--no-sync).*", text)
    assert not resyncing, "uv run puts the CUDA build back in a CPU venv"
