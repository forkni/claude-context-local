#!/usr/bin/env bash
# run_tests.sh - Run pytest using project virtual environment
# Usage: ./scripts/test/run_tests.sh [--parallel] [--no-sync-check] [pytest args...]
# Example: ./scripts/test/run_tests.sh tests/ -v --tb=short
# Example: ./scripts/test/run_tests.sh --parallel tests/unit/ -q

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Detect venv pytest (Windows/Linux/macOS). RUN_TESTS_PYTEST overrides it
# (tests/unit/scripts/test_run_tests_parallel.py uses a fake that echoes its args).
if [[ -n "${RUN_TESTS_PYTEST:-}" ]]; then
    PYTEST="$RUN_TESTS_PYTEST"
elif [[ -f "$PROJECT_ROOT/.venv/Scripts/pytest.exe" ]]; then
    PYTEST="$PROJECT_ROOT/.venv/Scripts/pytest.exe"
elif [[ -f "$PROJECT_ROOT/.venv/bin/pytest" ]]; then
    PYTEST="$PROJECT_ROOT/.venv/bin/pytest"
else
    echo "[ERROR] Virtual environment not found at $PROJECT_ROOT/.venv" >&2
    echo "Run: python -m venv .venv && .venv/Scripts/pip install -e .[dev]" >&2
    exit 1
fi

# --parallel is opt-in local/CI parity, not the default -- it strips itself
# out of "$@" and injects xdist flags matching branch-protection.yml
# (--dist loadfile keeps a module on one worker, required because of
# module-scoped otel fixtures + pytest-randomly). Serial stays the default
# so -x/--pdb/per-test output keep working unchanged.
#
# Workers: 4, not "auto". CI's "-n auto" runs on a 4-vCPU ubuntu runner, so 4
# is the parity value. Locally "auto" meant 28 workers, and each worker that
# collects the full suite imports CUDA torch and commits ~7 GB: 12 workers
# already hit the ~97 GB commit ceiling (RAM + the largest pagefile C: can
# hold), workers died with WinError 1450/1455 and the controller hung
# (2026-12-10). Override with RUN_TESTS_WORKERS (a number or "auto").
WORKERS="${RUN_TESTS_WORKERS:-4}"
PARALLEL_ARGS=()
ARGS=()
SYNC_CHECK=1
for arg in "$@"; do
    if [[ "$arg" == "--parallel" ]]; then
        PARALLEL_ARGS=("-n" "$WORKERS" "--dist" "loadfile")
    elif [[ "$arg" == "--no-sync-check" ]]; then
        SYNC_CHECK=0
    else
        ARGS+=("$arg")
    fi
done

cd "$PROJECT_ROOT" || exit 1

# Fail fast when the venv has drifted from uv.lock: a stale venv silently
# skips optional tiers (e.g. pyan) and lets local results diverge from CI.
# --inexact ignores extraneous packages; extras mirror what the suite imports
# (override via RUN_TESTS_SYNC_EXTRAS). Skip with --no-sync-check.
if [[ "$SYNC_CHECK" == "1" ]] && command -v uv &>/dev/null; then
    SYNC_EXTRAS="${RUN_TESTS_SYNC_EXTRAS---extra test --extra callgraph}"
    TORCH_ARGS=""
    REMEDY="uv sync --locked $SYNC_EXTRAS"
    # A CPU venv (scripts/batch/sync_dependencies.bat --cpu) holds torch X+cpu where
    # uv.lock pins X+cu130. Leave torch out of the check, but only for the locked X.
    for info in .venv/Lib/site-packages/torch-*+cpu.dist-info .venv/lib/python*/site-packages/torch-*+cpu.dist-info; do
        [[ -d "$info" ]] || continue
        REMEDY="scripts\\batch\\sync_dependencies.bat --cpu --locked $SYNC_EXTRAS"
        version="${info##*/torch-}"
        version="${version%%+cpu*}"
        if grep -A1 '^name = "torch"' uv.lock | grep -q "^version = \"${version//./\\.}[+\"]"; then
            TORCH_ARGS="--no-install-package torch"
        fi
    done
    # shellcheck disable=SC2086
    if ! uv sync --locked --check --inexact $TORCH_ARGS $SYNC_EXTRAS >/dev/null 2>&1; then
        echo "[ERROR] venv out of sync with uv.lock -- run: $REMEDY" >&2
        echo "        (stop the MCP server first -- it locks .pyd files -- or pass --no-sync-check to run anyway)" >&2
        exit 1
    fi
fi

echo "[INFO] Using pytest: $PYTEST"
exec "$PYTEST" "${PARALLEL_ARGS[@]}" "${ARGS[@]}"
