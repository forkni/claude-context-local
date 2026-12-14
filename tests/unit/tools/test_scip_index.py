"""Unit tests for tools/scip_index.py (the SCIP index producer for the planned "E" tier)."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from tools import scip_index
from tools.scip_index import hash_rust_files, make_scip_index


@pytest.fixture(autouse=True)
def _no_configured_rust_analyzer(monkeypatch) -> None:
    """main() must not read the machine's search_config.json in these tests."""
    monkeypatch.setattr(scip_index, "_configured_rust_analyzer", lambda: (None, None))


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "target" / "debug").mkdir(parents=True)
    (root / "Cargo.toml").write_text('[package]\nname = "ws"\n', encoding="utf-8")
    (root / "src" / "lib.rs").write_text("pub fn a() {}\n", encoding="utf-8")
    (root / "src" / "b.rs").write_text("pub fn b() {}\n", encoding="utf-8")
    (root / "target" / "debug" / "gen.rs").write_text(
        "// build output\n", encoding="utf-8"
    )
    return root


def _writing_runner(edit: Path | None = None):
    """A fake rust-analyzer: writes the --output file, optionally edits a source."""

    def run(cmd: list[str], env: dict[str, str]) -> int:
        Path(cmd[cmd.index("--output") + 1]).write_bytes(b"scip")
        if edit is not None:
            edit.write_text("pub fn b() { changed() }\n", encoding="utf-8")
        return 0

    return run


def test_hash_skips_build_output(workspace: Path) -> None:
    assert sorted(hash_rust_files(workspace)) == ["src/b.rs", "src/lib.rs"]


def test_hash_skips_linked_git_worktrees(workspace: Path) -> None:
    """A worktree under the project is a second copy of every source file."""
    copy = workspace / ".claude" / "worktrees" / "fix-a"
    (copy / "src").mkdir(parents=True)
    (copy / ".git").write_text(
        f"gitdir: {workspace.as_posix()}/.git/worktrees/fix-a\n", encoding="utf-8"
    )
    (copy / "src" / "lib.rs").write_text("pub fn a() {}\n", encoding="utf-8")
    assert sorted(hash_rust_files(workspace)) == ["src/b.rs", "src/lib.rs"]


def test_hash_keeps_submodules_and_a_worktree_root(workspace: Path) -> None:
    """Only a linked worktree below the root is a copy: a submodule holds its own files."""
    sub = workspace / "vendor" / "dep"
    sub.mkdir(parents=True)
    (sub / ".git").write_text("gitdir: ../../.git/modules/dep\n", encoding="utf-8")
    (sub / "dep.rs").write_text("pub fn d() {}\n", encoding="utf-8")
    # The project itself can be a linked worktree: its own files still count,
    # and git keeps its submodules below that worktree's record.
    (workspace / ".git").write_text(
        "gitdir: /repo/.git/worktrees/ws\n", encoding="utf-8"
    )
    inner = workspace / "vendor" / "inner"
    inner.mkdir(parents=True)
    (inner / ".git").write_text(
        "gitdir: /repo/.git/worktrees/ws/modules/vendor/inner\n", encoding="utf-8"
    )
    (inner / "inner.rs").write_text("pub fn i() {}\n", encoding="utf-8")
    # A submodule whose own path ends in worktrees/<name> is still a submodule.
    named = workspace / "vendor" / "worktrees" / "wt"
    named.mkdir(parents=True)
    (named / ".git").write_text(
        "gitdir: ../../../.git/modules/vendor/worktrees/wt\n", encoding="utf-8"
    )
    (named / "named.rs").write_text("pub fn n() {}\n", encoding="utf-8")
    assert sorted(hash_rust_files(workspace)) == [
        "src/b.rs",
        "src/lib.rs",
        "vendor/dep/dep.rs",
        "vendor/inner/inner.rs",
        "vendor/worktrees/wt/named.rs",
    ]


def test_writes_index_and_manifest(workspace: Path, tmp_path: Path) -> None:
    out = tmp_path / "scip"
    manifest = make_scip_index(
        workspace, out, "ra", runner=_writing_runner(), version="ra 1", decode=False
    )
    assert (out / "index.scip").read_bytes() == b"scip"
    on_disk = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert on_disk == manifest
    assert on_disk["format"] == 1
    assert on_disk["rust_analyzer"] == "ra 1"
    assert sorted(on_disk["files"]) == ["src/b.rs", "src/lib.rs"]
    assert on_disk["changed_during_run"] == []
    assert not list(out.glob("*.tmp"))


