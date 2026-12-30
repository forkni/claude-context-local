# Split large C, C++ and Rust functions

Status: accepted
Date: 2026-12-29 (Rust added 2026-12-30)

## Context

A function over `max_chunk_lines` (100) is stored in pieces, so that the embedding, which holds about
6,000 characters, sees all of it. Python and GLSL did this. C, C++ and CUDA did not: the chunker had no
cut points, looked for a Python `block` as the body, and took the whole function as the signature. The
edge table of ADR-0060 already listed `split_block` for them.

In voro-engine, 415 of 18,117 C and C++ functions were longer than the embedding, and 22.9% of all
function text was in no embedding. The longest function has 4,320 lines.

## Decision

1. `_CFamilyChunker` splits a `function_definition` over the limit, also one inside a `template <...>`.
   `BraceBodyChunker` holds the body, signature and marker hooks that GLSL already had.
2. A statement that is itself too large (a main loop, a `try`, a lambda) is cut inside its block. A cut
   is made only before a statement of a block or a branch (`case`, `else`, `catch`), never inside a
   `for (...)` header. A statement must start its line, because the lines are in the chunk id: two
   pieces of one line would have the same one, and a full reindex fails on that.
3. The first piece stands for the function in the call graph. It has all calls and relationships, as in
   Python, and it is the only call target. `split_part` on the chunk, its metadata and its graph node is
   `function` or `method` on the first piece and `rest` on the others. Without it, the pieces of one
   function count as several functions, and the ADR-0060 rules do not see that a piece is a method.
   Each piece has the `parent_chunk_id` of the function, and the class or namespace `contains` the
   first piece only.
4. A graph lookup that starts from a later piece starts from the first piece (`function_node`). A search
   can return any piece, and its callers and callees are those of the function. This covers
   `find_connections`, `find_path`, the caller and callee hints, and the neighbours and subgraph of a
   search. Two large overloads in one file stay two symbols for a lookup by name. The centrality score
   of a later piece is that of the first.
5. The lookups of rule 4 also start from the first piece in Python, with these differences:
   - Python pieces have no `split_part`. Only a first piece has calls, so a piece belongs to the last
     piece of that file and symbol before it that has any. This also tells a large getter from its
     setter, except when the later of the two calls nothing: it then shows the calls of the earlier one.
     No such pair is in five indexed projects; a mark on Python pieces would need a reindex of all.
   - The neighbours that a search adds stay those of the piece itself. With those of the first piece,
     recall@10 on the 193-query golden set fell by 0.014 (95% CI -0.023 to -0.004). Without that part,
     every query gives the same result as before.
   - A later piece keeps its own centrality score. In five indexed projects, none lost ranking boost for it.
6. Rules 1 to 4 also hold for Rust. `SplitFunctionChunker` has the shared part. A piece can start at
   any statement of a block, a `match` arm or an `else`, not between an attribute or a comment and
   what is under it. The first piece also has the docs, attributes and signature (ADR-0095) and
   their lines, because SCIP finds a definition by the line of its name (ADR-0092). Several large
   functions of one name are several candidates, not one.

## Consequences

- Unseen function text in voro-engine: 22.9% -> 1.2%. 552 functions give 5,870 pieces, 13% more chunks.
  The server sizes the pieces by the functions of the project (`sizing_mode: adaptive`), so they are
  smaller than the fixed 3,000 characters: about 1,150. The first version of this record had the
  figures for the fixed size (1.5%, 2,127 pieces, 6%).
- The call links are the same as without the split, per function: none of 133,294 calls changed in
  voro-engine, none of 3,603 in cuda-link. Without `split_part`, 2,535 changed.
- A `template` chunk is no node of the call graph, but the pieces of a split one are. The 13 large
  function templates of voro-engine give 1,351 calls that were missing, and 55 calls bind anew: 49 had
  no target, 2 lost their `exact` tag because a second function now has the name.
- A search with `chunk_type="function"` or `"method"` does not return a split function, as in Python.
- C and C++ projects need a full reindex.
- The effect on ranking is not measured for C++: there is no golden set for a C++ project.
- Rust, measured in hyprzero: unseen function text 4.7% -> 0.06%. 1,952 functions give 9,833 pieces, 9%
  more chunks in Rust files. None of 797,574 graph edges changed, per function, and none of 1,186,336
  without a SCIP table. Rust projects need a full reindex.
- The frozen 40-query set of hyprzero shows no proven loss: MRR 0.533 -> 0.521 (95% CI of the change -0.040
  to +0.016), recall@5 0.617 -> 0.667, recall@10 0.762 both times. Its answers are functions of 6 to 120
  lines, so it does not measure the gain for large ones. A search takes 2% to 8% longer.
- Still cut: a function that is one huge value (a table in an initializer, a macro call), and one that
  stays whole because two of its pieces would have the same lines (none in voro-engine or hyprzero).
