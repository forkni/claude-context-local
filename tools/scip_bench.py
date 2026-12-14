#!/usr/bin/env python3
"""A/B timing of ``rust-analyzer scip`` settings on one Cargo workspace.

Runs :func:`tools.scip_index.make_scip_index` several times per arm and writes
the numbers that ``_shared/perf-experiment-discipline.md`` asks for: the wall
time spread (min, median, stdev), rust-analyzer's own time, peak RAM, and the
reference-table counts (a knob that changes them changed the output, so it
cannot be kept as a pure speed-up).

The workspace needs no search index: output goes under ``--out`` (default
``logs/scip_bench/<time>``), never into project storage. All arms share one
``CARGO_TARGET_DIR``, and one warm-up run (not recorded) builds it first, so no
arm pays for the cold build scripts. Rounds go arm by arm (A, B, A, B, ...), so
slow drift on the machine spreads over all arms.

Usage::

    python tools/scip_bench.py --path D:/bench/ripgrep --runs 5 \\
        --arm base --arm "threads24:num_threads=24" \\
        --arm "weekly:ra=D:/bench/ra-weekly/rust-analyzer.exe"

An arm is ``label`` or ``label:key=value,key=value`` with the keys
``num_threads``, ``lru_cap`` and ``ra`` (a rust-analyzer executable).
"""

from __future__ import annotations

import argparse
import csv
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.scip_index import (  # noqa: E402 - after the sys.path insert
    _positive,
    _thread_count,
    _version,
    find_rust_analyzer,
    make_scip_index,
)


_KEYS = ("num_threads", "lru_cap", "ra")
_LABEL = re.compile(r"[A-Za-z0-9._-]+")
# Folders the bench itself writes under --out: an arm may not share them.
_RESERVED_LABELS = frozenset({".", "..", "warmup", "target"})
# Split "a=1,b=2" only before a known key, so "ra=D:/x,y/ra.exe" stays whole.
_SPEC_SPLIT = re.compile(r",(?=(?:" + "|".join(_KEYS) + r")=)")
FIELDS = (
    "arm",
    "run",
    "wall_secs",
    "ra_reported_secs",
    "peak_rss_bytes",
    "symbols",
    "refs",
)


@dataclass
class Arm:
    """One setting under test."""

    label: str
    num_threads: int | None = None
    lru_cap: int | None = None
    ra: str | None = None
    # The executable the arm runs: ``ra``, else the default. Not shown in the
    # summary, so only arms that set their own ``ra`` print one.
    exe: str = field(default="", compare=False)
    rows: list[dict] = field(default_factory=list)


def parse_arm(text: str) -> Arm:
    """``label`` or ``label:key=value,...`` -> :class:`Arm`; ValueError on a bad key.

    The label names the arm's output folder, so it must be a plain name. The
    spec splits only on a ``,`` that starts a known key, so an ``ra`` path may
    hold a comma.
    """
    label, _, spec = text.partition(":")
    if not _LABEL.fullmatch(label) or label in _RESERVED_LABELS:
        raise ValueError(
            f"arm {text!r}: the label must be letters, digits, . _ - and not one of "
            f"{sorted(_RESERVED_LABELS)}"
        )
    arm = Arm(label)
    for part in filter(None, _SPEC_SPLIT.split(spec)):
        key, sep, value = part.partition("=")
        if not sep or key not in _KEYS:
            raise ValueError(f"arm {text!r}: {part!r} is not one of {_KEYS} = value")
        if not value:
            # An empty value (an unset shell variable) would run the default.
            raise ValueError(f"arm {text!r}: {key} has no value")
        if key == "ra":
            arm.ra = value
            continue
        # The same rules as scip_index.py: num_threads takes auto, both are >= 1.
        convert = _thread_count if key == "num_threads" else _positive
        try:
            setattr(arm, key, convert(value))
        except (ValueError, argparse.ArgumentTypeError) as exc:
            raise ValueError(f"arm {text!r}: {key}={value!r}: {exc}") from None
    return arm


