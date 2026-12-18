# Testing Guide

## Overview

This comprehensive guide covers the testing infrastructure for the Claude Context MCP semantic
search system. The project maintains a professional test suite with 4,300+ passing unit tests (5,800+ before Phase 13.2b collapsed the parametrized golden-set guard)
organized into clear categories for effective quality assurance.

### Current Test Status

✅ **Full suite green in one process** (re-measured 2026-08-20, Phase 13 — see "Phase 13"
below; supersedes the 2026-08-05 numbers this block previously carried):

- **Unit Tests**: **3,997 collected** (`tests/unit/`, `--collect-only -q`) — down from the prior
  5,801 collected almost entirely because of Phase 13.2.b: `test_golden_set_guard.py`'s
  `@pytest.mark.parametrize`d drift guard collapsed from **2,218 individual per-golden-ID cases
  to 4 per-file aggregate cases** (identical protection — each case still asserts every ID in its
  file resolves live against the index, now reported as one failure listing every drifted ID
  instead of one failure per ID). Phase 13.3 added 49 new test functions on top of that drop
  (`test_guidance.py` 25, `test_base_searcher.py` 10, `test_deprecation.py` 7, 7 more appended to
  `test_searcher.py`). "3,997 unit tests" is collected-case count, not a claim that the suite
  shrank in what it verifies — see Phase 13.2.b below for the restructure.
  - Chunking (incl. relationships): includes `test_call_edge_resolver.py`,
    `test_call_graph_config.py`, `test_libcst_call_graph.py`,
    `test_lsp_call_graph.py` (1 POSIX skip)
  - Embeddings, Graph, Merkle, Search, MCP Server, Evaluation, Benchmark, Utils
- **Fast Integration Tests**: **102 collected** (`tests/fast_integration/`), unchanged.
- **Integration Tests**: **20 collected** (`tests/integration/`), +1 since 2026-08-05 —
  unrelated to Phase 13, not investigated further here.
- **Slow Integration Tests**: **107 passed, 1 skipped** (`tests/slow_integration/`), 2h39m30s
  wall clock — figures as last measured 2026-08-05 (Phase 13 did not touch this tier); now runs
  automatically in a weekly CI job (`.github/workflows/weekly.yml`, Phase 11.1; this tier never
  ran in any automated job before). The one skip is a runtime `pytest.skip()` conditioned on
  `searcher.embedder is None`, not a decorator-level skip. Two tests dominate the runtime
  (`test_incremental_indexer_class` ~42min, `test_multi_hop_reranking` ~61min) — confirmed
  genuine real-model download/load work, not hangs, since `tests/conftest.py`'s session-wide
  `CODE_SEARCH_STORAGE` redirect forces a fresh, empty model cache for every run of this tier.
- **Total**: `tests/ --ignore=tests/slow_integration/ -m "not slow"` in one process — **4,114
  passed, 2 skipped, 5 subtests passed, 0 failed** (2026-08-20, Phase 13.3 — CI-shaped, `-n auto
  --dist loadfile`). Branch coverage (same scope) is **85.94%** against `fail_under = 84` — see
  "Measuring and gating coverage" and "Phase 13" below for the two separately-measured effects
  behind that jump from the 2026-08-05 baseline (76.24%/`fail_under = 73`): a **scope
  correction** (dropping `tools/` from the coverage denominator, Phase 13.1, +9.39pp with zero
  new tests) and a **genuine ratchet** (Phase 13.3's new tests, +0.31pp) — conflating the two
  would misrepresent a denominator change as earned progress.
- **Resolved (Phase 10.2)**: the intermittent failure previously tracked here in
  `tests/unit/search/test_index_write_stage.py::TestInjectCallEdgesResolverSelection::test_none_resolvers_falls_back_to_default_pair`
  did not reproduce once across 22+ randomized whole-suite runs during the Phase 10 hardening
  pass, including a dedicated 10-run whole-suite loop (`detect_flaky_tests.sh --suite-loop`).
  Phase 10.4's fix to `_reset_singleton_state()` (unconditional imports, closing the path where
  a renamed symbol would silently degrade the reset to a no-op instead of failing the run) is
  the plausible incidental fix — it matches the singleton-reset root cause this note originally
  suspected. Closed as resolved rather than left open; the seed-replay tooling
  (`detect_flaky_tests.sh --suite-loop`) stays available if it resurfaces.