def test_file_changed_during_run_is_left_out(workspace: Path, tmp_path: Path) -> None:
    runner = _writing_runner(edit=workspace / "src" / "b.rs")
    manifest = make_scip_index(
        workspace, tmp_path / "scip", "ra", runner=runner, version="ra 1", decode=False
    )
    assert manifest["changed_during_run"] == ["src/b.rs"]
    assert sorted(manifest["files"]) == ["src/lib.rs"]


def test_failed_run_keeps_previous_index(workspace: Path, tmp_path: Path) -> None:
    out = tmp_path / "scip"
    make_scip_index(
        workspace, out, "ra", runner=_writing_runner(), version="ra 1", decode=False
    )
    with pytest.raises(RuntimeError, match="exited 101"):
        make_scip_index(
            workspace,
            out,
            "ra",
            runner=lambda cmd, env: 101,
            version="ra 1",
            decode=False,
        )
    assert (out / "index.scip").read_bytes() == b"scip"
    assert not list(out.glob("*.tmp"))


def test_target_dir_is_passed_to_the_build(workspace: Path, tmp_path: Path) -> None:
    seen: dict[str, str] = {}

    def run(cmd: list[str], env: dict[str, str]) -> int:
        seen.update(env)
        return _writing_runner()(cmd, env)

    target = tmp_path / "t"
    make_scip_index(
        workspace,
        tmp_path / "scip",
        "ra",
        target_dir=target,
        runner=run,
        version="v",
        decode=False,
    )
    assert seen["CARGO_TARGET_DIR"] == str(target)


def test_missing_cargo_toml_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Cargo.toml"):
        make_scip_index(
            tmp_path, tmp_path / "scip", "ra", runner=_writing_runner(), version="v"
        )


