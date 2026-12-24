# Resolve call edges against every chunk in the graph, on every index pass

Status: accepted
Date: 2026-12-24

The graph builder found call targets only among the chunks of the current batch. In a
full index the batch is the whole project. In an incremental pass it is the changed
files, so two things went wrong:

- `remove_file_nodes` dropped the edges from unchanged files into a changed file, and
  nothing resolved those calls again. Only the bare-name edge was left. It reads as
  `ambiguous`, and `find_connections` hides it by default: callers disappeared.
- When a name had two definitions and the batch held one, the call got an `exact` edge
  to that one.

Two writers also put the same batch into the graph: `CodeIndexManager.add_embeddings`
per chunk, then `HybridSearcher.add_embeddings` for the batch. With hybrid search off
only the first ran, and no call was resolved at all.

## Decision

- **One writer per kind of edge.** `GraphIntegration.add_chunk` writes what a chunk
  states: its node, one bare-name edge per call, its relationships and its `contains`
  edge. `GraphIntegration.resolve_call_edges` is the only writer of resolved call edges.
  `IndexWriteStage.resolve_call_edges` runs it on both index paths, also when a pass only
  removed files, before the resolver tiers inject theirs.
- **Calls resolve among all chunk nodes**, sorted by file and start line, so the index
  history cannot decide which candidates survive `ambiguous_fanout_cap`.
- **Only callers whose result can differ are resolved again.** `CodeGraphStorage` records
  the nodes added and removed since the last resolve, and the call edges that went away
  with a removed callee (`take_node_changes`). From that:
  - A new chunk is resolved.
  - A definition that only moved inside its file (same kind and symbol, same count) needs
    no work: its cut-off edges are written back with the new chunk id.
  - A name whose set of definitions changed gets all its callers resolved again.
  - A caller cut off from a chunk that is really gone is resolved again.

  In a full index every chunk is new, so there is one code path.
- **The builder never drops or overwrites a tier's edge.** An edge with a
  `resolver_source` other than `scip` / `scip_macro` belongs to pyan, LibCST or LSP.
  Such an edge also follows a callee that only moved. ADR-0044 still holds: the tiers
  themselves run on incremental passes only when `inject_on_incremental` is set.

## Consequences

Checked by building the graph from scratch after each pass and comparing the call edges:

| | Passes | Different |
|---|---|---|
| This repo, chained random edits (move, drop, rename, copy a definition, delete a file) | 270 | 0 |
| hyprzero (96,297 chunks), 12 real commits replayed | 2 comparisons | SCIP edges only, see below |

A full index gives the same edge set as before for this repo. For hyprzero, 1,130 of
801,952 edges change target, all `ambiguous`: the sort now picks the capped candidates.

Time to resolve in one incremental pass:

| | Before: median / max | Now: median / max |
|---|---|---|
| This repo | 0.00 s / 0.43 s | 0.04 s / 0.65 s |
| hyprzero, 12 real commits | 11.5 s / 13.4 s | 7.5 s / 33.4 s |

The hyprzero median falls because `_RustUsePass._type_member` now parses the crates that
can hold an `impl` only when the type's own crate has no match. The maximum is a commit
that adds or removes a definition of `new`, which 14,482 chunks call: 17,000 to 20,000
callers are resolved again. 5 of the 12 commits cost more than 2 s extra.

- **Kept SCIP edges.** When a callee only moved, its SCIP edge moves with it. A full index
  would refuse it, because the edited file no longer matches the SCIP table, and fall
  back to a name guess. The kept edge is the better one.
- **Rust gap.** A call is not resolved again when only a `mod` or `use` line elsewhere
  changes what its path means. A full index repairs it.
- **Existing indexes.** An edge that an earlier incremental pass lost comes back when its
  caller is indexed again or its callee's name changes. A full reindex brings all of them
  back at once.

## Rejected

- **Resolve every stored call on every pass.** The simplest rule, but 38-74 s per pass on
  hyprzero.
- **Resolve every caller that lost an edge or uses a name in a changed file.** An edit near
  the top of a file moves all its definitions, so most of this work gives back the same
  edges: 382 callers for one two-line edit on hyprzero, against none now.
- **Drop the bare-name edges.** The 2-hop ego walk, `result_view` and `find_path` read
  them, so that changes ranking and needs its own benchmark.
