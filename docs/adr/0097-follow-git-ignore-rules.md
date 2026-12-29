# Keep files that Git ignores out of the index

Status: accepted
Date: 2026-12-29

## Context

The indexer had a fixed list of ignored folder names and the `exclude_dirs` of each project. It did
not read `.gitignore`. In one project, two test tools wrote their runs into folders that Git ignores.
The status went to "STALE - 11350 added" half an hour after a full index, and 538 of these files were
code, against 646 indexed. An `exclude_dirs` entry fixes one folder name on one PC, and a re-index
that starts without the entry does not add it.

## Decision

1. `PathFilter` rejects a path that Git ignores. `search/git_ignore.py` asks Git
   (`git ls-files --others --ignored --exclude-standard --directory`) for the project and for each
   checked-out submodule.
2. The order of the rules stays: always-ignored folders, `exclude_dirs`, `include_dirs`, default
   names, and then Git. An include pattern re-admits an ignored path, as it does for a default name.
3. An `exclude_dirs` entry that starts with `!` keeps an ignored folder. For a folder inside another
   ignored one, the entry must be the path from the root. `"!*"` turns the rule off.
4. `Graph/*.tdgraph.json` stays in the index when Git ignores the `Graph` folder or the file itself.
   These exports exist only for this index (ADR-0062). In a folder that is ignored as a whole, such as
   a test run, they stay out.
5. A search does not start its automatic re-index when the new code files are at least 200 and at
   least half of the indexed ones, less the removed ones. It answers from the last index, without
   later edits, and names the new folders.
   `index_directory` accepts them.

## Reasons

- Git does the matching, so nested files, negations and global excludes are correct, and a tracked
  file is never dropped. A parser of our own would have to copy all of that.
- The `!` entry uses the list that each filter, snapshot and `project_info.json` already carries, so
  there is no new setting to pass through them.
- Without Git, outside a repository, or after a Git error, the filter works as before.

## Consequences

- `FILTER_SEMANTICS_VERSION` does not change. The ignored files read as removed, and the next normal
  re-index drops them.
- Each freshness check runs Git once, plus once for each checked-out submodule.
- A folder that is untracked but not ignored is still indexed. This includes a second checkout in
  such a folder, whose own `.gitignore` is not read. Point 5 is the guard for that case.
- A project that indexes generated files which Git ignores loses them until it gets a `!` entry.
