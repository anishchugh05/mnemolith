---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
edited: 2026-12-08 by Anish Chugh (suggested by Claude Code)
confirmed: 2026-12-13 by Anish Chugh (suggested by Claude Code)
files:
  - mnemolith/engine.py@71ef1e9249f6
---
The engine records which version and which jar it was started from (the version plus a sha256 fingerprint of the jar, in ~/.mnemolith/engine.version). Newer wins: an AI tool's session or the dashboard restarts the engine Mnemolith started only when this install is a newer version than the one that started it (e.g. after `uv tool upgrade mnemolith`); `mnemolith start` or `setup` also restart it for the same version with a different jar (a development build). It never restarts onto an older version, and engines Mnemolith didn't start are left alone.
