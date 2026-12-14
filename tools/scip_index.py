#!/usr/bin/env python3
"""Make a rust-analyzer SCIP index for an indexed Rust project (ADR-0091 follow-up "E").

``rust-analyzer scip`` is too slow and too large to run inside a reindex (hyprzero:
634 s cold, 16.48 GB peak), so it runs on demand from this command (or the
server launcher's Project Management menu). It writes two files into the
project's storage directory::

    <storage>/scip/index.scip     the SCIP index
    <storage>/scip/manifest.json  format, time, rust-analyzer version, and a
                                  sha256 for every .rs file
    <storage>/scip/refs.sqlite    call references decoded from the index
                                  (search/scip_refs.py), read by the graph build

The graph build uses a SCIP reference only when the caller's file and the
definition's file still have the hash recorded here, so a stale index can never
point an edge at moved lines. A file that changed while rust-analyzer ran is left
out of the manifest. Both files are written to a temporary name first and then
renamed, so a failed run keeps the previous index.

Usage::

    python tools/scip_index.py --path D:/code/my_workspace
    python tools/scip_index.py --path D:/code/my_workspace --digest-only
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import psutil

sys.path.insert(0, str(Path(__file__).parent.parent))

from search.scip_refs import (  # noqa: E402 - after the sys.path insert
    INDEX_NAME,
    MANIFEST_NAME,
    REFS_NAME,
    REINDEX_HINT,
    SCIP_DIRNAME,
    hash_rust_files,
    write_refs_table,
)
from utils.progress import _format_duration  # noqa: E402 - after the sys.path insert


MANIFEST_FORMAT = 1
# rust-analyzer's own output, overwritten on each run (kept after a failure).
LOG_NAME = "rust-analyzer.log"
# How often the timer bar checks whether rust-analyzer has exited.
POLL_SECS = 0.5
# Exit code of main() when the table is current and nothing needs doing; the
# launcher's chain counts it as skipped and runs no full index pass.
EXIT_SKIPPED = 3
# rust-analyzer's only timing line: "Generating SCIP finished 642.7861442s".
# The duration is Rust's Debug format for Duration (s, ms, µs or ns).
_RA_FINISHED = re.compile(r"Generating SCIP finished ([0-9.]+)(ns|µs|us|ms|s)\b")
_DURATION_UNIT = {"ns": 1e-9, "µs": 1e-6, "us": 1e-6, "ms": 1e-3, "s": 1.0}

Runner = Callable[[list[str], dict[str, str]], int]


def find_rust_analyzer(explicit: str | None = None) -> str | None:
    """The rust-analyzer executable: ``explicit``, then PATH, then ``~/.cargo/bin``."""
    if explicit:
        return explicit if Path(explicit).is_file() or shutil.which(explicit) else None
    found = shutil.which("rust-analyzer")
    if found:
        return found
    cargo_bin = Path.home() / ".cargo" / "bin"
    return shutil.which("rust-analyzer", path=str(cargo_bin))


def _time_left(elapsed: float, estimate_secs: float | None) -> str:
    """``~N min left`` against the estimate, ``over estimate`` past it, else empty."""
    if estimate_secs is None:
        return ""
    remaining = estimate_secs - elapsed
    if remaining <= 0:
        return "over estimate"
    return f"~{math.ceil(remaining / 60)} min left"


def _tree_rss(root: psutil.Process) -> int:
    """Resident bytes of a psutil process and all its children; 0 once it is gone.

    rust-analyzer starts a proc-macro server and cargo; their memory counts too.
    """
    import psutil

    total = 0
    try:
        procs = [root, *root.children(recursive=True)]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return 0
    for proc in procs:
        try:
            total += proc.memory_info().rss
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return total


def _default_runner(
    cmd: list[str],
    env: dict[str, str],
    log_path: Path | None = None,
    estimate_secs: float | None = None,
    stats: dict[str, int] | None = None,
) -> int:
    """Run ``cmd``; with ``log_path``, its stdout and stderr go to that file.

    With ``stats`` (and ``log_path``), ``stats["peak_rss_bytes"]`` gets the
    largest resident size of rust-analyzer and its child processes, sampled
    each :data:`POLL_SECS`.

    rust-analyzer writes thousands of known-bug lines during ``scip`` (ADR-0092),
    so the console gets a summary (:func:`summarize_rust_analyzer_log`) instead.
    While it runs, a terminal shows a timer bar: rust-analyzer reports no
    progress, so the bar fills against ``estimate_secs`` (the last run's time);
    with no estimate (a first run) the bar shows rich's pulse animation.

    The columns and colors match the chunking and embedding bars
    (``search/parallel_chunker.py``, ``embeddings/embedder.py``): spinner,
    description, bar, percentage, then plain text in parentheses. With an
    estimate the bar stops at 99% while rust-analyzer still runs past it. In
    both modes the bar turns green at 100% when rust-analyzer exits with
    code 0, and stays empty after a failure.
    """
    if log_path is None:
        return subprocess.run(cmd, env=env, check=False).returncode
    from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn

    from utils.console import get_progress_console, get_progress_spinner

    console = get_progress_console()
    columns = [
        get_progress_spinner(console),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
    ]
    if estimate_secs is not None:
        columns.append(TaskProgressColumn())
    columns.append(TextColumn("({task.fields[timing]})"))
    # No estimate: total=None makes rich pulse until rust-analyzer exits.
    total = estimate_secs
    ceiling = total * 0.99 if total is not None else None
    with log_path.open("wb") as log:
        proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
        watched = None
        if stats is not None:
            import psutil

            # No positive sample leaves the key unset: the manifest gets null, not 0.
            try:
                watched = psutil.Process(proc.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                watched = None
        try:
            with Progress(
                *columns,
                console=console,
                transient=False,
                disable=not console.is_terminal,
            ) as progress:
                task = progress.add_task(
                    "rust-analyzer scip...",
                    total=total,
                    timing=_timing(0.0, estimate_secs),
                )
                started = time.perf_counter()
                while proc.poll() is None:
                    if watched is not None and stats is not None:
                        rss = _tree_rss(watched)  # 0 once the process is gone
                        if rss > 0:
                            stats["peak_rss_bytes"] = max(
                                stats.get("peak_rss_bytes", 0), rss
                            )
                    elapsed = time.perf_counter() - started
                    progress.update(
                        task,
                        completed=min(elapsed, ceiling) if ceiling else None,
                        timing=_timing(elapsed, estimate_secs),
                    )
                    # wait(), not sleep(): it returns as soon as rust-analyzer
                    # exits, so the measured time is not rounded up to a poll.
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=POLL_SECS)
                elapsed = time.perf_counter() - started
                if total is None:
                    # End the pulse: a full green bar on success, empty on failure.
                    progress.update(
                        task,
                        total=1.0,
                        completed=1.0 if proc.returncode == 0 else 0.0,
                        timing=_format_duration(elapsed),
                    )
                else:
                    progress.update(
                        task,
                        completed=total if proc.returncode == 0 else None,
                        timing=_format_duration(elapsed),
                    )
        except BaseException:
            proc.kill()
            proc.wait()
            raise
    return proc.returncode


def _timing(elapsed: float, estimate_secs: float | None) -> str:
    """Text for the bar's last column: ``52s, ~12 min left`` or just ``52s``."""
    left = _time_left(elapsed, estimate_secs)
    duration = _format_duration(elapsed)
    return f"{duration}, {left}" if left else duration


def _last_run(out_dir: Path) -> tuple[float, str] | None:
    """``(wall_secs, local date)`` of the previous run, from its manifest; else None."""
    try:
        manifest = json.loads((out_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        wall = float(manifest["wall_secs"])
        created = datetime.fromisoformat(manifest["created"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if wall <= 0:
        return None
    return wall, created.astimezone().strftime("%Y-%m-%d")


def summarize_rust_analyzer_log(log_path: Path) -> dict[str, int]:
    """Count rust-analyzer's two known-bug messages in ``log_path`` (0 if no log).

    ``outside_document``: "definition ... should have been in an SCIP document";
    ``duplicate_symbols``: "Duplicate symbol:" entries. Neither loses a function
    definition from the reference table (ADR-0092).
    """
    counts = {"outside_document": 0, "duplicate_symbols": 0}
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return counts
    for line in text.splitlines():
        if "should have been in an SCIP document" in line:
            counts["outside_document"] += 1
        elif line.lstrip().startswith("Duplicate symbol:"):
            counts["duplicate_symbols"] += 1
    return counts


def reported_secs(log_path: Path) -> float | None:
    """rust-analyzer's own run time from its "Generating SCIP finished" line; else None.

    It covers load, cache priming and indexing, but not the process start, so
    the gap to ``wall_secs`` is start-up and the index write.
    """
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = _RA_FINISHED.findall(text)
    if not found:
        return None
    value, unit = found[-1]
    try:
        return round(float(value) * _DURATION_UNIT[unit], 1)
    except ValueError:
        return None


def _log_tail(log_path: Path, lines: int = 20) -> list[str]:
    """The last ``lines`` lines of ``log_path``; empty if it cannot be read."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


def _version(rust_analyzer: str) -> str:
    try:
        out = subprocess.run(
            [rust_analyzer, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return out.stdout.strip() or "unknown"


def make_scip_index(
    project: Path,
    out_dir: Path,
    rust_analyzer: str,
    *,
    target_dir: Path | None = None,
    runner: Runner | None = None,
    version: str | None = None,
    decode: bool = True,
    estimate_secs: float | None = None,
    num_threads: int | None = None,
    lru_cap: int | None = None,
) -> dict:
    """Run ``rust-analyzer scip`` on ``project`` and write the index and manifest.

    Args:
        project: Cargo workspace root (holds ``Cargo.toml``).
        out_dir: Directory for ``index.scip`` and ``manifest.json``.
        rust_analyzer: rust-analyzer executable.
        target_dir: ``CARGO_TARGET_DIR`` for the build scripts and proc macros
            rust-analyzer compiles; None leaves the environment unchanged.
        runner: Runs the command and returns its exit code (tests inject one).
            None runs it with its output in ``<out_dir>/rust-analyzer.log``.
        version: rust-analyzer version text; None asks the executable.
        decode: Also write the reference table (``refs.sqlite``) from the index.
        estimate_secs: Expected run time for the default runner's timer bar
            (the last run's ``wall_secs``); None shows elapsed time only.
        num_threads: rust-analyzer's ``--num-threads`` (cache-priming workers;
            the rest of the run is single-threaded). None leaves its default,
            the number of physical cores.
        lru_cap: ``RA_LRU_CAP`` for rust-analyzer's query cache (larger keeps
            more parse results, using more RAM). None leaves its default.

    The manifest records both, with ``ra_reported_secs`` (rust-analyzer's own
    time, from its log) and ``peak_rss_bytes``; the default runner fills the
    last two, an injected runner leaves them null.

    The three output files are written under temporary names and renamed only
    after all of them exist: index, then table, then the manifest last, so the
    manifest's hashes never describe files from an older run. On any failure the
    temporary files are removed and the previous output stays.

    Returns:
        The manifest that was written.

    Raises:
        FileNotFoundError: ``project`` has no ``Cargo.toml``.
        RuntimeError: rust-analyzer failed or wrote no index.
        ValueError, IndexError: the index could not be decoded.
    """
    if not (project / "Cargo.toml").is_file():
        raise FileNotFoundError(f"no Cargo.toml in {project}")
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_index = out_dir / f"{INDEX_NAME}.tmp"
    tmp_refs = out_dir / f"{REFS_NAME}.new"
    tmp_manifest = out_dir / f"{MANIFEST_NAME}.tmp"
    temporaries = (tmp_index, tmp_refs, tmp_manifest)
    for tmp in temporaries:
        tmp.unlink(missing_ok=True)

    before = hash_rust_files(project)
    env = dict(os.environ)
    if target_dir is not None:
        env["CARGO_TARGET_DIR"] = str(target_dir)
    if lru_cap is not None:
        env["RA_LRU_CAP"] = str(lru_cap)
    cmd = [rust_analyzer, "scip", str(project), "--output", str(tmp_index)]
    if num_threads is not None:
        cmd += ["--num-threads", str(num_threads)]
    stats: dict[str, int] = {}
    log_path = None
    if runner is None:
        log_path = out_dir / LOG_NAME
        runner = functools.partial(
            _default_runner,
            log_path=log_path,
            estimate_secs=estimate_secs,
            stats=stats,
        )
    started = time.perf_counter()
    code = runner(cmd, env)
    wall = time.perf_counter() - started
    if code != 0 or not tmp_index.is_file():
        tmp_index.unlink(missing_ok=True)
        raise RuntimeError(f"rust-analyzer scip exited {code} after {wall:.0f} s")
    run_info = {
        "ra_reported_secs": reported_secs(log_path) if log_path else None,
        "peak_rss_bytes": stats.get("peak_rss_bytes"),
        "num_threads": num_threads,
        "lru_cap": lru_cap,
    }
    try:
        manifest = _finish(
            project,
            out_dir,
            rust_analyzer,
            before,
            wall,
            version,
            decode,
            temporaries,
            run_info,
        )
    except BaseException:
        for tmp in temporaries:
            tmp.unlink(missing_ok=True)
        raise
    return manifest


def _finish(
    project: Path,
    out_dir: Path,
    rust_analyzer: str,
    before: dict[str, str],
    wall: float,
    version: str | None,
    decode: bool,
    temporaries: tuple[Path, Path, Path],
    run_info: dict[str, int | float | None],
) -> dict:
    """Hash again, decode, write the manifest, then rename all outputs into place."""
    tmp_index, tmp_refs, tmp_manifest = temporaries
    after = hash_rust_files(project)

    changed = sorted(
        p for p in before.keys() | after.keys() if before.get(p) != after.get(p)
    )
    files = {p: h for p, h in sorted(after.items()) if p not in changed}
    refs = write_refs_table(tmp_index, tmp_refs) if decode else None
    manifest = {
        "format": MANIFEST_FORMAT,
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        "project_path": str(project),
        "rust_analyzer": version if version is not None else _version(rust_analyzer),
        "wall_secs": round(wall, 1),
        **run_info,
        "index_bytes": tmp_index.stat().st_size,
        "changed_during_run": changed,
        "refs": refs,
        "files": files,
    }
    tmp_manifest.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    os.replace(tmp_index, out_dir / INDEX_NAME)
    if decode:
        os.replace(tmp_refs, out_dir / REFS_NAME)
    os.replace(tmp_manifest, out_dir / MANIFEST_NAME)
    return manifest


def _configured_rust_analyzer() -> tuple[str | None, int | None]:
    """``(call_graph.rust_analyzer_path, call_graph.rust_analyzer_num_threads)``.

    None for an empty path or a thread count below 1 (the settings' "use the
    default" values), so the command-line flags and PATH lookup apply.
    """
    from search.config import get_search_config

    call_graph = get_search_config().call_graph
    path = (call_graph.rust_analyzer_path or "").strip() or None
    threads = call_graph.rust_analyzer_num_threads
    return path, threads if isinstance(threads, int) and threads >= 1 else None


def _storage_scip_dir(project: Path) -> Path | None:
    """``<storage>/scip`` for an already-indexed project, else None.

    Read-only on purpose: ``get_project_storage_dir`` creates a storage folder
    for an unknown project, which this command must never do.
    """
    from mcp_server.storage_manager import get_storage_dir
    from search.config import get_search_config

    model = get_search_config().embedding.model_name
    wanted = os.path.normcase(str(project))
    for info_file in sorted(
        (get_storage_dir() / "projects").glob("*/project_info.json")
    ):
        try:
            info = json.loads(info_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        path = info.get("project_path")
        if (
            path
            and os.path.normcase(str(Path(path).resolve())) == wanted
            and info.get("embedding_model") == model
        ):
            return info_file.parent / SCIP_DIRNAME
    return None


def _table_status(project: Path, out_dir: Path) -> str | None:
    """The SCIP status the launcher's project list shows for this project.

    Same call as the list (``scripts/project_status.py`` ``scip_text``): only
    the ``.rs`` files the search index holds count, so a worktree or an
    excluded folder never makes the table stale. None when it cannot be read.
    """
    try:
        from mcp_server.storage_manager import get_storage_dir
        from scripts import project_status

        return project_status.scip_text(
            get_storage_dir(), str(project), [out_dir.parent]
        )
    except Exception as exc:  # noqa: BLE001 - an optional check must not stop the run
        print(f"[WARN] Could not check the SCIP table ({exc!r}); running anyway.")
        return None


def _manifest_version(out_dir: Path) -> str | None:
    """The ``rust_analyzer`` version text the last run recorded; None if unknown."""
    try:
        manifest = json.loads((out_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    version = manifest.get("rust_analyzer") if isinstance(manifest, dict) else None
    return version if isinstance(version, str) else None


def _thread_count(text: str) -> int:
    """``--num-threads`` value: a positive number, or ``auto`` for all logical CPUs."""
    if text == "auto":
        return os.cpu_count() or 1
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more, or auto")
    return value


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--path", required=True, help="Cargo workspace root of an indexed project"
    )
    parser.add_argument(
        "--rust-analyzer", help="rust-analyzer executable (default: PATH, ~/.cargo/bin)"
    )
    parser.add_argument(
        "--target-dir",
        help="CARGO_TARGET_DIR for rust-analyzer's build (default: <storage>/scip/target, "
        "so the project's own target/ is not locked)",
    )
    parser.add_argument(
        "--digest-only",
        action="store_true",
        help="Rebuild refs.sqlite from the existing index.scip; no rust-analyzer run",
    )
    parser.add_argument(
        "--num-threads",
        type=_thread_count,
        help="rust-analyzer cache-priming workers: a number or auto (all logical "
        "CPUs). Default: rust-analyzer's own (physical cores)",
    )
    parser.add_argument(
        "--lru-cap",
        type=_positive,
        help="RA_LRU_CAP for rust-analyzer's query cache. Default: rust-analyzer's own",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run even when no indexed .rs file changed since the last run",
    )
    args = parser.parse_args(argv)

    project = Path(args.path).resolve()
    if not (project / "Cargo.toml").is_file():
        print(f"[ERROR] No Cargo.toml in {project}: SCIP needs a Cargo workspace root.")
        return 2
    if args.digest_only:
        return _digest_only(project)
    configured_ra, configured_threads = _configured_rust_analyzer()
    explicit = args.rust_analyzer or configured_ra
    if args.num_threads is None and configured_threads:
        args.num_threads = configured_threads
    rust_analyzer = find_rust_analyzer(explicit)
    if rust_analyzer is None and explicit:
        source = (
            "--rust-analyzer"
            if args.rust_analyzer
            else "call_graph.rust_analyzer_path in search_config.json"
        )
        print(f"[ERROR] {source} {explicit} is not a file or a command on PATH.")
        return 2
    if rust_analyzer is None:
        print(
            "[ERROR] rust-analyzer not found. Install it: rustup component add rust-analyzer"
        )
        return 2
    out_dir = _storage_scip_dir(project)
    if out_dir is None:
        print(
            f"[ERROR] {project} is not indexed yet. Index it first, then make the SCIP index."
        )
        return 2
    target_dir = Path(args.target_dir) if args.target_dir else out_dir / "target"

    version = _version(rust_analyzer)
    if not args.force:
        status = _table_status(project, out_dir)
        previous = _manifest_version(out_dir)
        if status is not None and status.startswith("CURRENT"):
            if previous != version:
                # A different rust-analyzer build can index differently: the
                # table is not current for it, whatever the file hashes say.
                print(
                    f"[INFO] rust-analyzer changed ({previous or 'unknown'} -> "
                    f"{version}): making a new SCIP index."
                )
            else:
                print(f"[INFO] Project: {project}")
                print(f"[INFO] SCIP: {status}")
                print(
                    "[OK] Skipped rust-analyzer: no indexed .rs file changed since "
                    "the last run. Use --force to run it anyway."
                )
                # The table is newer than the search index: a full index pass
                # still has to read it, so the launcher must go on (exit 0).
                return 0 if status.endswith(REINDEX_HINT) else EXIT_SKIPPED

    print(f"[INFO] Project: {project}")
    print(f"[INFO] rust-analyzer: {rust_analyzer}")
    print(f"[INFO] Output: {out_dir / INDEX_NAME}")
    log_path = out_dir / LOG_NAME
    print(f"[INFO] rust-analyzer log: {log_path}")
    last = _last_run(out_dir)
    if last is not None:
        wall, day = last
        print(
            f"[INFO] Last run: {_format_duration(wall)} on {day}, "
            f"so expect about {math.ceil(wall / 60)} min."
        )
    print(
        "[INFO] Running rust-analyzer scip (large workspaces: ~10 min, ~16 GB RAM)..."
    )
    try:
        manifest = make_scip_index(
            project,
            out_dir,
            rust_analyzer,
            target_dir=target_dir,
            estimate_secs=last[0] if last is not None else None,
            version=version,
            num_threads=args.num_threads,
            lru_cap=args.lru_cap,
        )
    except (FileNotFoundError, RuntimeError, OSError, ValueError, IndexError) as exc:
        print(f"[ERROR] {exc}")
        if isinstance(exc, RuntimeError):
            tail = _log_tail(log_path)
            if tail:
                print(f"[ERROR] Last {len(tail)} lines of {log_path}:")
                for line in tail:
                    print(f"  {line}")
        return 1
    print(
        f"[OK] SCIP index: {manifest['index_bytes'] / 1e6:.1f} MB, "
        f"{len(manifest['files'])} .rs files hashed, {manifest['wall_secs']:.0f} s"
    )
    if manifest["ra_reported_secs"] is not None or manifest["peak_rss_bytes"]:
        ra_secs = manifest["ra_reported_secs"]
        peak = manifest["peak_rss_bytes"]
        print(
            "[INFO] rust-analyzer: "
            + (f"{ra_secs:.0f} s by its own clock" if ra_secs is not None else "")
            + (", " if ra_secs is not None and peak else "")
            + (f"peak RAM {peak / 1e9:.1f} GB" if peak else "")
        )
    noise = summarize_rust_analyzer_log(log_path)
    if any(noise.values()):
        print(
            f"[INFO] rust-analyzer reported {noise['outside_document']} definitions "
            f"outside a SCIP document and {noise['duplicate_symbols']} duplicate "
            "symbols (known rust-analyzer issues; call edges are not affected)"
        )
    if manifest["changed_during_run"]:
        print(
            f"[WARN] {len(manifest['changed_during_run'])} .rs file(s) changed during the run "
            "and are left out; rerun to cover them."
        )
    print(f"[OK] Reference table: {_table_summary(manifest.get('refs') or {})}")
    print(
        "[INFO] Set call_graph.rust_scip to true, then reindex, to use it in the call graph."
    )
    return 0


def _digest_only(project: Path) -> int:
    """Rebuild ``refs.sqlite`` from the stored index and record it in the manifest.

    Refuses without a manifest: the table is only usable with the hashes of the
    run that made the index.
    """
    out_dir = _storage_scip_dir(project)
    if (
        out_dir is None
        or not (out_dir / INDEX_NAME).is_file()
        or not (out_dir / MANIFEST_NAME).is_file()
    ):
        print(
            f"[ERROR] No SCIP index and manifest for {project}. "
            "Run without --digest-only first."
        )
        return 2
    tmp_manifest = out_dir / f"{MANIFEST_NAME}.tmp"
    try:
        manifest = json.loads((out_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        refs = write_refs_table(out_dir / INDEX_NAME, out_dir / REFS_NAME)
        manifest["refs"] = refs
        tmp_manifest.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        os.replace(tmp_manifest, out_dir / MANIFEST_NAME)
    except (OSError, ValueError, IndexError) as exc:
        tmp_manifest.unlink(missing_ok=True)
        print(f"[ERROR] {exc}")
        return 1
    print(f"[OK] Reference table: {_table_summary(refs)} -> {out_dir / REFS_NAME}")
    return 0


def _table_summary(refs: dict) -> str:
    """One line of reference-table counts (:func:`search.scip_refs.write_refs_table`).

    ``target_symbols`` 0 means rust-analyzer wrote no per-target symbols: an
    older build, or a changed symbol format that turns definition sharing off.
    """
    return (
        f"{refs.get('symbols', 0)} functions ({refs.get('external', 0)} external, "
        f"{refs.get('target_symbols', 0)} per target, "
        f"{refs.get('shared_def', 0)} shared), {refs.get('refs', 0)} references"
    )


if __name__ == "__main__":
    sys.exit(main())
