# Coding standards for review

A review of a change reads this file and applies each rule to the diff. A violation is a finding. The rules
here are judgement calls: a rule that a script can check goes into ruff, a pre-commit hook, the test-smell scan
(`scripts/scan_test_smells.py`) or a test, not into this file.

## A test for a fix fails on the code before the fix

A test that is also green without the fix proves nothing about it.

- Finding: the new assertion holds on the base branch too, and the test does not say that it guards a case
  that was already right.
- Finding: the test asserts only that a call returned. Several resolvers and lookups catch an error and give
  an empty result, so a broken fake also passes.

## A rule that links or accepts has a test with the nearest thing it must refuse

Much of this code decides that something counts: this call means that function, this chunk is a function, this
index fits the code. The worst fault of such a rule is to accept too much, and nothing reports that fault. The
nearest input is the one that has the same form and lacks the one fact that matters.

- Finding: a PR adds or widens such a rule, and no test gives it an input that it must refuse.
- Finding: the refused input in the test is far from the accepted one, and a nearer one exists.
- Evidence (PR #151, 2026-12-30): the rule that makes a C++ function template a node of the call graph also
  took `template <class T> constexpr bool small = ...;`, which is a variable.

## A lookup never answers for another symbol

When a name matches nothing, or more than one thing, the reply says so and gives candidates. It does not take
the nearest search hit. When a call can mean several functions, it is `ambiguous` and not `exact`.

- Finding: a fallback returns a symbol whose name is not the one that was asked for.
- Finding: a tie is broken by order, such as the first match or the first piece of a split function.
- Evidence (PR #130, 2026-12-28): `find_connections` and `find_path` took the nearest search hit and reported
  it under the name that was asked for.

## A change to chunks or links is measured on real projects, old against new

Tests show that the intended case works. They do not show what else moved. `tools/graph_diff.py` compares what
two versions of the code make of a project, without an index.

- Finding: a PR changes chunking, call resolution or a lookup, and its body has no old and new figures from at
  least one real project in that language.
- Finding: the figures show lost chunks or links, and the body does not say what they were.
- Evidence (PR #152, 2026-12-30): the first version of a faster lookup passed on the cases that it was written
  for. On one project it would have lost 4,749 links.

## A change to stored data says who must reindex

An index keeps the chunks and links of the code that made it. A fix in that code changes nothing for a project
until its next full reindex.

- Finding: a PR changes what is stored, and its `CHANGELOG.md` entry does not name the projects that need a
  reindex. An entry about a change at query time says "No reindex".
- Finding: new query code reads a new stored field and fails, or answers wrongly without a note, on an index
  that does not have the field yet.

## Code that reads source text handles bytes, byte order marks and line ends

Tree-sitter counts in bytes, Python and the embedding limit count in characters. Files on Windows can start with
a byte order mark (BOM) and have CRLF line ends. A parse-only repair must keep the length and the line ends of
the source, or each later position is wrong.

- Finding: a byte offset is used on a `str`, or a length in bytes is compared with a limit in characters.
- Finding: new code parses source text, and no test gives it a BOM or a letter outside ASCII.
- Evidence (PR #147, 2026-12-30): the call reader refused files with a BOM, and in one project 1,278 of 1,793
  calls were missing. PR #150, on the same day: a piece of a function was measured in bytes and cut too early.

## No lock and no wait in a destructor

The garbage collector can call `__del__` at any point, also in a thread that holds the lock that the destructor
needs. Close resources with an explicit call or a context manager.

- Finding: a `__del__`, or a `weakref` callback, takes a lock, joins a thread or closes a database.
- Evidence (commit de24ec80, 2026-12-24): `CodeIndexManager.__del__` closed its database, and CI runs stopped
  for 20 minutes.