def test_cli_refuses_unindexed_project(workspace: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(scip_index, "find_rust_analyzer", lambda explicit=None: "ra")
    monkeypatch.setattr(scip_index, "_storage_scip_dir", lambda project: None)
    assert scip_index.main(["--path", str(workspace)]) == 2
    assert "not indexed yet" in capsys.readouterr().out


def _len_field(number: int, payload: bytes) -> bytes:
    assert len(payload) < 128
    return bytes([number << 3 | 2, len(payload)]) + payload


_SYMBOL = b"rust-analyzer cargo ws 0.1.0 b()."
# One document, src/lib.rs: a definition of b() on line 1 and a reference on line 2.
_INDEX = _len_field(
    2,
    _len_field(1, b"src\\lib.rs")
    + _len_field(
        2, _len_field(1, b"\x00\x00\x01") + _len_field(2, _SYMBOL) + b"\x18\x01"
    )
    + _len_field(2, _len_field(1, b"\x01\x00\x01") + _len_field(2, _SYMBOL)),
)


def _index_runner(cmd: list[str], env: dict[str, str]) -> int:
    Path(cmd[cmd.index("--output") + 1]).write_bytes(_INDEX)
    return 0


def test_writes_reference_table(workspace: Path, tmp_path: Path) -> None:
    out = tmp_path / "scip"
    manifest = make_scip_index(workspace, out, "ra", runner=_index_runner, version="v")
    assert manifest["refs"] == {
        "symbols": 1,
        "external": 0,
        "multi_def": 0,
        "shared_def": 0,
        "target_symbols": 0,
        "refs": 1,
    }
    assert (out / "refs.sqlite").is_file()
    assert json.loads((out / "manifest.json").read_text(encoding="utf-8")) == manifest


def test_digest_only_rebuilds_the_table_and_manifest_counts(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    out = tmp_path / "scip"
    make_scip_index(
        workspace, out, "ra", runner=_index_runner, version="v", decode=False
    )
    assert (
        json.loads((out / "manifest.json").read_text(encoding="utf-8"))["refs"] is None
    )
    monkeypatch.setattr(scip_index, "_storage_scip_dir", lambda project: out)
    assert scip_index.main(["--path", str(workspace), "--digest-only"]) == 0
    assert (out / "refs.sqlite").is_file()
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["refs"]["refs"] == 1
    assert sorted(manifest["files"]) == ["src/b.rs", "src/lib.rs"]
    assert "1 references" in capsys.readouterr().out
    assert not list(out.glob("*.tmp"))


def test_digest_only_refuses_without_manifest(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    out = tmp_path / "scip"
    out.mkdir()
    (out / "index.scip").write_bytes(_INDEX)
    monkeypatch.setattr(scip_index, "_storage_scip_dir", lambda project: out)
    assert scip_index.main(["--path", str(workspace), "--digest-only"]) == 2
    assert not (out / "refs.sqlite").exists()
    assert "manifest" in capsys.readouterr().out


def test_undecodable_index_keeps_previous_output(
    workspace: Path, tmp_path: Path
) -> None:
    out = tmp_path / "scip"
    first = make_scip_index(workspace, out, "ra", runner=_index_runner, version="v")
    table = (out / "refs.sqlite").read_bytes()

    def garbage(cmd: list[str], env: dict[str, str]) -> int:
        # Field 2, length 5, but only 1 byte follows: a truncated document.
        Path(cmd[cmd.index("--output") + 1]).write_bytes(bytes([0x12, 0x05, 0x0A]))
        return 0

    with pytest.raises((ValueError, IndexError)):
        make_scip_index(workspace, out, "ra", runner=garbage, version="v")
    assert (out / "index.scip").read_bytes() == _INDEX
    assert (out / "refs.sqlite").read_bytes() == table
    assert json.loads((out / "manifest.json").read_text(encoding="utf-8")) == first
    leftovers = [p.name for p in out.iterdir() if p.suffix in {".tmp", ".new"}]
    assert leftovers == []


# Lines as rust-analyzer 1.100 writes them during `scip` (hyprzero, 2026-11-26).
_RA_NOISE = (
    "2026-11-26T16:38:43.19-05:00 ERROR Bug: definition at apps\\desktop\\src\\"
    "preview_layers.rs:22:9-22:16 should have been in an SCIP document but was not.\n"
    "2026-11-26T16:38:43.20-05:00 ERROR Bug: definition at crates\\sound-report\\"
    "tests\\common\\mod.rs:0:0-120:0 should have been in an SCIP document but was not.\n"
    "Encountered duplicate scip symbols, indicating an internal rust-analyzer bug.\n"
    "third_party\\masonry\\src\\properties\\track.rs:41:15-41:22\n"
    "  Duplicate symbol: rust-analyzer cargo masonry 0.4.0 properties/track/DEFAULT.\n"
    "\n"
    "third_party\\parley\\src\\layout\\line_break.rs:472:21-472:36\n"
    "  Duplicate symbol: rust-analyzer cargo parley 0.8.0 layout/line_break/x!\n"
    "Generating SCIP finished 642.7861442s\n"
)


def test_summarize_counts_known_rust_analyzer_noise(tmp_path: Path) -> None:
    log = tmp_path / scip_index.LOG_NAME
    log.write_text(_RA_NOISE, encoding="utf-8")
    assert scip_index.summarize_rust_analyzer_log(log) == {
        "outside_document": 2,
        "duplicate_symbols": 2,
    }


def test_summarize_without_a_log_is_zero(tmp_path: Path) -> None:
    assert scip_index.summarize_rust_analyzer_log(tmp_path / "none.log") == {
        "outside_document": 0,
        "duplicate_symbols": 0,
    }


def test_default_runner_writes_the_child_output_to_the_log(tmp_path: Path) -> None:
    log = tmp_path / scip_index.LOG_NAME
    child = (
        "import sys; print('to-stdout'); sys.stderr.write('to-stderr\\n'); sys.exit(3)"
    )
    code = scip_index._default_runner(
        [sys.executable, "-c", child], dict(os.environ), log_path=log
    )
    assert code == 3
    text = log.read_text(encoding="utf-8")
    assert "to-stdout" in text
    assert "to-stderr" in text


@pytest.mark.parametrize("estimate", [None, 600.0], ids=["no-estimate", "estimate"])
def test_default_runner_with_a_timer_returns_the_exit_code(
    tmp_path: Path, estimate: float | None
) -> None:
    log = tmp_path / scip_index.LOG_NAME
    code = scip_index._default_runner(
        [sys.executable, "-c", "print('done'); raise SystemExit(2)"],
        dict(os.environ),
        log_path=log,
        estimate_secs=estimate,
    )
    assert code == 2
    assert "done" in log.read_text(encoding="utf-8")


def _record_bar_frames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, estimate: float | None
) -> list[str]:
    """Run a 1.5 s child under the timer bar; return each drawn bar segment."""
    import io

    from rich.console import Console

    import utils.console

    buf = io.StringIO()
    console = Console(
        file=buf, force_terminal=True, width=100, color_system="truecolor"
    )
    monkeypatch.setattr(utils.console, "get_progress_console", lambda: console)
    code = scip_index._default_runner(
        [sys.executable, "-c", "import time; time.sleep(1.5)"],
        dict(os.environ),
        log_path=tmp_path / scip_index.LOG_NAME,
        estimate_secs=estimate,
    )
    assert code == 0
    frames = [f for f in buf.getvalue().split("\r") if "scip..." in f]
    return [f.split("scip...")[1].split("(")[0] for f in frames]


def test_default_runner_without_an_estimate_animates_the_bar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A first run (no estimate) pulses: the bar must change while it runs."""
    bars = _record_bar_frames(monkeypatch, tmp_path, None)
    running = bars[:-1]
    assert len(set(running)) >= 2, "bar is static while rust-analyzer runs"
    # The finished frame is a full bar in rich's default bar.finished green.
    assert "\x1b[38;2;114;156;31m" in bars[-1]


@pytest.mark.parametrize(
    ("elapsed", "estimate", "left"),
    [
        (0.0, None, ""),
        (0.0, 634.0, "~11 min left"),
        (600.0, 634.0, "~1 min left"),
        (634.0, 634.0, "over estimate"),
        (900.0, 634.0, "over estimate"),
    ],
    ids=["no-estimate", "start", "last-minute", "at-estimate", "past-estimate"],
)
def test_time_left(elapsed: float, estimate: float | None, left: str) -> None:
    assert scip_index._time_left(elapsed, estimate) == left


def test_last_run_reads_the_previous_manifest(tmp_path: Path) -> None:
    (tmp_path / scip_index.MANIFEST_NAME).write_text(
        json.dumps({"wall_secs": 634.2, "created": "2026-11-24T12:00:00+00:00"}),
        encoding="utf-8",
    )
    wall, day = scip_index._last_run(tmp_path)
    assert wall == 634.2
    assert day == (
        datetime.fromisoformat("2026-11-24T12:00:00+00:00")
        .astimezone()
        .strftime("%Y-%m-%d")
    )


def test_last_run_without_a_manifest_is_none(tmp_path: Path) -> None:
    assert scip_index._last_run(tmp_path) is None


def test_cli_prints_the_last_run_estimate(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    out = tmp_path / "scip"
    out.mkdir()
    (out / scip_index.MANIFEST_NAME).write_text(
        json.dumps({"wall_secs": 634.0, "created": "2026-11-24T12:00:00+00:00"}),
        encoding="utf-8",
    )
    seen: dict[str, float | None] = {}

    def fake(
        cmd: list[str],
        env: dict[str, str],
        log_path: Path | None = None,
        estimate_secs: float | None = None,
        **_: object,
    ) -> int:
        seen["estimate"] = estimate_secs
        return _index_runner(cmd, env)

    monkeypatch.setattr(scip_index, "find_rust_analyzer", lambda explicit=None: "ra")
    monkeypatch.setattr(scip_index, "_storage_scip_dir", lambda project: out)
    monkeypatch.setattr(scip_index, "_version", lambda ra: "ra 1")
    monkeypatch.setattr(scip_index, "_default_runner", fake)
    assert scip_index.main(["--path", str(workspace)]) == 0
    assert "[INFO] Last run: 10m34s on " in capsys.readouterr().out
    assert seen["estimate"] == 634.0


def test_default_run_logs_into_the_output_dir(
    workspace: Path, tmp_path: Path, monkeypatch
) -> None:
    seen: dict[str, Path | None] = {}

    def fake(
        cmd: list[str],
        env: dict[str, str],
        log_path: Path | None = None,
        estimate_secs: float | None = None,
        **_: object,
    ) -> int:
        seen["log_path"] = log_path
        return _index_runner(cmd, env)

    monkeypatch.setattr(scip_index, "_default_runner", fake)
    out = tmp_path / "scip"
    make_scip_index(workspace, out, "ra", version="v", decode=False)
    assert seen["log_path"] == out / scip_index.LOG_NAME


def _cli_run(
    workspace: Path, tmp_path: Path, monkeypatch, log_text: str, code: int
) -> str:
    """main() with a fake rust-analyzer that writes ``log_text`` to its log."""
    out = tmp_path / "scip"

    def fake(
        cmd: list[str],
        env: dict[str, str],
        log_path: Path | None = None,
        estimate_secs: float | None = None,
        **_: object,
    ) -> int:
        assert log_path is not None
        log_path.write_text(log_text, encoding="utf-8")
        if code == 0:
            _index_runner(cmd, env)
        return code

    monkeypatch.setattr(scip_index, "find_rust_analyzer", lambda explicit=None: "ra")
    monkeypatch.setattr(scip_index, "_storage_scip_dir", lambda project: out)
    monkeypatch.setattr(scip_index, "_version", lambda ra: "ra 1")
    monkeypatch.setattr(scip_index, "_default_runner", fake)
    assert scip_index.main(["--path", str(workspace)]) == (0 if code == 0 else 1)
    return str(out / scip_index.LOG_NAME)


def test_cli_prints_a_summary_not_the_rust_analyzer_output(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    log = _cli_run(workspace, tmp_path, monkeypatch, _RA_NOISE, 0)
    out = capsys.readouterr().out
    assert f"[INFO] rust-analyzer log: {log}" in out
    assert (
        "[INFO] rust-analyzer reported 2 definitions outside a SCIP document and "
        "2 duplicate symbols (known rust-analyzer issues; call edges are not affected)"
    ) in out
    assert "should have been in an SCIP document" not in out


def test_cli_prints_the_log_tail_on_failure(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    lines = "".join(f"ra line {i:02d}\n" for i in range(1, 31))
    log = _cli_run(workspace, tmp_path, monkeypatch, lines, 101)
    out = capsys.readouterr().out
    assert "[ERROR] rust-analyzer scip exited 101" in out
    assert f"[ERROR] Last 20 lines of {log}:" in out
    assert "ra line 11" in out
    assert "ra line 30" in out
    assert "ra line 10" not in out


def test_cli_reports_a_bad_rust_analyzer_path(workspace: Path, capsys) -> None:
    bad = str(workspace / "no-such-ra.exe")
    assert scip_index.main(["--path", str(workspace), "--rust-analyzer", bad]) == 2
    out = capsys.readouterr().out
    assert "is not a file or a command" in out
    assert "rustup" not in out


def test_knobs_are_passed_only_when_set(workspace: Path, tmp_path: Path) -> None:
    seen: list[tuple[list[str], dict[str, str]]] = []

    def run(cmd: list[str], env: dict[str, str]) -> int:
        seen.append((cmd, env))
        return _writing_runner()(cmd, env)

    plain = make_scip_index(
        workspace, tmp_path / "a", "ra", runner=run, version="v", decode=False
    )
    tuned = make_scip_index(
        workspace,
        tmp_path / "b",
        "ra",
        runner=run,
        version="v",
        decode=False,
        num_threads=24,
        lru_cap=4096,
    )
    (cmd, env), (tuned_cmd, tuned_env) = seen
    assert "--num-threads" not in cmd
    assert env.get("RA_LRU_CAP") == os.environ.get("RA_LRU_CAP")
    assert tuned_cmd[tuned_cmd.index("--num-threads") + 1] == "24"
    assert tuned_env["RA_LRU_CAP"] == "4096"
    assert (plain["num_threads"], plain["lru_cap"]) == (None, None)
    assert (tuned["num_threads"], tuned["lru_cap"]) == (24, 4096)
    # An injected runner has no log or memory reading.
    assert (tuned["ra_reported_secs"], tuned["peak_rss_bytes"]) == (None, None)


@pytest.mark.parametrize(
    ("line", "secs"),
    [
        ("Generating SCIP finished 642.7861442s\n", 642.8),
        ("Generating SCIP finished 950.25ms\n", 1.0),
        ("Generating SCIP finished 12.5µs\n", 0.0),
        ("Generating SCIP start...\n", None),
    ],
    ids=["seconds", "milliseconds", "microseconds", "no-finish-line"],
)
def test_reported_secs(tmp_path: Path, line: str, secs: float | None) -> None:
    log = tmp_path / scip_index.LOG_NAME
    log.write_text("rust-analyzer: Loading metadata\n" + line, encoding="utf-8")
    assert scip_index.reported_secs(log) == secs


def test_reported_secs_without_a_log_is_none(tmp_path: Path) -> None:
    assert scip_index.reported_secs(tmp_path / "none.log") is None


def test_default_run_records_rust_analyzer_time_and_peak_ram(
    workspace: Path, tmp_path: Path, monkeypatch
) -> None:
    def fake(
        cmd: list[str],
        env: dict[str, str],
        log_path: Path | None = None,
        estimate_secs: float | None = None,
        stats: dict[str, int] | None = None,
    ) -> int:
        assert log_path is not None
        assert stats is not None
        log_path.write_text(_RA_NOISE, encoding="utf-8")
        stats["peak_rss_bytes"] = 16_480_000_000
        return _index_runner(cmd, env)

    monkeypatch.setattr(scip_index, "_default_runner", fake)
    manifest = make_scip_index(workspace, tmp_path / "scip", "ra", version="v")
    assert manifest["ra_reported_secs"] == 642.8
    assert manifest["peak_rss_bytes"] == 16_480_000_000


def test_default_runner_measures_the_child_peak_ram(tmp_path: Path) -> None:
    stats: dict[str, int] = {}
    child = "b = bytearray(64 * 1024 * 1024); import time; time.sleep(1.5)"
    code = scip_index._default_runner(
        [sys.executable, "-c", child],
        dict(os.environ),
        log_path=tmp_path / scip_index.LOG_NAME,
        stats=stats,
    )
    assert code == 0
    assert stats["peak_rss_bytes"] >= 64 * 1024 * 1024


def _skip_cli(
    workspace: Path, tmp_path: Path, monkeypatch, status: str | None
) -> list[list[str]]:
    """Point main() at a fake table status; return the rust-analyzer commands run.

    The previous run's manifest names the same build ("ra 1") as ``_version``.
    """
    out = tmp_path / "scip"
    out.mkdir()
    (out / scip_index.MANIFEST_NAME).write_text(
        json.dumps({"rust_analyzer": "ra 1"}), encoding="utf-8"
    )
    runs: list[list[str]] = []

    def fake(cmd: list[str], env: dict[str, str], **_: object) -> int:
        runs.append(cmd)
        return _index_runner(cmd, env)

    monkeypatch.setattr(scip_index, "find_rust_analyzer", lambda explicit=None: "ra")
    monkeypatch.setattr(scip_index, "_storage_scip_dir", lambda project: out)
    monkeypatch.setattr(scip_index, "_version", lambda ra: "ra 1")
    monkeypatch.setattr(scip_index, "_default_runner", fake)
    monkeypatch.setattr(scip_index, "_table_status", lambda project, d: status)
    return runs


_CURRENT = "CURRENT (made 2026-12-13 09:58, 4430 .rs files)"


def test_cli_skips_a_current_table(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    runs = _skip_cli(workspace, tmp_path, monkeypatch, _CURRENT)
    assert scip_index.main(["--path", str(workspace)]) == scip_index.EXIT_SKIPPED
    assert runs == []
    out = capsys.readouterr().out
    assert f"[INFO] SCIP: {_CURRENT}" in out
    assert "--force" in out


def test_cli_skip_still_asks_for_the_full_pass_when_the_index_is_older(
    workspace: Path, tmp_path: Path, monkeypatch
) -> None:
    """A table newer than the search index: no rust-analyzer run, but exit 0,
    so the launcher's full index pass reads the table."""
    status = _CURRENT + scip_index.REINDEX_HINT
    runs = _skip_cli(workspace, tmp_path, monkeypatch, status)
    assert scip_index.main(["--path", str(workspace)]) == 0
    assert runs == []


@pytest.mark.parametrize(
    "status",
    ["STALE - 11 changed, 0 new, 0 removed since 2026-12-13 09:58", "NONE", None],
    ids=["stale", "no-table", "unreadable"],
)
def test_cli_runs_unless_the_table_is_current(
    workspace: Path, tmp_path: Path, monkeypatch, status: str | None
) -> None:
    runs = _skip_cli(workspace, tmp_path, monkeypatch, status)
    assert scip_index.main(["--path", str(workspace)]) == 0
    assert len(runs) == 1


def test_cli_force_runs_a_current_table_with_the_knobs(
    workspace: Path, tmp_path: Path, monkeypatch
) -> None:
    runs = _skip_cli(workspace, tmp_path, monkeypatch, _CURRENT)
    argv = ["--path", str(workspace), "--force", "--num-threads", "auto"]
    assert scip_index.main(argv) == 0
    (cmd,) = runs
    assert cmd[cmd.index("--num-threads") + 1] == str(os.cpu_count())


def test_cli_uses_the_configured_rust_analyzer_and_threads(
    workspace: Path, tmp_path: Path, monkeypatch
) -> None:
    """call_graph.rust_analyzer_path / _num_threads apply when no flag is given."""
    runs = _skip_cli(workspace, tmp_path, monkeypatch, "NONE")
    asked: list[str | None] = []
    monkeypatch.setattr(
        scip_index,
        "find_rust_analyzer",
        lambda explicit=None: asked.append(explicit) or explicit or "ra",
    )
    monkeypatch.setattr(
        scip_index, "_configured_rust_analyzer", lambda: ("D:/ra/weekly.exe", 28)
    )
    assert scip_index.main(["--path", str(workspace)]) == 0
    (cmd,) = runs
    assert asked == ["D:/ra/weekly.exe"]
    assert cmd[0] == "D:/ra/weekly.exe"
    assert cmd[cmd.index("--num-threads") + 1] == "28"


def test_cli_flags_win_over_the_configured_rust_analyzer(
    workspace: Path, tmp_path: Path, monkeypatch
) -> None:
    runs = _skip_cli(workspace, tmp_path, monkeypatch, "NONE")
    monkeypatch.setattr(
        scip_index, "find_rust_analyzer", lambda explicit=None: explicit or "ra"
    )
    monkeypatch.setattr(
        scip_index, "_configured_rust_analyzer", lambda: ("D:/ra/weekly.exe", 28)
    )
    argv = ["--path", str(workspace), "--rust-analyzer", "ra-flag"]
    assert scip_index.main([*argv, "--num-threads", "4"]) == 0
    (cmd,) = runs
    assert cmd[0] == "ra-flag"
    assert cmd[cmd.index("--num-threads") + 1] == "4"


def test_cli_reports_a_missing_configured_rust_analyzer(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    runs = _skip_cli(workspace, tmp_path, monkeypatch, "NONE")
    monkeypatch.setattr(scip_index, "find_rust_analyzer", lambda explicit=None: None)
    monkeypatch.setattr(
        scip_index, "_configured_rust_analyzer", lambda: ("D:/gone/ra.exe", None)
    )
    assert scip_index.main(["--path", str(workspace)]) == 2
    assert runs == []
    assert "call_graph.rust_analyzer_path" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("path", "threads", "expected"),
    [
        ("", 0, (None, None)),
        ("  D:/ra/weekly.exe ", 28, ("D:/ra/weekly.exe", 28)),
        ("D:/ra/weekly.exe", -1, ("D:/ra/weekly.exe", None)),
    ],
    ids=["defaults", "set", "bad-threads"],
)
def test_configured_rust_analyzer_reads_call_graph(
    monkeypatch, path: str, threads: int, expected: tuple
) -> None:
    import search.config
    from search.config import CallGraphConfig

    class _Config:
        call_graph = CallGraphConfig(
            rust_analyzer_path=path, rust_analyzer_num_threads=threads
        )

    monkeypatch.undo()  # drop the autouse stub: this test reads the real helper
    monkeypatch.setattr(search.config, "get_search_config", lambda: _Config())
    assert scip_index._configured_rust_analyzer() == expected


def test_cli_runs_a_current_table_when_rust_analyzer_changed(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Same files, new rust-analyzer build: the old table is not current for it."""
    runs = _skip_cli(workspace, tmp_path, monkeypatch, _CURRENT)
    monkeypatch.setattr(scip_index, "_version", lambda ra: "ra 2")
    assert scip_index.main(["--path", str(workspace)]) == 0
    assert len(runs) == 1
    assert "rust-analyzer changed (ra 1 -> ra 2)" in capsys.readouterr().out
    manifest = json.loads(
        (tmp_path / "scip" / scip_index.MANIFEST_NAME).read_text(encoding="utf-8")
    )
    assert manifest["rust_analyzer"] == "ra 2"


def test_table_status_failure_does_not_stop_the_run(
    workspace: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    import scripts.project_status

    def broken(*args: object) -> str:
        raise KeyError("children")

    monkeypatch.setattr(scripts.project_status, "scip_text", broken)
    assert scip_index._table_status(workspace, tmp_path / "scip") is None
    assert "[WARN] Could not check the SCIP table" in capsys.readouterr().out


def test_table_status_reads_the_real_table(
    workspace: Path, tmp_path: Path, monkeypatch
) -> None:
    """No fakes between main() and scip_status: a fresh table is skipped."""
    import mcp_server.storage_manager

    storage = tmp_path / "storage"
    out = storage / "projects" / "ws_0123abcd_model_8d" / scip_index.SCIP_DIRNAME
    make_scip_index(workspace, out, "ra", runner=_index_runner, version="ra 1")

    def must_not_run(*args: object, **kwargs: object) -> int:
        raise AssertionError("rust-analyzer ran for a current table")

    monkeypatch.setattr(mcp_server.storage_manager, "get_storage_dir", lambda: storage)
    monkeypatch.setattr(scip_index, "find_rust_analyzer", lambda explicit=None: "ra")
    monkeypatch.setattr(scip_index, "_storage_scip_dir", lambda project: out)
    monkeypatch.setattr(scip_index, "_version", lambda ra: "ra 1")
    monkeypatch.setattr(scip_index, "_default_runner", must_not_run)
    assert scip_index._table_status(workspace, out).startswith("CURRENT")
    assert scip_index.main(["--path", str(workspace)]) == scip_index.EXIT_SKIPPED


def test_default_runner_without_a_process_reading_leaves_no_peak(
    tmp_path: Path, monkeypatch
) -> None:
    import psutil

    def gone(pid: int) -> object:
        raise psutil.NoSuchProcess(pid)

    monkeypatch.setattr(psutil, "Process", gone)
    stats: dict[str, int] = {}
    code = scip_index._default_runner(
        [sys.executable, "-c", "pass"],
        dict(os.environ),
        log_path=tmp_path / scip_index.LOG_NAME,
        stats=stats,
    )
    assert code == 0
    assert "peak_rss_bytes" not in stats


def test_default_runner_without_a_positive_sample_leaves_no_peak(
    tmp_path: Path, monkeypatch
) -> None:
    """A process that is gone before a sample reads 0 bytes: that is no reading."""
    monkeypatch.setattr(scip_index, "_tree_rss", lambda watched: 0)
    stats: dict[str, int] = {}
    code = scip_index._default_runner(
        [sys.executable, "-c", "import time; time.sleep(0.3)"],
        dict(os.environ),
        log_path=tmp_path / scip_index.LOG_NAME,
        stats=stats,
    )
    assert code == 0
    assert "peak_rss_bytes" not in stats


def test_default_runner_returns_soon_after_the_child_exits(
    tmp_path: Path, monkeypatch
) -> None:
    """The exit is seen at once, not at the next POLL_SECS tick.

    With a 30 s poll, a sleep-based loop would take at least 30 s here.
    """
    monkeypatch.setattr(scip_index, "POLL_SECS", 30.0)
    started = time.perf_counter()
    code = scip_index._default_runner(
        [sys.executable, "-c", "pass"],
        dict(os.environ),
        log_path=tmp_path / scip_index.LOG_NAME,
    )
    assert code == 0
    assert time.perf_counter() - started < 15


@pytest.mark.parametrize("bad", ["0", "-2", "many"], ids=["zero", "negative", "word"])
def test_cli_refuses_a_bad_thread_count(workspace: Path, bad: str) -> None:
    with pytest.raises(SystemExit):
        scip_index.main(["--path", str(workspace), "--num-threads", bad])
