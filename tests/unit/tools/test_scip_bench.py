"""Unit tests for tools/scip_bench.py (A/B timing of rust-analyzer scip settings)."""

from __future__ import annotations

import pytest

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


@pytest.mark.parametrize(
    "bad",
    ["", ":num_threads=2", "x:threads=2", "x:lru_cap", "..", "../out", "a/b", "a b"],
    ids=[
        "empty",
        "no-label",
        "unknown-key",
        "no-value",
        "dot-dot",
        "parent-path",
        "slash",
        "space",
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
