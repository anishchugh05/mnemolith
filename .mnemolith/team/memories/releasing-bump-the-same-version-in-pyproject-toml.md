---
mnemolith: 1
status: active
author: Anish Chugh
created: 2026-11-12
edited: 2026-12-13 by Anish Chugh (suggested by Claude Code)
files:
  - .github/workflows/release.yml@508d2b7e8453
---
Releasing: run `python scripts/bump_version.py X.Y.Z`, which sets the same version in pyproject.toml, mnemolith/__init__.py, server.json (both `version` and `packages[0].version`), the README tag line and, for a stable release only, the website footers (a pre-release leaves docs/*.html alone). Then run `uv lock` at the root: the script does not touch the root uv.lock and the release workflow does not check it (0.4.3 shipped with a stale one). Commit, then push a tag `vX.Y.Z`. The release workflow fails if any version disagrees with the tag. It publishes to PyPI by trusted publishing and, for a stable release only, to the MCP Registry by GitHub OIDC, so no tokens are needed.
