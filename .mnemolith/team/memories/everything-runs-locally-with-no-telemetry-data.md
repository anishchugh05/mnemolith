---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
confirmed: 2026-12-13 by Anish Chugh (suggested by Claude Code)
files:
  - mnemolith/config.py@edb02cc92dff
  - mnemolith/javart.py@69f12bcdfa6e
---
Everything runs locally with no telemetry. Data lives under ~/.mnemolith (MNEMOLITH_HOME overrides it): the engine data, its log and pid, the downloaded embedding model (all-MiniLM-L6-v2, about 90 MB on first use) and a private Java from Adoptium if none is installed. The first start can take a minute while these download.
