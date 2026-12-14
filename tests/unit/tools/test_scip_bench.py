"""Unit tests for tools/scip_bench.py (A/B timing of rust-analyzer scip settings)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tools import scip_bench
from tools.scip_bench import Arm, parse_arm, summarize


def test_parse_arm_reads_label_and_settings() -> None:
    arm = parse_arm("tuned:num_threads=24,lru_cap=4096,ra=D:/ra/rust-analyzer.exe")
    assert (arm.label, arm.num_threads, arm.lru_cap, arm.ra) == (
        "tuned",
        24,
        4096,
        "D:/ra/rust-analyzer.exe",
    )
    assert parse_arm("base") == Arm("base")


def test_parse_arm_keeps_a_comma_inside_the_ra_path() -> None:
    arm = parse_arm("rc:ra=D:/tools/ra,v2/rust-analyzer.exe,num_threads=8")
    assert (arm.ra, arm.num_threads) == ("D:/tools/ra,v2/rust-analyzer.exe", 8)


def test_parse_arm_takes_auto_threads() -> None:
    assert parse_arm("all:num_threads=auto").num_threads == (os.cpu_count() or 1)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        ":num_threads=2",
        "x:threads=2",
        "x:lru_cap",
        "..",
        "../out",
        "a/b",
        "a b",
        "warmup",
        "target",
        "x:ra=",
        "x:num_threads=0",
        "x:num_threads=many",
        "x:lru_cap=-1",
    ],
    ids=[
        "empty",
        "no-label",
        "unknown-key",
        "no-equals",
        "dot-dot",
        "parent-path",
        "slash",
        "space",
        "reserved-warmup",
        "reserved-target",
        "empty-ra",
        "zero-threads",
        "word-threads",
        "negative-lru",
    ],
)
def test_parse_arm_refuses_bad_specs(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_arm(bad)


def _row(wall: float, refs: int = 10) -> dict:
    return {
        "wall_secs": wall,
        "ra_reported_secs": wall - 1,
        "peak_rss_bytes": 2_000_000_000,
        "symbols": 5,
        "refs": refs,
    }


def test_summarize_flags_an_arm_whose_output_differs() -> None:
    base = Arm("base", rows=[_row(10.0), _row(12.0), _row(11.0)])
    fast = Arm("fast", num_threads=24, rows=[_row(8.0), _row(8.0), _row(8.0)])
    lossy = Arm("lossy", lru_cap=64, rows=[_row(7.0, refs=9)])
    header, _, base_line, fast_line, lossy_line = summarize([base, fast, lossy])
    assert "Same output as baseline" in header
    assert base_line == (
        "| base | defaults | 10.0 / 11.0 / 1.0 | 10.0 | 2.00 | 5 / 10 | yes |"
    )
    assert fast_line.startswith("| fast | num_threads=24 | 8.0 / 8.0 / 0.0 |")
    # The resolved executable (exe) is not a setting: only an arm's own ra shows.
    fast.exe = "C:/default/rust-analyzer.exe"
    assert "default" not in summarize([base, fast])[3]
    assert fast_line.endswith("| yes |")
    assert lossy_line.endswith("| 5 / 9 | NO |")


def test_summarize_keeps_zero_second_runs() -> None:
    """A run under 50 ms reports 0.0 s: a real reading, not a missing one."""
    row = {**_row(0.1), "ra_reported_secs": 0.0}
    line = summarize([Arm("tiny", rows=[row, dict(row)])])[2]
    assert line.split(" | ")[3] == "0.0"


def _cargo_workspace(tmp_path: Path) -> Path:
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "ws"\n', encoding="utf-8")
    return tmp_path


def test_main_refuses_duplicate_arm_labels(tmp_path: Path, monkeypatch, capsys) -> None:
    def must_not_run(*args: object, **kwargs: object) -> dict:
        raise AssertionError("a run started before the labels were checked")

    monkeypatch.setattr(scip_bench, "find_rust_analyzer", lambda explicit=None: "ra")
    monkeypatch.setattr(scip_bench, "make_scip_index", must_not_run)
    argv = [
        "--path",
        str(_cargo_workspace(tmp_path)),
        "--out",
        str(tmp_path / "out"),
        "--arm",
        "base",
        "--arm",
        "base:num_threads=24",
    ]
    assert scip_bench.main(argv) == 2
    assert "Arm labels must differ: base" in capsys.readouterr().out


@pytest.mark.parametrize("runs", ["0", "-1"], ids=["zero", "negative"])
def test_main_refuses_fewer_than_one_run(tmp_path: Path, runs: str) -> None:
    with pytest.raises(SystemExit):
        scip_bench.main(["--path", str(_cargo_workspace(tmp_path)), "--runs", runs])
