# Rust chunks start at the item's attributes and doc comments

Status: accepted
Date: 2026-12-23

The Rust grammar makes `#[test]`, `#[derive(..)]` and `///` comments siblings of
the item below them, not part of it. A chunk started at the item node, so that
text went into the `module_preamble` run above it, or nowhere: a later run of
comments only is dropped as boilerplate. On hyprzero (5,372 Rust files) this gave
thousands of chunks that hold only `#[test]`, identical to the others in their file,
and 8,280 comment lines in no chunk.

A Rust chunk now starts at the first attribute or comment that belongs to its
item:

- Every outer attribute above the item, with what lies between, also across blank
  lines: Rust binds it the same way.
- Comments (`//`, `///`, `/* */`) on top of those, up to the first blank line.
- Not inner docs (`//!`, `/*!`) or `#![..]`, which belong to the file or module,
  and not a comment on the line where the previous item ends.

The hook is `LanguageChunker._leading_item_nodes`, empty for every other language.
Metadata, calls and complexity still come from the item node alone. A preamble run
is classified before the item takes its nodes, so a section comment that was
stored because of the attribute below it stays stored.

## Consequences

Old against new chunker on all hyprzero Rust files at `9ac543a12`:

| | Old | New |
|---|---|---|
| Chunks | 102,944 | 86,706 |
| `module_preamble` chunks | 23,080 | 6,842 |
| Comment lines in no chunk | 8,280 | 1,063 |
| Items, calls, relationships | 79,864 items | identical |
| Redundant copies of a vector (whole index) | 8,076 | 27 |

Search, 40 questions on a hyprzero worktree, same questions and commit, two identical
runs per side. The bar was set before the run: no paired 95% interval fully below 0.

| | Old | New | Difference (95% interval) |
|---|---|---|---|
| MRR | 0.607 | 0.604 | -0.003 (-0.080 to +0.076) |
| Recall@10 | 0.792 | 0.804 | +0.013 (-0.038 to +0.075) |
| Recall@20 | 0.800 | 0.813 | +0.013 (-0.038 to +0.075) |

The bar passed. This shows no large loss; it does not show better ranking. The change
is accepted for the stored text and the smaller index. The call graph has the same
node and edge counts.

- **Start lines move** for 33,073 of 79,864 items, and with them the chunk ids.
  SCIP and parent lookups test whether a line is inside a span, so they hold.
  `_RustUsePass._in_spans` compared the start line with module holes and would
  have made a documented inline `mod foo` a member of its parent module; it now
  compares the end line, which does not move.
- `include_signatures` skips the leading comments and attributes.
- **Rust projects need one full reindex** (`incremental=False`). There is no
  `INDEX_VERSION` bump, as in ADR-0037. Other languages are unchanged.

## Rejected

- **Only drop attribute-only chunks.** Smaller, but the attribute and comment
  text would not be searchable with the item.
- **Copy comments into `docstring` metadata, as ADR-0087 does for C-family.** It
  feeds 300 characters to the embedder and nothing to the chunk text, and leaves
  the attributes unsolved.
