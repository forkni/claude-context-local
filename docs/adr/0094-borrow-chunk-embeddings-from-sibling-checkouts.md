# Borrow chunk embeddings from the other checkouts of the same git repository

Status: accepted
Date: 2026-11-29

A git worktree of an indexed repository is a project of its own, with its own
model directory and its own chunk-embedding cache. Its first index embedded
every chunk again, although the embedding documents are almost all the same:
the cache key is a hash of the embedding document, and the document holds the
repo-relative path, not the absolute one. On hyprzero (85,123 chunks, three
indexed worktrees) 98.9% to 99.1% of each worktree's cache keys are in the
main checkout's cache, and one embedding pass costs about 3.5 minutes of GPU.

A project now **borrows**: its **checkout family** is the main checkout and the
linked worktrees of one repository, and the cache of each other member, indexed
with the same model and dimension, is a **cache lender**.

- **Two passes.** `embed_chunks` looks every chunk up in the project's own
  cache first. With 512 or more misses (`_LENDER_MIN_MISSES`) it calls
  `ChunkEmbeddingCache.borrow` once with all missed keys. Below that the GPU is
  faster than reading a lender, so a small incremental update reads nothing.
- **Read-only.** A lender file is read whole and never written. Its writer
  replaces it with `os.replace`, so a reader gets the old file or the new one.
  On Windows that replace fails with `PermissionError` while a reader has the
  file open (about 0.3 s for 320 MB), so `save` tries again for up to one
  second before it gives up and logs a warning.
  A lender with another model, dimension or provenance, or a damaged one, is
  skipped.
- **Copied.** A borrowed vector goes into the project's own cache and is saved
  with it, so the next run needs no lender. The vectors are bit-identical to
  the lender's: no ranking moves and no canon re-pin is needed.
- **Found from git's own files** (`search/cache_lenders.py`), with no `git`
  process: `.git`, `worktrees/<name>/gitdir` and `commondir`. The main checkout
  is asked first. A submodule is not in its parent's family.
- **Setting.** `embedding.chunk_cache_borrow`, default on.

**An index clear blocks one borrow.** `clear_index` deletes the project's
cache because it is the way to discard suspect vectors. Borrowing would copy
99% of them straight back, so the clear leaves
`chunk_cache_no_borrow.marker` in the index directory. While the marker
exists nothing is borrowed; the save of the next full pass removes it. Known
limit: deleting a whole project removes its model directory, marker included,
so a later index of that path borrows again. `CodeIndexManager.clear_index`
(recovery and force reindex) keeps the cache on purpose and leaves no marker.

## Considered options

The research that prompted this proposed one cache file for all projects.

| Option | Concurrent index runs | Size limit | Existing files |
|---|---|---|---|
| Borrow from lenders (chosen) | Safe with no lock: one writer for each file | Unchanged: each project prunes its own file | Used as they are |
| One global file for each model | Needs a file lock: the last writer wins today, and all writers share one `.tmp` name | A full pass prunes to its own keys, so a new policy is needed to keep other projects' entries | Need a migration |

Concurrency decided it: several sessions index worktrees of one repository at
the same time, and the cache has no lock by design.

Measured on the real hyprzero files (2026-11-29, `tmp/hz_borrow_probe.py`): a
cache that starts empty borrows 78,453 of the 79,147 keys of the `qa-main`
worktree from the main checkout in 0.48 s, and all 79,147 with the other
worktrees as lenders.
