# Link Rust traits to their implementations

Status: accepted
Date: 2026-12-31

## Context

A call through a trait (`storage.accept(..)` on a `&mut impl Storage`) leads to the trait's method.
Nothing led from there to the method that runs, so a method that is only called through a trait
showed no caller. In hyprzero, `DocumentProject.accept_with_locations` looked unused although three
places call `ProjectStorage::accept_with_locations`.

The `implements` link of an `impl` ended at the trait's bare name. A query for a trait reads bare-name
links only when no other symbol has the name, so the trait `Service`, one of 17 symbols of that name,
showed none of its three implementations.

A trait method without a body had no chunk. The call that a SCIP table resolves to it had no target.

## Decision

1. A function without a body in a trait is a chunk of type `method`. In an `extern` block it is not.
2. After the calls are resolved, `search/rust_trait_links.py` finds the trait of each `impl` through the
   use paths (ADR-0091). One trait found: the `implements` link moves to its chunk. A trait of another
   crate, an unknown path or several traits: the link stays at the bare name.
3. Each method of the trait gets a `calls` link to the method of the `impl` with its name, with
   `resolver_source="trait_impl"`.
4. An incremental index links only the new `impl` blocks and those of a new trait. The link keeps its
   bare name in `original_target`, so it returns to that name when the trait's file is indexed again.

The pass needs `call_graph.rust_use_paths`, which is on by default.

## Reasons

- With a `calls` link, `find_connections` and `find_path` follow a trait call without a special case.
  The trait's method shows as the direct caller, and the callers through the trait as indirect ones, so
  a reader sees that the call can also run another implementation.
- `overrides` links would say the same, but each query would have to read them backwards.
- A match by name alone would link `impl fmt::Display` to a project trait `Display`.

## Consequences

- A caller through a trait can reach every implementation of it, also the ones that this caller never
  uses. Static analysis cannot tell them apart.
- A change to a re-export in a third file is seen when the file with the `impl` or the trait is indexed
  again, or in a full index (as in ADR-0096).
- Implementations that a macro or a `derive` writes are not linked. Neither are supertraits.
- An existing index needs a full reindex.
