---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
confirmed: 2026-12-05 by Anish Chugh (suggested by Mender's rules)
files:
  - pyproject.toml@51c3279dc79f
  - mnemolith/engine/mnemolith-engine.jar@4d7b5ac478c0
---
The engine jar must stay inside the wheel and sdist: pyproject.toml lists it under hatch `artifacts` because *.jar is gitignored, and the release smoke test fails if the wheel lacks mnemolith/engine/mnemolith-engine.jar. Don't remove those artifacts lines.
