# Claude Context MCP Installation Guide

## Overview

This guide covers the complete installation process for the Claude Context MCP system, a **Windows-optimized general-purpose semantic code search tool** for software development. The system provides streamlined installation with automated CUDA detection and comprehensive verification.

## Table of Contents

1. [Prerequisites](#prerequisites)
2. [Installation Methods](#installation-methods)
3. [HuggingFace Authentication](#huggingface-authentication)
4. [Claude Code MCP Configuration](#claude-code-mcp-configuration)
5. [Claude Desktop MCP Configuration](#claude-desktop-mcp-configuration)
6. [Dependency Management](#dependency-management)
7. [PyTorch Installation](#pytorch-installation)
8. [Verification & Testing](#verification--testing)
9. [Troubleshooting](#troubleshooting)
10. [Performance Optimization](#performance-optimization)

## Prerequisites

### System Requirements

- **Python**: 3.11+ (tested with Python 3.11.1)
- **Operating System**: Windows 10/11
- **Disk Space**: 3-6 GB free space
  - BGE-M3 model: 1–1.5 GB (default)
  - EmbeddingGemma model: ~1.2 GB
  - Qwen3-0.6B model: ~2.3 GB (long-context, MRL support)
  - F2LLM-v2-0.6B model: ~2.2 GB (best retrieval ordering, opt-in)
  - PyTorch with CUDA: ~2.4 GB
  - Dependencies and cache: ~500 MB
- **Memory**: 4GB RAM minimum, 8GB+ recommended
- **GPU** (optional): NVIDIA GPU with a driver that supports CUDA 13.0 (R580+, primary) or CUDA 12.6 (R560+, fallback)
  - **Startup VRAM (v0.5.17+)**: 0 MB (lazy loading enabled)
  - **After first search**: 1.5-2 GB VRAM (single embedding model, plus ~2GB for the neural reranker if enabled)
  - Single-model mode: 2-4 GB VRAM total
  - RTX 3060 12GB: Comfortable headroom
  - RTX 4090 24GB: Excellent headroom

  Multi-model routing (loading several embedders concurrently) was removed in v0.19.0 —
  the system now loads exactly one embedding model at a time (instant `<150ms` switching
  via per-model index storage).

> **Windows Focus**: This system is optimized for Windows environments with automated installers and comprehensive verification tools.

### Software Dependencies

- **Git**: For cloning the repository
- **UV Package Manager**: Recommended for dependency resolution
- **Claude Code**: For MCP integration

## Installation Methods

### Recommended: Windows One-Click Installation

**The streamlined Windows installation process with automated verification.**

#### Windows Installation (Primary Method)

```powershell
# 1. Clone the repository
git clone https://github.com/forkni/claude-context-local.git
cd claude-context-local

# 2. Run the unified Windows installer
install-windows.cmd

# 3. Verify installation
verify-installation.cmd

# 4. Automatic Claude Code configuration (included in installation)
# If configuration fails, run manually:
.\scripts\batch\manual_configure.bat

# 5. Verify Claude Code configuration
.venv\Scripts\python.exe scripts\manual_configure.py --validate-only
```

**What this provides:**

- ✅ **Smart CUDA Detection**: Automatically detects and installs appropriate PyTorch version
- ✅ **Complete Setup**: All dependencies including hybrid search components
- ✅ **Automatic MCP Configuration**: Claude Code integration configured during installation
- ✅ **Path Verification**: Validates MCP server paths and detects configuration errors
- ✅ **Comprehensive Verification**: Built-in testing with verify-installation.cmd
- ✅ **Windows Optimized**: Specifically designed for Windows environments

#### Installer Menu Options

`install-windows.cmd` presents a menu on every run:

| Option | Installs | Use when |
|--------|----------|----------|
| [1] Auto-Install | Runtime deps only; CUDA build if an NVIDIA GPU is found, else CPU build | First-time setup, end users |
| [2] CPU-Only Installation | Runtime deps only, PyTorch CPU build | No NVIDIA GPU |
| [3] Update/Repair Existing Installation | Runtime deps only; keeps the installed PyTorch build | Refresh an existing venv |
| [4] Developer Install/Repair | Runtime **plus all extras** (`test`, `dev`, `callgraph`, `otel`, `gpu`, `lsp`); keeps the installed PyTorch build; a new venv gets the CUDA build if an NVIDIA GPU is found, else the CPU build | Contributing code — needed for `pytest`, `ruff`, `pyrefly`, `pip-audit`, and the test runner scripts under `scripts/test/` |
| [5] Clear Stale Snapshots/Indexes | — | Repair tool for indexing issues |
| [6] Verify Installation Status | — | Sanity check an existing install |

Option [4] is the supported way to get a venv that can run this repo's own test suite and lint
gate (see `tests/TESTING_GUIDE.md`).

The installer and the repair tool sync the venv through
`scripts\batch\sync_dependencies.bat`. A plain `uv sync` or `uv run` installs the CUDA build,
also in a CPU venv. To refresh a CPU venv by hand, run
`scripts\batch\sync_dependencies.bat --cpu`.

In a CPU venv, `scripts/test/run_tests.sh` accepts the CPU build of the locked torch version.
If you push with the CGW scripts in `scripts/git`, their venv check does not: set
`CGW_UV_SYNC_ARGS="--locked --all-extras --group dev --inexact --no-install-package torch"` in
your `.cgw.conf`.

#### uv Cache Location

The installer points `uv`'s package cache at `.uv-cache/` inside the project directory rather
than uv's machine-wide default (`%LOCALAPPDATA%\uv\cache`). This matters because uv installs
packages via NTFS hardlinks when the cache and the target `.venv` are on the **same volume** —
if they're on different drives (e.g. a machine-wide cache on `C:` with the project on `D:` or
`F:`), hardlinking silently falls back to a full byte-copy of every wheel on every sync, which
can turn a normally-instant `uv sync` into a multi-minute operation for the full dependency set.

`.uv-cache/` is git-ignored and excluded from semantic indexing automatically. The first install
after a fresh clone populates it (one-time cost, same as populating any cache); every sync after
that hardlinks and is fast. It's safe to delete at any time — uv repopulates it as needed.

### Alternative Platforms

For macOS and Linux support, please use the cross-platform version at [FarhanAliRaza/claude-context-local](https://github.com/FarhanAliRaza/claude-context-local), which this project was forked from.

## HuggingFace Authentication

### Overview

The EmbeddingGemma model (`google/embeddinggemma-300m`) requires HuggingFace authentication to download and use. This is a one-time setup that the installer will guide you through.

### Prerequisites

1. **HuggingFace Account**: Create a free account at [https://huggingface.co](https://huggingface.co)
2. **Model Access**: Accept terms at [https://huggingface.co/google/embeddinggemma-300m](https://huggingface.co/google/embeddinggemma-300m)
3. **Access Token**: Create a token with 'Read' permissions at [https://huggingface.co/settings/tokens](https://huggingface.co/settings/tokens)

### Installation Integration

The Windows installer (`install-windows.cmd`) includes automatic HuggingFace authentication:

1. **Automatic Detection**: Checks if you're already authenticated
2. **Interactive Setup**: Prompts for your token if needed
3. **Validation**: Tests token and model access
4. **Error Guidance**: Provides clear steps if authentication fails

### Manual Authentication

If you need to authenticate manually after installation:

#### Option 1: Using PowerShell Helper Script (Recommended)

```powershell
# Authenticate with your token
scripts\powershell\hf_auth.ps1 -Token "hf_your_token_here"

# Test authentication only
scripts\powershell\hf_auth.ps1 -TestOnly

# Clear cache and re-authenticate
scripts\powershell\hf_auth.ps1 -Token "hf_your_token_here" -ClearCache
```

#### Option 2: Command Line

```powershell
# Set environment variable
$env:HF_TOKEN = "hf_your_token_here"

# Or use UV CLI login
.venv\Scripts\uv.exe run --no-sync huggingface-cli login
```

#### Option 3: Standalone Verification

```powershell
# Check HuggingFace authentication status
verify-hf-auth.cmd

# Or run the Python script directly
.venv\Scripts\python.exe scripts\verify_hf_auth.py
```

### Token Requirements

Your HuggingFace token must:

- **Start with `hf_`** (personal access tokens)
- **Have 'Read' permissions** (minimum required)
- **Be associated with an account** that has accepted the EmbeddingGemma model terms

### Troubleshooting Authentication

#### Common Issues

1. **Token Format Error**

   ```
   Error: Token should start with 'hf_'
   ```

   - Solution: Ensure you're using a personal access token, not a different type

2. **Model Access Denied**

   ```
   Error: Repository not found or access denied
   ```

   - Solution: Visit [https://huggingface.co/google/embeddinggemma-300m](https://huggingface.co/google/embeddinggemma-300m) and accept terms

3. **Authentication Failed**

   ```
   Error: Invalid token or insufficient permissions
   ```

   - Solution: Regenerate token with 'Read' permissions

#### Verification Commands

Test your authentication with these commands:

```powershell
# Quick authentication test
.venv\Scripts\python.exe -c "from huggingface_hub import whoami; print(whoami())"

# Model access test
.venv\Scripts\python.exe -c "from huggingface_hub import model_info; print(model_info('google/embeddinggemma-300m').modelId)"

# Full verification
verify-installation.cmd
```

### Model Verification and Connectivity Failures

When a model is not already cached, the system checks that it exists on the
Hugging Face Hub before downloading it. Transient failures in that check are
retried up to three times with a short backoff.

- **`Model '<name>' not found on HuggingFace Hub!`**: Check the model ID for
  typos, confirm that the repository exists, and verify that your account has
  access to it.
- **`Could not verify model '<name>' on HuggingFace Hub after 3 attempts!`**:
  The Hub check failed repeatedly with a non-404 error. Check your internet
  connection, check for a Hugging Face service outage, and try again later.
  This message alone does not prove that the model is absent.

These retries apply to the Hub existence check; they do not retry the model
download itself.

### Security Notes

- **Token Storage**: Tokens are stored locally in `~/.cache/huggingface/token`
- **Environment Variables**: Set `HF_TOKEN` for session-based authentication
- **No Transmission**: Your token is only used locally, never transmitted by our code

## Claude Code MCP Configuration

### Automatic Configuration

The Windows installer (`install-windows.cmd`) automatically configures Claude Code MCP integration during installation:

1. **Automatic Detection**: Checks if Claude Code is installed and accessible
2. **MCP Server Registration**: Registers the code-search MCP server with Claude Code
3. **Configuration Verification**: Tests the configuration after setup
4. **Error Recovery**: Offers retry option if configuration fails

**Note on Authentication**: This MCP server does not require OAuth authentication. If Claude Code's `/mcp` menu shows an 'Authenticate' option for the code-search server, it can be safely ignored - no authentication is needed. This is a standard Claude Code UI element that appears for all MCP servers.

### Manual Configuration

If automatic configuration fails or you need to reconfigure:

```powershell
# Configure globally (recommended - works from any directory)
.\scripts\batch\manual_configure.bat

# Configure for current project only
.\scripts\batch\manual_configure.bat

# Remove existing configuration
.\scripts\batch\manual_configure.bat -Remove

# Test MCP server before configuration
.\scripts\batch\manual_configure.bat -Test
```

### Configuration Features

#### Smart Update Detection

The configuration script detects existing MCP server configurations:

1. **Checks for Existing Configuration**: Reads `.claude.json` to detect code-search server
2. **Shows Current Settings**: Displays command and args of existing configuration
3. **Prompts Before Overwriting**: Asks user permission before updating
4. **Safe Removal**: Removes old configuration before adding new one

**Example:**

```
[WARNING] code-search MCP server is already configured
Current configuration:
  Command: C:\old\path\wrapper.bat

Update configuration? (y/N)
```

#### Path Verification

After configuration, verify that the MCP server path is valid:

```powershell
# Verify Claude Code configuration
.venv\Scripts\python.exe scripts\manual_configure.py --validate-only
```

**Verification Checks:**

- ✅ Finds `.claude.json` configuration file (global or project-specific)
- ✅ Confirms code-search MCP server exists in configuration
- ✅ **Validates MCP server path exists on disk**
- ✅ Reports configuration status and provides troubleshooting guidance

**Example Output:**

```
[OK] code-search MCP server is configured!
Configuration details:
  Command: F:\path\to\wrapper.bat

[OK] MCP server path exists: F:\path\to\wrapper.bat
[SUCCESS] Claude Code is properly configured for semantic code search!
```

**If Path is Invalid:**

```
[ERROR] MCP server path does not exist: E:\invalid\path\wrapper.bat

[PROBLEM] The configured path is invalid or the file has been moved
[SOLUTION] Reconfigure Claude Code integration:
  .\.\scripts\batch\manual_configure.bat
```

### Configuration Modes

**Wrapper Script (Default):**

- Uses `mcp_server_wrapper.bat` for cross-directory compatibility
- Works from any location (VS Code, different folders, command prompt)
- Automatically sets correct working directory

```powershell
# Use wrapper script (default)
.\scripts\batch\manual_configure.bat

# Explicit wrapper mode
.\scripts\batch\manual_configure.bat -UseWrapper -Global
```

**Direct Python Mode:**

- Uses Python interpreter directly
- Requires correct working directory
- Advanced users only

```powershell
# Direct Python mode
.\scripts\batch\manual_configure.bat -DirectPython -Global
```

### GitHub Actions Integration (Optional)

For interactive Claude Code assistance in GitHub issues and pull requests:

**Setup Steps**:

1. Add `ANTHROPIC_API_KEY` to repository secrets (Settings → Secrets and variables → Actions)
2. Workflow `.github/workflows/claude.yml` enables @claude mentions
3. Use @claude in issues, PRs, and comments for AI assistance

**Features**:

- Interactive code review via @claude mentions
- Automated assistance in pull requests
- Custom commands in `.claude/commands/` directory

📚 **Complete integration guide**: [docs/GIT_WORKFLOW.md](GIT_WORKFLOW.md#-claude-code-github-integration)

### Troubleshooting Configuration

#### Claude Code Not Found

```
[WARNING] Claude Code configuration failed
[INFO] Common causes:
  - Claude Code not installed or not in PATH
  - 'claude' command not available
```

**Solution:**

1. Ensure Claude Code is installed
2. Verify `claude` command is in PATH
3. Restart terminal after installation
4. Run configuration manually after fixing

#### Configuration Path Errors

If the configured path becomes invalid (moved files, changed drives):

```powershell
# Check current configuration
.venv\Scripts\python.exe scripts\manual_configure.py --validate-only

# Reconfigure with correct path
.\scripts\batch\manual_configure.bat

# Or use repair tool
scripts\batch\repair_installation.bat
# Select: Option 3 - Reconfigure Claude Code integration
```

## Claude Desktop MCP Configuration

The **Claude Desktop** app can connect to the **same running HTTP server** as Claude Code (the
server accepts multiple concurrent connections). Because Desktop's config speaks stdio and its
custom-connector UI requires a public HTTPS endpoint, a small `mcp-remote` bridge (run via `npx`)
adapts Desktop's stdio to the local `http://localhost:8765/mcp` server.

**See the dedicated guide: [CLAUDE_DESKTOP_SETUP.md](CLAUDE_DESKTOP_SETUP.md)** for the exact
`claude_desktop_config.json` entry, activation steps, and troubleshooting.

## Dependency Management

### Dependency Structure

The project uses a clean separation between runtime and development dependencies:

**Runtime Dependencies** (`[project.dependencies]`):

- Core ML libraries: `torch`, `sentence-transformers`, `transformers`, `faiss-cpu`
- Search components: `rank-bm25`, `nltk`, `sqlitedict`
- MCP integration: `mcp`, `rich`, `psutil`
- Tree-sitter parsers: Individual language parsers (Python, JS, TS, Go, Rust, C, C++, C#, GLSL, Java)

**Test Dependencies** (`[project.optional-dependencies.test]`):

- `pytest`, `pytest-asyncio`, `pytest-cov`, `pytest-mock`

**Call-Graph Optional Extras** (higher-recall / higher-precision call edges):

| Extra | Packages | Adds |
|-------|----------|------|
| `[callgraph]` | `pyan3>=2.8.0`, `libcst>=1.8.6` | pyan (0.75 confidence) + LibCST FQN resolver (0.90 confidence) |
| `[lsp]` | `basedpyright>=1.21` | basedpyright LSP resolver (0.98 confidence; `lsp_enabled=true` by default, no-ops until this extra is installed) |

The core install (no extras) uses only the in-house AST resolver (0.5/0.7 confidence).
Cross-module call edges benefit most from `[callgraph]`; heavily-typed codebases benefit from `[lsp]`.

```bash
# Core only (in-house AST edges)
pip install -e "."

# Higher-recall cross-module edges (pyan3 + LibCST, MIT/GPL-2.0)
pip install -e ".[callgraph]"

# Highest-accuracy type-inference edges (basedpyright LSP)
pip install -e ".[lsp]"

# Full stack (test + callgraph + lsp)
pip install -e ".[test,callgraph,lsp]"
```

**A bare `uv sync` prunes optional extras it wasn't told to keep** — it resolves strictly to
whatever `--extra`/`--all-extras` flags were passed on that invocation, so re-running plain
`uv sync` (or `uv sync --extra callgraph` without also naming `lsp`) silently uninstalls
`basedpyright` even if a previous `pip install -e ".[lsp]"` put it there. There is no supported
"callgraph but not lsp" combination — `install-windows.cmd` option [4] (`--all-extras`) is the only
documented path that installs `[lsp]`, and it pulls `test`, `dev`, `callgraph`, `otel`, and `gpu`
alongside it. If you only want `[lsp]` added to an existing `uv`-managed environment without
touching the others, name **every** extra you currently have installed alongside `lsp` — check
`uv pip list` first if unsure. For the common `test` + `callgraph` + `otel` environment, that's
`uv sync --extra callgraph --extra test --extra otel --extra lsp`; omitting any of those from the
command prunes it just the same as a bare `uv sync` would. In a CPU venv, give the same flags to
`.\scripts\batch\sync_dependencies.bat` in place of `uv sync`.

To install with test dependencies:

```bash
# UV (recommended)
uv pip install -e ".[test]"

# pip
pip install -e ".[test]"
```

### Why UV is Recommended

1. **Advanced Dependency Resolution**
   - Handles complex version conflicts automatically
   - Prevents incompatible package combinations
   - Resolves PyTorch + transformers + sentence-transformers compatibility

2. **Performance Benefits**
   - Parallel downloads
   - Better caching mechanisms
   - Faster installation times

3. **PyTorch Integration**
   - Built-in support for PyTorch custom indexes
   - Automatic CUDA version detection
   - Handles mixed CPU/GPU dependencies

### UV vs pip Comparison

| Feature | UV | pip |
| --------- | ---- | ---- |
| Dependency Resolution | Advanced SAT solver | Basic backtracking |
| Installation Speed | Fast (parallel) | Slower (sequential) |
| Cache Management | Efficient | Basic |
| PyTorch CUDA | Native support | Manual configuration |
| Conflict Detection | Proactive | Reactive |

## PyTorch Installation

### Version Requirements

- **Required range**: `torch>=2.13.0,<2.14.0` — pinned in `pyproject.toml`, installed automatically by `uv sync`
- **Reason**:
  - The supported embedding models' own PyTorch floors are far below `>=2.13.0`, which is set by security fixes rather than model support
  - The `<2.14.0` ceiling holds each torch move to a retrieval A/B — see `docs/PYTORCH_COMPATIBILITY.md` for the full rationale and CVE tracking
- **CUDA Compatibility**: `pyproject.toml` pins an explicit `cu130` wheel index (default; needs driver R580+, works on RTX 30/40/50-series) with a `cu126` index kept as a manual fallback for drivers R560-R579
- **Compatible Versions**: `pyproject.toml` is the source of truth for the supported `torch`,
  `transformers`, and `sentence-transformers` ranges (and `uv.lock` for what is actually resolved);
  they are deliberately not repeated here because they change with every dependency audit

### Installation Commands

#### UV Method (Recommended)

```bash
# NVIDIA GPU: uv resolves torch via the pinned pytorch-cu130 index, no extra flags needed
uv sync
```

```batch
REM No NVIDIA GPU: a plain "uv sync" would download the CUDA build
.\scripts\batch\sync_dependencies.bat --cpu
```

> **Note**: This project declares `torch` directly. `torchvision` and `torchaudio` are not project dependencies and are not required by the codebase.

#### pip Method (Fallback)

```bash
# CUDA 13.0 build (primary index, driver R580+)
pip install "torch>=2.13.0,<2.14.0" --index-url https://download.pytorch.org/whl/cu130
```

### CUDA Index URLs

- **CUDA 13.0**: `https://download.pytorch.org/whl/cu130` (default; needs driver R580+, works on RTX 30/40/50-series)
- **CUDA 12.6**: `https://download.pytorch.org/whl/cu126` (fallback for drivers R560-R579 that can't run `cu130` wheels)
- **CPU only**: `https://download.pytorch.org/whl/cpu` (used by installer option [2])

> **Note**: See `docs/PYTORCH_COMPATIBILITY.md` for the full CUDA index configuration, the `<2.12.0` ceiling rationale, and troubleshooting steps.

## Verification & Testing

### Comprehensive Verification

The system includes a professional verification tool that tests all components:

```powershell
# Run the comprehensive verification script
verify-installation.cmd

# Expected output:
# [PASS] 15 tests completed successfully
# [OVERALL] Installation is FULLY FUNCTIONAL
# System ready for Claude Code integration
```

**Verification Tests Include:**

- ✅ Virtual environment and Python version
- ✅ PyTorch CUDA availability and GPU detection
- ✅ Core dependencies (transformers, sentence-transformers, FAISS)
- ✅ Hybrid search dependencies (BM25, NLTK)
- ✅ MCP server functionality
- ✅ Multi-language parsers (Python, JS, TS, Java, Go, Rust, C, C++, C#, GLSL)
- ✅ Performance benchmark
- ✅ EmbeddingGemma model loading

### Manual Component Testing

```powershell
# Test basic imports
.venv\Scripts\python.exe -c "import torch; print('PyTorch:', torch.__version__)"

# Test CUDA functionality
.venv\Scripts\python.exe -c "import torch; print('CUDA available:', torch.cuda.is_available())"

# Start MCP server (interactive menu)
start_mcp_server.cmd

# Alternative launcher options
scripts\batch\start_mcp_debug.bat    # Debug mode with enhanced logging
scripts\batch\start_mcp_simple.bat   # Simple mode with minimal output
```

### Dependency Version Validation

After installation, validate that all critical dependencies meet minimum version requirements:

```powershell
# Run version validation
.venv\Scripts\python.exe -m utils.version_check

# Expected output (versions are whatever `uv sync` resolved from uv.lock):
# [OK] torch==<installed version>
# [OK] transformers==<installed version>
# [OK] sentence-transformers==<installed version>
# [OK] numpy==<installed version>
# [OK] faiss-cpu==<installed version>
# All 5 critical dependencies validated successfully
```

**What Gets Validated:**

| Package | Minimum Version | Purpose |
| --------- | ---------------- | --------- |
| torch | >=2.8.0 | Core deep learning framework |
| transformers | >=4.30.0 | Hugging Face model support |
| sentence-transformers | >=2.2.0 | Semantic embedding models |
| numpy | >=1.24.0 | Numerical operations |
| faiss-cpu | >=1.7.0 | Vector search engine |

**Features:**

- Handles CUDA build metadata (e.g., `2.8.0+cu128` correctly compared)
- ASCII-safe output compatible with Windows console
- Clear error messages with upgrade instructions
- Validates at startup to catch environment issues early

**Common Issues:**

```powershell
# If versions are too old
[FAIL] torch==2.0.0 is too old. Required: >=2.8.0

# If package is missing
[FAIL] transformers is not installed. Install with: pip install transformers

# Upgrade dependencies
.venv\Scripts\pip.exe install --upgrade torch transformers sentence-transformers
```

### Advanced Testing Tools

#### Comprehensive Test Suite

The project includes 37 test files organized into professional categories.

**First, install test dependencies:**

```powershell
# UV (recommended)
.venv\Scripts\uv.exe pip install -e ".[test]"

# Or with pip
.venv\Scripts\pip.exe install -e ".[test]"
```

**Then run tests:**

```powershell
# Run all tests (37 test files)
.venv\Scripts\python.exe -m pytest tests/ -v

# Unit tests only (14 files) - Fast component testing
.venv\Scripts\python.exe -m pytest tests/unit/ -v

# Integration tests only (23 files) - Workflow validation
.venv\Scripts\python.exe -m pytest tests/integration/ -v

# Run with coverage report
.venv\Scripts\python.exe -m pytest tests/ --cov=. --cov-report=html

# Quick validation test
.venv\Scripts\python.exe -m pytest tests/unit/test_imports.py -v
```

#### Test Categories

- **Unit Tests** (`tests/unit/`): Component isolation testing for search, indexing, evaluation
- **Integration Tests** (`tests/integration/`): End-to-end workflow testing for MCP, installation, CUDA
- **Test Fixtures** (`tests/fixtures/`): Reusable mocks and sample data
- **Test Data** (`tests/test_data/`): Sample projects in Python, GLSL, multi-language

#### Development Debug Tools

The tracked installation tools are available from the repository root:

- `verify-installation.cmd` runs the installation checks.
- `scripts/batch/repair_installation.bat` provides the repair menu.

📚 **Complete testing guide**: [tests/README.md](../tests/README.md)

### MCP Server Launcher Scripts

The system provides multiple launcher options for different use cases:

#### Main Launcher (start_mcp_server.cmd)

```powershell
# Interactive menu
start_mcp_server.cmd
```

**Features:**

- Interactive menu with configuration options
- Performance benchmarking integration
- Installation and verification tools
- Project indexing and search utilities
- All menu options verified and functional

#### Debug Mode (start_mcp_debug.bat)

```powershell
# Enhanced logging and error reporting
scripts\batch\start_mcp_debug.bat
```

**Features:**

- Verbose output for troubleshooting
- Enhanced error reporting
- Debug environment variables set
- Detailed execution logging

#### Simple Mode (start_mcp_simple.bat)

```powershell
# Minimal output for production use
scripts\batch\start_mcp_simple.bat
```

**Features:**

- Minimal console output
- Suppressed debug messages
- Clean production startup
- Error-only reporting

## Performance Verification (Optional)

After successful installation, verify system performance and validate token efficiency claims:

### Quick Performance Test

```bash
# Token efficiency test (Recommended, ~10 seconds)
.venv\Scripts\python.exe evaluation/run_evaluation.py token-efficiency --max-instances 1
```

**Expected Results:**

- ✅ **Token Savings**: 63% reduction vs traditional file reading (see BENCHMARKS.md)
- ✅ **GPU Acceleration**: 8.6x faster indexing (with CUDA GPU)
- ✅ **Search Quality**: High precision on test scenarios

### Individual Benchmarks

```bash
# Token efficiency only (fastest validation)
.venv\Scripts\python.exe evaluation/run_evaluation.py token-efficiency --max-instances 1

# Full token efficiency suite
.venv\Scripts\python.exe evaluation/run_evaluation.py token-efficiency

# Custom project evaluation
.venv\Scripts\python.exe evaluation/run_evaluation.py custom --project test_evaluation
```

### Performance Validation Checklist

- [ ] **GPU Detection**: System detects your GPU correctly
- [ ] **Token Efficiency**: Shows >99% token reduction
- [ ] **Indexing Speed**: Fast index building (seconds, not minutes)
- [ ] **Search Quality**: Finds relevant code chunks for queries
- [ ] **Memory Management**: Proper cleanup after benchmarks

**If benchmarks fail**: Check GPU drivers, verify PyTorch CUDA installation, or run with `--cpu` flag for CPU-only testing.

📊 **Complete benchmark results**: [View Detailed Benchmarks](BENCHMARKS.md)

## Troubleshooting

### Repair Tools

The system includes comprehensive repair tools for common issues:

#### Automated Repair Tool

```powershell
# Launch the repair tool with interactive menu
scripts\batch\repair_installation.bat
```

**Available Repair Options:**

1. **Clear all Merkle snapshots** - Fixes stale change detection causing "No changes detected" errors
2. **Clear project indexes** - Resets search state and FAISS indexes
3. **Reconfigure Claude Code integration** - Re-registers MCP server with Claude Code
4. **Verify dependencies** - Checks all Python packages and versions
5. **Full system reset** - Clears both indexes and snapshots (fresh start)
6. **Return to main menu** - Exit without changes

**When to Use:**

- "No changes detected" despite file modifications
- Search results are stale or incorrect
- MCP server not showing up in Claude Code
- After major system updates or model changes

#### Force Reindex

If incremental indexing fails to detect changes:

```powershell
# Option 1: Via interactive menu
start_mcp_server.cmd
# Select: Option 3 - Force Re-index Existing Project

# Option 2: Via command line
.venv\Scripts\python.exe tools\batch_index.py --path "C:\Projects\MyProject" --mode force

# Option 3: Via repair tool
scripts\batch\repair_installation.bat
# Select: Option 1 - Clear all Merkle snapshots
```

**Force Reindex Features:**

- Bypasses Merkle tree snapshot checking
- Performs full reindex of all files
- Automatically deletes stale snapshots (v0.5.1+)
- Useful after git operations or file system changes

#### Several projects in one run

In Project Management, options 2 (incremental re-index), 3 (force re-index), 8 (Make SCIP
Index) and 9 (Make SCIP Index + Full Index Pass) accept several project numbers, separated by
commas and/or spaces (`1,3,5` or `1 3 5`). The projects run one after another, in the order you
type them, each in its own Python process. A failed project does not stop the others. A summary
after the last project shows the counts of ok, failed and skipped projects, and the names of the
failed projects. SCIP options skip projects without a `Cargo.toml`. Option 9 makes the SCIP
index and then runs a full index pass, so the call graph reads the new SCIP table at once. An
incremental pass does not rebuild the call graph when no files changed. For a project with
`call_graph.rust_scip` off, option 9 makes the SCIP index only.

#### Advanced Cleanup Utilities

For manual cleanup of orphaned snapshots and indices:

```powershell
# Clean up orphaned Merkle snapshots
.venv\Scripts\python.exe tools\cleanup_stale_snapshots.py

# Clean up orphaned project indices
.venv\Scripts\python.exe tools\cleanup_orphaned_projects.py
```

**When to Use:**

- `cleanup_stale_snapshots.py` - Removes Merkle snapshots for deleted projects or old model dimensions
- `cleanup_orphaned_projects.py` - Removes project indices that no longer have source directories

These utilities are interactive and will show you what will be deleted before proceeding.

### Common Issues

#### 1. DLL Loading Errors

**Error**: `OSError: [WinError 193] %1 is not a valid Win32 application`

**Solution**:

```bash
# NVIDIA GPU: reinstall the CUDA build
.\.venv\Scripts\uv.exe pip install --reinstall --no-deps "torch>=2.13.0,<2.14.0" --index-url https://download.pytorch.org/whl/cu130

# No NVIDIA GPU: reinstall the CPU build
.\.venv\Scripts\uv.exe pip install --reinstall --no-deps "torch>=2.13.0,<2.14.0" --index-url https://download.pytorch.org/whl/cpu
```

**Cause**: Corrupted PyTorch installation or architecture mismatch

#### 2. Version Conflicts

**Error**: `module 'torch.utils._pytree' has no attribute 'register_pytree_node'`

**Solution**:

```bash
# Ensure PyTorch is within the pinned range (>=2.13.0,<2.14.0)
uv pip install --upgrade "torch>=2.13.0,<2.14.0" --index-url https://download.pytorch.org/whl/cu130
# No NVIDIA GPU: use https://download.pytorch.org/whl/cpu as the index URL
```

**Cause**: Old PyTorch version incompatible with newer transformers

#### 3. NumPy Compatibility

**Error**: `A module that was compiled using NumPy 1.x cannot be run in NumPy 2.1.2`

**Solution**: UV automatically handles this, but for manual fix:

```bash
pip install "numpy<2.0"
```

#### 4. gemma3_text Architecture Error

**Error**: `The checkpoint you are trying to load has model type 'gemma3_text' but Transformers does not recognize this architecture`

**Solution**:

```bash
# Re-sync the project's supported dependencies, keeping the installed PyTorch build
.\scripts\batch\sync_dependencies.bat
```

**Root Cause**: The project requires Transformers 5.14.1 or newer (below 6), which includes the `gemma3_text` architecture used by EmbeddingGemma. The old Transformers 4.x preview command is no longer part of the supported installation path.

#### 5. MCP stdio Transport Issues

**Symptoms**: Claude Code 2.0.22+ experiencing stdio-related bugs:

- Issue #3426: stdio transport parsing errors
- Issue #768: MCP connection failures
- Issue #3487: stdio buffer overflow
- Issue #3369: stdio deadlocks

**Solution**: Use StreamableHTTP Transport as alternative

```powershell
# Option 1: Via interactive menu
start_mcp_server.cmd
# Select: 1 - Quick Start Server (launches HTTP directly)

# Option 2: Direct launcher
scripts\batch\start_mcp_http.bat

# Option 3: Manual start (development)
.venv\Scripts\python.exe -m mcp_server.server --transport http
```

**StreamableHTTP Transport Features:**

- Runs on `http://localhost:8765/mcp`
- Automatic port conflict detection
- Auto-kill for processes on port 8765
- All 20 MCP tools available
- Identical functionality to stdio
- <10ms latency overhead
- Single bidirectional endpoint (no separate POST back-channel)

**When to Use StreamableHTTP:**

- Claude Code version 2.0.22 or later
- Experiencing stdio connection issues
- Need more reliable transport
- Debugging MCP communication
- Multiple concurrent Claude Code sessions

**When to Use stdio:**

- Default Claude Code integration
- No stdio bugs experienced
- Standard MCP workflow

#### 6. Port Conflicts (StreamableHTTP Transport)

**Error**: `Port 8765 is already in use`

**Automatic Resolution**: HTTP launcher detects and offers to kill conflicting process

**Manual Resolution**:

```powershell
# Find process using port 8765
netstat -ano | findstr :8765

# Kill process (replace PID with actual process ID)
powershell -Command "Stop-Process -Id <PID> -Force"
```

**Prevention**: Only run one HTTP server instance at a time

#### 7. WinError 64 - StreamableHTTP Transport Connection Issues

**Error**: `OSError: [WinError 64] The specified network name is no longer available`

**Symptoms**:

- HTTP server starts successfully but shows WinError 64 in logs
- Server accepts initial connections but becomes unresponsive
- Error occurs in asyncio event loop: `asyncio.windows_events.py`

**Root Cause**: Windows asyncio ProactorEventLoop bug where socket errors incorrectly close the listening socket ([Python issue #93821](https://github.com/python/cpython/issues/93821))

**Solution**: **Automatically fixed in v0.5.2+**

The MCP server now automatically detects Windows and uses SelectorEventLoop instead of ProactorEventLoop when running HTTP transport. No user action required.

**Verification**: Check server logs for confirmation message:

```
Windows: Using SelectorEventLoop for HTTP (uvicorn 0.36+ fix)
```

**Additional Mitigation** (Windows Console QuickEdit Mode):

If you still experience connection issues, disable QuickEdit mode in Windows console:

1. Right-click console window title bar → Properties
2. Uncheck "QuickEdit Mode" under "Edit Options"
3. Click OK and restart the HTTP server

**Why this helps**: QuickEdit mode can pause console output when text is selected, causing connection timeouts.

**Manual Workaround** (for older versions < 0.5.2):

```python
# Add before mcp.run() in mcp_server/server.py
if platform.system() == "Windows" and transport == "sse":
    import asyncio

    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
```

#### 8. First Search is Slow (5-10 seconds)

**Symptom**: First search after server startup takes 8-15 seconds

**Root Cause**: **Normal behavior** - Lazy model loading (v0.5.17+)

**What's Happening**:

- Models load on-demand (not at startup) to reduce startup VRAM from 4.86GB to 0 MB
- **First search**: 5-10s model loading + 3-5s search = 8-15s total
- **Subsequent searches**: 3-5s (models stay loaded in memory)
- **After cleanup**: Next search requires 5-10s reload (one-time)

**Verification**:

```powershell
# 1. Check VRAM before first search
/get_memory_status
# Output: {"allocated_vram_mb": 0, "models_loaded": 0}

# 2. Run first search (slow, loads models)
/search_code "authentication"
# Takes 8-15s - THIS IS NORMAL

# 3. Check VRAM after first search
/get_memory_status
# Output: {"allocated_vram_mb": 1500-5300, "models_loaded": 1-3}

# 4. Run second search (fast, models cached)
/search_code "error handling"
# Takes 3-5s - models already loaded
```

**This is EXPECTED behavior, not a bug**:

✅ **Benefits**:

- **Zero startup VRAM**: 0 MB vs 4.86GB (100% reduction)
- **5-10x faster startup**: 3-5s vs 15-30s server start
- **Instant server ready**: No waiting for model loading

⏱️ **Trade-off**:

- **First search delay**: 5-10s one-time model loading per session
- **After cleanup**: Models reload on next search (5-10s)

**To free memory after use**:

```powershell
/cleanup_resources
# Unloads models, returns to 0 MB VRAM
# Next search will reload models (5-10s)
```

**Performance Timeline**:

```
Server startup:              0 MB VRAM, ready in 3-5s
       ↓ First search:       8-15s (includes 5-10s model load)
       ↓ Models loaded:      1.5-5.3 GB VRAM
       ↓ Searches:           3-5s per search (fast)
       ↓ cleanup_resources:  Returns to 0 MB
       ↓ Next search:        8-15s (models reload)
```

**Related Documentation**:

- Performance expectations: See "Runtime Performance (v0.5.17+)" section above
- Manual cleanup: See `/cleanup_resources` in MCP_TOOLS_REFERENCE.md
- Memory management: Use `/get_memory_status` to monitor VRAM

### Debug Commands

```bash
# Check package versions
uv pip list | grep -E "(torch|transformers|sentence)"

# Test model loading
python -c "from sentence_transformers import SentenceTransformer; model = SentenceTransformer('google/embeddinggemma-300m'); print('Model loaded successfully')"

# Memory check
python -c "import torch; print('GPU memory:', torch.cuda.get_device_properties(0).total_memory // 1024**3, 'GB')"
```

## Performance Optimization

### GPU Acceleration

#### VRAM Management Settings (v0.8.3+)

Two new settings are available to manage GPU memory allocation on systems with limited VRAM (8GB laptops):

**1. RAM Fallback** (`allow_ram_fallback`):

- **Default**: `false` (strict VRAM limit, faster but may OOM)
- **Enabled**: Allows PyTorch to spill to system RAM when dedicated VRAM is full (slower but reliable)
- **Use When**: Experiencing OOM errors with neural reranker on 8GB VRAM laptops
- **Access**: `start_mcp_server.cmd` → 3 (Search Config) → 7 (Performance) → 3 (Configure RAM Fallback)

**2. VRAM Limit Fraction** (`vram_limit_fraction`):

- **Default**: `0.80` (80% of dedicated VRAM)
- **Range**: 70% - 95%
- **Purpose**: Sets hard ceiling for dedicated VRAM usage to prevent shared memory spillover
- **Access**: `start_mcp_server.cmd` → 3 (Search Config) → 7 (Performance) → 4 (Adjust VRAM Limit)

**Recommended Configurations**:

| GPU VRAM | Configuration | Notes |
| ---------- | --------------- | ------- |
| **8GB Laptop** | `allow_ram_fallback: false` | Spill-free, relies on the PyTorch VRAM cap below |
| **10-12GB** | `vram_limit_fraction: 0.80` (default) | Balanced |
| **16GB+** | `vram_limit_fraction: 0.85-0.90` | More headroom |
| **24GB+** | `vram_limit_fraction: 0.90-0.95` | Maximum capacity |

**How They Work Together**:

1. **Batch Sizing**: `gpu_memory_threshold` (70%) calculates optimal batch size
2. **Hard Ceiling**: `vram_limit_fraction` (80%) enforces VRAM limit
3. **Spillover Control**: `allow_ram_fallback` (false) prevents slow shared memory usage

**Automatic adjustment for other processes (Windows)**:

On Windows, the effective VRAM cap is automatically reduced when other processes
(browsers, games, other ML workloads) hold GPU memory at runtime. At each embedding
run and model load, the system re-measures free and allocated VRAM and derives an
effective fraction that prevents our process from overcommitting physical VRAM —
which would otherwise trigger the WDDM driver to evict memory to shared system RAM
(10–100× slower than dedicated VRAM). Check `[VRAM_LIMIT]` log lines for the
requested vs. effective fraction and the per-process breakdown.

**When `allow_ram_fallback=true`**:

- `vram_limit_fraction` is ignored for the *PyTorch* allocator (no PyTorch hard cap set)
- PyTorch can use system RAM when VRAM is full (slower but won't OOM for PyTorch ops)

**Configuration File**: Settings are persisted in `search_config.json` under `performance` section.

**Note**: Changes require MCP server restart to take effect.

---

### Runtime Performance (v0.5.17+)

**Lazy Model Loading**: Embedding models load on-demand during first search, not at server startup.

#### Startup Performance

- **Server startup**: 3-5 seconds (fast, no models loaded)
- **VRAM at startup**: 0 MB (models load on first search)
- **Import time**: ~3s (without model loading overhead)

#### Search Performance

| Phase | VRAM | Time | What's Happening |
| ------- | ------ | ------ | ------------------ |
| Server startup | 0 MB | 3-5s | Fast startup, no models |
| First search (cold) | 0 MB → 1.5-5.3 GB | 8-15s | 5-10s model load + 3-5s search |
| Subsequent searches (warm) | 1.5-5.3 GB | 3-5s | Models cached, instant search |
| After `/cleanup_resources` | 0 MB | N/A | Models unloaded |

#### Memory Usage Lifecycle

```
Startup (server starts):              0 MB VRAM (lazy loading)
↓ First search triggers model load:   5-10s loading time
↓ Models loaded in memory:            1.5-5.3 GB VRAM (depends on config)
↓ Search operations:                  3-5s per search (fast)
↓ Manual cleanup (/cleanup_resources): Returns to 0 MB baseline
↓ Next search after cleanup:          5-10s reload (one-time)
```

#### When Models Load

- **First `/search_code` query** per session (5-10s delay)
- **First `/index_directory` operation** per session
- **After `/cleanup_resources`** (next search reloads models)

#### Optimization Benefits

**Completed Optimizations (v0.5.17+)**:

1. **ThreadPool Reuse** - 71.8% faster parallel search (5.7ms per 50 tasks)
2. **Query Embedding Cache** (v0.8.6+) - 2-3x faster multi-hop search with 300s TTL (eliminates redundant GPU computation)
3. **Lazy Model Loading** - 100% startup VRAM reduction, 5-10x faster startup

**Performance Tips**:

- **First search is slow**: This is normal (5-10s model loading), not a bug
- **Subsequent searches are fast**: Models stay loaded (3-5s per search)
- **Free memory when done**: Use `/cleanup_resources` to unload models
- **Check memory usage**: Use `/get_memory_status` to monitor VRAM

**Trade-offs**:

- ✅ **Benefit**: Instant server startup (3-5s vs 15-30s)
- ✅ **Benefit**: Zero startup VRAM (0 MB vs 4.86GB)
- ⏱️ **Trade-off**: First search has 5-10s model load delay
- ⏱️ **Trade-off**: Models reload after cleanup (5-10s)

1. **CUDA Setup**
   - Install NVIDIA drivers (latest)
   - Verify the driver supports CUDA 13.0 (R580+); no CUDA Toolkit is needed, the wheel bundles the runtime
   - Use cu130 PyTorch builds (fall back to cu126 on drivers R560-R579)

2. **Memory Management**
   - Monitor GPU memory usage during indexing
   - Adjust batch sizes based on available VRAM
   - Clear cache after large operations

### Indexing Performance

1. **Hardware Recommendations**
   - NVIDIA RTX 4090: ~5x speedup vs CPU
   - 16GB+ VRAM for large codebases
   - SSD storage for faster file I/O

2. **Configuration Tuning**
   - Increase embedding batch size for more VRAM
   - Enable incremental indexing for large projects
   - Use FAISS GPU index for faster search

### Token Optimization Results

- **Traditional file reading**: ~5,600 tokens for 3 files
- **Semantic search**: ~400 tokens for targeted results
- **Reduction**: 63% fewer tokens used
- **Speed**: 2-3x faster than traditional approach

## Maintenance

### Regular Updates

```bash
# Update the system
git pull
# Syncs to uv.lock and keeps the installed PyTorch build (CPU or CUDA)
.\scripts\batch\sync_dependencies.bat

# NVIDIA GPU only: reinstall the CUDA build if needed
.\scripts\batch\install_pytorch_cuda.bat
```

### Cache Management

**Query Embedding Cache (v0.8.6+)**:

- **Automatic TTL expiration**: Entries expire after 300 seconds (5 minutes)
- **Configuration**: Set `CLAUDE_QUERY_CACHE_TTL=600` for custom TTL (seconds)
- **Manual cleanup**: Use `/cleanup_resources` MCP tool to clear cache immediately

**Storage Cache**:

```bash
# Clear embedding cache
rm -rf ~/.claude_code_search/models/

# Clear pip cache
pip cache purge

# Clear UV cache
uv cache clean
```

### Monitoring

- Check GPU memory usage with `nvidia-smi`
- Monitor disk space in `~/.claude_code_search/`
- Review MCP server logs for errors

## Support

For issues not covered in this guide:

1. Check the GitHub Issues for your repository
2. Review CLAUDE.md for project-specific documentation
3. Run diagnostic commands from the troubleshooting section
4. Provide system information when reporting bugs

---

## Quick Reference

### Essential Commands

```bash
# Install with UV (recommended), on a PC with an NVIDIA GPU
.\scripts\batch\install_pytorch_cuda.bat
# On a PC with no NVIDIA GPU: run install-windows.cmd and choose option 2

# Test installation
verify-installation.cmd

# Start MCP server
start_mcp_server.cmd

# Index a project
.venv\Scripts\python.exe tools\batch_index.py --path "path\to\project" --mode new
```

### File Locations

- **Scripts**: `scripts/powershell/` (Windows PowerShell), `scripts/batch/` (Windows batch)
- **Configuration**: `CLAUDE.md`, `pyproject.toml`
- **Cache**: `~/.claude_code_search/`
- **Logs**: MCP server stdout/stderr