def summarize(arms: list[Arm]) -> list[str]:
    """Markdown table rows: one per arm, against the first arm (the baseline)."""
    lines = [
        "| Arm | Settings | Wall min / median / stdev (s) | rust-analyzer median (s) "
        "| Peak RAM median (GB) | Symbols / refs | Same output as baseline |",
        "|---|---|---|---|---|---|---|",
    ]
    base = arms[0].rows[0] if arms and arms[0].rows else None
    for arm in arms:
        if not arm.rows:
            continue
        walls = [r["wall_secs"] for r in arm.rows]
        ra = [
            r["ra_reported_secs"] for r in arm.rows if r["ra_reported_secs"] is not None
        ]
        peaks = [
            r["peak_rss_bytes"] for r in arm.rows if r["peak_rss_bytes"] is not None
        ]
        counts = {(r["symbols"], r["refs"]) for r in arm.rows}
        same = (
            base is not None
            and len(counts) == 1
            and counts == {(base["symbols"], base["refs"])}
        )
        settings = ", ".join(
            f"{k}={getattr(arm, k)}" for k in _KEYS if getattr(arm, k) is not None
        )
        stdev = statistics.stdev(walls) if len(walls) > 1 else 0.0
        cells = [
            arm.label,
            settings or "defaults",
            f"{min(walls):.1f} / {statistics.median(walls):.1f} / {stdev:.1f}",
            f"{statistics.median(ra):.1f}" if ra else "-",
            f"{statistics.median(peaks) / 1e9:.2f}" if peaks else "-",
            ", ".join(f"{s} / {r}" for s, r in sorted(counts, key=str)),
            "yes" if same else "NO",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--path", required=True, help="Cargo workspace root")
    parser.add_argument(
        "--runs", type=_positive, default=5, help="Recorded runs per arm (1 or more)"
    )
    parser.add_argument(
        "--arm",
        action="append",
        type=parse_arm,
        help="label[:key=value,...]; repeat for each arm. Default: one 'base' arm",
    )
    parser.add_argument("--rust-analyzer", help="Default executable for every arm")
    parser.add_argument("--out", help="Output folder (default logs/scip_bench/<time>)")
    parser.add_argument(
        "--no-warmup", action="store_true", help="Skip the unrecorded warm-up run"
    )
    args = parser.parse_args(argv)

    project = Path(args.path).resolve()
    if not (project / "Cargo.toml").is_file():
        print(f"[ERROR] No Cargo.toml in {project}")
        return 2
    default_ra = find_rust_analyzer(args.rust_analyzer)
    arms: list[Arm] = args.arm or [Arm("base")]
    labels = [arm.label for arm in arms]
    repeated = sorted({label for label in labels if labels.count(label) > 1})
    if repeated:
        # Each arm writes into out/<label>: two arms with one label overwrite
        # each other's index and share rows in the summary.
        print(f"[ERROR] Arm labels must differ: {', '.join(repeated)}")
        return 2
    for arm in arms:
        exe = arm.ra or default_ra
        if exe is None or find_rust_analyzer(exe) is None:
            print(f"[ERROR] arm {arm.label}: no rust-analyzer ({exe})")
            return 2
        arm.exe = exe
    repo = Path(__file__).resolve().parent.parent
    out = (
        Path(args.out)
        if args.out
        else repo / "logs" / "scip_bench" / time.strftime("%Y%m%d_%H%M%S")
    )
    out.mkdir(parents=True, exist_ok=True)
    target = out / "target"

    for arm in arms:
        print(f"[INFO] arm {arm.label}: {_version(arm.exe)} ({arm.exe})")
    if not args.no_warmup:
        print("[INFO] Warm-up run (not recorded): builds the shared target dir")
        make_scip_index(
            project, out / "warmup", arms[0].exe, target_dir=target, decode=False
        )

    csv_path = out / "runs.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for run in range(1, args.runs + 1):
            for arm in arms:
                print(f"[INFO] run {run}/{args.runs}, arm {arm.label}")
                manifest = make_scip_index(
                    project,
                    out / arm.label,
                    arm.exe,
                    target_dir=target,
                    num_threads=arm.num_threads,
                    lru_cap=arm.lru_cap,
                )
                refs = manifest.get("refs") or {}
                row = {
                    "arm": arm.label,
                    "run": run,
                    "wall_secs": manifest["wall_secs"],
                    "ra_reported_secs": manifest["ra_reported_secs"],
                    "peak_rss_bytes": manifest["peak_rss_bytes"],
                    "symbols": refs.get("symbols"),
                    "refs": refs.get("refs"),
                }
                arm.rows.append(row)
                writer.writerow(row)
                fh.flush()

    table = summarize(arms)
    (out / "summary.md").write_text("\n".join(table) + "\n", encoding="utf-8")
    print("\n".join(table))
    print(f"[OK] {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