- **Fixed (Phase 10.5)**: `_no_real_storage_pollution` previously diffed a shared directory
  listing (`~/.claude_code_search/{projects,merkle,graphs}`) before/after each test to catch
  production code that bypasses `get_storage_dir()`'s `CODE_SEARCH_STORAGE` redirection. That
  design had no notion of *which process* wrote a file — a live code-search MCP server was
  found to be concurrently auto-reindexing this repo while the suite ran, and its writes (real
  deployed project-hash + model-slug filenames, mtime-confirmed mid-run) were attributed to
  whichever unrelated test's teardown happened to straddle the write. Replaced with a
  process-local write ledger: a session-scoped fixture wraps `builtins.open` (write modes
  only), `os.replace`, `os.rename`, and `Path.mkdir`, recording any target that resolves under
  the real `~/.claude_code_search` together with its call stack; `_no_real_storage_pollution`
  now asserts on that ledger (cleared per test) instead of the directory diff. Immune to writes
  from other processes on the machine, and a leak now names its own call site instead of a bare
  filename. Also closed a related bypass: `mock_snapshot_manager_for_unit_tests` patched
  `merkle.snapshot_manager.SnapshotManager` at its definition-module attribute while its
  docstring claimed this was "sufficient for all imports" — five eager importers
  (`search/incremental_indexer.py`, `search/index_write_stage.py`,
  `mcp_server/tools/status_handlers.py`, `merkle/change_detector.py`, `merkle/__init__.py`)
  bind the class at import time and never saw the patch. Now patches
  `SnapshotManager.__init__` directly, which every holder shares regardless of import style;
  docstring corrected to state what is actually patched.
  The new ledger immediately surfaced a genuine, previously-invisible production leak:
  `search/search_executor.py`'s `search_dense()` read `Path.home() / ".claude_code_search" /
  "models"` directly instead of going through `get_storage_dir()`. The old diff-based guard
  missed it because `Path.mkdir(parents=True, exist_ok=True)` on an already-existing real
  directory (`~/.claude_code_search/models`, which genuinely exists from real deployment
  usage) produces no new directory-listing entry to diff against — the new ledger records the
  call regardless of whether the target pre-existed. Fixed by routing through
  `get_storage_dir()` with the same try/except fallback pattern already used by
  `SnapshotManager.__init__`, so the cache dir now honors `CODE_SEARCH_STORAGE` under test.
  Verified clean: seeds `1059340664` and `3422619523` (both originally failing with real-storage
  writes) now replay with zero such failures. Wall-clock overhead of wrapping `builtins.open`
  measured directly (seed `777002`, `tests/unit/`, one shared outlier test deselected — see
  below): 111.43s wrapped vs. 114.70s with the wrap disabled — the unwrapped run was not
  faster, and the ~3% spread is inside the same collection-count noise band documented for
  Phase 10.6 (5639 vs. 5643 collected items at nominally the same seed). No measurable
  overhead; `builtins.open` stays wrapped alongside `os.replace`/`os.rename`/`Path.mkdir`.
- **Investigated and closed (Phase 10.6)**: a 5-failure run under `--randomly-seed=811371831`
  (`test_index_sync.py` / `test_hybrid_search.py`, all sharing one signature — an explicit
  attribute set on a `MagicMock` not visible to production code at read time) did not reproduce
  across 4 consecutive full-suite replays under the same nominal seed (5,625 collected / 0
  failed each time, vs. the original run's 5,620 collected / 5 failed — a stable 5-item
  collection-count delta). `pytest-randomly`'s seed controls `random.shuffle()` over the
  *collected* item list; it does not make collection itself stable across runs.
  `tests/unit/evaluation/test_golden_set_guard.py` builds its 2,216-case parametrize list
  (`_all_golden_id_cases()`) by reading four `evaluation/*golden*.json` files live at collection
  time — the same files this repo's benchmark scripts (`scripts/benchmark/merge_h_queries.py`,
  `scripts/benchmark/mine_commit_queries.py`) write to as part of routine golden-set
  maintenance (`git log` shows commits to those exact files, e.g. `988f1f9`, from this same
  session window). A concurrent edit to any of those files between the original run and a
  replay shifts the collected count, desynchronizing the shuffle from that point on even under
  an identical `--randomly-seed`. Same failure class as 10.5: an out-of-band process on the
  machine mutating shared state the suite reads without isolation, misattributed as an in-suite
  ordering bug. `search/index_sync.py` and `search/hybrid_searcher.py` are unmodified and clean
  (behaving per ADR-0025); no production or test-mock change was made. Re-open only if the exact
  signature recurs *and* `evaluation/*golden*.json` is confirmed unchanged across the run pair.
- **Fixed (Phase 10.7)**: gate batch 3/5 hit a new signature —
  `test_resolve_bounded_when_server_hangs` failed with `ExceptionGroup: multiple unraisable
  exception warnings (6 sub-exceptions)` (all `ResourceWarning: unclosed file <_io.FileIO ...>`)
  under `--randomly-seed=1552417537`. Neither an isolated file replay nor a full-suite replay at
  that exact seed reproduced it — confirming the GC-timing-dependent misattribution this repo's
  `pyproject.toml` `filterwarnings` comment already predicted: a leaked handle surfaces on
  whichever unrelated test happens to be running when the interpreter reaps it, not on the test
  that leaked it (`test_name_resolution.py`, the file that comment names as a prior victim,
  contains no subprocess/file-handle code of its own). Root cause:
  `_LspClient.close()` (`chunking/relationships/lsp_call_graph.py`) waited on / killed the
  subprocess and joined the reader thread, but never closed `self._proc.stdin`/`stdout`/`stderr`
  or joined `self._stderr_thread` — `subprocess.Popen` does not close its pipe `FileIO` objects on
  `wait()`/`kill()`, only via an explicit `.close()` or its own `__exit__`. Fixed by closing all
  three streams (`contextlib.suppress`-wrapped) and joining `_stderr_thread` in `close()`.
  Regression: `test_initialize_and_close_leaves_no_process` now asserts `.closed` on all three
  streams after `close()`. Verified with `-W error::ResourceWarning` (escalating the
  normally-ignored warning class back to a hard failure): both LSP test files clean, plus two full
  `tests/unit/` runs (one ordered via `-p no:randomly`, one randomly-ordered) both clean at 5,644
  passed / 1 skipped. No evidence found of the second leak site the same `pyproject.toml` comment
  names (`chunking/languages/glsl.py:745`) — current source at that file has zero `open()`/file-handle
  calls, so that half of the original claim could not be located and may already be stale.
  `ignore::ResourceWarning` stays in `pyproject.toml` as defense-in-depth against a leak elsewhere
  in the dependency tree, not because a known first-party leak remains.
- **Fixed (Phase 10.8)**: a deferred-work note claimed "six `tests/unit/` tests run 6–7s vs a <1s
  budget" and "none are integrity gaps." Diagnosis found the second half wrong: those six
  `tests/unit/search/test_hybrid_search.py::TestHybridSearcher` tests were slow because
  `HybridSearcher` was constructed with no `embedder=`, so `search_dense()`'s lazy-embedder branch
  (`search/search_executor.py`) built a **real** `CodeEmbedder` and a real `jina-reranker-v3`
  cross-encoder on the GPU — live HTTPS to `huggingface.co`, a GPU model load, and (per the
  Phase 10.5 write-ledger) a write into real `~/.claude_code_search` home storage, every run. Fixed
  by constructing `HybridSearcher` with an explicit stub embedder and a test-owned
  `SearchConfig(reranker.enabled=False)` (`_stub_search_deps()` helper, reusing the
  `get_search_config` patch pattern `test_weight_change_takes_effect_without_rebuild`
  already established) instead of the after-the-fact `patch("embeddings.embedder.CodeEmbedder")`
  that never touched the reranker's separate load path.
  `test_search_dense_creates_embedder_lazily_when_none` is untouched — it deliberately exercises
  that branch and still does.
  Added a function-scoped autouse guard in `tests/conftest.py`
  (`_block_network_and_real_model_downloads` et al.) so this class of bug fails fast instead of
  silently degrading a `<1s` unit test into multi-second live network/GPU I/O: sets
  `HF_HUB_OFFLINE`/`TRANSFORMERS_OFFLINE` and patches `socket.socket.connect` to raise on any
  non-loopback address, naming the actual call site in the error. `tests/slow_integration/` is
  exempted by path (it legitimately downloads real models); an individual test can opt out with
  `@pytest.mark.allow_network`.
  Separately, escalated `pyproject.toml`'s `filterwarnings` from a blanket ignore-everything list
  to `"error"` first with scoped third-party re-ignores (`torch.*`/`transformers.*`/
  `huggingface_hub.*`/the FAISS SWIG pattern/`ResourceWarning`, the last per Phase 10.7 above) —
  first-party `DeprecationWarning`/`PendingDeprecationWarning`/`UserWarning` now fail the test that
  raises them instead of vanishing. An `-o filterwarnings=always` inventory across the full unit
  tier first confirmed the blast radius was zero pre-existing warnings of those classes (only the
  15 `ResourceWarning`s Phase 10.7 later traced and fixed), so this was a pure policy change with
  no cleanup debt attached.
  Also deleted `tests/conftest.py`'s `pytest_configure` hook: its 9 `addinivalue_line("markers",
  ...)` calls were byte-identical duplicates of `pyproject.toml`'s list (the file `--strict-markers`
  actually reads — `asyncio` was declared there only), and its `warnings.filterwarnings(".*builtin
  type.*")` call duplicated both this file's module-level block and the ini entry above.
  Finally, added an opt-in `--parallel` flag to `scripts/test/run_tests.sh` that injects the same
  `-n auto --dist loadfile` `branch-protection.yml` (`74d0a40`) already uses in CI — serial stays
  the default so `-x`/`--pdb`/per-test output are unaffected; `--parallel tests/unit/` reproduces
  the same 5,644/1-skipped pass count in roughly half the wall-clock.
  **Update (2026-12-10):** `--parallel` now passes `-n 4` (CI parity: the CI runner has 4 vCPUs),
  not `-n auto`. On the 28-CPU dev box `auto` meant 28 workers at ~7 GB commit each, which ran out of
  commit (WinError 1450/1455). `RUN_TESTS_WORKERS` overrides the count.
- **Correction (Phase 5.1):** `test_result_to_dict` in `tests/unit/search/test_incremental_indexer.py`
  originally asserted `IncrementalIndexResult.to_dict()` by exact-equality, including the
  `call_edges_injected` / `call_edge_resolvers` fields added by the in-flight call-graph-injection
  feature. At the time that assertion was written, those fields existed only in an uncommitted
  working tree — checking out that commit alone (e.g. for a `git bisect`) would fail the test. The
  assertion now uses subset validation over the stable fields plus a separate dataclass-field
  completeness check, per "Use subset validation for metadata" below — this passes regardless of
  which in-flight dataclass fields have landed yet.

- **Fixed (Phase 10.9)**: the Phase 10.7/10.8 work above landed in commit `9ed2ed2` untested
  against CI and broke it: the `_LspClient.close()` None-guard gap pyrefly had been silently
  accepting became a real `missing-attribute` error once the `stream.close()` loop was added
  (`Popen.stdin`/`stdout`/`stderr` are typed `IO[bytes] | None`) — fixed with an explicit
  `if stream is None: continue` before the `contextlib.suppress(Exception)` close. Separately,
  the new `_block_real_network` guard (Phase 10.8) converted a pre-existing latent
  machine-dependence into 22 hard test failures: `ModelLoader.load()`
  (`embeddings/model_loader.py`) and `JinaRerankerV3._load_or_fetch()`
  (`search/neural_reranker.py`) both only reach HuggingFace when the on-disk model cache is
  missing/invalid, so 21 tests in `tests/unit/embeddings/test_embedder.py` and 1 in
  `tests/unit/search/test_jina_reranker_v3.py` passed silently on any developer machine with a
  warm cache and failed only on CI's cold one — invisible locally, and CI's own
  `--maxfail=20` run hid the true count (21+1) behind a reported 20. Fixed by adding a
  file-scoped autouse `huggingface_hub.model_info` stub to `test_embedder.py` (42 of its 43
  tests that patch `ModelLoader`'s `SentenceTransformer` were missing it) and the
  already-established-elsewhere-in-the-file `AutoConfig.from_pretrained` patch to
  `test_cleanup_releases_resources`.
  **To reproduce a cold cache locally** (the only way to catch this failure class before
  pushing — a warm dev cache structurally cannot see it), repoint the home dir the loaders
  resolve their cache path from (`Path.home()`; there is no env-var override):

  ```bash
  USERPROFILE='C:\path\to\empty\tmp\dir' HOME='C:\path\to\empty\tmp\dir' \
    ./scripts/test/run_tests.sh tests/unit/ -q -p no:randomly -n 4 --dist loadfile
  ```

  Run this before pushing any change that touches model loading or `tests/conftest.py`'s
  network guard.

- **Fixed (Nightly CI, 2026-08-05)**: the 6-test failure in nightly run 30986597353 (job
  `92242674117`, windows-latest) traced to three root causes, all fixed, none a production
  defect:
  - **`tests/conftest.py`'s write-ledger crashed on integer file descriptors.** The session-wide
    autouse `_install_real_storage_write_ledger` wraps `builtins.open`; multiprocessing's Windows
    `spawn` opens the child pipe via `open(wfd, "wb", closefd=True)` where `wfd` is a raw int, and
    `_record_if_real_storage` unconditionally called `Path(target).resolve()` on it, raising
    `TypeError`. This escaped `ProcessPoolExecutor.submit()` in `run_resolvers()`
    (`chunking/relationships/call_edge_resolver.py`) — silently disabling every process-pool call
    graph resolver (pyan, libcst) under pytest, locally and in CI, with zero prior unit coverage
    of that code path (`TestRunResolvers`'s stubs are never `isinstance`-matched into the
    process-pool branch). Fixed with an `isinstance` guard in `_record_if_real_storage`; regression
    test in `tests/unit/test_conftest_guards.py` (new file — the conftest guards had no prior test
    coverage at all). A second, defensive fix wraps the process-pool submit loop in its own
    per-resolver `try/except` so a future submit failure can't take the thread-pool (LSP) resolvers
    down with it; regression test in `TestRunResolvers` using a real `PyanResolver` instance.
  - **Windows 8.3 short paths** (`C:\Users\RUNNER~1\...` vs. the `Path.resolve()`d
    `C:\Users\runneradmin\...` production code actually stores) broke three raw
    `tempfile.mkdtemp()`-based path comparisons (`test_merkle.py` ×2,
    `test_project_switch.py::test_switch_project_shows_correct_index`). Fixed by pinning
    `tempfile.tempdir` to its resolved form at `tests/conftest.py` module load, before any test
    can call `mkdtemp()` — removes the whole failure class rather than patching the three tests.
  - **No Hugging Face cache in `nightly.yml`** blocked the real `BAAI/bge-m3` download the two
    `@pytest.mark.slow` observability tests need (`test_observability_e2e.py`). Added the same
    `actions/cache` step `weekly.yml` already has, and `@pytest.mark.allow_network` (registered
    but, until now, never actually used anywhere in the suite) to both tests.

  Verified: targeted suite green, `test_call_edge_injection_integration.py` confirmed injecting
  real pyan/libcst/LSP edges under pytest for the first time (previously always silently 0), full
  `tests/ --ignore=tests/slow_integration` green in one process — see "Reproducible baseline"
  below for exact counts.

**Note**: Run `uv run pytest tests/ --ignore=tests/slow_integration -q` for the fast CI subset
(excludes GPU-dependent slow tests, ~2 min).

### Reproducible baseline (Phase 12.3, re-measured 2026-08-05; unit/integration rows re-measured 2026-09-02)

Every count and percentage quoted above and in the root `CLAUDE.md` Quick Reference is
reproducible from one of these commands, re-run 2026-08-05 after the nightly CI fix above:

| Metric | Value | Command |
| ------ | ----- | ------- |
| Unit collected cases | 4,351 (4,349 passed, 2 skipped) as of 2026-09-02 — was 5,801 before Phase 13.2b collapsed the golden-set guard | `bash scripts/test/run_tests.sh tests/unit/ -q` |
| Fast integration | 102 passed | `bash scripts/test/run_tests.sh tests/fast_integration/ -q` |
| Integration | 20 collected, 20 passed, 0 failed (2026-09-02) | `bash scripts/test/run_tests.sh tests/integration/ -q` |
| Slow integration | 108 collected (107 passed, 1 skipped) | `bash scripts/test/run_tests.sh tests/slow_integration/ -v --tb=short --no-cov` (~2h39m wall clock) |
| Full CI-shaped subset | 5,921 passed, 1 skipped, 0 failed (unit + fast_integration + integration; duration not re-measured at this count) | `bash scripts/test/run_tests.sh tests/ --ignore=tests/slow_integration -q` |
| CI-shaped coverage | 76.24% vs. `fail_under = 73` (up from 75.03% on 2026-08-04) | `bash scripts/test/run_tests.sh tests/ --ignore=tests/slow_integration/ --cov --cov-branch --cov-report=term-missing` |
| Golden-set guard share | 2,218 of 5,801 unit cases (~38%) from one parametrized function — collapsed to per-file cases in Phase 13.2b, hence the 2026-09-02 unit count | `.venv/Scripts/python.exe -m pytest tests/unit/evaluation/test_golden_set_guard.py --collect-only -q` |

## Recommended Testing Approach

### Why Run Tests by Module? (legacy workaround — being phased out)

Earlier measurements (2026-07-02) documented 11 cross-module contamination failures when running
the full suite in one process, and recommended module-by-module execution as a workaround. The
2026-07-26 re-measurement above shows the full suite now passes cleanly in one process in the
overwhelming majority of runs — the three test-drift bugs behind the originally-documented failures
have been identified and fixed, and only the one intermittent flake noted above remains open. The
module-by-module commands below still work as a mitigation if you hit that flake, but are no longer
required for a clean run.

### Quick Start: Run Tests by Module

```bash
# Recommended: Run all modules sequentially
.venv/Scripts/python.exe -m pytest tests/unit/chunking/ --tb=short
.venv/Scripts/python.exe -m pytest tests/unit/embeddings/ --tb=short
.venv/Scripts/python.exe -m pytest tests/unit/graph/ --tb=short
.venv/Scripts/python.exe -m pytest tests/unit/merkle/ --tb=short
.venv/Scripts/python.exe -m pytest tests/unit/search/ --tb=short
.venv/Scripts/python.exe -m pytest tests/unit/mcp_server/ --tb=short
.venv/Scripts/python.exe -m pytest tests/integration/ --tb=short
```

### Automated Module Testing Script

**Usage:**

```cmd
cd tests
run_all_tests.bat
```

This script is located at `tests/run_all_tests.bat`:

```batch
@echo off
setlocal

echo ========================================
echo Running Claude Context Test Suite
echo ========================================
echo.

set "PYTEST=..env\Scripts\python.exe -m pytest"
set "FAILED=0"

echo [1/7] Testing Chunking module...
%PYTEST% unit/chunking/ --tb=short -q || set "FAILED=1"

echo [2/7] Testing Embeddings module...
%PYTEST% unit/embeddings/ --tb=short -q || set "FAILED=1"

echo [3/7] Testing Graph module...
%PYTEST% unit/graph/ --tb=short -q || set "FAILED=1"

echo [4/7] Testing Merkle module...
%PYTEST% unit/merkle/ --tb=short -q || set "FAILED=1"

echo [5/7] Testing Search module...
%PYTEST% unit/search/ --tb=short -q || set "FAILED=1"

echo [6/7] Testing MCP Server module...
%PYTEST% unit/mcp_server/ --tb=short -q || set "FAILED=1"

echo [7/7] Testing Integration...
%PYTEST% integration/ --tb=short -q || set "FAILED=1"

echo.
if %FAILED%==0 (
    echo ========================================
    echo ALL TESTS PASSED
    echo ========================================
    exit /b 0
) else (
    echo ========================================
    echo SOME TESTS FAILED
    echo ========================================
    exit /b 1
)
```

## Running Tests

### Module-Specific Testing (Recommended)

```bash
# Chunking tests (~9s)
pytest tests/unit/chunking/ -v

# Embeddings tests (~1s)
pytest tests/unit/embeddings/ -v

# Graph tests (~2s)
pytest tests/unit/graph/ -v

# Merkle tests (~1s)
pytest tests/unit/merkle/ -v

# Search tests (~26s)
pytest tests/unit/search/ -v

# MCP Server tests (~2s)
pytest tests/unit/mcp_server/ -v

# Integration tests (~19s)
pytest tests/integration/ -v
```

### Quick Testing Options

```bash
# Run specific module with minimal output
pytest tests/unit/chunking/ -q

# Run specific module and stop on first failure
pytest tests/unit/search/ -x

# Run specific module with detailed failure info
pytest tests/unit/embeddings/ --tb=long

# Run specific test file
pytest tests/unit/chunking/test_smart_dedent.py -v
```

### Coverage Testing by Module

```bash
# Generate coverage for specific module
pytest tests/unit/search/ --cov=search --cov-report=html

# Coverage for multiple modules
pytest tests/unit/chunking/ tests/unit/embeddings/ --cov=chunking --cov=embeddings --cov-report=term-missing

# Combined coverage report (run modules separately, append coverage)
pytest tests/unit/chunking/ --cov=chunking --cov-report=xml
pytest tests/unit/embeddings/ --cov=embeddings --cov-append --cov-report=xml
pytest tests/unit/graph/ --cov=graph --cov-append --cov-report=xml
# ... continue for all modules
```

## Test Organization

### Directory Structure

```
tests/
├── __init__.py               # Package initialization
├── conftest.py               # Global pytest configuration
├── README.md                 # Detailed test documentation (407 lines)
├── TESTING_GUIDE.md          # This comprehensive guide
├── README_TESTING_UTILS.md   # Testing utilities documentation
├── testing_utils.py          # Reusable testing utilities (decorators, context managers)
├── fixtures/                 # Test fixtures and mocks
│   ├── __init__.py
│   ├── installation_mocks.py # Installation testing mocks
│   └── sample_code.py        # Sample code for testing
├── helpers/                  # Shared test helper utilities
│   ├── __init__.py
│   ├── check_auth.py         # Authentication validation
│   └── embeddings.py         # Shared embedding helper functions
├── test_data/                # Test datasets and sample projects
│   ├── glsl_project/         # GLSL shader samples
│   ├── multi_language/       # Multi-language test files
│   └── python_project/       # Python project samples
├── unit/                     # Unit tests (4,349 passed, 2 skipped as of 2026-09-02; see CI for current count)
│   ├── test_bm25_index.py    # BM25 index functionality
│   ├── test_bm25_population.py # BM25 document population
│   ├── test_embedder.py      # Embedding generation
│   ├── test_testing_utils.py # Testing utilities validation (11 tests)
│   ├── test_evaluation.py    # Evaluation framework components
│   ├── test_hybrid_search.py # Hybrid search logic
│   ├── test_import_resolution.py # Import-based call graph resolution (26 tests)
│   ├── test_incremental_indexer.py # Incremental indexing
│   ├── test_mcp_server.py    # MCP server tools
│   ├── test_merkle.py        # Merkle tree functionality
│   ├── test_model_selection.py # Multi-model support (Gemma/BGE-M3)
│   ├── test_multi_language.py # Multi-language parsing
│   ├── test_reranker.py      # RRF reranking algorithm
│   ├── test_search_config.py # Search configuration
│   ├── test_token_efficiency.py # Token efficiency evaluation
│   └── test_tree_sitter.py   # Tree-sitter parsing
├── fast_integration/         # Fast integration tests (< 5s each)
│   ├── test_complete_workflow.py # End-to-end workflow
│   ├── test_cuda_detection.py # GPU/CUDA detection
│   ├── test_encoding_validation.py # Text encoding validation
│   ├── test_glsl_chunking.py # GLSL chunking validation
│   ├── test_import_resolution_integration.py # Import resolution end-to-end (11 tests)
│   ├── test_installation.py  # Installation verification
│   ├── test_installation_flow.py # Installation workflow
│   ├── test_mcp_project_management.py # MCP project management
│   ├── test_model_switching.py # Model switching (Gemma/BGE-M3)
│   ├── test_token_efficiency_workflow.py # Token efficiency workflow
│   └── test_tree_sitter_*.py # Tree-sitter parsing tests
├── slow_integration/         # Slow integration tests (> 10s each; excluded from main CI run)
│   ├── test_auto_reindex.py  # Auto-reindexing functionality
│   ├── test_direct_indexing.py # Direct indexing tests
│   ├── test_full_flow.py     # Complete search workflow
│   ├── test_glsl_advanced.py # Advanced GLSL features
│   ├── test_hybrid_search_integration.py # Hybrid search integration
│   ├── test_incremental_indexing.py # Incremental indexing
│   ├── test_mcp_indexing.py  # MCP indexing workflow
│   ├── test_multi_hop_flow.py # Multi-hop semantic search
│   ├── test_relationship_extraction_integration.py # Code relationship extraction
│   ├── test_semantic_search.py # End-to-end semantic search
│   └── test_system.py        # System integration tests
└── regression/               # Regression tests (1 file, 15 checks)
    └── test_mcp_configuration.ps1 # MCP config validation (PowerShell)
```

### Design Principles

- **Separation of Concerns**: Unit tests focus on individual components, integration tests verify interactions
- **Professional Organization**: Clear categorization improves maintainability and test discovery
- **Comprehensive Coverage**: All major components and workflows have corresponding tests
- **Realistic Test Data**: Sample projects mirror real-world usage patterns

## Running Tests

### Basic Test Execution

```bash
# Run all tests (5,600+ tests; use --ignore=tests/slow_integration/ for CI speed)
pytest tests/

# Run with verbose output
pytest tests/ -v

# Run with brief output
pytest tests/ -q

# Stop on first failure
pytest tests/ -x
```

### Category-Specific Testing

```bash
# Unit tests only (< 1s each) - Fast component testing
pytest tests/unit/

# Fast integration tests only (< 5s each) - Quick workflow validation
pytest tests/fast_integration/

# Slow integration tests only (> 10s each) - Comprehensive workflow validation
pytest tests/slow_integration/

# All integration tests
pytest tests/fast_integration/ tests/slow_integration/

# Regression tests (PowerShell, 1 file, 15 checks)
tests\regression\test_mcp_configuration.ps1

# Specific test files
pytest tests/unit/test_bm25_index.py
pytest tests/fast_integration/test_complete_workflow.py
pytest tests/slow_integration/test_full_flow.py
```

### Interactive Menu Testing

```bash
# Launch interactive menu
start_mcp_server.cmd

# Navigate: Advanced Options (6) → Testing Options
# - Option 1: Start Server in Debug Mode
# - Option 2: Run Unit Tests
# - Option 3: Run Integration Tests
# - Option 4: Run Regression Tests
# - Option 5: Back to Main Menu
```

### Pattern-Based Testing

```bash
# Test specific functionality
pytest tests/ -k "bm25"
pytest tests/ -k "hybrid and not slow"
pytest tests/ -k "installation"

# Test specific components
pytest tests/unit/test_hybrid_search.py tests/integration/test_hybrid_search_integration.py
```

### Coverage Testing

```bash
# Run with coverage report
pytest tests/ --cov=. --cov-report=html

# Coverage, gated by [tool.coverage.report] fail_under in pyproject.toml (single
# source of truth for the threshold -- CI deliberately omits --cov-fail-under, see
# "Measuring and gating coverage" below)
pytest tests/ --cov=. --cov-branch

# Terminal coverage report
pytest tests/ --cov=. --cov-report=term-missing
```

### Performance and Debugging

```bash
# Run last failed tests first
pytest tests/ --lf

# Show detailed failure information
pytest tests/ --tb=long

# Run tests in parallel (if pytest-xdist installed). Use 4 workers, not auto: each worker
# that collects the suite commits ~7 GB (CUDA torch), and auto = 28 workers on the dev box
# ran out of commit (WinError 1450/1455, 2026-12-10). run_tests.sh --parallel does this.
pytest tests/ -n 4

# Time the slowest tests
pytest tests/ --durations=10
```

## Test Categories

### Unit Tests

**Purpose**: Test individual components in isolation with mocked dependencies.

**Key Areas**:

- **Search Components**: BM25 indexing, hybrid search algorithms, reranking
- **Language Support**: Tree-sitter parsing, multi-language chunking
- **Model Support**: Multi-model configuration (Gemma/BGE-M3), model selection
- **Core Infrastructure**: Merkle trees, incremental indexing, search configuration
- **Evaluation Framework**: Token efficiency measurement, evaluation components
- **MCP Integration**: Server tools, import validation
- **Call Graph Resolution**: Import-based resolution (`ImportResolver`), type annotations (`TypeResolver`), assignment tracking (`AssignmentTracker`) - v0.5.12-v0.5.16

**Characteristics**:

- Very fast execution (< 1 second per test)
- Isolated from external dependencies
- Extensive use of mocks and fixtures
- High code coverage targets (>90%)

### Fast Integration Tests

**Purpose**: Verify component interactions with quick feedback cycles for CI/CD.

**Key Areas**:

- **Quick Workflows**: End-to-end workflow validation, installation verification
- **System Integration**: CUDA detection, encoding validation
- **MCP Server**: Project management, basic indexing workflows
- **Model Switching**: Embedding generation with Gemma and BGE-M3
- **Language-Specific**: GLSL chunking validation, tree-sitter parsing
- **Performance**: Token efficiency workflows, import resolution integration

**Characteristics**:

- Fast execution (< 5 seconds per test)
- Real component interactions with mocked slow operations
- File system operations (using temporary directories)
- Ideal for CI fast feedback loops

### Slow Integration Tests

**Purpose**: Comprehensive end-to-end validation of complete workflows.

**Key Areas**:

- **Complete Workflows**: Full indexing and search processes with real embeddings
- **Advanced Features**: Multi-hop search, hybrid search integration, auto-reindexing
- **Code Relationships**: Phase 3 relationship extraction and call graph analysis
- **System Tests**: Complete system integration, semantic search end-to-end
- **Performance**: Large codebase performance testing, incremental indexing
- **GLSL Advanced**: Advanced GLSL shader processing features

**Characteristics**:

- Longer execution time (> 10 seconds per test, some minutes)
- Real component interactions without mocking
- File system and potentially network operations
- Comprehensive workflow validation
- Marked with `@pytest.mark.slow` decorator

### Regression Tests (1 file, 15 checks)

**Purpose**: Prevent previously fixed bugs from reoccurring and validate system configuration integrity.

**Key Areas**:

- **MCP Configuration**: Validates `.claude.json` structure and required fields
  - Checks for required 'args' and 'env' fields
  - Validates PYTHONPATH and PYTHONUNBUFFERED environment variables
  - Ensures correct Python executable paths
  - Verifies working directory configuration
- **Configuration Integrity**: Checks environment variables and paths
- **Deployment Validation**: Pre-deployment configuration checks

**Characteristics**:

- Standalone PowerShell scripts
- Fast execution (< 5 seconds)
- No Python dependencies required
- Can be run independently of pytest
- Validates system state and configuration

**When to Add Regression Tests**:

- Critical bug was fixed and you want to prevent it from reoccurring
- System configuration structure has changed
- Need to validate batch/PowerShell scripts work correctly
- Pre-deployment checks for configuration integrity

## Fast vs Slow Test Organization

### 4-Tier Test Organization

The test suite uses a 4-tier system optimized for CI/CD performance:

| Tier | Location | Count | Execution Time | Purpose |
| ------ | ---------- | ------- | ---------------- | --------- |
| **Unit** | `tests/unit/` | 5,644 passed, 1 skipped | < 1s per test (~100s total serial / ~52s with `--parallel`) | Component isolation testing |
| **Fast Integration** | `tests/fast_integration/` | 102 passed | < 5s per test | Quick workflow validation |
| **Integration** | `tests/integration/` | 6 files, 16 passed | up to ~15s per test | Real-component E2E (no model downloads, so still fast enough for CI) |
| **Slow Integration** | `tests/slow_integration/` | 107 passed, 1 skipped | > 10s per test, up to ~61min | Comprehensive end-to-end (real model downloads); weekly CI job, not on every PR |

Kept as a 4th tier rather than folded into `fast_integration/` (Phase 6 decision — see the >5s
durations table below: every `tests/integration/` file has at least one test over the 5s tier
budget).

The unit tier's `<1s` budget is not enforced by a timing assertion — nothing fails a test purely
for running long. It is enforced indirectly by the `tests/conftest.py` network and storage guards
(Phase 10.8's `_block_network_and_real_model_downloads`, Phase 10.5's `_no_real_storage_pollution`
write ledger): the dominant way a unit test silently balloons past the budget is by reaching real
network I/O, a real model load, or real disk storage instead of a mock, and those guards now fail
that test outright rather than letting it pass slowly.

Unit/fast_integration/integration counts above re-measured 2026-08-04 (Phase 10.8);
slow_integration count re-measured the same day (Phase 11, first-ever automated run of that
tier). No combined `pytest tests/` (all tiers, one process) figure is carried here anymore — the
previous "3,592 passed ... 478.55s" measurement predates the Phase 10.5–10.8 fixes and would
understate the current unit-tier count alone; re-measure per-tier as needed rather than trusting
a stale total.

**Tests over 5s** (unit-tier row re-measured 2026-08-04 via `--durations=0`, Phase 10.8;
integration/slow_integration rows carried over from the 2026-07-26 baseline, not re-measured this
pass):

| Duration | Test | Current tier |
| ---------- | ------ | --------------- |
| 66.81s | `test_auto_reindex.py::test_auto_reindex` | slow_integration |
| 60.22s | `test_semantic_search.py::...test_semantic_search_basic` (setup) | slow_integration |
| 14.80s | `test_observability_e2e.py::test_search_span_hierarchy_via_mcp_handlers` | integration |
| 13.26s | `test_hybrid_search_integration.py::...test_hybrid_search_returns_results` | slow_integration |
| 10.32s | `test_hybrid_search_integration.py::...test_index_persistence` | slow_integration |
| 9.26s | `test_multi_hop_flow.py::...test_multi_hop_basic_functionality` | slow_integration |
| 6.87s | `test_mcp_indexing.py::...test_incremental_indexing_mcp_path` | slow_integration |
| 6.62s | `test_auto_reindex_fixes.py::...test_uses_config_default_when_not_specified` | integration |
| 6.54s | `test_retrieval_evaluation.py::...test_bm25_file_hit[RQ01]` | slow_integration |
| 6.05s | `test_observability_e2e.py::test_index_full_span_via_mcp_handler` | integration |
| 5.89s | `test_phase_implementations.py::test_phase2_symbol_hash_cache` | integration |
| 5.16s | `test_logging_setup.py::...test_run_index_directory_configures_logging_before_first_log` | unit |

The seven unit-tier rows previously listed here (`test_mcp_server_can_import_as_first_module` at
8.83s down to `test_multi_hop_uses_batched_search` at 6.31s) are gone: `test_weight_optimization`
no longer exists, and the other six were the `test_hybrid_search.py::TestHybridSearcher` tests
fixed under Phase 10.8 above — their multi-second runtime was the real-model-load bug, not
inherent test cost. Only one unit test now exceeds the 5s mark.

All 6 `tests/integration/` files have at least one sub-15s test — none are candidates for folding
into `tests/fast_integration/` (< 5s) outright; kept as a documented 4th tier per Phase 6 (table
above), rather than merged. `tests/test_mmap_cleanup.py` (repo-root) did not appear in the >5s
durations list, i.e. it runs fast, and exercises a real `FaissVectorIndex` (not a mock) — so
Phase 6 relocated it to `tests/fast_integration/test_mmap_cleanup.py`. Note: this file is listed in
`.gitignore` as a "local development test file" — it is not tracked in git and does not run in CI;
it only appears in local full-suite runs on a machine where it happens to exist on disk. The
relocation preserves that untracked status (the `.gitignore` entry was updated to the new path);
un-ignoring it would be a separate decision.

### Slow Test Marker

All slow integration tests are marked with the `@pytest.mark.slow` decorator:

```python
import pytest


@pytest.mark.slow
def test_full_indexing_workflow(tmp_path):
    """Complete indexing workflow with real embeddings."""
    # Test implementation...


@pytest.mark.slow
class TestComprehensiveSearch:
    """Comprehensive search integration tests."""

    def test_multi_hop_search(self):
        """Test multi-hop semantic search."""
        # Test implementation...
```

**Benefits**:

- Skip slow tests during development: `pytest tests/ -m "not slow"`
- Run only slow tests for comprehensive validation: `pytest tests/ -m slow`
- Separate fast CI pipeline from comprehensive nightly builds

### CI/CD Optimization Strategy

**Fast CI Pipeline** (< 3 minutes):

```bash
# Run unit + fast integration only. Gated by [tool.coverage.report] fail_under
# in pyproject.toml, not a --cov-fail-under flag here -- see "Measuring and
# gating coverage" below.
pytest tests/unit/ tests/fast_integration/ --cov=. --cov-branch
```

**Comprehensive CI Pipeline** (10-15 minutes):

```bash
# Run all tests including slow integration
pytest tests/ --cov=. --cov-branch
```

**Development Workflow**:

```bash
# Quick validation during development (< 3 min)
pytest tests/unit/ tests/fast_integration/ -x

# Pre-commit validation (< 5 min)
pytest tests/ -m "not slow" -v

# Full validation before PR (10-15 min)
pytest tests/ -v
```

### When to Add Tests to Each Tier

**Unit Tests** (`tests/unit/`):

- Testing individual functions, classes, or modules
- All external dependencies mocked
- No file system operations (or using in-memory alternatives)
- No network calls
- Execution time < 1 second

**Fast Integration Tests** (`tests/fast_integration/`):

- Quick end-to-end workflows with mocked slow operations
- File system operations using `tmp_path` fixture
- Mocked model loading (avoid downloading 4GB+ models)
- Basic MCP server operations
- System integration checks (CUDA detection, encoding validation)
- Execution time < 5 seconds

**Slow Integration Tests** (`tests/slow_integration/`):

- Complete workflows with real embeddings and models
- Large codebase indexing and search
- Multi-hop search, hybrid search with real data
- Performance benchmarking
- Comprehensive relationship extraction
- Execution time > 10 seconds (mark with `@pytest.mark.slow`)

### Test Fixtures and Utilities

#### testing_utils.py

**Professional testing utilities** (based on HuggingFace Transformers patterns):

- **Hardware requirement decorators**:
  - `@require_torch` - Skip test if PyTorch not installed
  - `@require_torch_gpu` - Skip test if no CUDA GPU available
- **Output capture utilities**:
  - `CaptureStdout()` - Capture stdout in context manager
  - `CaptureStderr()` - Capture stderr in context manager
  - `CaptureStd()` - Capture both stdout and stderr
  - `CaptureLogger(logger_name, level)` - Capture logging output
- **Environment mocking**:
  - `@mockenv(**kwargs)` - Decorator to temporarily set environment variables
  - `mockenv_context(**kwargs)` - Context manager for environment variables

**Example usage**:

```python
from tests.testing_utils import require_torch_gpu, CaptureLogger, mockenv


@require_torch_gpu
def test_gpu_inference():
    """Test runs only if CUDA GPU is available."""
    # Test GPU-specific code


def test_logging_output():
    """Verify logging output."""
    with CaptureLogger("search.hybrid_searcher") as cl:
        searcher.add_embeddings(results)
    assert "resolved" in cl.out


@mockenv(CUDA_VISIBLE_DEVICES="0", MODEL_NAME="test")
def test_env_dependent():
    """Test with specific environment variables."""
    # Environment automatically restored after test
```

**Documentation**: See `README_TESTING_UTILS.md` for complete guide.

#### fixtures/ directory

**Purpose**: Provide reusable test data and mocks.

**Components**:

- **installation_mocks.py**: Mock components for installation testing
- **sample_code.py**: Comprehensive sample codebase with realistic patterns
- **Shared fixtures**: Common test data and configuration

### Test Data (tests/test_data/)

**Purpose**: Sample projects for realistic testing scenarios.

**Projects**:

- **python_project/**: Python codebase with various architectural patterns
- **multi_language/**: Files in multiple programming languages
- **glsl_project/**: GLSL shader files for graphics programming validation

## Creating New Tests

### Test Naming Convention

```python
# Test files
test_<component>.py

# Test classes
class Test<ComponentName>:

# Test methods
def test_<specific_behavior>(self):
```

### Example Test Structure

```python
"""
tests/unit/test_new_component.py
"""

import pytest
from unittest.mock import Mock, patch

from your_module import NewComponent


class TestNewComponent:
    """Test cases for NewComponent."""

    @pytest.fixture
    def component(self):
        """Create a test instance of NewComponent."""
        return NewComponent(config={"test": True})

    def test_basic_functionality(self, component):
        """Test basic operation."""
        # Arrange
        input_data = "test input"
        expected_output = "expected result"

        # Act
        result = component.process(input_data)

        # Assert
        assert result == expected_output

    def test_error_handling(self, component):
        """Test error conditions."""
        with pytest.raises(ValueError, match="Invalid input"):
            component.process(None)

    def test_edge_cases(self, component):
        """Test boundary conditions."""
        # Test empty input
        assert component.process("") == ""

        # Test large input
        large_input = "x" * 10000
        result = component.process(large_input)
        assert len(result) > 0

    @patch("your_module.external_dependency")
    def test_mocked_dependency(self, mock_dependency, component):
        """Test with mocked external dependency."""
        # Arrange
        mock_dependency.return_value = "mocked result"

        # Act
        result = component.process_with_dependency("input")

        # Assert
        assert result == "mocked result"
        mock_dependency.assert_called_once_with("input")
```

### Integration Test Example

```python
"""
tests/integration/test_new_workflow.py
"""

import pytest
import tempfile
from pathlib import Path

from your_module import WorkflowManager


class TestNewWorkflow:
    """Integration tests for complete workflow."""

    @pytest.fixture
    def temp_project(self):
        """Create temporary project structure."""
        with tempfile.TemporaryDirectory() as temp_dir:
            project_path = Path(temp_dir) / "test_project"
            project_path.mkdir()

            # Create sample files
            (project_path / "main.py").write_text("print('hello')")
            (project_path / "config.json").write_text('{"setting": "value"}')

            yield project_path

    def test_complete_workflow(self, temp_project):
        """Test end-to-end workflow."""
        # Arrange
        manager = WorkflowManager()

        # Act
        result = manager.process_project(temp_project)

        # Assert
        assert result.success is True
        assert len(result.processed_files) == 2
        assert result.errors == []
```

### Guidelines for New Tests

1. **Use descriptive test names** that explain the behavior being tested
2. **Follow AAA pattern**: Arrange, Act, Assert
3. **One assertion per concept** - avoid testing multiple unrelated things
4. **Use fixtures** for common setup and teardown
5. **Mock external dependencies** in unit tests
6. **Test both success and failure paths**
7. **Include edge cases and boundary conditions**
8. **Use temporary directories** for file system operations
9. **Assert on counts produced, not on calls made** — when a test's job is to
   catch a regression in an object's *value* (a count, a result, a persisted
   field), assert on that value from a real run, not on whether a mocked
   dependency was called. A `Mock().method.call_args_list` assertion proves
   the call happened; it says nothing about whether the return value was
   ever used. This is exactly the shape that let a call-edge injection bug
   ship silently (`3adc724`): `tests/unit/search/test_index_write_stage.py`
   asserted only `storage.add_call_edge.call_args_list` against a `Mock`
   graph, so the call always looked correct even after the real return value
   started being discarded. Pair fast Mock-based unit tests (for branch
   coverage) with at least one real integration test that drives production
   objects end-to-end and asserts on the resulting count or persisted state
   — see `tests/integration/test_call_edge_injection_integration.py`, which
   indexes `tests/fixtures/mini_repo/` for real and asserts
   `result.call_edges_injected > 0` plus `resolver_source` in the saved
   graph JSON.

### Best Practices from Recent Fixes (2025-01-10)

**Critical lessons learned from recent test fixes:**

1. **Always mock model loading**: Never let tests download 4GB+ models

   ```python
   from unittest.mock import Mock, patch


   @patch("embeddings.embedder.SentenceTransformer")
   def test_with_mocked_model(mock_transformer):
       mock_model = Mock()
       mock_model.encode.return_value = np.random.randn(768).astype("float32")
       mock_transformer.return_value = mock_model
       # Test logic here
   ```

2. **Use subset validation for metadata**: Don't assume exact field matches

   ```python
   # Bad: Exact equality fails when BM25 adds extra fields
   assert meta == expected

   # Good: Subset validation
   for key, value in expected.items():
       assert key in meta, f"Expected key '{key}' not found"
       assert meta[key] == value
   ```

3. **Import Mock explicitly**: Don't rely on it being available

   ```python
   from unittest.mock import Mock, patch  # Always import explicitly
   ```

4. **Verify test data accuracy**: Ensure fixture values match actual behavior

   ```python
   # Update test assertions to match actual implementation
   assert env.disk_space_gb == 0.5  # Not 1.0 for low disk test
   ```

5. **Add public methods for testing**: Don't test private methods directly

   ```python
   # Added public load() method to CodeIndexManager for test access
   def load(self) -> bool:
       """Public method for loading index (used by tests)."""
       if self._index is not None and len(self._chunk_ids) > 0:
           return True
       # Load logic here
   ```

6. **Mock at the right level**: Mock external dependencies, not internal logic

   ```python
   # Mock SentenceTransformer to avoid downloads
   @patch('embeddings.embedder.SentenceTransformer')
   ```

7. **Test error messages flexibly**: Accept reasonable variations

   ```python
   # Allow multiple acceptable error messages
   assert any(
       msg in str(exc.value)
       for msg in ["Project directory not found", "Invalid project path"]
   )
   ```

8. **Create regression tests for bugs**: Prevent fixed issues from reoccurring
   - MCP configuration validation test created after fixing missing 'args'/'env' fields
   - 15 checks ensure configuration integrity

## Test Isolation and Production Directory Protection

### Overview

**CRITICAL**: All tests MUST use isolated temporary directories to prevent production directory pollution. Tests that write to `~/.claude_code_search` in the user's home directory will cause:

- Conflicts with production index data
- Test artifacts persisting after test completion
- Unreliable test results due to shared state
- Data corruption in production usage

### Production Directory Structure

The following directories are production-only and MUST NOT be accessed by tests:

```
~/.claude_code_search/
├── graphs/                  # CodeGraphStorage data
├── merkle/                  # SnapshotManager data
│   └── *_metadata.json     # Merkle tree snapshots
└── projects/               # Project-specific indices
    └── project_name_*/     # Per-project storage
