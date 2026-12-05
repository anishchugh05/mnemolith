---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
confirmed: 2026-12-05 by Anish Chugh (suggested by Claude Code)
files:
  - src/main/java/Main.java@c0cabf82e00e
---
Memories never change silently: every change is a logged event with a timestamp and a reason. The engine writes each memory to the append-only log with the id and timestamp it assigned, so a replay after restart rebuilds the exact same memories and histories. Changes to memory code in Main.java must keep that replay deterministic.
