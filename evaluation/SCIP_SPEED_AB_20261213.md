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

## hyprzero (desktop)

2026-12-13. 28 logical CPUs, 32 GB RAM. hyprzero `b897bd294`, 5,804 `.rs` files.
`tools/scip_bench.py --runs 1`, one warm-up run, output under `logs/scip_bench/hyprzero`.
The MCP server was stopped; 16.5 GB of RAM was free at the start. One run per arm.

| Arm | rust-analyzer | Wall (s) | rust-analyzer clock (s) | Peak RAM (GB) | Symbols / refs | Multi-def symbols |
|---|---|---|---|---|---|---|
| base | rustup 1.100.0, defaults | 1017.6 | 779.7 | 20.22 | 59,130 / 1,016,151 | 421 |
| weekly | 0.3.3146, defaults | 436.2 | 430.2 | 20.60 | 60,222 / 1,016,151 | 32 |
| weekly_t28 | 0.3.3146, `--num-threads 28` | 221.3 | 215.6 | 20.62 | 60,222 / 1,016,151 | 32 |

- `weekly` is 2.3x faster than `base` by wall time and 1.8x by rust-analyzer's clock.
- `--num-threads 28` halves the weekly time again (one run). It made no difference on the
  laptop. It is not measured with rustup 1.100.0.

### Call graph: not the same

`base` equals the live table at all reference sites, and `weekly` equals `weekly_t28`.
`base` against `weekly`: 804,134 reference sites in both, and 10,825 have different
definition locations. In the terms of `_RustScipPass.decide`, 2,990 sites change outcome
(reference sites, so an upper bound for call edges):

| Change | Sites |
|---|---|
| `dup_def` to resolved (gain) | 2,107 |
| resolved to external (loss) | 879 |
| external to resolved | 4 |

The losses are calls into test support modules that several test targets include
(`mod common;`, `v5_support`, `support`). For 877 of 879, the weekly table has the same
definition under another target's prefix: references carry `test/words/common/...`, and
the definition carries the prefix of one other target only. Most are in
`crates/sound-report/tests/common/mod.rs` (483) and
`crates/processorman/tests/v5_support/mod.rs` (255).

So "the symbol format change does not change edges" is true for ripgrep and false for
hyprzero. The weekly table was not installed, and no full index pass was run.

### Diagnosis and digest fix

Cause: rust-analyzer PR #23173 (`f074879df4`, 2026-10-16) puts the cargo target into each
symbol, but `cli/scip.rs` still writes each file once, in one crate. A module that several
targets include is defined under the first target only. A 3 s repro (a package with
`tests/a.rs`, `tests/b.rs` and `tests/common/mod.rs`) loses `b`'s call with the weekly
build and keeps both with rustup 1.100.0. After renaming `a.rs` to `z.rs`, `z` loses its
call. rust-analyzer has no flag that turns the target prefix off.

Fix in the digest (`search/scip_refs.py`, `_share_definitions`): a symbol with no
definition takes the definitions of the same package, version and path under another
target. Symbols that have a definition are not changed. New manifest count: `shared_def`.

hyprzero weekly index, digested again with the fix (253 `shared_def` symbols), against
`base`:

| Change | Sites |
|---|---|
| `dup_def` to resolved (gain) | 2,107 |
| resolved to external (loss) | 2 |
| external to resolved | 4 |

The 6 remaining sites are one file that `#[path]` mounts twice in the same lib target
(`rudiment-runtime/tests/channel_clips/fixture.rs`). Each build keeps one mount: base
loses 3 sites, the weekly build 2. This case was there before the target change and is
not fixed here.

### The slow run

`base` took 1017.6 s, near the 1086.9 s of the run earlier that day, so that run was not a
one-off. The 2026-11-24 runs took 592 s and 634 s; since then the workspace grew from
5,435 to 5,804 files and from 915,853 to 1,016,151 refs, which is too little to explain
the time alone. Peak RAM is 20.2 GB, more than the 16.5 GB free at the start, so paging is
possible; the weekly arms had the same peak and were much faster. `base` also spent 238 s
after "Generating SCIP finished" (warm-up 216 s, weekly arms 6 s). The cause of that tail
is not known.

### Live table and full pass (weekly build kept)

`tools/scip_index.py --rust-analyzer D:\tools\ra-weekly\rust-analyzer.exe
--num-threads 28 --force`: 404 s wall, 397 s by rust-analyzer's clock, peak 19.3 GB,
60,222 functions (60,013 per target, 253 shared). The old table is kept in
`logs/scip_desktop_before/`. `tools/batch_index.py --mode force`: 98,955 chunks,
389 s, call graph 93,974 nodes / 688,709 edges.

```text
before (2026-12-13 11:09, rustup table):
[RUST_SCIP] resolved=176997 refused_external=326663 no_ref=71216 no_doc=13588 (140 files) multi=7027 dup_def=1712 stale_caller=0 stale_def=0 unmapped=10184
[RUST_SCIP_MACRO] candidates=116643 resolved=35410 refused_external=59745 no_ref=16238 no_doc=2944 multi=1099 dup_def=249 stale_caller=0 stale_def=0 unmapped=958
after (2026-12-13 22:29, weekly table with the digest fix):
[RUST_SCIP] resolved=178676 refused_external=326694 no_ref=71220 no_doc=13587 (140 files) multi=7027 dup_def=82 stale_caller=0 stale_def=0 unmapped=10185
[RUST_SCIP_MACRO] candidates=116665 resolved=35672 refused_external=59749 no_ref=16239 no_doc=2944 multi=1099 dup_def=4 stale_caller=0 stale_def=0 unmapped=958
```

Launcher menu 8 and 9 now use the weekly build and 28 threads through
`call_graph.rust_analyzer_path` and `call_graph.rust_analyzer_num_threads`.

## Not yet known

- Whether rustup 1.100.0 with `--num-threads 28` gets the speed with an unchanged call
  graph.
- What rust-analyzer 1.100.0 does in the time after "Generating SCIP finished".