```

### Automatic Safety Net (Phase 8)

Two autouse fixtures in `tests/conftest.py` back up the manual practices below:

- **`_redirect_test_storage`** (session-scoped) points `CODE_SEARCH_STORAGE` at an isolated
  `tmp_path_factory` directory for the whole test session. `get_storage_dir()`
  (`mcp_server/storage_manager.py`) reads that env var, so anything that goes through it —
  including `SnapshotManager()`'s default `storage_dir` — never resolves to the real
  `~/.claude_code_search` while tests are running.
- **`_no_real_storage_pollution`** (autouse, every test) is the backstop for what the redirect
  above cannot reach: `CodeGraphStorage`'s default `storage_dir` reads `Path.home()` directly
  (`graph/graph_storage.py`), bypassing `get_storage_dir()` entirely, so it is **not** covered by
  the redirect. This fixture snapshots `~/.claude_code_search/{projects,merkle,graphs}` before and
  after each test and fails loudly if a new entry appears.

These two fixtures make production-directory pollution fail the test suite instead of silently
corrupting real data — but they are a safety net, not a substitute for the practices below.
`storage_dir=` is still mandatory for `CodeGraphStorage` in particular, since it is the one
component the redirect doesn't cover.

**Known false-positive source: a concurrent live MCP client.** If this repo's `code-search` MCP
server (port 8765) is also being used interactively — e.g. from another Claude Code window working
on a different project — while the test suite runs, that server writes to the *real*
`~/.claude_code_search` independently of pytest, on its own schedule. `_no_real_storage_pollution`
cannot distinguish that from genuine test leakage, since both look like "a new top-level entry
appeared." Observed once during Phase 9 measurement: a teardown error reported a new
`agentic-perf-loop_<hash>_f2llm-v2-0.6b_1024d` project entry, but `~/.claude_code_search/project_selection.json`
showed `last_project_path` pointing at that same unrelated real project, updated minutes after the
directory appeared — confirming a different concurrent session, not this repo's test suite, wrote
it. If this fires, check whether the leaked project name matches something in `tests/` fixtures
(e.g. `test_project`, a `tmp_path` name) before assuming a real regression; if it's an unrelated
real project path, it's this exception, not a bug in the code under test.

### Required Isolation Practices

#### 1. Always Use `tmp_path` Fixture

```python
def test_with_graph_storage(tmp_path):
    """Correct: Use tmp_path for isolated testing."""
    from graph.graph_storage import CodeGraphStorage

    # Create storage in temporary directory
    storage_dir = tmp_path / "graphs"
    graph = CodeGraphStorage("test_project", storage_dir=storage_dir)

    # Test logic here
    # Cleanup is automatic via pytest's tmp_path
```

**Bad Example (Production Pollution)**:

```python
def test_with_graph_storage_bad():
    """WRONG: Creates data in production directory."""
    from graph.graph_storage import CodeGraphStorage

    # ❌ No storage_dir - defaults to ~/.claude_code_search/graphs
    graph = CodeGraphStorage("test_project")
```

#### 2. Use Provided Fixtures

The test suite provides reusable fixtures in `tests/conftest.py`:

```python
@pytest.fixture
def graph_storage(tmp_path: Path):
    """Isolated CodeGraphStorage fixture."""
    # Use this fixture instead of creating CodeGraphStorage manually


@pytest.fixture
def snapshot_manager(tmp_path: Path):
    """Isolated SnapshotManager fixture."""
    # Use this fixture instead of creating SnapshotManager manually
```

**Usage Example**:

```python
def test_with_fixture(graph_storage):
    """Use provided fixtures for automatic isolation."""
    # graph_storage is already configured with tmp_path
    graph_storage.add_node(
        chunk_id="test.py:1-10:function:test",
        name="test",
        chunk_type="function",
        file_path="test.py",
    )
    # Cleanup is automatic
```

#### 3. Mock Production Components in Unit Tests

For unit tests, mock components that would access production directories:

```python
from unittest.mock import Mock, patch


def test_initialization_with_defaults(tmp_path):
    """Mock SnapshotManager to prevent production access."""
    with patch("search.incremental_indexer.SnapshotManager") as mock_snapshot_class:
        # Configure mock to use temp directory
        mock_snapshot_instance = Mock()
        mock_snapshot_instance.storage_dir = tmp_path / "merkle"
        mock_snapshot_class.return_value = mock_snapshot_instance

        # Test logic here - no production pollution
```

#### 4. Provide Explicit Paths for Integration Tests

Integration tests should provide explicit temporary paths:

```python
def test_full_indexing_workflow(tmp_path):
    """Integration test with explicit temporary paths."""
    from search.incremental_indexer import IncrementalIndexer
    from merkle.snapshot_manager import SnapshotManager

    # Create components with temporary storage
    snapshot_manager = SnapshotManager(storage_dir=str(tmp_path / "merkle"))
    indexer = IncrementalIndexer(snapshot_manager=snapshot_manager)

    # Test logic here
```

### Common Violations and Fixes

| Violation | Problem | Fix |
| ----------- | --------- | ----- |
| `CodeGraphStorage("test_project")` | No `storage_dir` → writes to `~/.claude_code_search/graphs` | Add `storage_dir=tmp_path / "graphs"` |
| `SnapshotManager()` | No `storage_dir` → writes to `~/.claude_code_search/merkle` | Add `storage_dir=str(tmp_path / "merkle")` |
| `IncrementalIndexer()` | Creates default SnapshotManager → production pollution | Provide explicit `snapshot_manager` instance or mock |
| Missing `tmp_path` parameter | Can't create isolated directories | Add `tmp_path` to test function signature |

### Validation Checklist

Before committing new tests, verify:

- [ ] Test function has `tmp_path` parameter
- [ ] All storage components use `tmp_path` subdirectories
- [ ] No hardcoded paths to `~/.claude_code_search`
- [ ] Fixtures used instead of manual instantiation
- [ ] Unit tests mock production components
- [ ] Test cleanup is automatic (via `tmp_path` or teardown)

### Verification Command

Run this command to detect production directory access:

```bash
# Run tests and check for production directory artifacts
pytest tests/unit/ tests/fast_integration/ -v
ls -la ~/.claude_code_search/graphs/
ls -la ~/.claude_code_search/merkle/

