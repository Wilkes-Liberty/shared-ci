---
section: Fixed
---
Name the committed base and head SHAs used by changelog entry and lossless
checks. Structure and deleted-heading checks still read the worktree. An
uncommitted archive edit is not part of the entry comparison, and a dirty
worktree is not itself a failure.
