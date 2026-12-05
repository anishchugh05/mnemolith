---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
confirmed: 2026-12-05 by Anish Chugh (suggested by Claude Code)
files:
  - scripts/build_engine.py@4cd70ba6580d
  - .gitignore@fbfc5d1d3d6c
  - src/main/java/Main.java@c0cabf82e00e
  - mnemolith/engine/mnemolith-engine.jar@4d7b5ac478c0
---
The engine source is src/main/java/Main.java, but the Python package runs the prebuilt jar mnemolith/engine/mnemolith-engine.jar. After changing Main.java, rebuild it with `python scripts/build_engine.py` (needs a JDK) and commit the jar, or the change never reaches users. *.jar is gitignored except this one file.
