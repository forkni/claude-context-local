#!/usr/bin/env bash
# run_tests.sh - Run pytest using project virtual environment
# Usage: ./scripts/test/run_tests.sh [--changed] [--parallel] [--no-sync-check] [pytest args...]
# Example: ./scripts/test/run_tests.sh tests/ -v --tb=short
# Example: ./scripts/test/run_tests.sh --parallel tests/unit/ -q
# Example: ./scripts/test/run_tests.sh --changed -q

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
CHANGED=0
for arg in "$@"; do
    if [[ "$arg" == "--parallel" ]]; then
        PARALLEL_ARGS=("-n" "$WORKERS" "--dist" "loadfile")
    elif [[ "$arg" == "--no-sync-check" ]]; then
        SYNC_CHECK=0
    elif [[ "$arg" == "--changed" ]]; then
        CHANGED=1
    else
        ARGS+=("$arg")
    fi
done

cd "$PROJECT_ROOT" || exit 1

# --changed: the test files that belong to what differs from the base branch
# (RUN_TESTS_BASE, default origin/development), uncommitted and new files included.
# For a module: the tests that name it, in an import or in a patch("a.b.c") string.
# For any other file: the tests that name it. For a conftest.py: its whole folder.
# Slow and manual tests run only if they changed. Paths in the arguments run as well.
# A test that reaches a module only through another one is not found: CI runs all.
tests_of_changed_files() {
    local file module parent name pattern
    local tests=('tests/**/test_*.py' ':!tests/slow_integration' ':!tests/manual')
    {
        git -c core.quotePath=false diff --name-only --no-renames "$1"
        git -c core.quotePath=false ls-files --others --exclude-standard
    } |
        while IFS= read -r file; do
            name="${file##*/}"
            if [[ "$file" == tests/* && "$name" == test_*.py ]]; then
                if [[ -f "$file" ]]; then echo "$file"; fi
            elif [[ "$file" == tests/conftest.py ]]; then
                git ls-files -- "${tests[@]}" | cut -d/ -f1,2 | sort -u
            elif [[ "$file" == tests/* && "$name" == conftest.py ]]; then
                if [[ -d "${file%/*}" ]]; then echo "${file%/*}"; fi
            else
                pattern="(^|[^[:alnum:]_])${name//./\\.}([^[:alnum:]_]|$)"
                if [[ "$name" == *.py ]]; then
                    module="${file%.py}"
                    module="${module%/__init__}"
                    module="${module//\//.}"
                fi
                if [[ "$name" == *.py && "$module" != *.* ]]; then
                    # The word alone ("search") is in most tests.
                    pattern="(import|from) ${module}([^[:alnum:]_]|$)"
                elif [[ "$name" == *.py ]]; then
                    parent="${module%.*}"
                    pattern="(^|[^[:alnum:]_.])${module//./\\.}([^[:alnum:]_]|$)"
                    pattern+="|from ${parent//./\\.} import (.*[ ,(])?${module##*.}([^[:alnum:]_]|$)"
                    # from a.b import (    <- the names are on lines of their own
                    git -c core.quotePath=false grep --untracked -lE --all-match -e "from ${parent//./\\.} import \\(" \
                        -e "^[[:space:]]+${module##*.}([^[:alnum:]_]|$)" -- "${tests[@]}"
                fi
                git -c core.quotePath=false grep --untracked -lE "$pattern" -- "${tests[@]}"
            fi
        done | sort -u
}

if [[ "$CHANGED" == "1" ]]; then
    BASE="${RUN_TESTS_BASE:-origin/development}"
    if ! FORK_POINT="$(git merge-base "$BASE" HEAD 2>/dev/null)"; then
        echo "[ERROR] --changed: no common commit with $BASE (set RUN_TESTS_BASE)" >&2
        exit 1
    fi
    HAS_PATH=0
    for arg in "${ARGS[@]}"; do
        if [[ -e "${arg%%::*}" ]]; then HAS_PATH=1; fi
    done
    SELECTED=0
    while IFS= read -r test_file; do
        [[ -n "$test_file" ]] || continue
        ARGS+=("$test_file")
        SELECTED=$((SELECTED + 1))
    done < <(tests_of_changed_files "$FORK_POINT")
    # Without a path, pytest would run every test.
    if [[ "$SELECTED" == "0" && "$HAS_PATH" == "0" ]]; then
        echo "[INFO] --changed: no test names a file that differs from $BASE"
        exit 0
    fi
    echo "[INFO] --changed: $SELECTED test file(s) for the difference from $BASE"
fi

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
        REMEDY="./scripts/batch/sync_dependencies.bat --cpu --locked $SYNC_EXTRAS"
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
