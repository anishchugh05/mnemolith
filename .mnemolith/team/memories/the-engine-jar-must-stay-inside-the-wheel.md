---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
confirmed: 2026-12-04 by Anish Chugh (suggested by Mender's rules)
files:
  - pyproject.toml@a6a01e2aa2c5
  - mnemolith/engine/mnemolith-engine.jar@d9ea2adaf5c7
---
The engine jar must stay inside the wheel and sdist: pyproject.toml lists it under hatch `artifacts` because *.jar is gitignored, and the release smoke test fails if the wheel lacks mnemolith/engine/mnemolith-engine.jar. Don't remove those artifacts lines.