# Should see: "No such file or directory" (good!)
# If you see test artifacts, tests are polluting production
```

### Related Resources

- **Fixture Definitions**: `tests/conftest.py` lines 261-302
- **Example Fixes**:
  - `tests/fast_integration/test_type_annotation_integration.py` (lines 26, 290)
  - `tests/unit/test_incremental_indexer.py` (line 119)
  - `tests/slow_integration/test_direct_indexing.py` (line 117)

## Automatic Cleanup of Orphaned Test Projects

### Overview

After each pytest session, orphaned test projects — and their merkle trees — are automatically cleaned up via the `pytest_sessionfinish` hook. This prevents test artifacts from accumulating in `~/.claude_code_search/projects/` and `~/.claude_code_search/merkle/`.

**Why This Matters:**

- Tests create project indices and merkle snapshots for incremental indexing
- Test projects point at pytest's temporary directories (`tmp_path`), which are deleted after the test run
- Without automatic cleanup, the resulting orphaned project entries — and their merkle trees — accumulate over time
- Manual cleanup is error-prone and easy to forget

### How It Works

The cleanup system runs automatically after every pytest session:

1. **Automatic trigger**: Runs after every pytest session (unit, integration, or full suite)
2. **Silent operation**: No output on success, only warnings on errors/timeouts
3. **Safe cleanup**: Only removes projects whose `project_path` no longer exists on disk — real projects are left untouched
4. **Timeout protection**: 30-second timeout to prevent blocking test completion

### Implementation Details

| Component | Location | Purpose |
| ----------- | ---------- | --------- |
| **Hook** | `tests/conftest.py` → `pytest_sessionfinish()` | Triggers cleanup after tests |
| **Script** | `tools/cleanup_orphaned_projects.py` | Removes projects whose `project_path` no longer exists, along with their merkle trees |
| **Mode** | `--auto` flag | Silent non-interactive execution |
| **Exit codes** | 0 (passed) or 1 (some failures) | Only runs on test completion |

**Hook Implementation** (`tests/conftest.py` lines 154-197):

```python
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Clean up test-created project indices and merkle trees after test session.

    Only runs cleanup_orphaned_projects.py which safely identifies test projects by
    checking if their project_path still exists. Test projects point to temporary
    directories (pytest's tmp_path) that are deleted after tests, so they can be
    safely cleaned up along with their merkle trees.

    NOTE: cleanup_stale_snapshots.py is NOT run automatically because it identifies
    "stale" snapshots by checking for missing indices, not by checking if the original
    project path exists. This could incorrectly delete merkle trees for real projects
    if their indices were temporarily affected by tests.
    """
    if exitstatus in (0, 1):
        orphan_cleanup_script = (
            Path(__file__).parent.parent / "tools" / "cleanup_orphaned_projects.py"
        )
        if orphan_cleanup_script.exists():
            subprocess.run(
                [sys.executable, str(orphan_cleanup_script), "--auto"],
                capture_output=True,
                text=True,
                timeout=30,
            )
```

`tools/cleanup_stale_snapshots.py` (below) is a separate, **manual-only** tool. It is deliberately not run automatically: it judges staleness by missing indices rather than by a missing project path, which could delete a real project's merkle trees if its index was temporarily affected by a test run.

### Manual Cleanup

For manual cleanup or debugging:

```bash
# Interactive mode (shows details, asks for confirmation)
.venv/Scripts/python.exe tools/cleanup_stale_snapshots.py

# Auto mode (silent, for scripts/CI)
.venv/Scripts/python.exe tools/cleanup_stale_snapshots.py --auto
```

**Interactive mode output:**

```
======================================================================
Merkle Snapshot Cleanup Utility
======================================================================

Scanning for stale snapshots...
Found 50 stale snapshot files (49.5 KB)

Stale snapshots by project:
----------------------------------------------------------------------

Project ID: abc123...
  Models: qwen3, bge-m3
  Dimensions: 768d, 1024d
  Files: 4
  ...

Delete all stale snapshots? [y/N]:
```

### Troubleshooting

If cleanup warnings appear after tests:

- **`[Cleanup] Warning: Snapshot cleanup timed out`**
  - Cleanup took >30 seconds
  - Many stale files (run manual cleanup to see count)
  - Solution: Run `python tools/cleanup_stale_snapshots.py` manually

- **`[Cleanup] Warning: Snapshot cleanup failed: <error>`**
  - Script failed to execute
  - Check Python path and permissions
  - Solution: Verify `.venv/Scripts/python.exe` exists

### Verification

To verify cleanup is working correctly:

```bash
# Check stale snapshots before test run
ls ~/.claude_code_search/merkle/

# Run tests (cleanup runs automatically after)
pytest tests/unit/test_merkle.py -v

# Verify stale files were removed
ls ~/.claude_code_search/merkle/
```

**Expected behavior:**

- Before tests: May see orphaned snapshots from previous runs
- After tests: Only snapshots for currently indexed projects remain

### Disabling Automatic Cleanup

If needed for debugging, you can temporarily disable the hook:

1. **Comment out hook** in `tests/conftest.py`:

   ```python
   # def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
   #     """Clean up stale Merkle snapshots after test session completes."""
   #     ...
   ```

2. **Or skip specific tests** that create many snapshots:

   ```bash
   pytest tests/ -k "not merkle" -v
   ```

## Coverage Requirements

### Target Coverage by Component

| Component | Target Coverage | Priority |
| ----------- | ---------------- | ---------- |
| **Core search logic** | >90% | Critical |
| **MCP server tools** | >85% | High |
| **Language parsing** | >85% | High |
| **Evaluation framework** | >80% | Medium |
| **Error handling** | >75% | Medium |
| **Utility functions** | >70% | Low |

### Generating Coverage Reports

```bash
# HTML coverage report (recommended)
pytest tests/ --cov=. --cov-report=html
# View: htmlcov/index.html

# Terminal coverage report
pytest tests/ --cov=. --cov-report=term-missing

# XML coverage report (for CI)
pytest tests/ --cov=. --cov-report=xml

# Fail if coverage below threshold -- threshold comes from [tool.coverage.report]
# fail_under in pyproject.toml, not a CLI flag (see "Measuring and gating coverage")
pytest tests/ --cov=. --cov-branch
```

### Coverage Analysis

```bash
# Show missing lines
pytest tests/ --cov=. --cov-report=term-missing

# Coverage for specific modules
pytest tests/ --cov=mcp_server --cov=search --cov-report=html

# Branch coverage (more comprehensive)
pytest tests/ --cov=. --cov-branch --cov-report=html
```

## Pre-commit Testing

### Quick Validation Checklist

```bash
# 1. Run fast tests first (unit + fast integration, < 3 min)
pytest tests/unit/ tests/fast_integration/ -q

# 2. Run specific feature tests
pytest tests/unit/test_hybrid_search.py tests/slow_integration/test_hybrid_search_integration.py

# 3. Fast test suite with coverage (skip slow tests) -- threshold from
#    [tool.coverage.report] fail_under in pyproject.toml, not a CLI flag
pytest tests/ -m "not slow" --cov=. --cov-branch

# 4. Full test suite with coverage (includes slow tests, ~15 min)
pytest tests/ --cov=. --cov-branch
```

### Pre-commit Hook (Phase 13.2.e correction)

This section previously showed a fictional `.git/hooks/pre-commit` that ran pytest + a
coverage threshold. No hook in `.githooks/` (this project's real, installed hooks — see
`scripts/git/install_hooks.sh`, a maintainer-local script — `scripts/git/` is gitignored and
absent from a fresh clone, where `pre-commit install` is the tracked equivalent) runs pytest
or checks coverage; that example never matched
what actually runs locally, and duplicated a gate CI already owns (`branch-protection.yml`
via `pyproject.toml`'s `fail_under`). The real `.githooks/pre-commit` blocks local-only
files (`CLAUDE.md`, `MEMORY.md`, etc.) from being committed — a different, narrower job.
Running the fast tiers before committing is still good practice; do it explicitly via
`./scripts/test/run_tests.sh tests/unit/ tests/fast_integration/ -q` (project convention:
never bare `pytest`, see the project `CLAUDE.md`), not via an automated hook.

## Debugging Failed Tests

### Common Debugging Commands

```bash
# Run with detailed output
pytest tests/failing_test.py -v --tb=long

# Drop into debugger on failure
pytest tests/failing_test.py --pdb

# Show local variables in traceback
pytest tests/failing_test.py --tb=auto -vvv

# Run only failed tests from last run
pytest tests/ --lf

# Show output from print statements
pytest tests/failing_test.py -s
```

### Debugging Strategies

#### 1. Import Errors

```bash
# Test imports specifically
pytest tests/unit/test_imports.py -v

# Check Python path
python -c "import sys; print('\n'.join(sys.path))"

# Verify module structure
python -c "from mcp_server import server; print('Import successful')"
```

#### 2. CUDA/GPU Issues

```bash
# Test CUDA detection
pytest tests/integration/test_cuda_detection.py -v

# Force CPU mode
pytest tests/ --cpu-only

# Check GPU availability
python -c "import torch; print('CUDA available:', torch.cuda.is_available())"
```

#### 3. File System Issues

```bash
# Check permissions
pytest tests/integration/test_encoding_validation.py -v

# Use temporary directories
pytest tests/ --basetemp=/tmp/pytest_temp
```

#### 4. Mock-related Issues

```bash
# Run without mocks (integration focus)
pytest tests/integration/ -v

# Debug mock calls
pytest tests/unit/test_component.py -v -s
```

#### 5. Regression Test Issues

```powershell
# Run MCP configuration validation
tests\regression\test_mcp_configuration.ps1

# Test specific config file
tests\regression\test_mcp_configuration.ps1 -ConfigPath "C:\path\to\.claude.json"

# Check Claude Code configuration
.venv\Scripts\python.exe scripts\manual_configure.py --validate-only
```

**Common regression test failures:**

- Missing 'args' or 'env' fields in `.claude.json`
- Incorrect PYTHONPATH configuration
- Invalid Python executable paths
- Wrong working directory in MCP config

### Troubleshooting Checklist

- [ ] **Environment**: Virtual environment activated and dependencies installed
- [ ] **Imports**: All required modules can be imported
- [ ] **Permissions**: Read/write access to test directories
- [ ] **GPU**: CUDA drivers and PyTorch compatibility
- [ ] **Memory**: Sufficient RAM for test operations
- [ ] **Network**: Internet access for model downloads (if needed)
- [ ] **MCP Config**: Valid `.claude.json` with required fields (run regression tests)

## Flaky Test Detection

**Flaky tests** are tests that pass or fail inconsistently without any code changes. They can be caused by timing issues, random data, external dependencies, or test ordering problems.

### Detecting Flaky Tests

Use the flaky test detection script to run tests multiple times:

```bash
# Run all unit tests 5 times
./scripts/test/detect_flaky_tests.sh 5 tests/unit/

# Run specific test module 10 times
./scripts/test/detect_flaky_tests.sh 10 tests/unit/chunking/

# Run fast integration tests 3 times
./scripts/test/detect_flaky_tests.sh 3 tests/fast_integration/
```

**Output**:

- ✅ All tests passed across N runs - no flaky tests detected
- ❌ Tests failed - potential flaky tests or genuine failures

### Identifying Flaky Tests

Signs of flaky tests:

- Test passes sometimes, fails other times (no code changes)
- Different results on different machines
- Failures appear random or timing-dependent
- Test fails in CI but passes locally (or vice versa)

### Common Causes and Fixes

| Cause | Example | Fix |
| ------- | --------- | ----- |
| **Random Data** | `random.randint()`, `uuid.uuid4()` | Use fixed seeds or deterministic data |
| **Timing Issues** | `time.sleep()`, async operations | Use explicit waits with timeouts |
| **External Dependencies** | Network calls, file system | Mock external dependencies |
| **Test Ordering** | Tests depend on previous tests | Use isolated fixtures with `tmp_path` |
| **Global State** | Shared class variables | Reset state in fixtures or use `autouse=True` |
| **Resource Cleanup** | File handles, GPU memory | Use context managers and cleanup fixtures |

### Marking Flaky Tests

If a test is legitimately flaky and cannot be easily fixed, mark it with the `@pytest.mark.flaky` decorator:

```python
import pytest


@pytest.mark.flaky(reruns=3, reruns_delay=1)
def test_potentially_unstable():
    """Test that may fail intermittently due to external factors."""
    result = external_api_call()
    assert result is not None
```

**Note**: This requires `pytest-rerunfailures` plugin:

```bash
pip install pytest-rerunfailures
```

### Best Practices

1. **Fix, Don't Mark**: Always try to fix flaky tests before marking them
2. **Document Why**: Add comments explaining why a test is flaky
3. **Use Deterministic Data**: Avoid random values in tests
4. **Mock External Calls**: Don't rely on network, filesystem, or time
5. **Isolate Tests**: Each test should be completely independent
6. **Clean Up Resources**: Always close handles, clear GPU memory

### Example: Fixing a Flaky Test

**Before (Flaky)**:

```python
import random


def test_random_selection():
    data = [1, 2, 3, 4, 5]
    result = random.choice(data)
    assert result == 3  # Flaky: only passes 20% of the time
```

**After (Fixed)**:

```python
import random


def test_random_selection():
    random.seed(42)  # Fixed seed for determinism
    data = [1, 2, 3, 4, 5]
    result = random.choice(data)
    assert result == 4  # Always passes with seed 42
```

## Continuous Integration

### CI-Friendly Test Commands

```bash
# Fast CI pipeline (unit + fast integration, < 3 min). Threshold from
# [tool.coverage.report] fail_under in pyproject.toml, not a CLI flag.
pytest tests/unit/ tests/fast_integration/ --cov=. --cov-branch

# Fast test run (skip slow tests using marker)
pytest tests/ -m "not slow" --cov=. --cov-branch

# Full test suite with XML output (includes slow tests, ~15 min)
pytest tests/ --cov=. --cov-report=xml --junit-xml=test-results.xml

# Parallel execution (fast tests only)
pytest tests/unit/ tests/fast_integration/ -n 4 --dist=loadfile

# Parallel execution (all tests)
pytest tests/ -n 4 --dist=loadfile
```

### CI Pipeline Strategies

These two illustrative pipelines are hypothetical — actual CI is one workflow,
`branch-protection.yml` (see "Measuring and gating coverage" above and "Codecov integration"
below for what it actually runs and gates).

**Fast Feedback Pipeline** (runs on every commit, < 3 min):

- Unit tests (~5s)
- Fast integration tests (~2 min)
- **Total time**: ~3 minutes
- **Purpose**: Quick feedback for developers

**Comprehensive Pipeline** (runs on PR/nightly, ~15 min):

- All unit tests
- All fast integration tests
- All slow integration tests
- Coverage check with `fail_under = 73` threshold (`[tool.coverage.report]` in
  `pyproject.toml` — the single gate; see "Measuring and gating coverage" above)
- **Total time**: ~15 minutes
- **Purpose**: Complete validation before merge

### CI Configuration Examples

#### Fast Feedback Workflow

```yaml
# .github/workflows/fast-tests.yml
name: Fast Tests

on: [push]

jobs:
  fast-tests:
    runs-on: windows-latest

    steps:
    - uses: actions/checkout@v3

    - name: Set up Python
      uses: actions/setup-python@v3
      with:
        python-version: '3.11'

    - name: Install dependencies
      run: |
        python -m pip install --upgrade pip
        pip install -r requirements.txt
        pip install pytest pytest-cov

    - name: Run unit tests
      run: pytest tests/unit/ --cov=. --cov-report=xml -v

    - name: Run fast integration tests
      run: pytest tests/fast_integration/ --cov=. --cov-append --cov-report=xml -v

    - name: Upload coverage
      uses: codecov/codecov-action@v3
      with:
        file: ./coverage.xml
        flags: fast-tests
```

#### Comprehensive Validation Workflow

```yaml
# .github/workflows/comprehensive-tests.yml
name: Comprehensive Tests

on:
  pull_request:
  schedule:
    - cron: '0 2 * * *'  # Run nightly at 2 AM

jobs:
  comprehensive-tests:
    runs-on: windows-latest

    steps:
    - uses: actions/checkout@v3

    - name: Set up Python
      uses: actions/setup-python@v3
      with:
        python-version: '3.11'

    - name: Install dependencies
      run: |
        python -m pip install --upgrade pip
        pip install -r requirements.txt
        pip install pytest pytest-cov

    - name: Run all tests
      run: pytest tests/ --cov=. --cov-report=xml --junit-xml=test-results.xml -v

    - name: Upload coverage
      uses: codecov/codecov-action@v3
      with:
        file: ./coverage.xml
        flags: comprehensive-tests

    - name: Upload test results
      uses: actions/upload-artifact@v3
      if: always()
      with:
        name: test-results
        path: test-results.xml
```

### Performance Testing in CI

```bash
# Quick performance validation (fast integration)
pytest tests/fast_integration/test_token_efficiency_workflow.py --benchmark-only

# Comprehensive performance testing (slow integration)
pytest tests/slow_integration/test_full_flow.py::TestFullSearchFlow::test_performance_with_large_codebase -v

# Memory usage testing (all tests)
pytest tests/ --memory-profile

# Time-limited testing (fast tests only)
timeout 180 pytest tests/unit/ tests/fast_integration/

# Time-limited testing (all tests)
timeout 900 pytest tests/
```

## Best Practices Summary

### For Test Writers

1. **Write tests first** (TDD approach when possible)
2. **Use descriptive names** that explain the behavior
3. **Keep tests simple** and focused on one concept
4. **Mock external dependencies** in unit tests (especially model loading)
5. **Use real interactions** in integration tests
6. **Test both success and failure paths**
7. **Include edge cases** and boundary conditions
8. **Use subset validation for metadata** (don't assume exact matches)
9. **Import Mock explicitly** from unittest.mock
10. **Create regression tests for critical bugs**
11. **Use testing utilities**: Leverage `tests/testing_utils.py` for hardware requirements, output capture, and environment mocking
12. **Skip GPU tests gracefully**: Use `@require_torch_gpu` decorator for GPU-dependent tests
13. **Capture and verify logs**: Use `CaptureLogger` to test logging output

### For Test Maintenance

1. **Run tests frequently** during development
2. **Keep test data current** with code changes
3. **Refactor tests** when refactoring production code
4. **Monitor coverage trends** over time
5. **Update fixtures** when APIs change
6. **Document complex test scenarios**
7. **Review recent fixes** for lessons learned
8. **Update regression tests** when configuration changes

### For CI/CD

1. **Run fast tests first** for quick feedback
2. **Use parallel execution** for speed
3. **Generate coverage reports** for analysis
4. **Fail fast** on critical test failures
5. **Archive test results** for historical analysis
6. **Include regression tests** in CI pipeline
7. **Validate configuration** before deployment

### Recent Test Improvements

#### 2026-01-14: Testing Utilities and Phase 2 Call Graph

**All 1,065 tests now passing:**

- ✅ **Professional Testing Utilities** (based on HuggingFace Transformers):
  - `tests/testing_utils.py` - Reusable decorators and context managers
  - Hardware requirement decorators (`@require_torch`, `@require_torch_gpu`)
  - Output capture utilities (`CaptureStdout`, `CaptureLogger`, etc.)
  - Environment mocking (`@mockenv`, `mockenv_context`)
  - 11 comprehensive tests validating all utilities
  - Complete documentation in `README_TESTING_UTILS.md`
- ✅ **Mock Embedding Result Factory Fixture**:
  - New `mock_embedding_result_factory` fixture in `tests/conftest.py`
  - Factory pattern for creating mock `EmbeddingResult` objects without full chunking pipeline
  - Deterministic embeddings based on chunk_id hash
  - Supports call graph testing with `calls` and `relationships` parameters
  - Reduces test boilerplate and ensures consistent mock structure
- ✅ **Phase 2 Call Graph Edge Resolution**:
  - 4 new tests for call target resolution in `test_hybrid_search.py`
  - Tests verify unique function name resolution, ambiguous names, external calls
  - 100% pass rate with no regressions

#### 2025-11-19: Core Test Suite Stabilization

**All 389 tests passing:**

- ✅ Fixed BM25 metadata handling with subset validation
- ✅ Fixed CUDA detection disk space assertions
- ✅ Added proper Mock imports to all test files
- ✅ Added public load() method to CodeIndexManager
- ✅ Added SentenceTransformer mocking to prevent downloads
- ✅ Created comprehensive MCP configuration regression test (15 checks)
- ✅ **Phase 4 Import Resolution Tests** (v0.5.15):
  - `test_import_resolution.py` - 26 unit tests for import extraction and resolution
  - `test_import_resolution_integration.py` - 11 integration tests for end-to-end import resolution

This comprehensive testing guide ensures high-quality, maintainable code through systematic testing practices and clear documentation.

---

## Testing Infrastructure (2026-06 overhaul)

### Summary of changes

| Area | Before | After |
| ------ | -------- | ------- |
| pytest config | `pytest.ini` (legacy) | `[tool.pytest.ini_options]` in `pyproject.toml` |
| Import mode | `prepend` (default) + manual `sys.path.insert` in conftest | `importlib` + `pythonpath = ["."]` |
| New markers | — | `gpu`, `e2e` |
| New test deps | — | `pytest-randomly`, `pytest-xdist`, `syrupy` |
| Coverage config | None | `[tool.coverage.*]` in `pyproject.toml` (branch coverage) |
| CI install | `pip install` | `uv sync --locked` (matches local `uv.lock`) |
| CI lint gate | non-blocking (`continue-on-error: true`) | `ruff` blocking; `pyrefly` blocking (verified green 2026-06-30); `pre-commit` non-blocking |
| CI pre-commit | not enforced | `uvx pre-commit run --all-files` in CI |

### Order-randomization (Phase 2 — pytest-randomly)

`pytest-randomly` is now a declared test dependency. Use it to expose hidden ordering dependencies:

```bash
# Run unit tests with randomised order (different seed each time)
bash scripts/test/run_tests.sh tests/unit -p randomly

# Reproduce a failure with a specific seed
bash scripts/test/run_tests.sh tests/unit -p randomly --randomly-seed=<N>

# Verify order-independence: 20 consecutive randomised runs
for i in $(seq 1 20); do
    bash scripts/test/run_tests.sh tests/unit -p randomly -q || break
done
```

Any test that fails under randomisation is an ordering dependency — fix the root cause (typically
global state not reset between tests). The autouse fixtures `reset_global_state`,
`_redirect_test_storage`, and `_no_real_storage_pollution` protect the main globals and the real
`~/.claude_code_search` storage tree, but new state mutations need function-scoped teardown.

### Measuring and gating coverage

Coverage config lives in `pyproject.toml` `[tool.coverage.*]`. Branch coverage is on.

**Single gate, not two.** Earlier revisions of this guide documented two separate coverage gates
(`pyproject.toml`'s `fail_under` for the full suite, plus a CI-only `--cov-fail-under` CLI flag in
`branch-protection.yml`) that could silently disagree. The CLI flag was removed in `7a751fb` — CI
now runs `pytest tests/ --ignore=tests/slow_integration/ --cov --cov-branch` with no
`--cov-fail-under` override, so pytest-cov falls back to `[tool.coverage.report] fail_under` in
`pyproject.toml`. That one number is the single source of truth, and it is measured against the
**CI-shaped run** (`--ignore=tests/slow_integration/`), not the full suite — `tests/slow_integration/`
runs only in the separate weekly job (`weekly.yml`, Phase 11) and is never part of this gate.

**Baseline (measured 2026-08-04, Phase 11.4 of the hardening campaign):**

- CI-shaped, `--ignore=tests/slow_integration/`: **75.03%** (5,762 passed, 1 skipped, 3
  pre-existing failures unrelated to coverage scope — see "Current Test Status" above) →
  `fail_under = 73` in `[tool.coverage.report]`.
- This is a drop from the prior 83.52%/`fail_under = 81` baseline (2026-08-03), not a regression
  in the tests themselves: Phase 11.3 added `tools` to `[tool.coverage.run] source` so that its
  two existing test files (`test_safe_clear_index.py`, `test_cleanup_stale_snapshots.py`) would
  actually count toward the gate. That honestly surfaced 7 of `tools/`'s 9 files (~4.5k lines of
  CLI/batch scripts) as having zero test coverage, which they always did — the old baseline just
  never measured them. `codecov.yml` deliberately excludes `tools/**` from its patch gate for the
  same reason; this whole-repo floor is now the only place `tools/`'s coverage is tracked at all.

(Previous baselines: 82.59%/81 combined incl. slow_integration and 81.69%/80 CI-only, both
2026-07-26 — obsolete under the single-gate model above, kept here only as history. 78.53%/77
combined, 2026-06-30, predates the two-gates-differ correction that revision made.)

```bash
# Re-measure the number this gate actually uses (matches CI exactly, no --cov-fail-under
# override — pytest-cov reads fail_under from pyproject.toml):
bash scripts/test/run_tests.sh tests/ --ignore=tests/slow_integration/ \
  --cov --cov-branch --cov-report=term-missing
```

Ratchet upward: when coverage improves, bump `fail_under` in `pyproject.toml` from a fresh
CI-shaped measurement, with a comment recording the date, the measured percentage, and the
passing-test count. Never gate on the full-suite (incl. `slow_integration/`) number — CI never
produces it, so a gate on it can never actually trip.

**Phase 9 coverage additions:** `tests/unit/mcp_server/test_metrics.py` (`SessionMetrics` was at 0%
coverage — a small, zero-mock, deterministic class with no prior tests at all) and
`tests/unit/mcp_server/test_tool_registry.py` (`build_tool_list()` / `_advanced_tools_enabled()` were
at 35%, exercised only incidentally through integration tests). Both are pure in-memory logic with no
I/O beyond `monkeypatch.setenv`, so no mocking was needed. Remaining low-coverage modules at the time
(`mcp_server/guidance.py` 34%, `mcp_server/server.py` 62%, `mcp_server/resource_manager.py` 54%,
`search/searcher.py` 54%, `search/bm25_index.py` 64%) were left untouched — they need async/process-
boundary mocking to test properly, which is a larger, separate effort than this ratchet pass.

**Phase 13.3 re-triage (2026-08-20):** that blanket "needs async/process-boundary mocking" verdict
was wrong for one of the five and partially stale for two more — re-checked against fresh
`--cov-report=term-missing` output plus a direct read of each module's actual missing lines before
writing anything:

- `mcp_server/guidance.py` — **mis-triaged.** One import (`typing.Any`), four pure functions, zero
  collaborators, zero async/I-O. `tests/unit/mcp_server/test_guidance.py` now covers it 34% → 100%
  with plain `@pytest.mark.parametrize` cases, no mocks.
- `mcp_server/server.py` — verdict **confirmed accurate.** Read the actual missing lines (501-526,
  556-571, 602-646): these are `async def handle_*` MCP JSON-RPC handlers (`ctx:
  ServerRequestContext`, cancellation/error-response paths) — genuinely transport-shaped.
- `mcp_server/resource_manager.py` — verdict **confirmed accurate.** Read `_cleanup_previous_resources`
  (the source of most of the gap): seven independent `try/except Exception` isolated-teardown blocks
  wrapping global singleton state (`get_state()`), GPU memory release, and OTel span flushing — by
  design, each failure must not block its siblings. Legitimately process-boundary code.
- `search/searcher.py` — **partially stale.** Four thin, low-collaborator methods
  (`search_by_file_pattern`, `search_by_chunk_type`, `find_similar_to_chunk`,
  `get_search_suggestions`) were unit-testable with the same `unittest.mock.Mock`-based style
  `test_searcher.py` already used elsewhere in the file; added, 55% → 82%. The remaining gap
  (`is_ready`/`graph_storage` one-line properties, `get_by_chunk_id`'s cache-hit/miss path) is a
  legitimate candidate for a future ratchet step, not mis-triaged, just not reached this pass.
- `search/bm25_index.py` — **partially stale, not yet acted on.** `validate_consistency()` (~57
  statements) reads only the instance's own in-memory lists (`self._doc_ids`, `self._documents`,
  etc.) — testable without filesystem mocking, unlike `save()`/`load()`, which are genuinely
  I/O-boundary (pickle to disk) and correctly described by the original note. Left for a future
  ratchet step — Phase 13.3 was scoped to the four targets verified in the plan, not a full sweep
  of this file.

`search/base_searcher.py` (53% → 95%, `tests/unit/search/test_base_searcher.py`) and
`utils/deprecation.py` (0% → 100%, `tests/unit/utils/test_deprecation.py`) were not part of this
mis-triage note (they were correctly identified as unproven-but-testable in the Phase 13 plan) but
landed in the same pass.

### Snapshot / golden-file regression testing (Phase 4 — Syrupy)

`syrupy` is a declared test dependency. Use it for deterministic complex outputs:
pure metric functions, formatter outputs, MCP tool-handler responses.

**Existing snapshot tests:**

- `tests/unit/evaluation/test_metrics_snapshot.py` — `calculate_metrics_from_results` and
  `aggregate_metrics` (9 snapshots)
- `tests/unit/mcp_server/test_search_results_snapshot.py` — `_format_search_results` (4 snapshots)

Snapshot files live in `__snapshots__/` dirs next to each test module and are committed to the
repo. They are diffable JSON (via `JSONSnapshotExtension`) so diffs in PR reviews are human-readable.

#### Fixture pattern (used in this project)

Override the `snapshot` fixture per module to force JSON extension — do not rely on the default
`.ambr` format:

```python
import pytest
from syrupy.extensions.json import JSONSnapshotExtension


@pytest.fixture
def snapshot(snapshot):
    return snapshot.use_extension(JSONSnapshotExtension)


def test_some_output(snapshot):
    assert compute_thing() == snapshot  # stored as JSON, one file per test
```

#### Workflow

**First run (generate snapshots):**

```bash
# Generate snapshots for a new test file:
bash scripts/test/run_tests.sh tests/unit/evaluation/test_metrics_snapshot.py \
  --snapshot-update -q

# Then commit the generated __snapshots__/ files along with the test file.
```

**Normal run (no flag needed — snapshots are in the suite):**

```bash
bash scripts/test/run_tests.sh tests/unit/evaluation/test_metrics_snapshot.py -q
# "N snapshots passed." printed by syrupy if all match
```

**After intentional output change — regenerate:**

```bash
bash scripts/test/run_tests.sh tests/unit/evaluation/test_metrics_snapshot.py \
  --snapshot-update -q
# Then review the diff before committing:
git diff tests/unit/evaluation/__snapshots__/
```

#### Reading a snapshot diff

When a snapshot test fails, syrupy prints a unified diff between the stored JSON and the new
output. Example (truncated):

```
AssertionError: snapshot does not match
+ {"mrr": 0.85, "ndcg@5": 0.72, ...}
- {"mrr": 0.80, "ndcg@5": 0.72, ...}
```

`+` is the new value, `-` is the stored value. Review the diff to decide:

- **Expected change** (intentional refactor) → `--snapshot-update` and commit
- **Regression** (metric formula broken) → fix the code, do not update

#### Masking volatile fields

For outputs with timestamps, UUIDs, or absolute paths, mask with `path_type`:

```python
from syrupy.matchers import path_type


def test_with_timestamp(snapshot):
    assert result == snapshot(
        matcher=path_type({".*timestamp.*": (str,), ".*path.*": (str,)})
    )
```

The pure-function targets in this project have no volatile fields — masking is not needed for
existing snapshot tests.

#### Guidelines

- Snapshot tests run in the normal suite with no separate marker (no `@pytest.mark.snapshot`).
- Keep the set small: a handful of high-value pure functions, not every handler.
- Do NOT snapshot heavily-mocked handlers — mock identity dominates the output, not real behaviour.
- `--snapshot-update` is the only way to update; the flag is intentionally absent from CI.

### Mutation testing (Phase 4.2 — periodic, not per-commit)

Engines: **cosmic-ray** (local Windows, config-driven) + **mutmut** (Linux CI,
`workflow_dispatch`-triggered via `.github/workflows/mutation-testing.yml`).

**Governing rule:** mutation testing payoff is inversely proportional to mock density. Only target
pure deterministic cores (zero or near-zero mocks). Do NOT run mutation tests on heavily-mocked
orchestration shells — they test the mocks, not the logic.

#### Tier 1+2 targets (zero-mock deterministic cores)

| Target | Total | Killed | Pragmaed | Genuine survivors | Score |
| -------- | ------- | -------- | ---------- | ------------------ | ------- |
| `chunking/relationships/call_edge_resolver.py` | 56 | 40 | 16 | 0 | **100%** |
| `search/reranker.py` | 529 | 265 | 261 | 0 | **100%** |
| `evaluation/metrics.py` | 581 | 183 | 181 | 1 | **99.5%** |

Score = killed / (killed + genuine survivors). Incompetent and pragmaed mutations are excluded.

`search/reranker.py` pragmas cover: `__init__` default params, `analyze_fusion_quality` body,
`tune_parameters` body, `_calculate_std` body — none affect ranking output. Genuine ranking-math
mutants (lines 66, 68, 88) are killed by precision tests.

`evaluation/metrics.py` pragmas cover: magnitude guards (`> 0` / `!= 0` when value ≥ 0 always),
`round(x, 4)` display-precision constants, `False` defaults when key always present, k-literal
constants in metric labels (5, 7, 10), `while`-condition `<` vs `!=` equivalence for monotonic
index, pointer-advance tie-break `<` vs `<=` for equal endpoints in merged inputs. The 1 remaining
item is a confirmed-killed transient false positive (cosmic-ray `NumberReplacer` on L290,
`merge_ranges` `prev_end + 1`; `test_adjacent` kills it in isolation — verified manually).

#### Local run workflow (cosmic-ray)

```bash
# Per-target session (cr-*.toml configs are tracked; *.sqlite sessions are gitignored)
uv run cosmic-ray init cr-<target>.toml cr-<target>.sqlite
uv run cosmic-ray baseline cr-<target>.toml
uv run cr-filter-pragma cr-<target>.sqlite                   # mark # pragma: no mutate lines BEFORE exec
uv run cosmic-ray exec cr-<target>.toml cr-<target>.sqlite   # sequential, not parallel
uv run cr-report cr-<target>.sqlite
```

Windows gotcha: `test-command` must use the explicit `.venv` interpreter path, not bare `python`:

```toml
test-command = ".venv/Scripts/python.exe -m pytest <paths> -q --no-header --tb=no"
```

`subprocess.run(['python', ...])` resolves to system Python via Windows App Paths registry even
when the venv is first in PATH. See the tracked `cr-*.toml` files at the repo root for the per-target configs.

#### CI run (`cosmic-ray` on `windows-2025`)

Trigger via `Actions → Mutation Testing (Periodic) → Run workflow` (`.github/workflows/mutation-testing.yml`, also scheduled Mondays 06:00 UTC). Select `target` (default: `all`, expanding to `cr-metrics.toml`, `cr-reranker.toml`, `cr-call_edge.toml`, `cr-centrality_ranker.toml`, `cr-reranking_engine.toml`). Each matrix leg installs locked `test`+`dev`+`callgraph` extras, verifies `cosmic-ray baseline`, initializes the `.sqlite` session, runs `cr-filter-pragma`, executes mutations, reports survivors, gates via `cr-rate --fail-over 25.0`, and uploads the `*.sqlite` session artifact (14 days retention).

#### Tier 3 targets (de-mocked; mutation runs in progress / complete)

De-mocked 2026-06-30 — `FakeMetadataStore` + real `SearchConfig`/`RerankerConfig` dataclasses
replace MagicMock; `_session_oom_detected` drives real methods without patching:

| Module                        | Status                | Score              |
|-------------------------------|----------------------|-------------------|
| `search/centrality_ranker.py` | **complete** (2026-07-01) | **100.0%** (199/199) |
| `search/reranking_engine.py`  | **complete** (2026-07-01) | **100.0%** (56/56) |

**`search/centrality_ranker.py`** — 511 mutations total (185 incompetent, 199 killed,
0 survived, 127 pragma-skipped). 10 kill-tests cover all genuine mutants (including
`Div_FloorDiv` in `_apply_size_normalization` via non-divisible `chunk_lines=75, target=50`).
127 `# pragma: no mutate` trailing-inline markers for equivalents (precision `round()`,
unreachable defaults, untestable exception paths, log-only arithmetic, boundary operators
that differ only at exact float equality, CPython-interned string `is`/`==`).

**`search/reranking_engine.py`** — 170 mutations total (8 incompetent, 56 killed,
0 survived, 103 pragma-skipped, 3 NO_TEST for type-annotation `|` union operators).
All pragmas use trailing-inline format (`code  # pragma: no mutate`) required by
`cr-filter-pragma`'s `end_pos_row` check. Covered equivalents: `TYPE_CHECKING` AddNot,
`except ImportError` ExceptionReplacer, VRAM arithmetic `NumberReplacer`/`GtE→Gt`,
type-union annotation operators, OOM detection `And/Or/AddNot/TrueWithFalse`, timing
log-only arithmetic, and other GPU/mock-boundary paths.

#### De-mocking backlog (deferred)

These modules have irreducibly high mock density — mutation testing payoff is near-zero without
first extracting pure scoring cores or building in-memory fakes for heavy dependencies:

| Module | Mock count | Deferral rationale |
|--------|-----------|-------------------|
| `search/hybrid_searcher.py` | ~133 | Pure orchestrator over FAISS/BM25/embedder boundaries — no in-memory fakes exist for these backends. Pure logic was already extracted to sibling modules (`ego_graph_retriever`, `graph_scoring_stage`). Revisit only if a future refactor extracts another pure scoring core. |

### Deferred improvements (trigger thresholds documented here)

| Improvement | Add when |
| ------------- | ---------- |
| `pytest-xdist -n auto` per job | per-runner wall-clock > ~5 min |
| `pytest-split` sharding across runners | per-runner wall-clock > ~10 min after xdist |
| Python 3.12 matrix | validated clean on 3.11 + meaningful new-version diff |
| Combined cross-runner coverage | matrix sharding is added |
| `pyrefly` blocking gate | ✅ **DONE** 2026-06-30 — enforced against `pyrefly-baseline.json` in `branch-protection.yml` (`lint` job) |
| `pre-commit` blocking gate | ✅ **DONE** 2026-07-21 — `uv run pre-commit run --all-files` is a blocking aggregated check in `branch-protection.yml` (`lint` job) |
| Mutation testing (periodic) | already added; re-run before releases or after major test refactors |

When adding `pytest-split`: use `--splitting-algorithm least_duration` (compatible with
`pytest-randomly`); commit `.test_durations` to repo; re-run `--store-durations` after major suite
changes.

### Codecov integration (Phase 3 CI scaffolding 2026-06-30; `codecov.yml` added Phase 11, 2026-08-03)

`codecov/codecov-action@v6` is wired into `branch-protection.yml` (test job).
CI emits `--cov-report=xml`; the XML is uploaded after each run including on coverage-gate
failures, so regressions remain visible on Codecov. The README badge tracks the `development` branch.

`codecov.yml` at the repo root configures two status checks, both distinct from the
`pyproject.toml` `fail_under` whole-repo floor described above:

- **`patch` — blocking.** Target 80% coverage on changed lines only (not the whole repo);
  `threshold: 0%` means no slack below target; `if_ci_failed: error` fails the check if the
  CI run itself failed. This is the gate that actually blocks a PR on coverage — a PR is
  blocked only for regressions it introduces on the lines it touches, not pre-existing gaps
  elsewhere.
- **`project` — informational only.** `target: auto` makes this a true ratchet (it re-baselines
  to whatever the current measured total is, ±0.5% threshold) rather than a hand-maintained
  number; `informational: true` means it never blocks merges, just reports drift.
- **`ignore: ["tests/**", "scripts/**", "tools/**"]`** — none of these count toward either
  Codecov status. `tools/**` is the same set of mostly-untested CLI scripts that dragged the
  `pyproject.toml` whole-repo floor down in Phase 11.3/11.4 above; excluding it from `patch`
  means new `tools/` code isn't held to the 80%-on-changed-lines bar, but the whole-repo
  `fail_under` floor is still the only place its coverage is tracked at all.

**Notes:**

- `fail_ci_if_error: false` — Codecov outages or missing token never fail the CI gate.
- `pyrefly` and `pre-commit` are both **blocking gates** in `branch-protection.yml`'s `lint` job (aggregated with `ruff check`, `ruff format`, `check_skipped_tests.py`, `scan_test_smells.py`, and `typos` into `All Gates Green`).

### Integrity-gap remediation (Phases 10–12 — 2026-08-04)

The 2026-06 overhaul above (Phases 1–9) built the scaffolding — config, order-randomization,
coverage gating, snapshot/mutation testing. Phases 10–12 closed a different class of problem:
places where the suite *reported* protection it did not actually provide.

| Area | Before | After |
| ------ | -------- | ------- |
| Flaky-run detection | `detect_flaky_tests.sh` looped a single test file only | `--suite-loop` mode loops the whole tier, randomized order, to surface cross-test ordering flakes |
| `test_index_write_stage.py` flake | documented as an open, tolerated flake since 2026-07-26 | closed as unreproducible (22+ clean randomized whole-suite runs); Phase 10.4's unconditional singleton reset is the plausible incidental fix |
| `test_clear_index_clears_bm25_and_dense` | quarantined (skipped) | un-quarantined, passing |
| `_reset_singleton_state()` | conditional imports, could silently no-op | unconditional imports |
| Real-home-storage guard (`_no_real_storage_pollution`) | attributed any external write in `~/.claude_code_search` to whichever test happened to be running (misattributed a live MCP server's own writes to the test suite) | process-local write ledger (wraps `os.replace`/`os.rename`/`Path.mkdir`); failure message names the actual writing call site |
| `mock_snapshot_manager_for_unit_tests` | patched `SnapshotManager` at its definition module only — silently bypassed by every module that imports the class eagerly (`incremental_indexer.py`, `index_write_stage.py`, `status_handlers.py`, `change_detector.py`, `merkle/__init__.py`) | patches `SnapshotManager.__init__`, the attribute every holder shares regardless of import style |
| BM25 mock-config order dependency (seed `811371831`) | unexplained, order-dependent `MagicMock` attribute-visibility failures in `test_index_sync.py`/`test_hybrid_search.py` | root-caused and fixed (Phase 10.6) |
| `tests/slow_integration/` (107 tests) | never ran in any automated job | weekly CI job (`.github/workflows/weekly.yml`), first-ever automated run confirmed 107 passed/1 skipped |
| `tests/fast_integration/test_mmap_cleanup.py` | gitignored — silently excluded from every run and from git history | untracked from `.gitignore`, committed, running |
| `[tool.coverage.run] source` | omitted `tools/` (4.5k lines, 0% measured) | includes `tools/`; honestly surfaced 7 of 9 files as untested |
| `fail_under` (`pyproject.toml`) | 81, measured before `tools/` was in scope | re-baselined to 73 against the honest 75.03% CI-shaped measurement |
| Coverage gate architecture | described as "two gates, two numbers" (`pyproject.toml` + CI `--cov-fail-under`) | CI's `--cov-fail-under` CLI flag removed (`7a751fb`); `pyproject.toml`'s `fail_under` is the single source of truth |
| `codecov.yml` | did not exist; doc claimed "relying on Codecov defaults" | added — blocking `patch: 80%` (changed-line) gate + informational `project: auto` ratchet, `tools/**`/`scripts/**`/`tests/**` ignored |
| This doc's numbers | several stale (pre-`tools/`-inclusion coverage %, pre-weekly-job slow_integration status, fictional "no codecov.yml") | reconciled against `pyproject.toml`, `branch-protection.yml`, `weekly.yml`, `codecov.yml` (Phase 12.1) |

**Pitfall generalized from Phase 10.5:** `unittest.mock.patch()` (and `patch.object`) rebinds a
name in **one namespace** — the module you point it at. `patch("pkg.module.ClassName")` only
affects code that looks up `pkg.module.ClassName` at call time (e.g. a lazy `import pkg.module`
inside a function, then `pkg.module.ClassName(...)`). Any module that already did
`from pkg.module import ClassName` at its own import time holds an independent local binding —
patching the original module does not touch it, and the mock silently fails to apply with no
error raised. This generalizes beyond `SnapshotManager`: before trusting a `patch()` target,
check every import site (`grep -rn "import ClassName\|from .* import.*ClassName"`) for `from X
import Y` style imports, not just `import X` style. Two fixes, in order of preference: (1) patch
the attribute/method every holder shares regardless of import style — `patch.object(ClassName,
"__init__", ...)` rather than replacing the class reference itself; (2) if the class reference
itself must be swapped, patch it at every eager-import call site, not just the definition
module. A fixture docstring claiming to patch "all import locations" is itself worth verifying —
Phase 10.5 found one that was wrong.

### Coverage re-scope + first ratchet (Phase 13 — 2026-08-20)

The user set a hard coverage-baseline target of 90% (against the then-current `fail_under = 73`)
and ruled directly on one open scope question: `tools/` is a standalone CLI/batch-script
directory, not shipped package code, and should not count toward the whole-repo coverage floor —
`codecov.yml`'s `ignore: ["tools/**"]` already treated it that way; `pyproject.toml`'s
`[tool.coverage.run] source` (Phase 11.3) did not, so the two gates disagreed. Phase 13 is a
structural audit (0 xfail, 0 unconditional skips, 1 `assert True`, no `sys.path` hacks, no
singleton-reset gaps, order-dependence already solved — nothing to fix there) plus a scope
correction, integrity fixes, and one earned ratchet step. It does **not** claim to reach 90% —
see the honest-ceiling note below.

| | Before | After |
| --- | --- | --- |
| Coverage source packages | 9 (incl. `tools`) | 8 |
| Statements measured | 19,861 | 17,451 (measured; supersedes the plan's 17,745 estimate) |
| Coverage — scope change only (Phase 13.1, zero new tests) | 76.24% (2026-08-05, 149 commits stale) | 85.63% |
| Coverage — after new tests (Phase 13.3) | — | 85.94% |
| `fail_under` | 73 | 83 (Phase 13.1) → 84 (Phase 13.3) |
| Per-test timeout | none | 300s, `timeout_method = "thread"` (Windows-safe; slow-tier's two long tests carry `@pytest.mark.timeout(5400)`) |
| `test_golden_set_guard` collected cases | 2,218 | 4 (one per golden file, aggregate assertion — same protection, see 13.2.b) |

**Phase 13.1 — re-scope and re-measure honestly.** Dropped `tools/` from `[tool.coverage.run]
source`; the resulting +9.39pp is a **denominator correction, not an earned ratchet** — the same
code is tested to exactly the same degree before and after, only the statement count in the
denominator changed. Re-measured CI-shaped (`--ignore=tests/slow_integration/ -m "not slow" -n
auto --dist loadfile --cov --cov-branch`), clean run (6,279 passed, 1 skipped, 5 subtests passed,
0 failures): 85.63%. A same-command first attempt showed 76.11% with 1 failure — a worker
(`gw10`) crashed on a CUDA `mem_get_info` call mid-integration-test under `-n auto`, and
`pytest-cov` silently discarded that worker's entire loadfile group's coverage data
("coverage: failed workers"), not just the one test's; a clean re-run reproduced 0 failures at
85.63%, confirming the crash was a transient parallel-worker resource-contention flake, not a
logic bug — worth knowing if a future coverage re-measurement shows an inexplicable drop paired
with a worker crash message. `fail_under` set to 83, a ~2pp margin matching the existing
75.03%→73 / 83.52%→81 precedents.

**Phase 13.2 — integrity fixes**, each independently committed:

- **13.2.a** — added `pytest-timeout>=2.3.0`; no per-test timeout existed before, and the weekly
  slow tier runs 2h39m with no indication which test would hang if one did. `thread` method
  (not `signal`) because `SIGALRM` doesn't exist on Windows.
- **13.2.b** — collapsed `test_golden_set_guard.py`'s parametrization from one case per golden
  ID (2,218 cases, ~39% of the entire unit tier, `_all_golden_id_cases()` re-reading 4 JSON files
  twice at collection time) to one case per golden file (4 cases), asserting the aggregate set of
  drifted IDs is empty and reporting the full list on failure. Identical protection, identical
  diagnostics, collection no longer re-reads the golden files twice, and the case count no longer
  shifts under seed replay whenever a golden file changes (Phase 10.6's root cause).
- **13.2.c** — `test_bm25_population.py` set `os.environ["MCP_DEBUG"] = "1"` at module import
  time with no teardown, leaking into every test running afterward in the same process; converted
  to `monkeypatch.setenv` in a fixture.
- **13.2.d** — added a guard that fails (not silently skips) when `CI=true` and an optional extra
  callgraph/lsp dependency is missing, so a broken `--extra` install can't silently vanish 31
  `pytest.skip()`-gated tests from CI without failing anything.
- **13.2.e** — documentation truth-up: stale `--cov-fail-under=75`/`=80` examples replaced or
  removed (CI omits the flag deliberately, `pyproject.toml` is the single source per "Measuring
  and gating coverage" above); the bare-`pytest` pre-commit-hook example aligned with project
  convention; dead `gpu`/`e2e` markers (0 uses each) dropped from `[tool.pytest.ini_options]
  markers`.
- **13.2.f — explicitly not done**: the 142 redundant `@pytest.mark.asyncio` decorators (no-ops
  under `asyncio_mode = "auto"`, high merge-conflict cost for zero behavioural change) and the
  de-mocking backlog (2,117 mock occurrences, 92.7% in `search/`/`mcp_server/`/`embeddings/`) —
  both noted as known debt, neither is a coverage step, and folding either in here would make the
  ratchet unmeasurable.

**Phase 13.3 — first ratchet step.** The original target list came from a "no test file imports
this module directly" scan; verifying it against the MCP semantic index of `tests/` found a
~52%-by-statement false-positive rate (171 of 327 named statements were already covered
*behaviourally*, through a facade — `chunking/relationships/resolvers/*`, `mcp_server/tools/
responses.py`, `utils/path_utils.py`, `chunking/languages/glsl.py`). Final targets were the ones
that survived both a direct-import scan *and* a `--cov-report=term-missing` check:

- `mcp_server/guidance.py` (34% → 100%, `test_guidance.py`, 25 tests) — the exemplar and a
  corrected mis-triage: one import, four pure functions, zero collaborators, zero I/O; this
  file's own module docstring in the repo had lumped it in with modules that "need
  async/process-boundary mocking to test properly," which was simply wrong for this one. Verified
  non-vacuous with a break-and-revert check: temporarily changed `generate_search_message`'s
  `elif count <= 5:` to `elif count <= 4:`, confirmed exactly
  `test_few_results_no_graph[5]` failed, reverted (`git diff --stat` clean).
- `search/base_searcher.py` (53% → 95%, `test_base_searcher.py`, 10 tests) — an ABC with 3
  abstract methods but 4 concrete ones carrying real logic (dimension validation, cache eviction,
  cache-stat reporting). Tested via a minimal concrete `_FakeSearcher` (a fake, not a mock, per
  house style) whose `execute()` drives `_validate_dimensions`/`_evict_cache_if_needed` through
  the public `search()` seam rather than calling the private helpers directly. The 3 remaining
  uncovered statements are the abstract-method `pass` bodies — unreachable through normal
  subclass usage.
- `utils/deprecation.py` (0% → 100%, `test_deprecation.py`, 7 tests) — a single decorator with no
  caller anywhere in the production tree yet. This project's `filterwarnings = ["error", ...]`
  means every call into a `@deprecated`-wrapped function had to be wrapped in `pytest.warns`, or
  the uncaught `DeprecationWarning` would fail the triggering test rather than just document the
  behavior.
- `search/searcher.py` (55% → 82%, 7 new tests appended to the existing `test_searcher.py`) — four
  previously-untested methods (`search_by_file_pattern`, `search_by_chunk_type`,
  `find_similar_to_chunk`, `get_search_suggestions`), tested with the same `unittest.mock.Mock`
  house style the rest of that file already uses. The filter-wrapper tests route through
  `BaseSearcher.search()`, which resolves `search.config.get_search_config()` when no explicit
  config is passed — patched to a bare `SearchConfig()` so the test doesn't depend on this
  process's on-disk/env config state. One test bug found and fixed during writing: an
  `assert_called_once_with` on `get_similar_chunks` failed because `find_similar_to_chunk` calls
  it once for the primary lookup and then once more per result during enrichment
  (`context_depth=1`) — corrected to assert only `call_args_list[0]`.

The other four modules the same stale mis-triage note covered (`mcp_server/server.py`,
`mcp_server/resource_manager.py`, `search/searcher.py`, `search/bm25_index.py`) were re-triaged
against fresh `term-missing` output and a direct read of each module's actual missing lines — see
"Measuring and gating coverage" above for the corrected, per-module verdict (one mis-triaged and
fixed, two confirmed genuinely process-boundary-shaped, one partially stale and left as a future
candidate).

Re-measured clean, same CI-shaped command (4,114 passed, 2 skipped, 5 subtests passed, 0
failures — the drop from 6,279 is the Phase 13.2.b golden-guard collapse, not a regression):
**85.94%**, a real but small +0.31pp gain — the four target modules total only 225 statements
against a 17,451-statement denominator. `fail_under` set to 84, a ~1.9pp margin — tighter than
Phase 13.1's because the confirmed transient xdist/CUDA worker-crash flake documented above is
the risk this margin exists to absorb, and a small measured gain doesn't justify widening it back
out.

**Honest verdict on 90%.** Not reached, and this phase does not claim it was. The ceiling for a
single ratchet step built from genuinely pure, zero-mock cores was always going to be small — the
surviving confirmed targets totaled 225 statements against 17,451. The remaining low-coverage
modules (`mcp_server/server.py`'s async JSON-RPC transport wiring,
`mcp_server/resource_manager.py`'s isolated-teardown exception handlers around global GPU/OTel
state, `search/bm25_index.py`'s I/O-bound `save()`/`load()`) are genuinely
process-boundary-shaped, where unit tests mostly assert that mocks were called rather than verify
real behavior — coverage is a floor, not a target, and padding those with low-value tests to hit
a number would be a regression in the four-pillars sense, not progress. `search/bm25_index.py`'s
`validate_consistency()` (pure in-memory list-length checks, ~57 statements) is a legitimate,
already-identified candidate for a future, separately-scoped ratchet step.

**Verification.** All items from the plan's Verification section confirmed:

1. Collection is clean: `tests/unit/` collects 3,997 cases post-13.2.b (down from ~5,801).
2. Clean CI-shaped run, 0 failures, 85.94% coverage (above).
3. Gate enforces at the new floor: 85.94% > `fail_under = 84`.
4. `detect_flaky_tests.sh 5 tests/unit/` (pytest-repeat, 5×) — first run was **not** clean:
   138 failed / 18,473 passed / 10 skipped. Both failure categories were fully diagnosed, not
   waved off:
   - **130 failures — a tooling incompatibility, not a defect.** All 130 were
     `test_search_results_snapshot.py` (and other syrupy-backed) cases; pytest-repeat's
     `--count` appends a `[k-N]` suffix to every node ID, and syrupy looks up snapshots keyed
     by that exact node ID — `[k-N]` never matches the recorded (unsuffixed) snapshot name, so
     every repeat after the first reports "Snapshot ... does not exist!" regardless of whether
     the code under test is correct. Verified with a minimal control:
     `test_search_results_snapshot.py` alone passes 4/4 on a normal run and fails 8/8 under
     `--count=2` — 100% failure rate independent of any code change confirms this is structural,
     not a real flake. Snapshot-backed tests are not repeat-mode-compatible; this is a known
     limitation to route around (exclude snapshot tests from future repeat-mode runs), not
     something fixable in the snapshot tests themselves.
   - **8 failures — a real, fixed test-isolation bug**, unrelated to Phase 13.3:
     `test_index_handlers.py::TestPurgeIndexDirFailureReporting`'s two tests build
     `index_dir` under `get_storage_dir()` (session-scoped — same path every call) and call
     `index_dir.mkdir(parents=True)` with no `exist_ok` and no cleanup; a `tmp_path` fixture
     argument is accepted but was already unused (dead from an earlier refactor, per the
     test's own comment). Fine on a single run; back-to-back repeats within the same session
     hit `FileExistsError: [WinError 183]` on the second invocation. Fixed by clearing the
     directory (`shutil.rmtree(index_dir, ignore_errors=True)`) immediately before `mkdir`, in
     both tests. Re-verified: `--count=5` on just this class — 10/10 pass (was 8/10 failing);
     full `test_index_handlers.py` — 26/26 pass unaffected.
   Re-running the full `detect_flaky_tests.sh 5 tests/unit/` after the fix was judged
   unnecessary — the 130 syrupy failures are a known, reproduced-independently repeat-mode
   artifact (not a regression signal to re-check), and the 8 real failures were isolated,
   reproduced, fixed, and re-verified directly against the exact failing node IDs above.
5. Timeout wiring deliberately tripped: a temporary `test_timeout_trip_temp.py` with
   `time.sleep(400)` (no CLI override, using the real configured 300s default) fired exactly at
   the `time.sleep(400)` call, dumped the thread-method stack trace, and force-exited with code 1
   after ~300s — confirmed as a Timeout failure, not a hang. File deleted after the check,
   `git status` clean. (An initial attempt using a `--timeout=2` CLI override to shortcut the
   wait instead tripped during per-test setup's heavy import chain before the test body ever ran
   — not a useful signal; discarded in favor of the real 300s default.)
6. Env-leak fix (13.2.c) holds under both orders: `tests/unit/search/` — 1,698 passed with
   `-p no:randomly`, 1,698 passed randomized. Both clean.
7. Every Phase 13.3 target re-verified against both `term-missing` and an MCP `search_code()`
   query before a test was written for it, per the plan's two-independent-checks rule (a
   direct-import scan alone had already produced false positives once).

### Phase 13.4 — commits

```bash
./scripts/git/commit_enhanced.sh "test: re-scope coverage to package, drop tools/ (Phase 13.1)"
./scripts/git/commit_enhanced.sh "test: add pytest-timeout and fix env leak (Phase 13.2)"
./scripts/git/commit_enhanced.sh "test: collapse golden-set guard to per-file cases (Phase 13.2b)"
./scripts/git/commit_enhanced.sh "test: cover pure mcp_server/utils cores, ratchet fail_under (Phase 13.3)"
./scripts/git/commit_enhanced.sh "test: fix repeat-mode isolation bug in TestPurgeIndexDirFailureReporting"
./scripts/git/commit_enhanced.sh "docs: record Phase 13 in TESTING_GUIDE (Phase 13.4)"
```

### Test-strength remediation (Phase 14.1 — 2026-08-20)

A fresh audit against the `harden-test-suite` checklist found tests that pass on broken
code — the skill's own named failure mode, and one that had survived inside the very commit
that earned Phase 13.3's `fail_under` bump. Phase 14.1 fixes the four concrete instances
found, at zero coverage-number cost: `fail_under` stays at 84 throughout, per the plan's
explicit "strengthen, hold the number" scoping.

| | Before | After |
| --- | --- | --- |
| `TestValidateDimensions` (`test_base_searcher.py`) | 5 of 6 tests relied on a trailing `# must not raise` comment; 2 named a skip behavior (`test_none_index_skips_validation`, `test_none_embedder_skips_validation`) they never checked | all 6 assert an observable outcome; skip tests assert the collaborator was never consulted, via instrumented `_FakeIndex.d`/`_FakeEmbedder.get_model_info()` access-tracking |
| Fixed sleeps (`test_auto_reindex_fixes.py`) | `time.sleep(6)` + `time.sleep(2)` — 8s of wall-clock in the 20-test integration tier | `os.utime()` mtime backdating on the snapshot file — instant, same assertion coverage |
| Assert-on-stub tautologies | ~205 `.assert_called*` sites flagged for triage across 5 concentration files | 4 files, 4 sites fixed: each replaced a redundant interaction assertion on a stub with either nothing (outcome assertion already proved the call) or a documenting comment explaining why |
| Weak call verification (`assert_called_once()` → `assert_called_once_with(...)`) | 146 bare `assert_called_once()` vs 47 `assert_called_once_with()` | 11 genuine upgrades landed across 6 files where arguments carried unverified meaning (paths, project ids, config objects, relationship edges); remainder confirmed either zero-arg lifecycle calls, dispatch/branch-routing proofs, or already covered by adjacent manual `call_args` inspection |

**`TestValidateDimensions` rewrite.** `BaseSearcher._validate_dimensions`
(`search/base_searcher.py:118-144`) short-circuits on `None` index/embedder before touching
either collaborator, then swallows `AttributeError`/`KeyError` into a `logger.debug` call.
None of that was observable from the old test bodies. Fixed by making `_FakeIndex.d` a
property that records access and `_FakeEmbedder.get_model_info()` record whether it fired,
plus a `caplog` assertion on the swallowed-exception branch. Verified non-vacuous with a
manual mutation self-check: temporarily inverting the `if index is not None and embedder is
not None:` guard in `search/base_searcher.py` now fails exactly the test targeting that
behavior, confirmed reverted (`git diff --stat` clean).

**Assert-on-stub triage** (`e505936`) — 4 sites across
`test_code_relationship_analyzer.py`, `test_tool_handlers.py`, `test_incremental_indexer.py`
(×2), `test_search_executor.py`. Each followed the `TEST-DOUBLES.md` rule: a double that
only supplies data is a stub, and an interaction assertion on it is redundant once an
outcome assertion already proves the call fired (e.g. a result's specific line range or
object identity is reachable *only* through the mocked return value, so checking that
outcome already proves the call happened — a separate `assert_called_once()` verified
nothing beyond what the outcome check already required). Each deletion left an inline
comment naming which outcome assertion carries the proof, so the reasoning survives the
diff.

**Weak call verification** (`3150e18`) — 11 sites across `test_config_handlers.py` (×3,
mock-identity assertions on a `load_config()` → mutate → `save_config(config)` round-trip
through a plain `Mock()`, exploiting `Mock`'s default identity-based `__eq__`),
`test_tool_handlers.py` (×1, cleanup-queue `add(path, reason)` reconstructed from the
production error-message format), `test_search_orchestrator.py` (×1, source-position
reorder call with a zero budget so the input list passes through untouched),
`test_batch_operations.py` (×2, FAISS `create(dim, index_type)` after a rebuild),
`test_graph_integration.py` (×1, a full `RelationshipEdge` dataclass equality check),
`test_incremental_indexer.py` (×4, chunker constructor kwargs, `needs_reindex(path, ttl)`
×2, `delete_snapshot(path)`, `remove_files(set, project_name)`). Every expected-value
literal was traced back to its production call site
(`mcp_server/tools/config_handlers.py`, `mcp_server/cleanup_queue.py`,
`mcp_server/tools/index_handlers.py`, `mcp_server/tools/result_view.py`,
`search/incremental_indexer.py`) before being hardcoded into the assertion, per the rule
that an upgrade must be deterministically computable from data already in the test body —
not guessed and back-filled from a passing run.

**Left unchanged, and why:** zero-argument lifecycle calls (`clear()`, `save_config`-style
cleanup, `gc.collect()`, `SnapshotManager()` construction) stay bare — there is no argument
to verify. Dispatch/branch-routing tests that pair `assert_called_once()` on the executed
path with `assert_not_called()` on the sibling path stay as-is — the call-count-with-negative-
proof pattern already answers "which branch ran," which is what those tests are named for.
Sites immediately followed by manual `call_args`/`call_args.kwargs[...]` inspection stay
bare, since call-count-exactly-one is already independent information from the manual
inspection. ~16 further files (`test_embedder.py`, `test_neural_reranker.py`,
`test_index_handlers.py`, `test_reranking_engine.py`, `test_jina_reranker_v3.py`, and others)
were reviewed in full against the same criteria and needed no changes.

**Gate:** full suite green throughout (3,995 passed / 2 skipped after the golden-guard
collapse baseline); `fail_under` held at 84, unchanged from Phase 13.3 — no production code
was touched, so coverage could not move.

Commits:

```bash
./scripts/git/commit_enhanced.sh "test: strengthen dimension-validation tests, kill fixed sleeps (Phase 14.1)"
./scripts/git/commit_enhanced.sh "test: close assert-on-stub triage sweep (Phase 14.1)"
./scripts/git/commit_enhanced.sh "test: upgrade weak assert_called_once sites (Phase 14.1)"
```

### Complexity + CRAP gate (Phase 14.2 — 2026-08-20)

The one `harden-test-suite` instrument the campaign had never run (skill Phase 3.5):
`C901` sat in ruff's global `ignore` list with no `[tool.ruff.lint.mccabe]` section, and
neither `radon` nor `crap4py` was installed — so the suite had no stop condition telling it
when chasing coverage stops paying.

| | Before | After |
| --- | --- | --- |
| `C901` in `[tool.ruff.lint].ignore` | present ("skip for faster checks") | removed |
| `[tool.ruff.lint.mccabe]` | absent | `max-complexity = 15` |
| C901 violations, whole repo (threshold 10 / 15) | 92 / 30 | unchanged (measurement, not a fix target) |
| C901 violations, 8 gated packages only (threshold 15) | 22 (uncounted — no gate existed) | 22, gated via `per-file-ignores` debt list |
| `ruff check --select C901 .` | N/A (rule disabled) | clean (all 22 offenders explicitly exempted) |
| `radon` / `crap4py` in `[project.optional-dependencies].dev` | absent | `radon>=6.0.1`, `crap4py>=0.1.1` |
| Functions with CRAP score > 30 (whole repo, `crap4py --max-crap 30`) | never measured | 39, all inside the 8 gated packages (none in `scripts/`/`tools/`/`tests/`, which crap4py sorts last as uncovered/`N/A`) |

**Ruff gate.** Removed `"C901"` from `[tool.ruff.lint].ignore` and added
`[tool.ruff.lint.mccabe] max-complexity = 15`. Measured (not assumed) violation counts via
`ruff check --select C901`, confirming the plan's own pre-registered numbers: 92 whole-repo /
30 at threshold 10/15 respectively (whole-repo 15-threshold count is 30, one below the plan's
pre-measurement estimate of 31 — attributable to unrelated in-flight `tools/` edits present
in the working tree at measurement time, outside `tools/`'s wholesale C901 exemption so it
doesn't affect the gate). The 8-gated-package count at threshold 15 is **22**, matching the
plan's pre-registered number exactly. `15` is the adoption ceiling — real debt in gated
packages without threshold-10's noise (65 there). The 22 offenders are listed individually in
`[tool.ruff.lint.per-file-ignores]` as a named, shrinkable debt list (one file,
`search/graph_integration.py`, carries 2 of the 22 — `_extract_split_block_calls` and
`_two_pass_build`); `scripts/**`, `tools/**`, and `tests/fixtures/**` are exempted wholesale,
matching the existing `BLE001` treatment on the same three trees rather than itemizing
every script/tool offender. **Do not substitute the MCP `search_code` tool's
`complexity_score` field for this metric** — it's chunker-computed and disagrees with McCabe
(verified per the plan: `RerankingEngine._ensure_reranker` scores 12 there but doesn't appear
in ruff's list at threshold 10 at all). The gate and the tracked count are both ruff-sourced,
full stop.

**Dependencies.** Added `radon>=6.0.1` and `crap4py>=0.1.1` to
`[project.optional-dependencies].dev`. One correction to the plan during install: PyPI's
latest published `crap4py` is `0.1.1`, not the plan's assumed `>=1.0.0` — pinned to the real
latest instead. `radon` briefly failed to install silently: a single combined `pip install
"radon>=6.0.1" "crap4py>=1.0.0"` call let pip's resolver fail the whole batch on the bad
`crap4py` pin, installing neither package with no clear "radon didn't install" signal beyond
the resolver error naming only `crap4py` — worth knowing if a future combined install of
multiple new packages appears to partially succeed.

**CRAP baseline.** Ran `run_tests.sh tests/unit/ tests/fast_integration/ --cov --cov-branch`
(4,097 passed, 2 skipped, 85.36% — measured against a working tree that also carried an
unrelated, uncommitted, in-progress refactor elsewhere in the repo; not a clean Phase-14-only
measurement, and the statement count will shift again once that lands or is reverted),
`coverage lcov -o lcov.info`, then `crap4py . --lcov lcov.info --max-crap 30`. Windows-specific
trap: `crap4py`'s default file reader has no explicit encoding, so it opens source under the
system codepage (`cp1252`) instead of UTF-8 — one file with non-cp1252 bytes crashed the run
with `UnicodeDecodeError`. Fixed by setting `PYTHONUTF8=1` in the environment for the
`crap4py` invocation, which forces Python's UTF-8 mode so text I/O without an explicit
encoding argument defaults to UTF-8; this is an invocation-time workaround, not a config
file change, since `crap4py` is a third-party tool. Result: **39 functions score CRAP > 30**,
every one of them inside the 8 gated packages (`search/indexer.py`
`get_similar_chunks_batched` worst at 380.0, `search/bm25_index.py` `remove_files` next at
240.0) — `scripts/`, `tools/`, and `tests/` carry zero, since they're outside
`[tool.coverage.run] source` and crap4py reports them `N/A`/uncovered rather than
high-CRAP. One entry, `McpResourceRefresher.refresh_before_full_index`
(`mcp_server/resource_manager.py`, CRAP 107.0), belongs to the unrelated in-flight refactor
noted above, not to any code this campaign touched — re-baseline after that work lands, this
number will move independent of anything Phase 14 does. Not gated on: per the plan, this is a
recorded stop-condition baseline, not yet a CI check — it tells later phases (14.3 in
particular) where mutation testing pays off most (complex *and* already covered, e.g.
`embeddings/embedder.py` `embed_chunks` at CRAP 106.7 with 76.9% coverage), and it identifies
where coverage work stops paying (0%-covered high-complexity functions like
`get_similar_chunks_batched` need a real test, not a coverage-padding one).

**`lcov.info`** added to `.gitignore` (regenerated by the pipeline above, never committed).

**Gate:** `ruff check` clean (confirmed above); the `per-file-ignores` offender list matches
the measured count exactly (22 entries covering 22 functions, one file holding 2).
`fail_under` unchanged at 84 — this phase is instrumentation, not a coverage-affecting
change.

Commits:

```bash
./scripts/git/commit_enhanced.sh "chore: add complexity+CRAP gate, radon/crap4py deps (Phase 14.2)"
```

### De-mock + mutation-test hybrid_searcher.py (Phase 14.3 — 2026-08-20)

`search/hybrid_searcher.py` is the highest-value module in the repo — RRF fusion, ego-graph
expansion, parent expansion, tail rerank — and mutation payoff ∝ 1/mock-density. All 42
existing tests carried the same `@patch("search.hybrid_searcher.CodeIndexManager")` +
`@patch("search.hybrid_searcher.BM25Index")` pair, so none of that logic ever ran against a
real rank list; the file could not be a mutation-testing target in that state.

| | Before | After |
| --- | --- | --- |
| `CodeIndexManager`/`BM25Index` patches | 42 per-test decorator pairs, scripted `Mock()` returns | 0 — module-level fixture backed by `FakeDenseIndex`/`FakeBM25Index` (`tests/fixtures/search_fakes.py`, new, 445 lines) |
| Test count | 42 | 59 |
| Mutation score (`cr-hybrid-searcher.toml`, 648 mutants) | never measured | 31.33% survived (203/648), down from an initial 50.31% (326/648) — see progression below |
| `fail_under` | 84 | 84 (unchanged — production code untouched) |

**De-mock refactor** (`2e47108`). Added `FakeDenseIndex`/`FakeBM25Index` to a new
`tests/fixtures/search_fakes.py`, alongside the existing `mcp_mocks.py`/`installation_mocks.py`
fixtures-module pattern — real in-memory add/search/save/load semantics (cosine similarity
over an in-memory array is mathematically identical to FAISS `IndexFlatIP` on normalized
vectors), so RRF fusion runs against genuine rank lists instead of scripted returns. Collapsed
the 42 repeated `@patch` decorator pairs into one fixture returning the fakes, and converted
`.assert_called*` interaction checks to outcome assertions on the returned rankings.

De-mocking surfaced a latent bug in the tests themselves, not the production code: several
tests patched `search.hybrid_searcher.get_search_config`, but `BaseSearcher.search()`
re-resolves the name via a local `from search.config import get_search_config` on every call
— so that patch target was a no-op, and real disk config / GPU reranker / network calls were
silently leaking into what were supposed to be isolated unit tests. Retargeted to
`search.config.get_search_config` everywhere in the file.

**Mutation testing — three rounds.** `cr-hybrid-searcher.toml` targets the file with the
absolute venv Python (bare `python` resolves to system Python via the Windows App Paths
registry, the same trap `MUTATION-TESTING.md` documents for every other target config).

- **Round 1** — first-ever run against the de-mocked file: **50.31% survived (326/648)**.
  `cr-report.exe --surviving-only --show-diff` traced the largest clusters to two code paths
  that were reachable through real fakes for the first time but still never actually
  exercised: `_apply_ego_graph_expansion`'s neighbor cap (`hybrid_searcher.py:856`,
  `min(max_neighbors_per_hop * k_hops, original_k * 3)`) and `_apply_parent_expansion`'s
  `max_results_to_expand` slice guard and combine order — both had zero tests. Added
  `TestEgoGraphExpansion` and `TestParentExpansion` (2 tests each) plus
  `TestRemoveFilesCacheEviction` (2 tests, a third gap on the cache-eviction guard found in
  the same pass). One of the six, `test_caps_neighbors_to_min_of_hop_budget_and_k_multiple`,
  was initially weak: its constants (`max_neighbors_per_hop=3, k_hops=2, original_k=1`) made
  `min(3*2, 1*3)` and `min(3+2, 1*3)` both evaluate to 3, so a `*`→`+` mutant on the cap
  arithmetic was invisible to it. Fixed by choosing constants where the two terms diverge
  (`max_neighbors_per_hop=4, k_hops=3, original_k=10` — `min(12,30)=12` vs the mutant's
  `min(7,30)=7`), re-verified via manual mutation (backup file, hand-edit the mutant, confirm
  the test fails, restore) that all six tests now genuinely catch their target mutants:
  **37.19% survived (241/648)**.
- **Round 2** — re-triaged the remaining 241 survivors and found four more genuinely-untested
  code paths, distinct from the round-1 findings: `get_stats()`
  (`hybrid_searcher.py:501-515`) and `get_index_size()` (`:517-521`) were entirely untested
  (the existing `test_stats_collection` only covers the separate `.stats` property, a
  different code path); `index_documents()`'s length-mismatch guard (`:572`, raises
  `ValueError` when `documents`/`doc_ids`/`embeddings` disagree) was entirely untested;
  `execute()`'s semantic-mode empty-index guard (`:666`, `elif search_mode ==
  SearchMode.SEMANTIC:`) was entirely untested — no existing test called `search()` with
  `search_mode="semantic"`; and `_apply_parent_expansion`'s `include_parent_content=False`
  content-stripping branch (`:929-933`) couldn't be reached through a real index round trip
  because `FakeDenseIndex.add_embeddings` already strips `"content"` from metadata at
  indexing time, so `get_chunk_by_id` was mocked directly instead — a legitimate boundary
  mock, since the fake structurally cannot produce the needed input. Added `TestIndexStats`,
  `TestIndexDocumentsLengthValidation`, `TestSemanticModeEmptyIndexGuard`, and
  `TestParentExpansionContentStripping` (8 tests). One test,
  `test_semantic_search_on_empty_dense_index_returns_empty`, initially passed under its
  target `==`→`!=` mutant: with an all-empty searcher, the correct semantic-only guard and
  the mutant's fallthrough to the hybrid branch's combined-readiness check both return `[]`,
  so the two paths were indistinguishable. Root-caused to the one scenario that does
  distinguish them — BM25 empty, dense populated, bypassing `index_documents()` (which always
  populates both together) by adding directly via `EmbeddingResult`/`dense_index.add_embeddings`
  — and added `test_semantic_search_ignores_empty_bm25_when_dense_is_populated`, re-verified
  it catches the mutant. Full campaign re-run: **31.33% survived (203/648)**.
- **Round 3** — while writing this section, one more gap surfaced by inspection of the round-2
  survivor diff: `test_get_stats_with_populated_indices` and
  `test_get_index_size_reflects_populated_dense_index` both used equal bm25/dense counts, so
  `get_stats()`'s `"synced": bm25_count == dense_count` (`:511`) and `get_index_size()`'s
  empty-index ternary else-branch (`:520`) were only exercised in a way where `==`/`<=`/`>=`
  all agree, and the empty-searcher case (where the ternary's else-value actually matters) was
  never called for `get_index_size()` at all. Added
  `test_get_index_size_on_empty_index`, `test_get_stats_synced_false_when_dense_exceeds_bm25`,
  and `test_get_stats_synced_false_when_bm25_exceeds_dense`, verified via targeted manual
  mutation (all four individual mutants — `511: ==→<=`, `511: ==→>=`, `520: if→if not`,
  `520: else 0→else 1` — caught, file restored clean each time). **Not** re-measured with a
  fourth full 648-job campaign — each full run costs on the order of an hour of wall-clock,
  and the marginal survivor count at this point is a long tail of ones and twos; the manual
  spot-check gives the same catch/no-catch answer for these specific mutants at a fraction of
  the cost. The recorded score above (31.33%) predates this round's three tests and is
  expected to drop somewhat further on a hypothetical fourth run.

**Deliberately not remediated — documented, not chased:**

- **Logging/observability-only branches** — the `__init__` index-mismatch warning guard
  (`:190-194`, `abs(total_bm25 - dense_count) > 10`), `_load_dense_index`'s
  fresh-vs-existing log branch (`:354`), the BM25 zero-indexed error-log guard (`:598`), an
  OTel span attribute (`ATTR_RESULT_COUNT`), and the legacy `add_embeddings()` sync path's
  content-stripping dict comprehension (`:1154` — textually identical to the round-2-fixed
  `:932` line but a different call site, feeding only a metadata dict that downstream tests
  don't assert on directly). None of these change a return value or observable state a test
  can assert on without instrumenting the logger — consistent with this campaign's
  established policy of not chasing logging-only mutants (Phase 14.1's `caplog` assertions
  are the one place that policy is reversed, because there the log call *is* the entire
  observable behavior of an otherwise-empty `except` arm).
- **Pure timing** — `dense_time`/`bm25_time = time.time() - start_time` (`:586`, `:621`) feed
  only log messages; inherently unproductive to test via mocked clocks for a value nothing
  branches on.
- **Deep-integration dispatch, deferred as disproportionate** — `execute()`'s
  ego-graph-triggered rerank guard (`:741`, `elif (effective_config.ego_graph.enabled and
  self.reranking_engine and len(results) > k):`) requires full `execute()`-level integration
  (reranking engine mocked, ego-graph enabled, single-pass disabled, results exceeding `k`)
  disproportionate to the remaining value at this point in the campaign. The one item here
  with a plausible future test if this file is revisited.
- **Equivalent-mutant debt** — `get_index_size()`'s empty-branch `else -1` mutant
  (`:520`) is behaviorally equivalent for every valid input: `bm25_count` is never negative,
  so `max(bm25_count, -1) == max(bm25_count, 0) == bm25_count` always. `get_stats()`'s
  `"synced": bm25_count is dense_count` mutant (`:511`) is equivalent whenever both counts
  fall inside CPython's small-int cache (`-5..256`), which covers every value any realistic
  or test-constructed index size will ever take — no test can distinguish `is` from `==`
  without deliberately constructing counts large enough to defeat interning, which would
  assert a CPython implementation detail, not a behavior.

**Gate:** all 59 tests green, zero internal `CodeIndexManager`/`BM25Index` patches remain
(`grep -c 'patch("search.hybrid_searcher' tests/unit/search/test_hybrid_search.py` finds only
the module docstring's historical description and one legitimate OTel-tracing boundary patch
— neither is the pattern being gated on). Full `tests/unit/`/`tests/fast_integration/` suite
re-confirmed green after every round (final: 4,151 passed, 2 skipped, 85.54% coverage,
`fail_under` unchanged at 84). Mutation score **not** met against the plan's 15% fail-over
threshold — recorded at 31.33% (203/648), with every surviving cluster traced to source and
categorized above (logging/observability, timing, one deferred deep-integration branch, two
CPython-equivalent-mutant edge cases). No further remediation is planned within this phase's
scope.

Commits:

```bash
./scripts/git/commit_enhanced.sh "test: de-mock test_hybrid_search.py (Phase 14.3)"
./scripts/git/commit_enhanced.sh "test: close hybrid_searcher mutation-testing gaps (Phase 14.3)"
./scripts/git/commit_enhanced.sh "docs: record Phase 14.3 in TESTING_GUIDE"
```

### Test Suite Audit & Hardening Campaign (Phase 15 — 2026-10-01)

Comprehensive structural quality audit and remediation campaign executed under the `/harden-test-suite` skill protocol.

#### Audit Baseline Findings (Phase 15.1)

- **Fast Suite Health**: 5,210 passed, 2 skipped, 5 subtests passed, 30 snapshots passed (0 failures) in 102.07s (`-n auto --dist loadfile`).
- **Branch Coverage**: Measured at **87.10%** across 20,766 statements and 7,252 branches (prior floor `fail_under = 84`).
- **High-CRAP Inventory**: 49 functions exceeded CRAP ceiling 30; top offenders identified: `CodeIndexManager.get_similar_chunks_batched` (CRAP 380, CC 19, 0% cov) and `BM25Index.remove_files` (CRAP 240, CC 15, 0% cov).
- **Test Smells Baseline**: Initial scan of 4,994 test functions uncovered 398 smells across 11 smell categories (33 `no-assert`, 27 `sleep`, 112 `overprotective`, 77 `persistent-temp`, 66 `abs-path`, 27 `parametrize-no-ids`, 16 `multi-mock-assert`, 3 `bitwise-assert`, 1 `platform-check`).

#### Mechanical Smell Remediation (Phase 15.2)

- Added `scripts/scan_test_smells.py` and locked baseline at `.smell-baseline.json` via `[tool.scan_test_smells]` in `pyproject.toml`.
- Enhanced AST assertion helper detector to recognize internal assertion helpers with leading underscores (`_assert_...`, `_check_...`), eliminating false positives in `test_graph_integration.py` and `test_faiss_vector_index.py`.
- Pruned empty placeholder test (`TestGraphSizeReduction` in `tests/unit/test_relation_filter.py`).
- Remedied all 24 true `no-assert` (shallow promises) tests across unit suites with behavioral and state assertions:
  - `test_chunk_cache.py`: logged warning and file-existence verification.
  - `test_model_loader.py`: GPU memory log verification.
  - `test_embedder_concurrency.py`: `_model` and `_model_loader` null assertions after double cleanup.
  - `test_arm_overrides.py`: `validate_overrides` return assertion.
  - `test_extractor_registry.py`: GLSL relationship string enum roundtrip assertions.
  - `test_filter_semantics_backfill.py`: corrupt JSON content preservation assertion.
  - `test_index_handlers.py`: file sample size limit checks, purge results, and `gc.collect()` call on torch absence.
  - `test_metrics.py`: `[METRICS SUMMARY]` caplog output verification.
  - `test_bm25_index.py`: special document content indexing and search assertions.
  - `test_faiss_vector_index.py`: uninitialized save warning and path non-existence assertions.
  - `test_graph_integration.py`: `graph.storage is None` and `node_count == 0` assertions for storage-less methods.
  - `test_graph_view.py`: converted suppressed `PPRConvergenceError` to explicit `pytest.raises` assertion.
  - `test_index_write_lock.py`: `is_index_write_locked` release assertions.
  - `test_indexer_close.py`: storage directory preservation and `probe_metadata_deletable` assertions.
  - `test_mmap_vectors.py`: loaded state verification and Windows share-delete / destructor unlinking assertion.
  - `test_reranking_engine.py`: neural reranker state assertion after shutdown.
  - `test_storage_layout.py`: string type return assertion for model dir parser.
  - `test_console.py`: line spinner cp1252 byte-encoding assertions.
  - `test_observability.py`: noop span return value assertion and tracing overhead headroom.
- **Result**: `no-assert` smells reduced from 33 to **0**. Total test smells dropped from 398 to **365** (and further reduced to **316** in commit `fdf9c1c3`).

#### High-CRAP & Complexity Remediation (Phase 15.3)

- Hardened `BM25Index` (Phase 15.1 top CRAP offender):
  - Created dedicated `TestBM25FileRemovalAndConsistency` test class in `tests/unit/search/test_bm25_index.py`.
  - Added unit test suite covering `BM25Index.remove_files` (multi-file deletion, BM25 model rebuild, metadata pruning, empty and non-matching target handling, and Okapi IDF behavior).
  - Added unit test suite covering `BM25Index.validate_index_consistency` (aligned valid index, doc_id/document length mismatch detection, missing BM25 model detection, and missing metadata detection).
- Audited standing McCabe complexity debt (C901 > 15):
  - Verified and registered 6 unexempted files in `pyproject.toml` `per-file-ignores` debt list with documented function names and CC scores: `chunking/multi_language_chunker.py` (16), `chunking/td_network_chunker.py` (26, 24, 20), `evaluation/tracer/build.py` (16), `mcp_server/tools/search_handlers.py` (18), `mcp_server/tools/status_handlers.py` (18, 20), `search/intent_classifier.py` (18).
  - Clean `ruff check --select C901 .` verified across entire repository.

#### Coverage Ratchet & Baseline Lock (Phase 15.4)

- **Coverage Ratchet**: `fail_under` ratcheted from **84** to **86** in `pyproject.toml` `[tool.coverage.report]`. Verified clean run across 5,214 passing tests (0 failures, 30 snapshots passed) in 96.14s with branch coverage reaching **87.39%** across 20,766 statements and 7,252 branches.
- **Smell Baseline**: `.smell-baseline.json` locked at 316 total smells (0 `no-assert`, 0 `commented-test`, 0 `suboptimal-assert`).

### Test Suite Audit & Hardening Campaign (Phase 16 — 2026-10-09)

Comprehensive structural quality audit and remediation campaign executed under the `/harden-test-suite` skill protocol.

#### Audit Baseline Findings (Phase 16.1)

- **Fast Suite Health**: 5,304 passed, 2 skipped, 5 subtests passed, 30 snapshots passed (0 failures) in 243.21s (`-n auto --dist loadfile -m "not slow" -p no:faulthandler`).
- **Branch Coverage**: Measured at **88.06%** across 20,894 statements and 7,300 branches (prior floor `fail_under = 86`).
- **High-CRAP Inventory**: 49 functions exceeded CRAP ceiling 30; top offender identified: `check_filter_semantics_migration` (CRAP 179.0, CC 15, 10% cov) and `_patterns_touching_dependency_tree` in `mcp_server/storage_manager.py`.
- **Test Smells Baseline**: 373 total smells detected (+8 newly introduced since Phase 15.4: +4 `multi-mock-assert`, +4 `parametrize-no-ids`).

#### Mechanical Smell & Platform Fixes (Phase 16.2)

- Fixed Windows `PermissionError` [WinError 5] in `search/filters.py::find_project_at_different_drive` by wrapping `candidate_path.exists()` in `try ... except OSError: continue` (preventing unhandled access denial when probing non-existent/inaccessible drives like `G:\`).
- Remediated 4 `multi-mock-assert` smells in `tests/unit/search/test_hybrid_search.py` (lines 505–538) by asserting `call_count == 0/1` on the `embedder` stub rather than mock assertion methods alongside `spy.assert_called_once_with`.
- Added explicit IDs to 4 `@pytest.mark.parametrize` call sites:
  - `tests/unit/search/test_indexer_filtered_widening.py:119` (`ids=["k=1", "k=7"]`)
  - `tests/unit/mcp_server/test_tool_specs.py:263` (`ids=["chunking", "reranking", "search_mode", "performance"]`)
  - `tests/unit/search/test_faiss_vector_index.py:1208` (`test_nlist_rule` ids) & `:1230` (`test_nprobe_rule` ids).
- **Result**: `multi-mock-assert` reduced from 20 to 16; `parametrize-no-ids` reduced from 27 to 23 (with updated `scan_test_smells.py` detector); total smells dropped from 316 down to **309** in `.smell-baseline.json` (0 `no-assert`, 0 `suboptimal-assert`).

#### High-CRAP Offender Hardening & Flake Immunity (Phase 16.3)

- Added dedicated test suite `TestCheckFilterSemanticsMigration` (12 test cases) to `tests/unit/mcp_server/test_filter_semantics_backfill.py`. Covered all execution paths of `check_filter_semantics_migration` and `_patterns_touching_dependency_tree` (missing project paths, missing storage layouts, non-existent storage dirs, unmigrated schemas with and without dependency tree patterns, legacy v1 schemas, already migrated v2 schemas, corrupt JSON configs, unreadable project roots, and full backfill dry-runs).
- Reduced missing statements in `check_filter_semantics_migration` from 116 to 0 (coverage jumped from 10% to 100%, CRAP score plummeting from 179.0 down to ~15.0).
- Parallel CPU contention & timing flake hardening:
  - `tests/unit/utils/test_observability.py`: relaxed `max_ms` under active coverage tracing (`sys.gettrace()`) from 1500ms to 2500ms to eliminate parallel CPU saturation flakes.
  - `tests/unit/mcp_server/test_mcp_server.py`: bumped subprocess timeout from 60s to 120s for `test_mcp_server_can_import_as_first_module`.
  - `tests/unit/mcp_server/test_logging_setup.py`: bumped subprocess timeouts from 60s to 120s for `test_importing_index_handlers_alone_does_not_configure_logging` and `test_run_index_directory_configures_logging_before_first_log`.

#### Coverage Ratchet & Baseline Lock (Phase 16.4)

- **Coverage Ratchet**: `fail_under` ratcheted from **86** to **87** in `pyproject.toml` `[tool.coverage.report]`. Verified clean run across 5,316+ passing tests (0 failures, 30 snapshots passed) with branch coverage solidly above the ratchet floor (**88.06%** across 20,894 statements).
- **Smell Baseline**: Verified cleanly against `.smell-baseline.json` at 309 total smells (`multi-mock-assert: 16`, `parametrize-no-ids: 23`, 0 `no-assert`, 0 `suboptimal-assert`).
- **Post-merge baseline**: after merging Phase 16 with the Phase 17 `bitwise-assert` detector fix and the BM25 `case_gated` parametrize ids, `.smell-baseline.json` is locked at 308 total smells (`multi-mock-assert: 17`, `parametrize-no-ids: 23`, `bitwise-assert: 1`).

### CI/CD Pipeline & Test Suite Hardening (Phase 17 — 2026-10-14)

Verified the repository's CI/CD pipeline and test suite against `setup-ci-cd-pipeline` (v1.6.0) and `harden-test-suite` (v1.4.1):

| Dimension | Before | After |
| --- | --- | --- |
| Test-smell ratchet (`scripts/scan_test_smells.py`) | 322 smells (regressed +6 over 316 baseline across 5 categories) | **314 smells** (**308** once merged with the Phase 16 audit; `.smell-baseline.json` ratcheted down from 316 → 314; `bitwise-assert` detector enhanced to recognize local `set`-assigned variables) |
| Local CGW hook parity (`check_lint.sh` / `commit_enhanced.sh`) | `scan_test_smells.py`, `check_skipped_tests.py`, and `--snapshot-update` guard ran only on GitHub Actions | Enforced locally in `scripts/git/check_lint.sh` (blocking on push) and `scripts/git/commit_enhanced.sh` (advisory on commit) |
| Pytest strictness (`[tool.pytest.ini_options]`) | `--strict-markers` in `addopts` only | Added `strict_markers = true`, `strict_config = true`, `xfail_strict = true` |
| Installed-wheel smoke gate (`branch-protection.yml`) | `pytest tests/ -m smoke -q \|\| true` (swallowed failures and exit code 5) | Tagged `TestIsChunkId` with `@pytest.mark.smoke` and removed `\|\| true` so smoke failures fail fast |
| Workflow security & anatomy | Read-only checkouts omitted `persist-credentials: false`; `nightly.yml`/`weekly.yml` used `windows-latest` without `concurrency:` or `shell: bash`; `mutation-testing.yml` omitted `cr-filter-pragma` | `persist-credentials: false` on all read-only checkouts; `merge_group:` trigger and `--output-format=github` on `pyrefly`; `windows-2025`, `concurrency:`, and `shell: bash` in `nightly.yml`/`weekly.yml`; `cr-filter-pragma` in `mutation-testing.yml`; `dependabot.yml` torch ignore updated to `>=2.12.0` |

### Test Suite Audit, Property Tests & Mutation Sweep (Phase 18 — 2026-11-18)

Ran against the `harden-test-suite` skill v1.12.0 (scripts synced into `scripts/` in this phase).
Measured on Linux, Python 3.11.15, CPU-only torch 2.11.0, 4 cores, the locked dependency set.
Windows-only tests skip here, so the coverage figure is not directly comparable to the Windows
baselines above.

#### Audit baseline (Phase 18.1)

| Metric | Value |
| --- | --- |
| Total tests (CI-shaped run: `tests/` minus `slow_integration`, `-m "not slow and not quarantine"`) | 5,620 passed, 26 skipped, 0 failed |
| Fast loop (`tests/unit`, `-n 3`) | ~57 s wall per run |
| CI-shaped run with coverage (`-n 3 --dist loadfile`) | 104 s wall |
| Branch coverage (clean run) | **87.94%** (21,440 statements, 7,464 branches) |
| Current `fail_under` | 87 (unchanged; 87.94% does not clear 88) |
| Functions over CRAP 30 (`crap4py`, 8 gated packages) | 40 (was 39 at Phase 14.2). Worst: `CodeEmbedder.embed_chunks` 240.2, `LSPResolver._session` 215.5, `MultiLanguageChunker.chunk_directory` 156.0 at **0%** coverage, `GraphQueryEngine.find_all_callers` / `find_all_callees` 90.0 at 0% |
| `ruff --select C901` over 15 | 2 without a per-file ignore: `chunking/languages/c.py` `extract_metadata` (16), `search/neural_reranker.py` `_load_or_fetch` (16) |
| Order independence (10 × `tests/unit` under `pytest-randomly`, seeds in the run log) | 10 / 10 green; `rank_failures.py`: no failing test |
| Past-fix recall (`replay_fixes.py --last 10`) | **6 / 7 = 86%** (3 skipped: no test change or no `.py` change). MISSED: `52614e1` (skipped-rerank race), fixed in 18.4. Two CAUGHT verdicts (`26b09be`, `4c5d187`) went red with a pytest *error*, not an assertion failure, so they are weaker evidence |
| Test-smell scan total (`scan_test_smells.py`) | 307 (308 before the set-intersection false positive was fixed); `real-clock` report-only: 12 |
| Mutation score | see 18.3 |

Structure (AUDIT Step 1): config is in `[tool.pytest.ini_options]` with `--import-mode=importlib`,
`pythonpath`, strict markers/config and `xfail_strict`. Gaps: no `-ra` in `addopts` (skips and
xfails are not summarised by default); the quarantine hook in `tests/conftest.py` checks `reason`,
`issue` and `expires` but not the skill's one-re-date rule (`redated=`); the global `timeout = 300`
is above the skill's 120 s default (deliberate per Phase 13.2.a). No code pollution
(`TESTING` / `is_test` flags) in production packages. `tests/slow_integration/test_system.py:317`
calls test functions from a `main()` script entry point, not from another test (Nit).

#### Script sync and Hypothesis tooling (Phase 18.2)

- `scripts/scan_test_smells.py` synced with the skill (adds the report-only `real-clock`
  detector). The upstream `bitwise-assert` detector counted `a & b` on set-valued names; the set
  tracking now covers module scope, annotated assignments and names built from other sets
  (`tests/unit/tools/test_scan_test_smells.py`). `.smell-baseline.json`: 308 → 307.
- Added `scripts/rank_failures.py`, `scripts/replay_fixes.py`, `scripts/crap_dry_gate.py`.
  Point `rank_failures.py` at a directory holding only the JUnit files: it also parses `*.log` and
  `*.txt`, and mixing them double-counts runs.
- `hypothesis>=6.116.0` in the `test` extra; `tests/conftest.py` registers `ci` (derandomized, no
  deadline, no database), `dev` (50 examples) and `nightly` (2,000 examples, database in
  `.hypothesis/examples`). The default follows the `CI` env var.

Phase 4.1 property tests (30 tests, `ci` profile and seeds 1/2/3 green):

| File | Core | Properties |
| --- | --- | --- |
| `tests/unit/evaluation/test_metrics_properties.py` | `evaluation/metrics.py` | range merge/intersect/count and line recall/precision/IoU against a set-of-lines model; recall@k, precision@k, MRR against their definitions; recall@k monotone in k; NDCG in [0, 1] and 1 for an ideal ranking |
| `tests/unit/search/test_reranker_properties.py` | `RRFReranker.rerank` | uniqueness and length, order by `rrf_score`, `appears_in_lists`, prefix-of-a-longer-cut, input-list-order independence, dominance, reserved slots keep the plain-RRF head |
| `tests/unit/search/test_chunk_id_properties.py` | `search/chunk_id.py` | parse/str round trip, `normalize`/`dedup_key` idempotent, line-range and Windows-separator invariance, `split_block` → `method` key |

Not given a property: `call_edge_resolver` (orchestration over resolvers and process pools) and
`centrality_ranker` (config-weighted boosts; 0.59% mutant survival, nothing a property adds).

#### Mutation sweep (Phase 18.3)

Ran every `cr-*.toml` on Linux (each target in its own worktree, test command made
`-x -p no:randomly`). Survivors were then replayed against **every** test file that imports the
module (`scratchpad` helper, not committed) before writing tests, which separates config scope
from missing tests.

| Target | Mutants (non-pragma) | Survived (config test-command) | Still alive after broad replay | Killed by new tests | Left alive |
| --- | --- | --- | --- | --- | --- |
| `chunking/relationships/call_edge_resolver.py` | 107 | 44 (35%) | 44 | 1 (L477 process-pool loop) | 43: 33 type-annotation, 4 logging-only counters/tie-break, 6 executor-shutdown flags |
| `search/reranking_engine.py` | 159 | 99 (38%) | 15 | 10 | 5: 4 equivalent (L255 window guard ×3, L293 `@staticmethod` on a class-called method) and L186 `!=` → `is not` (differs only for equal names in distinct string objects) |
| `search/reranker.py` | 484 | 83 (17%) | 43 (the replay already ran the 15 `analyze_fusion_quality` kills from 18.3's first test) | 16 | 27: equivalent reserve-path variants (reserve 0, fallback guard entered more often, earlier scan start, `break` → `continue` after the loop is full), L472 ×2 equivalent, L206 `+` → `**` (real, narrow) |
| `search/centrality_ranker.py` | 382 | 3 (0.8%) | 3 | 1 (L369) | L129 equivalent; L119 cache-key suffix inverted (real, narrow) |
| `evaluation/metrics.py` | 944 | 210 (22%) | 71 | 35 (`test_metrics_mutation_pins.py`) | 36: 20 type-annotation (L355), L237 ×3 (zero grades add no gain), L304 ×2 (rank offset shifts both ranks), L311 `break` → `continue` after both ranks are found, `split(":", 1)[0]` maxsplit variants (L94, L958); narrow, not pinned: length checks that differ only for 4-part drive-letter ids (L859 `!= 3`, L1042, L1094 ×3) and L933 for a tag with two colons |
| `search/hybrid_searcher.py` | — | not run: ~12 h at this machine's pace (33 / 692 in 35 min); it is not in CI's `all` set either | | | |

Findings beyond the counts:

- **Config scope was the largest cause.** `cr-reranking_engine.toml` ran only
  `test_reranking_engine.py`; widening it to the interleave and window-policy tests killed 84 of
  99 survivors with no new test. The three test commands that missed covering tests (and now also
  run the property files with `--hypothesis-profile=ci`) were widened in a separate commit.
- **Pragma drift.** In `RRFReranker.analyze_fusion_quality` the `# pragma: no mutate` comments
  sit on closing-paren lines left by `ruff format`, not on the lines the mutants change, so 13
  arithmetic mutants ran and survived. A formatter pass can silently move a pragma off its line;
  re-check pragmas after reformatting.
- `call_edge_resolver`'s 35% survival rate would fail `mutation-testing.yml`'s
  `cr-rate --fail-over 25.0` gate on the next scheduled run; 33 of its 44 survivors are
  annotation mutants on `list[str] | None` (lines 171, 306, 354) that only `# pragma: no mutate`
  on those lines (or an operator filter) removes.
- One OOM kill per long run came from mutants that make a loop grow without bound (10–12 GB
  RSS); cosmic-ray counts those as killed, which is correct, but run fewer targets in parallel on
  a 16 GB machine.

#### Fix-commit review and the missed fix (Phase 18.4)

- `52614e1` (detect a skipped rerank by list identity) had no test guarding the race it fixed:
  `test_a_concurrent_failed_rerank_does_not_hide_this_ones_success` stages it deterministically and
  fails with the fix reverted. `replay_fixes.py` still reports the commit MISSED by design (it
  only runs the fix commit's own tests).
- Checklist review of `6fd1be8`, `3dcecef`, `4c5d187`, `26b09be` (hand-mutation of each fix, plus a
  same-bug-class search): three Important findings, all untouched here because they need
  production changes:
  1. The vanished-config fix is per-instance, and `invalidate_config_caches()`
     (`mcp_server/state.py:387`) discards the instance on every project switch, so a drive drop
     after a switch still reverts to the default model (reproduced).
  2. `save_config` does not refresh the cached file layer, so a vanish after a save restores the
     pre-save settings (reproduced).
  3. Dropping the Merkle snapshot after a partial clear (`_drop_snapshot_if_index_changed`, the
     `index_changed` attribute, three call sites) has no test: making it a no-op passes the suite.
  Same class elsewhere (Pre-existing): `mcp_server/tools/index_handlers.py:564-570` and
  `:310-348` still report any `PermissionError` / `OSError` as "locked" and surface raw WinError
  text.

### Phase 18 follow-up: production fixes and a working mutation gate (Phase 19 — 2026-11-18)

Scope: items 1-5, 7-8 and 16-17 of `docs/plans/TEST_HARDENING_PHASE18_FOLLOWUP_20261118.md`.
Measured on Windows 11, Python 3.11, the project `.venv`. Each fix was written test first and
shown failing; each new test passes under `pytest-randomly` seeds 1, 2 and 3 and fails under a
hand-mutation of the line it covers.

#### Before / after

| Metric | Phase 18 (Linux) | Phase 19 (Windows) |
| --- | --- | --- |
| `tests/unit` | 5,524 passed, 25 skipped | 5,586 passed, 2 skipped (Windows; `-ra` names both skips) |
| `call_edge_resolver` mutation survival (`cr-rate`) | 35% (44 / 107, on Linux with an overridden test command) | **6.30%** (8 / 127 jobs, 53 skipped by pragma; 8 / 74 = 10.8% of tested mutants) |
| Mutants a CI run on Windows actually tested | **0**: every job INCOMPETENT (see D below) | all non-skipped jobs |
| Past-fix recall on this phase's fixes (`replay_fixes.py`) | — | 4 / 4 CAUGHT |
| Smell total / `real-clock` | 307 / 12 | 307 / 12 |
| `fail_under` | 87 | 87 |

#### A. Config cache (`search/config.py`) — `24d751f9`, `f4610afb`, `f42018aa`

- The last good config-file layer moved from the `SearchConfigManager` instance to a module-level
  dict keyed by the resolved config path, so it survives the `_config_manager = None` reset of
  every `switch_project` / `index_directory`. Keyed by path, a manager for another file never
  receives this file's settings (`test_kept_settings_are_per_config_file` kills a single-slot
  mutant).
- `save_config` stores the written dict as the kept layer.
- `load_config` reads `search_config.json.example` only when the file has no kept layer, and a
  `FileNotFoundError` between `exists()` and `stat()` counts as a missing file. The kept layer is
  stored only when the real file was read: keeping the template would log a false "unreadable"
  warning on a template-only install (`test_template_only_install_reloads_without_warning`).
- `replay_fixes.py`: `24d751f` went red through 11 setup *errors* (`setup_method` clears
  `_last_file_layers`, which the reverted source lacks), not an assertion failure, as Phase 18
  noted for two older fixes. The assertion itself was shown failing before the fix
  (`'BAAI/bge-m3' == 'codefuse-ai/F2LLM-v2-0.6B'`).
- Still open: an unreadable per-project `search_overrides.json` is dropped without a warning.

#### B. Snapshot drop after a partial clear — `33840f78`

Every existing lock test built `IndexFilesInUseError` with the default `index_changed=False`, so no
test reached the drop branch. Six tests now drive the incremental-run, recovery and full-index call
sites with `files_in_use_error(..., index_changed=True)` and the unchanged-index controls. All five
hand mutations (no-op drop, `index_changed` not stored, each of the three call sites removed) fail
a test.

#### C. Lock errors on delete and clear (`mcp_server/tools/index_handlers.py`) — `aa30809d`

`_delete_failure_reason` names each failure: "locked by another process" only for WinError 32/33
(`is_lock_violation`), "access denied" for any other `PermissionError`, otherwise the OS text
without the `[WinError n]` prefix. `_purge_index_dir` returns `failed` as `{name: reason}`;
`clear_index` says "locked" only when every leftover is a lock. Delete-project still queues every
failure for retry, because a delete-pending directory can surface as WinError 5 (unverified, see
the follow-up doc §2.3 item 11). `files_in_use_guard` does not fit here: it raises, and both paths
continue past a failure. Four hand mutations, all killed.

#### D. Mutation gate — `49df530c`, `fa933de7`

- **Every `cr-*.toml` test command failed to start on Windows.** cosmic-ray passes
  `shlex.split(test-command)` to `Popen`, and `CreateProcess` cannot start the relative path
  `.venv/Scripts/python.exe` written with forward slashes (WinError 2). Every job ended
  INCOMPETENT, and `cr-rate` counts INCOMPETENT as killed: a local run reported **0.00%** survival
  with nothing tested, and the scheduled `windows-2025` run would have passed the same way. The
  commands now use a TOML literal string, `'".venv\Scripts\python.exe" -m pytest ...'`: `shlex`
  keeps backslashes inside double quotes. A bare `python` is not a fix, because the venv's
  `python.exe` is a redirector and `CreateProcess` searches the base interpreter's directory
  before `PATH`. **Check the outcome counts, not only `cr-rate`, after every run**: an INCOMPETENT
  job is never a kill.
- **How pragmas drift, and where they belong.** `cr-filter-pragma` matches the *last* line of the
  mutated node, so a pragma on a closing `)` is correct when a multi-line expression ends there.
  The drift came from long trailing reasons: ruff counts the comment toward the 88-column limit
  and wraps the code. New pragmas are bare, with the reason on the line above. Four pragmas on
  closing-bracket lines (`reranker.py` ×3, `centrality_ranker.py` ×1) had no mutation ending on
  their line and were removed (score-neutral); the three on `):` lines guard one `AddNot` each
  and stay.
- Annotation mutants marked equivalent: `call_edge_resolver.py` `list[str] | None` ×3 (33 mutants,
  PEP 563 postponed) and `metrics.py` L355 local-variable annotation (22 mutants, never evaluated).
- `cr-call_edge.toml` result: 127 jobs, 66 killed, 8 survived, 53 skipped, 0 incompetent. The 8
  survivors are the Phase 18 left-alive set: executor `shutdown(wait=..., cancel_futures=...)`
  flags ×4 (L565, L567), the equal-confidence tie-break at L535 ×2, and the logged file count at
  L459 ×2.

#### E. Pytest hygiene — `d6282f81`

`-ra` is in `addopts`. `_check_quarantine` enforces the one-re-date rule (`redated=<old
expires>`; a re-dated quarantine that expires again fails collection with "delete the test") and
rejects unknown marker arguments; `today` is injectable (`tests/unit/test_conftest_quarantine.py`,
10 tests, four hand mutations killed).

#### Review follow-up (PR #104, agy gemini-4-carbon-medium) — `6de0bc4d`, `dcd1ea25`, `9ba7cad8`

Five findings, all confirmed against the code and fixed test first:

- `load_config` stats each path once through `_file_mtime`; any `OSError` (not only "not found";
  `Path.exists()` lets access-denied, I/O and device errors through) reaches the kept layer.
- The kept-layer key is resolved once in `__init__`, so the cache-hit path is a single `stat()`.
- The delete-project hint adds "see errors" only for a non-`OSError` failure (it compared a set
  size with a list length).
- `test_handle_clear_index_left_locked_files_says_locked` could not fail (the error echoes the
  per-file reasons); it now checks the stated cause, and a mixed-reasons test pins `all` against
  `any`.
- `_check_quarantine` rejects positional marker arguments.

#### Still open

- Re-run the other five targets with the fixed commands (follow-up doc §2.2 item 9) and run
  `search/hybrid_searcher.py` on a bigger machine (item 10). Their Phase 18 numbers came from
  Linux with an overridden command.
- `mutation-testing.yml` has no guard against INCOMPETENT jobs; a future command breakage would
  pass the gate again.
- §2.3 (Windows-only checks: the real-handle lock test, `uv.lock` regeneration, coverage),
  §2.4 (coverage and complexity debt) and §2.5 items 18-21 (real-clock tests, `rank_failures.py`
  input, `replay_fixes.py` error verdicts, more properties).

### Phase 20: live uncovered code, dead code, complexity (2026-12-18)

Scope: items 14, 15 and 18 of `docs/plans/TEST_HARDENING_PHASE18_FOLLOWUP_20261118.md`, run from the
merged PR 112 state of `development`. Measured on Windows 11, Python 3.11, the project `.venv`, with the
CI-shaped command (`--parallel`, `--ignore=tests/slow_integration/`, `-m "not slow"`, `--cov --cov-branch`).
Each new test was written from the documented behaviour, passes under `pytest-randomly` seeds 1, 2 and 3,
and fails under a hand mutation of the line it covers.

#### Before / after

| Metric | Phase 20 start | Phase 20 end |
| --- | --- | --- |
| Tests (CI-shaped, not slow) | 6,186 passed, 2 skipped | 6,243 passed, 2 skipped |
| Full-suite seeds 1, 2, 3 | 3 / 3 clean | not repeated after the phase; each new file was run under seeds 1-3 |
| Branch coverage (23,616 -> 23,583 statements) | 88.82% | 89.56% |
| `fail_under` | 87 | 88 (own commit) |
| Functions with no covered line | 125 (10 at complexity 6 or more) | 116 (3 at complexity 6 or more) |
| Functions over `max-complexity = 15` | 4 | 0 |
| Smell total / `real-clock` | 307 / 16 | 307 / 16 |
| Test functions scanned | 5,742 | 5,790 |

#### A. Dead code deleted: three `GraphQueryEngine` methods

`find_all_callers`, `find_all_callees` and `find_related_functions` had no caller in code, tests or tool
handlers (ADR 0027 had already named `find_related_functions` as dead code). They were 0% covered and two sat
above the CRAP gate. They are deleted, not tested: a test for code nothing calls only moves the number.

#### B. Tests for live uncovered functions

57 new tests. Hand mutations: 48 killed, 3 equivalent (listed), 0 left alive.

| Function | Tests | Mutants killed |
| --- | --- | --- |
| `MultiLanguageChunker.chunk_directory` (complexity 12) | 12 | 5 (+1 equivalent) |
| `SearchOrchestrator._handle_chunk_id_lookup` | 7 | 6 |
| `RelationshipAnalyzer._filter_by_types` | 7 | 4 |
| `pytest_callgraph._check_guards` | 13 | 8 |
| `TraceCollector._on_call` (existing tests, +1 new) | 1 | 7 |
| C `typedef` name lookup | 5 | 3 |
| Jina tokenizer pre-load | 1 | 4 |
| libcst edge recording | 10 | 6 |
| Rust `use` / item recording | 1 | 5 (+2 equivalent) |

- **`TraceCollector._on_call` was never untested.** It runs inside a `sys.setprofile` handler, where
  `coverage.py` cannot trace, so it reports 0% while about 20 collector tests drive it. Five of six hand
  mutations already failed; the sixth (a test-dir function recorded as a callee) survived and is now pinned.
  Treat its 0% as a measurement artifact.
- **Equivalent mutants:** skipping the `& SUPPORTED_EXTENSIONS` intersection in `chunk_directory`
  (`chunk_file` rejects unsupported files itself); a later `use` replacing an earlier one in the Rust index
  (a differing re-import is a conflict and is never read); a `use` declaration without an argument (the
  grammar always has one).
- **Survivors that became tests:** the tokenizer pin check after a failed pre-load, identical cfg-twin
  imports in the Rust index, and the method-depth, unknown-line and unmappable-caller rules of the libcst
  edge recording. Each was invisible to the existing suite.

#### C. The four functions over the complexity limit

`c.extract_metadata`, `NeuralReranker._load_or_fetch`, `LibCSTResolver.resolve` and
`RustModuleIndex._fill` each lose a named branch to an extracted method (`_typedef_name`,
`_preload_tokenizer`, `_record_edges`, `_record_use` / `_record_item`). In every case the test that pins the
moved code was committed first, then the extraction, so the hand mutations ran against the moved lines.
`_load_or_fetch` and `resolve` still exceed the statement limit (PLR0915), as before; no file ends with more
violations than it started with.

#### D. The 16 `real-clock` findings: triaged, none changed

None is a flake risk, so no test was edited.

- Three real-subprocess watchdog tests in `test_lsp_call_graph_subprocess.py` bound a hang at 10 s, or
  budget plus 3 s: wide margins on a real child process, which is the point of those tests.
- Three marker-file polling loops in `test_index_write_lock.py` already wait on an event with a deadline.
- Four absolute micro-benchmarks (`test_symbol_cache.py`, `test_reranker.py`) have at least 30x headroom:
  lookup 0.0008 ms against 0.1 ms, hash 0.31 us against 10 us.
- The lookup-growth ratio in `test_phase_implementations.py` measured 0.95 against a bound of 8 in three runs.
- The rest are a bracketed `before + 30 <= deadline <= now + 30` check, a bound that already allows for
  coverage tracing, a 15 s bound against a 30 s poll, and an always-true `>= 0`.

#### E. Findings outside the plan

- **An intermittent 20-minute hang in CI.** The `development` push run after the PR 112 merge (run
  50213262710, seed 709364200, 2 workers, `--dist loadfile`) went silent at 6% on `gw0` and hit the job's
  20-minute limit; the per-test `timeout = 300` (thread method) never fired. The re-run of the same commit
  passed. Replaying the in-file order for that seed names the stalled test as
  `test_incremental_indexer.py::TestFullIndexOrphanSelfHeal::test_prune_guard_declines_when_faiss_side_also_broken`
  (it builds a real FAISS index). It did not reproduce on Windows in serial (95 passed in 36 s). Open: a hang
  that the thread timeout cannot break points to native code holding the process.
- **`agy-pr-review` exports the PR tree into its output directory.** An `-o` directory inside the repo puts a
  second copy of every module under `logs/`, and the ownership tests that scan the tree then fail
  ("Stray `SearchResult` class definitions"). Use a scratchpad path for `-o`.
- **The smell ratchet failed on `development` itself** (`overprotective` 111 -> 114 since the
  `find_connections` commits) until PR 112 removed three redundant `job is not None` guards.

#### Still open

- The CI hang above: needs a Linux reproduction, or `faulthandler.dump_traceback_later` in the CI job.
- Re-run the other mutation targets and `search/hybrid_searcher.py` (Phase 19 items 9 and 10).
- A job task cancelled before its first loop step leaves its `JobRegistry` job `running` and its
  single-flight slot held (found by the agy review of PR 112, reproduced; pre-existing, low impact).
- `MerkleDAG.get_stats` (complexity 6) and `utils.debug_utils.snoop_decorator` are the only other
  0%-covered functions at complexity 6 or more.
