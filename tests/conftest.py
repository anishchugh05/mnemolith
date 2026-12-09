"""Tests marked `engine` start real engines and take several seconds, so `python -m pytest tests` skips them.
Run them with `python -m pytest tests -m engine` (the release checklist does)."""
import pytest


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
def never_the_real_port(monkeypatch):
    """No test uses the real engine's port (7380), here or in a subprocess it starts. engine.check_scratch refuses it
    for any run with the fake embedder, which most tests set; tests that start real engines choose their own port."""
    from mnemolith import config
    monkeypatch.setattr(config, "PORT", 17380)
    monkeypatch.setenv("MNEMOLITH_PORT", "17380")
