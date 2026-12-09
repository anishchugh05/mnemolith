"""Where Mnemolith keeps things, and how to reach the engine. All settings are optional."""
import os
from pathlib import Path


def _env(*names: str, default: str = "") -> str:
    """First set environment variable among names. Each MNEMOLITH_* setting also accepts the names from before
    the rename (AETHER_*, and MEMORY_* from before that), so existing setups keep working."""
    names = [n for name in names for n in (name, name.replace("MNEMOLITH_", "AETHER_", 1))]
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


# Everything lives under one folder: the engine's data, its log, and the downloaded embedding model.
HOME = Path(_env("MNEMOLITH_HOME", default=str(Path.home() / ".mnemolith"))).expanduser()
CUSTOM_HOME = bool(_env("MNEMOLITH_HOME"))
DATA_DIR = HOME / "data"
LOG_FILE = HOME / "engine.log"
PID_FILE = HOME / "engine.pid"
STAMP_FILE = HOME / "engine.version"  # which engine file the running engine was started from
MODELS_DIR = HOME / "models"

# Where people can reach us when something goes wrong (the website's contact form).
CONTACT_URL = "https://mnemolith.dev/install.html#contact"

# The engine listens on this machine only. The port is deliberately not Redis's 6379, so Mnemolith
# never collides with a real Redis you may already run.
HOST = _env("MNEMOLITH_HOST", "MEMORY_HOST", default="127.0.0.1")
PORT = int(_env("MNEMOLITH_PORT", "MEMORY_PORT", default="7380"))

# Which AI tool this server is running for (recorded with every memory it saves).
SOURCE = _env("MNEMOLITH_SOURCE", "MEMORY_SOURCE", default="unknown")
MODEL = _env("MNEMOLITH_MODEL", "MEMORY_MODEL", default="sentence-transformers/all-MiniLM-L6-v2")
FAKE_EMBEDDER = _env("MNEMOLITH_EMBEDDER", "MEMORY_EMBEDDER") == "fake"  # testing only, needs no download
# Existing memories at least this similar to a newly saved one are shown to the AI to judge.
# Low on purpose: in calibration, "we use Postgres" vs "we migrated to MySQL" scored only 0.30.
RELATED_SIMILARITY = float(_env("MNEMOLITH_RELATED_SIMILARITY", "MEMORY_RELATED_SIMILARITY", default="0.25"))
# How similar an existing memory (personal or team) must be for remember to flag it as a possible duplicate of
# the fact it just saved. It flags rather than refuses, because duplicate and different-fact scores overlap: in
# README.md's calibration table ("Similarity can't detect contradictions, so the AI judges"), duplicates scored
# 0.73 and 0.92, a contradiction (not a duplicate) 0.94 and a related-but-different pair 0.34. A bar that
# refused would also refuse real new facts. The AI reads the flagged memory and retires the new copy if it says
# the same thing. Near-identical text (>= 0.97) is merged by the engine instead.
SAME_FACT_SIMILARITY = float(_env("MNEMOLITH_SAME_FACT_SIMILARITY", "MEMORY_SAME_FACT_SIMILARITY", default="0.5"))


def no_terminal() -> bool:
    """Whether the person may have no terminal (Claude Desktop's extension sets MNEMOLITH_NO_TERMINAL=1), so
    messages say what to do in plain words instead of naming commands (see hints.py)."""
    return _env("MNEMOLITH_NO_TERMINAL").strip().lower() in ("1", "on", "true", "yes")


def from_extension() -> bool:
    """Whether this server was started by Claude Desktop's Mnemolith extension (its manifest sets
    MNEMOLITH_EXTENSION=1). A claude-desktop server without it is an entry in claude_desktop_config.json."""
    return _env("MNEMOLITH_EXTENSION").strip().lower() in ("1", "on", "true", "yes")


def project_override() -> str:
    return _env("MNEMOLITH_PROJECT", "MEMORY_PROJECT")


def repo_override() -> str:
    """The project folder, when the AI tool says where it is (Cursor passes ${workspaceFolder}).
    Ignored if the tool didn't fill in the placeholder."""
    value = _env("MNEMOLITH_REPO", "MEMORY_REPO")
    return "" if "${" in value else value


# Settings people choose (as opposed to environment variables): Mender on or off, for now.
SETTINGS_FILE = HOME / "settings.json"


def mender_enabled() -> bool:
    """Whether Mender (drafted fixes for stale memories) is on. MNEMOLITH_MENDER=on/off overrides the saved
    setting, which `mnemolith setup` asks about and `mnemolith mender on|off` changes."""
    import json
    env = _env("MNEMOLITH_MENDER").strip().lower()
    if env in ("1", "on", "true", "yes"):
        return True
    if env in ("0", "off", "false", "no"):
        return False
    try:
        settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return bool(settings.get("mender")) if isinstance(settings, dict) else False
    except (OSError, ValueError):
        return False


def team_repos() -> list:
    """The repos whose team memory this person chose to use (`mnemolith team init`), as folder paths."""
    import json
    try:
        settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        repos = settings.get("team") if isinstance(settings, dict) else None
        return [p for p in repos if isinstance(p, str)] if isinstance(repos, list) else []
    except (OSError, ValueError):
        return []
