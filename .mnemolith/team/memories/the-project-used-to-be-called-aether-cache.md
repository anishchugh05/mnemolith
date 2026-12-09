---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
confirmed: 2026-12-08 by Anish Chugh (suggested by Mender's rules)
files:
  - mnemolith/config.py@ac7944a040cb
  - mnemolith/legacy.py@15053e37b52b
  - memory_mcp/server.py@7beb8722aa8b
---
The project used to be called Aether Cache. Backward compatibility is deliberate and must be kept: every MNEMOLITH_* env var also accepts AETHER_* and older MEMORY_* names (config._env), legacy.py moves ~/.aether-cache to ~/.mnemolith once, memory_mcp/server.py keeps old `python memory_mcp/server.py` setups working, and the release still builds the final legacy/aether-cache package.
