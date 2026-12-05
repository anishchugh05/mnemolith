---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
edited: 2026-11-23 by Anish Chugh (suggested by Claude Code)
confirmed: 2026-12-05 by Anish Chugh (suggested by Claude Code)
files:
  - mnemolith/server.py#blob_hash@1d00eb2f3607
  - mnemolith/server.py#check_staleness@e85818774368
---
Decision: staleness compares file contents, not commits. Each linked file is stored as path@<git blob hash> (git hash-object), and a linked part of a file as path#symbol@<hash of that part>. recall re-hashes the linked files before every search. That catches uncommitted edits, ignores commits that didn't touch the file, and needs no git hooks.
