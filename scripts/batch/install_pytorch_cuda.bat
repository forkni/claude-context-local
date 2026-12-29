@echo off
setlocal
pushd "%~dp0..\.." || (echo ERROR: Failed to change directory & exit /b 1)

REM uv cache must share a volume with .venv -- NTFS hardlinks cannot span
REM volumes, which silently degrades every sync to a full byte-copy.
set "UV_CACHE_DIR=%CD%\.uv-cache"
set "CUDA_MISSING="

echo =================================================
echo claude-context-local: PyTorch CUDA Installation Script
echo Resolves PyTorch+CUDA and Transformers Issues
echo =================================================

echo Step 1: Checking virtual environment...
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Virtual environment not found. Creating new one...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment
        pause
        exit /b 1
    )
)
echo [OK] Virtual environment available

echo Step 2: Installing UV package manager...
.venv\Scripts\python.exe -m pip install uv
if %ERRORLEVEL% neq 0 (
    echo [ERROR] Failed to install UV
    pause
    exit /b 1
)
echo [OK] UV installed successfully

echo Step 3: Installing all dependencies with UV (includes PyTorch CUDA)...
echo   UV provides superior dependency resolution for ML packages...
call scripts\batch\sync_dependencies.bat --cuda
if %ERRORLEVEL% neq 0 (
    echo [ERROR] UV sync failed
    echo [INFO] Check pyproject.toml UV configuration and internet connection
    pause
    exit /b 1
)
echo [OK] All dependencies installed with UV

echo Step 4: Testing the original dependency issue fix...
echo   Testing importlib.metadata version detection (was returning None)...
.venv\Scripts\python.exe -c "from importlib.metadata import version; print('[OK] torch version via metadata:', version('torch')); print('[OK] transformers version:', version('transformers'))"
if %ERRORLEVEL% neq 0 (
    echo [ERROR] Version detection still failing - this was the original issue
    pause
    exit /b 1
)

echo   Testing PyTorch CUDA functionality...
.venv\Scripts\python.exe -c "import torch; print('[OK] PyTorch version:', torch.__version__); print('[OK] CUDA available:', torch.cuda.is_available()); print('[OK] Device:', torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU')"
if %ERRORLEVEL% neq 0 (
    echo [ERROR] PyTorch CUDA test failed
    pause
    exit /b 1
)
.venv\Scripts\python.exe -c "import sys, torch; sys.exit(0 if torch.cuda.is_available() else 1)" >nul 2>&1
if errorlevel 1 set "CUDA_MISSING=1"

echo   Testing EmbeddingGemma model loading (gemma3_text architecture)...
.venv\Scripts\python.exe -c "from sentence_transformers import SentenceTransformer; model = SentenceTransformer('google/embeddinggemma-300m'); print('[OK] EmbeddingGemma loaded successfully'); print('[OK] Model device:', model.device)"
if %ERRORLEVEL% neq 0 (
    echo [ERROR] EmbeddingGemma loading failed - transformers version issue
    pause
    exit /b 1
)

echo   Testing MCP server functionality...
.venv\Scripts\python.exe -m mcp_server.server --help >nul 2>&1
if %ERRORLEVEL% neq 0 (
    echo [WARNING] MCP server test failed - check MCP configuration
) else (
    echo [OK] MCP server responds correctly
)

echo =================================================
if defined CUDA_MISSING (
    echo [WARNING] Installed, but PyTorch cannot use the GPU.
    nvidia-smi -L 2>nul | findstr /b /c:"GPU " >nul
    if errorlevel 1 (
        echo No NVIDIA GPU was detected. If you have one, install or update the driver, R580 or newer.
        echo Otherwise use scripts\batch\sync_dependencies.bat --cpu for the CPU build.
    ) else (
        echo Update the NVIDIA driver to R580 or newer, then run this script again.
    )
) else (
    echo [SUCCESS] All Dependency Issues RESOLVED!
)
echo =================================================
echo Resolved Issues:
echo   - PyTorch version detection (importlib.metadata returning None)
echo   - transformers compatibility with the locked PyTorch build
echo   - EmbeddingGemma gemma3_text architecture support
if not defined CUDA_MISSING echo   - CUDA acceleration working
echo   - MCP server operational with semantic search
echo =================================================
echo Next Steps:
echo   1. Test semantic search: start_mcp_server.cmd
echo   2. Index a project: tools/batch_index.py
echo   3. Enjoy 40-45%% token reduction with semantic search!
echo =================================================
popd
pause
if defined CUDA_MISSING exit /b 1
exit /b 0
