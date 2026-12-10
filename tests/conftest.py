"""Tests marked `engine` start real engines and take several seconds, so `python -m pytest tests` skips them.
Run them with `python -m pytest tests -m engine` (the release checklist does)."""
import os

import pytest

# Every pytest run is a scratch run (engine.scratch_run): anything a test, or a subprocess it starts, does that reaches
# the real home or the real engine port (7380) is refused. Set before mnemolith is imported, so it holds at import time.
os.environ["MNEMOLITH_SCRATCH"] = "1"

from mnemolith import config as _config  # noqa: E402

_IMPORT_HOME = _config.HOME  # the real home, before any test changes it


def pytest_configure(config):
    config.addinivalue_line("markers", "engine: starts real engines (slow); run with -m engine")


def pytest_collection_modifyitems(config, items):
    if "engine" in (config.option.markexpr or ""):  # the person chose whether to run them (-m engine / "not engine")
        return
    skip = pytest.mark.skip(reason="starts real engines; run with -m engine")
    for item in items:
        if "engine" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def no_real_claude_desktop(tmp_path_factory, monkeypatch):
    """Claude Desktop's files are never the real ones: Mnemolith reads its extension list (connect.
    claude_desktop_extension) next to claude_desktop_config.json, from the server's recall and remember too, and the
    real one on a developer's Mac may list the Mnemolith extension. Tests that need Desktop's files patch
    claude_desktop_config again, to their own tmp folder."""
    from mnemolith import connect
    folder = tmp_path_factory.getbasetemp() / "no-claude-desktop" / "Claude"
    monkeypatch.setattr(connect, "claude_desktop_config", lambda: folder / "claude_desktop_config.json")


@pytest.fixture(autouse=True)
def no_real_claude_code(tmp_path, monkeypatch):
    """Claude Code's files are never the real ones: connect.claude_code_entry reads them (CLAUDE_CONFIG_DIR moves
    .claude.json, settings and plugins; the managed folder is a system path), and the real ones on a developer's
    machine list Mnemolith. Tests that need them write their own under CLAUDE_CONFIG_DIR."""
    from mnemolith import connect
    base = tmp_path / "no-claude-code"  # per test: one test's CLAUDE.md is never another's
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(base / "config"))
    monkeypatch.delenv("CLAUDE_CODE_PLUGIN_CACHE_DIR", raising=False)
    monkeypatch.setattr(connect, "claude_managed_dir", lambda: base / "managed")


class _NoEngine:
    """server.db() in a test that gives none of its own: no project has a recorded folder (a GET of
    mnemolith:repo:<project> answers "none"), and anything else fails as a stopped engine does. Since the
    false-deleted fix a failed folder lookup is an error, never "no folder", so tests that stand in only for
    server.run need this answer to check files in the folder they pass, as before."""

    def get(self, key):
        from mnemolith import server
        if key.startswith(server.REPO_KEY):
            return None
        raise _down()

    def __getattr__(self, name):
        raise _down()


def _down():
    import redis
    return redis.ConnectionError("no engine in this test")


@pytest.fixture(autouse=True)
def no_engine_by_default(monkeypatch):
    """server._db is _NoEngine unless a test sets server.db or server._db itself (those win: they run later)."""
    from mnemolith import server
    monkeypatch.setattr(server, "_db", _NoEngine())


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def session_port() -> int:
    """One free port for this pytest run, never the real engine's (7380). A fixed port here let two runs at once
    reach each other's engines and hang."""
    from mnemolith import engine
    port = _free_port()
    while port == engine.DEFAULT_PORT:
        port = _free_port()
    return port


@pytest.fixture(autouse=True)
def never_the_real_port(monkeypatch, session_port):
    """No test uses the real engine's port (7380), here or in a subprocess it starts. engine.check_scratch refuses it
    for any run with the fake embedder, which most tests set; tests that start real engines choose their own port."""
    from mnemolith import config
    monkeypatch.setattr(config, "PORT", session_port)
    monkeypatch.setenv("MNEMOLITH_PORT", str(session_port))


def _home_paths(modules, home):
    """(module, name, path) for every module-level pathlib.Path in modules that is home or under it."""
    from pathlib import Path
    found = []
    for module in modules:
        for name, value in list(vars(module).items()):
            if isinstance(value, Path) and (value == home or home in value.parents):
                found.append((module, name, value))
    return found


def _audit():
    """Asserts that no module-level Path in the modules that touch the home is still in a real home (the import-time
    one, or the account's from the OS). the scratch_home fixture runs it last, and
    hands it out as the scratch_audit fixture so tests/test_scratch_guard.py can run it on a planted path."""
    from mnemolith import config, engine, javart, mender, server, team
    real = [_IMPORT_HOME]
    try:
        real += engine._real_homes()
    except engine.EngineError:
        pass  # the OS can't say; check_scratch refuses then too
    left = [f"{m.__name__}.{n} = {p}" for folder in real
            for m, n, p in _home_paths((config, mender, javart, engine, team, server), folder)]
    assert not left, f"still in a real home after the scratch home was set: {left}"


@pytest.fixture
def scratch_audit():
    return _audit


@pytest.fixture
def scratch_home(tmp_path, monkeypatch):
    """For tests that start a real engine or reach engine.client: a scratch Mnemolith home and a free port, with
    every path made from the real home moved into it. Returns (home, port).

    It finds the paths itself rather than listing them: every Path in config, and every copy of one that another
    module took at import time (mender.SETTINGS_FILE, javart.JAVA_DIR), that is the home or under it is rebased onto
    the scratch home. Then the audit checks that no module-level Path in the modules that touch the home is
    still in a real home, so a path added later that this misses fails here, not on a developer's real folder."""
    import sys
    from mnemolith import config
    home = tmp_path / "home"
    port = _free_port()
    monkeypatch.setenv("MNEMOLITH_HOME", str(home))
    monkeypatch.setenv("MNEMOLITH_PORT", str(port))
    monkeypatch.setattr(config, "CUSTOM_HOME", True)
    monkeypatch.setattr(config, "PORT", port)
    loaded = [m for name, m in list(sys.modules.items()) if name.startswith("mnemolith") and m is not None]
    for module, name, path in _home_paths(loaded, _IMPORT_HOME):
        monkeypatch.setattr(module, name, home / path.relative_to(_IMPORT_HOME))
    _audit()
    return home, port
