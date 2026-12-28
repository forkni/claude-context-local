@echo off
setlocal EnableDelayedExpansion
REM Sync .venv with uv.lock and keep the chosen PyTorch build.
REM Usage: sync_dependencies.bat [--cpu ^| --cuda] [uv sync flags]
REM
REM pyproject.toml pins torch to the cu130 index, so a plain "uv sync" installs the
REM CUDA build. The CPU path syncs everything except torch, then installs the CPU
REM wheel of the same version from the PyTorch CPU index.
REM With neither flag the installed build is kept. With no torch installed, the build
REM chosen last time is used (.venv\torch_build.txt). In a new venv it is the CUDA
REM build if nvidia-smi lists a GPU, else the CPU build.

REM Keep this version equal to the torch version in uv.lock.
set "TORCH_CPU_SPEC=torch==2.13.0+cpu"
set "TORCH_CPU_INDEX=https://download.pytorch.org/whl/cpu"

pushd "%~dp0..\.." || exit /b 1
if not defined UV_BIN if exist ".venv\Scripts\uv.exe" set "UV_BIN=%CD%\.venv\Scripts\uv.exe"
REM A venv made with a global uv has no uv.exe of its own.
if not defined UV_BIN set "UV_BIN=uv"
if not defined UV_CACHE_DIR set "UV_CACHE_DIR=%CD%\.uv-cache"

set "BUILD="
set "SYNC_FLAGS="
if /i "%~1"=="--cpu" (
    set "BUILD=cpu"
    shift
) else if /i "%~1"=="--cuda" (
    set "BUILD=cuda"
    shift
)

:collect_flags
if "%~1"=="" goto flags_collected
set "SYNC_FLAGS=!SYNC_FLAGS! %1"
shift
goto collect_flags

:flags_collected
if defined BUILD goto build_chosen
set "BUILD=cuda"
if exist ".venv\Lib\site-packages\torch-*.dist-info" (
    if exist ".venv\Lib\site-packages\torch-*+cpu.dist-info" set "BUILD=cpu"
) else if exist ".venv\torch_build.txt" (
    findstr /x /c:"cpu" ".venv\torch_build.txt" >nul && set "BUILD=cpu"
) else (
    REM A new venv: take the CUDA build only if there is a GPU for it.
    nvidia-smi -L 2>nul | findstr /b /c:"GPU " >nul || set "BUILD=cpu"
)

:build_chosen
REM Save the choice: a sync or download that fails part way can leave no torch at all.
if exist ".venv\" >".venv\torch_build.txt" echo !BUILD!
if "!BUILD!"=="cpu" goto sync_cpu

call "%UV_BIN%" sync!SYNC_FLAGS!
set "RESULT=!ERRORLEVEL!"
goto done

:sync_cpu
call "%UV_BIN%" sync!SYNC_FLAGS! --no-install-package torch
set "RESULT=!ERRORLEVEL!"
if not "!RESULT!"=="0" goto done
call "%UV_BIN%" pip install --python "%CD%\.venv\Scripts\python.exe" --no-deps --index-url %TORCH_CPU_INDEX% "%TORCH_CPU_SPEC%"
set "RESULT=!ERRORLEVEL!"

:done
REM Again for a new project, where the sync itself made .venv.
if exist ".venv\" >".venv\torch_build.txt" echo !BUILD!
popd
endlocal & exit /b %RESULT%
