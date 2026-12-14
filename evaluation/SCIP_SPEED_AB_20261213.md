# rust-analyzer SCIP speed A/B (2026-12-13, laptop, ripgrep 16.0.0)

Goal: cut the wall time of `tools/scip_index.py` (hyprzero: 19m18s on the desktop on
2026-12-13, 634 s in the ADR-0092 probe). rust-analyzer `scip` has no incremental mode,
so the levers are run-time settings, the rust-analyzer build, and skipping runs that are
not needed (`scip_index.py` now skips a CURRENT table, exit 3).

## Setup

- Laptop: 16 physical / 24 logical cores, 32 GB RAM, Windows 11.
- Project: ripgrep 16.0.0 (`669cb4c7`), 105 `.rs` files, at `D:/bench/ripgrep`.
- `tools/scip_bench.py --runs 10`, one unrecorded warm-up run, a shared target dir,
  arms run in turn (A, B, C, ... each round).
- Times are rust-analyzer's own ("Generating SCIP finished"). In this run the bench's
  wall time was quantized to the 0.5 s poll interval of the runner, so it is not used
  here. The runner now waits on the process instead of sleeping, so later runs record
  wall time to about 0.3 s above rust-analyzer's own.

## Results (10 runs per arm)

| Arm | Settings | rust-analyzer min / median / stdev (s) | Peak RAM (GB) | Edges vs base | Verdict |
|---|---|---|---|---|---|
| base | rustup rust-analyzer 1.100.1 (2026-11-25), defaults | 7.10 / 7.30 / 0.15 | 1.12 | - | baseline |
| threads24 | `--num-threads 24` | 7.10 / 7.25 / 0.10 | 1.13 | same | within noise: no default |
| lru1024 | `RA_LRU_CAP=1024` | 7.20 / 7.30 / 0.13 | 1.12 | same | within noise: no default |
| lru8192 | `RA_LRU_CAP=8192` | 7.10 / 7.25 / 0.14 | 1.12 | same | within noise: no default |
| weekly | GitHub release 2026-12-07 (`0.3.3146`, ab4c80c6aa) | 3.70 / 3.80 / 0.11 | 1.19 | same | **1.9x faster: use it** |

"Edges vs base": every reference site in `refs.sqlite` (19,506) maps to the same
definition file and line. The weekly build writes the target into each symbol
(`lib/…`, `bench/bench/…`, `custom-build/…`), so the symbol strings all differ, and it
splits one symbol that 1.100.1 gave two definitions (4,778 symbols against 4,777; the
ADR-0092 step 4 duplicate case). The graph build reads definitions by location, so no
edge changes.

## Not yet known

- Whether the 1.9x holds on hyprzero, where the single-threaded per-file walk is a larger
  share of the run. The `--num-threads` and LRU knobs may also matter there (more
  dependency crates to prime). The desktop confirmation run answers both.
- Why the desktop run grew from 634 s to 19m18s. The new manifest fields
  (`ra_reported_secs`, `peak_rss_bytes`, version) on the next desktop run show it.
