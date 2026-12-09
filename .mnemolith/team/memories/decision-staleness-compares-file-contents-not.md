---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
edited: 2026-12-06 by Anish Chugh (suggested by Claude Code)
confirmed: 2026-12-08 by Anish Chugh (suggested by Claude Code)
files:
  - mnemolith/server.py#blob_hash@606c59405473
  - mnemolith/server.py#check_staleness@38dbbe6ec8c7
---
Decision: staleness compares file contents, not commits. Each linked file is stored as path@<git blob hash> (git hash-object), a whole .docx or .xlsx as path@c1-<hash of what it says> so saving it again unchanged doesn't flag, and a linked part of a file as path#symbol@<hash of that part>. recall re-hashes the linked files before every search. That catches uncommitted edits, ignores commits that didn't touch the file, and needs no git hooks.
