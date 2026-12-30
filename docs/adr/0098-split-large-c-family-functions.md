# Split large C and C++ functions

Status: accepted
Date: 2026-12-29

## Context

A function over `max_chunk_lines` (100) is stored in pieces, so that the embedding, which holds about
6,000 characters, sees all of it. Python and GLSL did this. C, C++ and CUDA did not: the chunker had no
cut points, looked for a Python `block` as the body, and took the whole function as the signature. The
edge table of ADR-0060 already listed `split_block` for them.

In voro-engine, 415 of 18,117 C and C++ functions were longer than the embedding, and 22.9% of all
function text was in no embedding. The longest function has 4,320 lines.

## Decision

1. `_CFamilyChunker` splits a `function_definition` over the limit. `BraceBodyChunker` holds the body,
   signature and marker hooks that GLSL already had.
2. A statement that is itself too large (a main loop, a `try`, a lambda) is cut inside its block. A cut
   is made only before a statement of a block or a branch (`case`, `else`, `catch`), never inside a
   `for (...)` header.
3. The first piece stands for the function in the call graph. It has all calls and relationships, as in
   Python, and it is the only call target. `split_part` on the chunk, its metadata and its graph node is
   `function` or `method` on the first piece and `rest` on the others. Without it, the pieces of one
   function count as several functions, and the ADR-0060 rules do not see that a piece is a method.
   Each piece has the `parent_chunk_id` of the function, and the class or namespace `contains` the
   first piece only.
4. A graph lookup that starts from a later piece starts from the first piece (`function_node`). A search
   can return any piece, and its callers and callees are those of the function. This covers
   `find_connections`, `find_path`, the caller and callee hints, and the neighbours and subgraph of a
   search. Two large overloads in one file stay two symbols for a lookup by name.

## Consequences

- Unseen function text in voro-engine: 22.9% -> 1.5%. 514 functions give 2,127 pieces, 6% more chunks.
- The call links are the same as without the split, per function: none of 133,294 calls changed in
  voro-engine, none of 3,603 in cuda-link. Without `split_part`, 2,535 changed.
- A search with `chunk_type="function"` or `"method"` does not return a split function, as in Python.
- C and C++ projects need a full reindex.
- The effect on ranking is not measured: there is no golden set for a C++ project.
- Python pieces do not have rule 4: a lookup from a later piece finds no callers or callees, as before.
- Still cut: a function that is one huge value (a table in an initializer), and function templates (13 in
  voro-engine), which are `template` chunks. Rust functions are not split either (ADR-0070).
