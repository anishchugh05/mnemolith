"""The open_dashboard tool (server.open_dashboard, ui.start / ui.serve / ui.in_background / ui.open_in_browser) and
the engine version rule (engine.needs_upgrade, read_stamp, version_key, _note_upgrade, flipping).

The version rule: the stamp says "<version> <jar fingerprint>"; a stamp with no version (0.4.5 and earlier) counts
as older than any stamp with one. An AI tool's session or the dashboard restarts the engine only for a strictly newer
version; `mnemolith start` and `setup` also restart the same version from another engine file; nothing restarts it
to go to an older version. An older install restarting the engine again soon after this one replaced it is a flip,
which recall tells the user about once.

These need no engine, no Java and no network, except the one test marked `engine`, which starts a real engine on a
scratch home and a free port (run with `python -m pytest tests -m engine`).
"""
import asyncio
import json
import os
import re
import shlex
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

import mnemolith
from mnemolith import cli, config, engine, hints, server, ui

ADDRESS = re.compile(r"http://127\.0\.0\.1:(\d+)/#token=([\w-]+)")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def get(url: str, token: str):
    port = ADDRESS.search(url).group(1)
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/projects", headers={"X-Mnemolith-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    monkeypatch.delenv("AETHER_NO_TERMINAL", raising=False)


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")


def says_no_command(text: str) -> bool:
    """The same words as tests/test_desktop_prep.py's NO_TERMINAL_WORDS."""
    low = text.lower()
    return not any(word in low for word in ("terminal", "`mnemolith ", "mnemolith doctor", "git add", "commit"))


# ---------- the version rule ----------

class Installs:
    """One engine on one computer, shared by installs of different versions. `probe`, `running_pid`, `stop` and
    starting java are stand-ins; the stamp file and the start lock are real files in a tmp home."""

    def __init__(self):
        self.running = False
        self.pid = 1000
        self.starts = []  # each command this install started the engine with
        self.stops = 0

    def probe(self):
        return "ours" if self.running else None

    def running_pid(self):
        return self.pid if self.running else None

    def stop(self):
        self.running = False
        self.stops += 1
        return "Engine stopped."

    def popen(self, command, **kwargs):
        self.starts.append(command)
        self.running = True
        self.pid += 1

        class Process:
            pid = self.pid

            @staticmethod
            def poll():
                return None

        return Process()

    def started_by_another(self, stamp: str):
        """Another install (another version, or the same version from another engine file) starts the engine."""
        self.running = True
        self.pid += 1
        config.PID_FILE.write_text(str(self.pid), encoding="utf-8")
        config.STAMP_FILE.write_text(stamp, encoding="utf-8")


OURS = "ours0000ours0000"
OLD_STAMP = "0123456789abcdef"  # what 0.4.5 and earlier write: only the jar's fingerprint


@pytest.fixture
def installs(tmp_path, monkeypatch, terminal):
    home = tmp_path / "home"
    home.mkdir()
    for name, value in (("HOME", home), ("STAMP_FILE", home / "engine.version"), ("PID_FILE", home / "engine.pid"),
                        ("LOG_FILE", home / "engine.log"), ("DATA_DIR", home / "data")):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config, "CUSTOM_HOME", True)
    monkeypatch.setattr(engine, "__version__", "0.5.0")
    monkeypatch.setattr(engine, "_fingerprint", OURS)
    jar = tmp_path / "mnemolith-engine.jar"
    jar.write_bytes(b"not really a jar")
    monkeypatch.setattr(engine, "JAR", jar)
    world = Installs()
    monkeypatch.setattr(engine, "probe", world.probe)
    monkeypatch.setattr(engine, "running_pid", world.running_pid)
    monkeypatch.setattr(engine, "stop", world.stop)
    monkeypatch.setattr(engine, "_java_or_download", lambda: "java")
    monkeypatch.setattr(engine, "_migrate_old_data", lambda: None)
    monkeypatch.setattr(engine.subprocess, "Popen", world.popen)
    monkeypatch.setattr(server, "_flip_told", False)
    return world


def strictly_rising(order):
    keys = [engine.version_key(v) for v in order]
    return all(a < b for a, b in zip(keys, keys[1:]))


def test_the_next_releases_sort_in_order():
    # Anish: the next release is 0.5.0b1
    assert strictly_rising(["0.4.5", "0.5.0b1", "0.5.0b2", "0.5.0rc1", "0.5.0"])


def test_versions_sort_the_way_releases_go():
    assert strictly_rising(["0.4.5", "0.5.0.dev1", "0.5.0.dev2", "0.5.0a1", "0.5.0alpha2", "0.5.0b1.dev1", "0.5.0b1",
                            "0.5.0b2", "0.5.0rc1.dev1", "0.5.0rc1", "0.5.0", "0.5.0.post1.dev1", "0.5.0.post1",
                            "0.5.0.post2", "0.5.1", "0.9", "0.10.0", "1!0.1"])
    # Codex's two cases
    assert engine.version_key("0.5.0rc1.dev1") < engine.version_key("0.5.0rc1")
    assert engine.version_key("0.5.0alpha1") < engine.version_key("0.5.0alpha2")
    assert engine.version_key("0.5.0alpha2") == engine.version_key("0.5.0a2")
    assert engine.version_key("1.0-1") == engine.version_key("1.0.post1")
    assert engine.version_key("0.5.0+local.build") == engine.version_key("0.5.0")
    assert engine.version_key("0.5") == engine.version_key("0.5.0") == engine.version_key("v0.5.0")
    assert engine.version_key("0.5.0.dev") < engine.version_key("0.5.0")
    assert engine.version_key("0.10") > engine.version_key("0.9.9")
    for nothing in (None, "", "garbage", "abcdef0123456789"):
        assert engine.version_key(nothing) < engine.version_key("0.0.1"), nothing


def test_reading_a_stamp_never_fails(installs):
    stamp = config.STAMP_FILE
    assert engine.read_stamp() == (None, "")  # no stamp at all
    for text, expected in (("", (None, "")), ("  \n", (None, "")), (OLD_STAMP + "\n", (None, OLD_STAMP)),
                           ("0.5.0 " + OURS, ("0.5.0", OURS)), ("0.6.0 extra " + OURS, ("0.6.0", OURS))):
        stamp.write_text(text, encoding="utf-8")
        assert engine.read_stamp() == expected, text
    stamp.write_bytes(b"\xff\xfe\x00 \x80")  # garbled: read, compared as an unreadable version, no error
    version, fingerprint = engine.read_stamp()
    assert isinstance(version, str) and isinstance(fingerprint, str)
    installs.running = True
    assert engine.needs_upgrade() is True and engine.newer_engine() is None  # unreadable counts as older
    stamp.unlink()
    stamp.mkdir()  # not even a file
    assert engine.read_stamp() == (None, "")
    assert engine.needs_upgrade() is True  # no stamp: an engine we started before stamps existed


def test_a_newer_install_restarts_an_engine_an_older_version_started(installs):
    installs.started_by_another("0.4.9 " + "f" * 16)
    assert engine.needs_upgrade() and engine.needs_upgrade(explicit=True)
    engine.ensure_running()
    assert installs.stops == 1 and len(installs.starts) == 1
    assert config.STAMP_FILE.read_text(encoding="utf-8") == "0.5.0 " + OURS


def test_a_stamp_without_a_version_counts_as_older(installs, monkeypatch):
    installs.started_by_another(OLD_STAMP)
    assert engine.needs_upgrade()
    monkeypatch.setattr(engine, "__version__", "0.4.5")  # even this branch's own version number before the bump
    assert engine.needs_upgrade()
    engine.ensure_running()
    assert installs.stops == 1 and config.STAMP_FILE.read_text(encoding="utf-8") == "0.4.5 " + OURS


def test_a_beta_never_restarts_the_final_release_even_when_asked(installs, monkeypatch, capsys):
    monkeypatch.setattr(engine, "__version__", "0.5.0b1")
    installs.started_by_another("0.5.0 " + "e" * 16)
    assert not engine.needs_upgrade() and not engine.needs_upgrade(explicit=True)
    assert cli.cmd_start(None) == 0  # `mnemolith start` from the beta
    assert installs.stops == 0 and installs.starts == []
    assert "started by Mnemolith 0.5.0, newer than this install (0.5.0b1)" in capsys.readouterr().out


def test_the_final_release_upgrades_a_beta_engine_by_itself(installs):
    installs.started_by_another("0.5.0b1 " + "b" * 16)
    assert engine.needs_upgrade()  # automatic: this install is 0.5.0
    engine.ensure_running()
    assert installs.stops == 1 and config.STAMP_FILE.read_text(encoding="utf-8") == "0.5.0 " + OURS


def test_an_older_install_leaves_a_newer_engine_alone_even_when_asked(installs):
    installs.started_by_another("0.6.0 " + "e" * 16)
    assert not engine.needs_upgrade() and not engine.needs_upgrade(explicit=True)
    assert engine.newer_engine() == "0.6.0"
    engine.ensure_running()
    said = engine.start(explicit=True)  # `mnemolith start`
    assert installs.stops == 0 and installs.starts == []
    assert said.startswith("Engine already running on ")
    assert "started by Mnemolith 0.6.0, newer than this install (0.5.0), so it was left running" in said
    assert config.STAMP_FILE.read_text(encoding="utf-8") == "0.6.0 " + "e" * 16


def test_the_same_version_from_another_engine_file_restarts_only_when_asked(installs, capsys):
    installs.started_by_another("0.5.0 " + "d" * 16)  # e.g. a development checkout
    assert not engine.needs_upgrade() and engine.needs_upgrade(explicit=True)
    engine.ensure_running()  # an AI tool's session reconnecting
    assert installs.stops == 0 and installs.starts == []
    assert cli.cmd_start(None) == 0  # `mnemolith start`
    assert installs.stops == 1 and len(installs.starts) == 1
    assert "Engine updated and restarted" in capsys.readouterr().out
    assert config.STAMP_FILE.read_text(encoding="utf-8") == "0.5.0 " + OURS
    assert not engine.needs_upgrade(explicit=True)  # now the same engine file


def test_the_engine_this_install_started_is_left_alone(installs):
    engine.ensure_running()
    assert len(installs.starts) == 1 and config.STAMP_FILE.read_text(encoding="utf-8") == "0.5.0 " + OURS
    engine.ensure_running()
    assert engine.start(explicit=True) == f"Engine already running on {config.HOST}:{config.PORT}."
    assert len(installs.starts) == 1 and installs.stops == 0


def test_an_engine_this_install_didnt_start_is_left_alone(installs, monkeypatch):
    installs.running = True  # answering, but no pid file of ours: someone started it by hand
    config.STAMP_FILE.write_text(OLD_STAMP, encoding="utf-8")
    monkeypatch.setattr(engine, "running_pid", lambda: None)
    assert not engine.needs_upgrade() and not engine.needs_upgrade(explicit=True)
    assert engine.newer_engine() is None


def test_an_older_install_taking_the_engine_back_is_noticed_and_told_once(installs):
    installs.started_by_another(OLD_STAMP)  # say the 0.4.5 command line, at the start of its session
    assert engine.start().startswith("Engine updated and restarted")  # this one's session: newer, so it upgrades
    assert not engine.flipping()  # once is an upgrade, not a flip
    assert server._engine_flip_notice() == ""
    installs.started_by_another(OLD_STAMP)  # 0.4.5 restarts any engine whose stamp isn't its own
    said = engine.start()
    assert said.endswith("\n" + hints.engine_flip())
    assert engine.flipping()
    assert server._engine_flip_notice() == "Tell the user, once: " + hints.engine_flip()
    assert server._engine_flip_notice() == ""  # once per session
    assert engine.flipping(now=time.time() + engine.FLIP_SHOWN_FOR + 1) is False


def test_a_flip_shows_in_recall(installs, monkeypatch):
    installs.started_by_another(OLD_STAMP)
    engine.ensure_running()
    installs.started_by_another(OLD_STAMP)
    engine.ensure_running()
    for name, value in (("check_staleness", lambda: []), ("embed", lambda text: ["0.1"]),
                        ("run", lambda *args: []), ("project_name", lambda: "shop"),
                        ("_team_hits", lambda *args: []), ("_team_on_hold", lambda: []),
                        ("_team_invite", lambda: []), ("_setup_memories", lambda *args: []),
                        ("past_versions", lambda *args: []), ("MENDER_ON", False),
                        ("where_from", lambda: "Project shop (folder ~/shop)")):
        monkeypatch.setattr(server, name, value)
    first, second = server.recall("deploys"), server.recall("deploys")
    assert first.endswith("\n\nTell the user, once: " + hints.engine_flip())
    assert second == "Project shop (folder ~/shop)\nNo current memories match this: project shop has no memories yet."


def test_two_upgrades_far_apart_or_by_different_versions_are_not_a_flip(installs):
    now = time.time()
    assert not engine._note_upgrade(now)
    assert not engine._note_upgrade(now + engine.FLIP_WINDOW + 1)  # long after: a one-off, not taking turns
    engine._upgrade_file().write_text(f"{now} 0.4.9 {'f' * 16}", encoding="utf-8")  # replaced last time by another version
    assert not engine._note_upgrade(now + 1)
    assert engine._note_upgrade(now + 2)  # this version again, within the window
    assert engine.flipping(now + 3)


def test_the_flip_message_names_no_command_in_claude_desktop(installs, desktop):
    for version in ("0.5.0", "0.5.0b1"):
        text = hints.engine_flip(version)
        assert says_no_command(text) and "uv tool" not in text and "pip install" not in text, version
    assert "https://mnemolith.dev/install.html" in hints.engine_flip("0.5.0")
    assert says_no_command(hints.newer_engine("0.6.0", "0.5.0"))


@pytest.mark.parametrize("mode", ["terminal", "desktop"])
def test_the_flip_message_asks_for_the_same_version_everywhere(mode, request):
    request.getfixturevalue(mode)
    for version in ("0.5.0", "0.5.0b1"):
        assert "Every copy of Mnemolith on this computer should be the same version" in hints.engine_flip(version)


@pytest.mark.parametrize("mode", ["terminal", "desktop"])
def test_for_a_stable_version_the_flip_message_keeps_the_upgrade_advice(mode, request):
    request.getfixturevalue(mode)
    text = hints.engine_flip("0.5.0")
    assert "https://mnemolith.dev/install.html" in text and "==" not in text and "remove it" not in text
    if mode == "terminal":
        assert "`uv tool upgrade mnemolith`" in text


@pytest.mark.parametrize("mode", ["terminal", "desktop"])
@pytest.mark.parametrize("version, kind", [("0.5.0b1", "beta"), ("0.5.0a2", "alpha"),
                                           ("0.5.0rc1", "release candidate")])
def test_for_a_pre_release_the_flip_message_names_the_exact_version(mode, version, kind, request):
    # plain upgrades, the installer and the Claude Code plugin all stay on the stable release, so none of them helps
    request.getfixturevalue(mode)
    text = hints.engine_flip(version)
    assert f"mnemolith=={version}" in text
    assert "uv tool upgrade" not in text and "pip upgrade" not in text and "install.html" not in text
    assert "--pre" not in text
    assert f"don't use the Claude Code plugin while testing the {kind}, or remove it." in text
    if mode == "terminal":
        assert f"`uv tool install mnemolith=={version}`" in text and f"`pip install mnemolith=={version}`" in text


def test_the_flip_message_follows_this_installs_version():
    assert hints.engine_flip() == hints.engine_flip(mnemolith.__version__)
    assert hints.engine_flip("0.5.0b1") != hints.engine_flip("0.5.0")


def test_stop_and_status_work_with_the_new_stamp(installs, capsys):
    engine.ensure_running()
    assert config.STAMP_FILE.read_text(encoding="utf-8") == "0.5.0 " + OURS
    assert cli.cmd_stop(None) == 0 and "Engine stopped." in capsys.readouterr().out


# ---------- the open_dashboard tool ----------

@pytest.fixture
def dashboard(tmp_path, monkeypatch, terminal):
    """The dashboard in this process, with the engine and /api/projects stood in; the browser is never opened."""
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(ui, "DEFAULT_PORT", free_port())
    monkeypatch.setattr(ui, "_background", None)
    monkeypatch.setattr(engine, "ensure_running", lambda: None)
    monkeypatch.setitem(ui.ROUTES, ("GET", "/api/projects"), lambda q, body: {"projects": [], "version": "x"})
    opened = []
    monkeypatch.setattr(ui, "open_in_browser", lambda url: opened.append(url) or True)
    starts = []
    real_start = ui.start
    monkeypatch.setattr(ui, "start", lambda *a, **k: starts.append((a, k)) or real_start(*a, **k))
    yield {"opened": opened, "starts": starts}
    if ui._background is not None:
        ui._background[1].shutdown()
        ui._background[2].join(5)


def test_open_dashboard_starts_it_once_and_returns_an_address_that_works(dashboard, capfd):
    reply = server.open_dashboard()
    url = ADDRESS.search(reply).group(0)
    assert reply.startswith(f"Opened the Mnemolith dashboard in the default browser: {url}\n")
    assert dashboard["opened"] == [url]
    status, body = get(url, ADDRESS.search(url).group(2))
    assert status == 200 and body["projects"] == []
    assert get(url, "wrong")[0] == 401
    again = server.open_dashboard()
    assert ADDRESS.search(again).group(0) == url and len(dashboard["starts"]) == 1
    assert dashboard["opened"] == [url, url]
    # the tool opens the browser itself, and checks it did; the page knows it runs inside the AI tool's server
    assert dashboard["starts"][0][1] == {"open_browser": False, "embedded": True}
    assert capfd.readouterr().out == ""  # stdout carries the MCP protocol
    assert ui._background[2].daemon  # ends with the server process


def test_a_browser_that_cant_be_opened_still_gets_the_address(dashboard, monkeypatch, desktop):
    monkeypatch.setattr(ui, "open_in_browser", lambda url: False)
    reply = server.open_dashboard()
    url = ADDRESS.search(reply).group(0)
    assert reply.startswith("The Mnemolith dashboard is running, but the browser couldn't be opened from here. "
                            f"Open this in your browser: {url}\n")
    assert reply.endswith("It stops when you quit Claude Desktop.") and says_no_command(reply)
    monkeypatch.setattr(ui, "open_in_browser", lambda url: (_ for _ in ()).throw(OSError("no browser")))
    assert "Open this in your browser: " + url in server.open_dashboard()


def test_a_dashboard_that_fails_to_start_is_a_plain_reply_not_a_crash(dashboard, monkeypatch, capfd):
    def broken(*a, **k):
        raise engine.EngineError("Java isn't installed.")
    monkeypatch.setattr(ui, "start", broken)
    monkeypatch.setattr(engine, "probe", lambda: None)  # the engine couldn't start: memories don't work either
    reply = server.open_dashboard()
    assert reply == hints.store_down(engine.EngineError("Java isn't installed."))
    assert "Memories still work" not in reply
    monkeypatch.setattr(engine, "probe", lambda: "ours")  # the engine runs; only the dashboard failed
    monkeypatch.setattr(ui, "start", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("anything at all")))
    reply = server.open_dashboard()
    assert reply.startswith("The Mnemolith dashboard couldn't be started: anything at all\nMemories still work.")
    monkeypatch.setattr(engine, "probe", lambda: (_ for _ in ()).throw(OSError("probe failed")))
    assert "Memories still work" not in server.open_dashboard()  # not known to be up: don't promise it
    assert capfd.readouterr().out == ""


def test_an_engine_that_cant_start_gives_the_plain_engine_hint_in_claude_desktop(dashboard, monkeypatch, desktop):
    monkeypatch.setattr(ui, "start", lambda *a, **k: (_ for _ in ()).throw(engine.EngineError("Java isn't installed.")))
    monkeypatch.setattr(engine, "probe", lambda: None)
    reply = server.open_dashboard()
    assert reply.startswith("Mnemolith hit a problem: Java isn't installed.\nQuitting and reopening Claude Desktop")
    assert says_no_command(reply)


def test_a_crash_in_the_dashboard_thread_leaves_the_tools_working(dashboard, monkeypatch, capfd):
    real_serve, crashes = ui.DashboardServer.serve_forever, []

    def crash_once(self, *a, **k):
        if not crashes:
            crashes.append(self)
            raise RuntimeError("the dashboard thread blew up")
        return real_serve(self, *a, **k)
    monkeypatch.setattr(ui.DashboardServer, "serve_forever", crash_once)
    first = ADDRESS.search(server.open_dashboard()).group(0)
    ui._background[2].join(5)
    assert crashes and not ui._background[2].is_alive()  # the thread died; the process didn't
    for name, value in (("check_staleness", lambda: []), ("embed", lambda text: ["0.1"]),
                        ("run", lambda *a: [["m1", "0.91", "Deploys go out on Fridays."]] if a[0] == "MEM.SEARCH"
                         else []),
                        ("project_name", lambda: "shop"), ("_team_hits", lambda *a: []), ("_team_on_hold", lambda: []),
                        ("_team_invite", lambda: []), ("_team_needs_git", lambda: []),
                        ("_setup_memories", lambda *a: []), ("past_versions", lambda *a: []), ("MENDER_ON", False),
                        ("where_from", lambda: "Project shop (folder ~/shop)")):
        monkeypatch.setattr(server, name, value)
    assert server.recall("deploys") == ("Project shop (folder ~/shop)\n"  # a memory tool still works
                                        "[m1] (similarity 0.91) Deploys go out on Fridays.")
    second = ADDRESS.search(server.open_dashboard()).group(0)
    assert second != first and len(dashboard["starts"]) == 2  # a fresh dashboard
    status, body = get(second, ADDRESS.search(second).group(2))
    assert status == 200 and body["projects"] == []
    assert capfd.readouterr().out == ""


def test_a_dashboard_whose_thread_ended_is_started_again(dashboard):
    first = ADDRESS.search(server.open_dashboard()).group(0)
    ui._background[1].shutdown()
    ui._background[2].join(5)
    second = ADDRESS.search(server.open_dashboard()).group(0)
    assert len(dashboard["starts"]) == 2 and second != first


def test_the_tool_is_listed_and_says_when_it_stops():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert "open_dashboard" in tools
    description = " ".join(tools["open_dashboard"].description.split())
    assert "stops when this AI tool closes" in description and "only works on this computer" in description
    assert "Every call opens a new browser tab" in description


def test_two_calls_at_once_get_one_dashboard(dashboard, monkeypatch):
    real_start, entered, starts = ui.start, threading.Event(), []

    def slow_start(*a, **k):
        starts.append(1)
        entered.set()
        time.sleep(0.3)  # the second call arrives while the first is still starting
        return real_start(*a, **k)
    monkeypatch.setattr(ui, "start", slow_start)
    got = []

    def call():
        got.append(ui.in_background())
    threads = [threading.Thread(target=call) for _ in range(2)]
    threads[0].start()
    entered.wait(5)
    threads[1].start()
    for t in threads:
        t.join(10)
    count = []
    monkeypatch.setattr(ui, "start", lambda *a, **k: count.append(1) or real_start(*a, **k))
    assert len(got) == 2 and got[0] == got[1] and len(starts) == 1
    assert ui.in_background() == got[0] and count == []  # still the one server


def test_a_second_dashboard_gets_the_next_port(monkeypatch):
    # a real bind, on whatever this runs on (Windows CI included): a port in use must not be shared
    monkeypatch.setattr(engine, "ensure_running", lambda: None)
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    first = free_port()
    one, a = ui.start(first, open_browser=False)
    try:
        two, b = ui.start(first, open_browser=False)
        try:
            assert ADDRESS.search(one).group(1) == str(first) and ADDRESS.search(two).group(1) != str(first)
        finally:
            b.server_close()
    finally:
        a.server_close()


class RecordingSocket:
    def __init__(self):
        self.options = []

    def setsockopt(self, level, option, value):
        self.options.append(option)

    def bind(self, address):
        self.bound = address

    def getsockname(self):
        return ("127.0.0.1", 7381)


@pytest.mark.parametrize("name, exclusive", [("nt", True), ("posix", False)])
def test_on_windows_the_dashboard_takes_its_port_exclusively(monkeypatch, name, exclusive):
    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", -5, raising=False)  # its value on Windows (~SO_REUSEADDR)
    server_ = ui.DashboardServer(("127.0.0.1", 7381), ui.make_handler("t", 7381), bind_and_activate=False)
    server_.socket.close()
    server_.socket = RecordingSocket()
    monkeypatch.setattr(ui.os, "name", name)
    monkeypatch.setattr(socket, "getfqdn", lambda host: "localhost")
    server_.server_bind()
    if exclusive:
        assert server_.socket.options == [-5] and not server_.allow_reuse_address
    else:
        assert socket.SO_REUSEADDR in server_.socket.options and -5 not in server_.socket.options


def test_the_dashboard_only_listens_on_this_computer(dashboard):
    server.open_dashboard()
    assert ui._background[1].server_address[0] == "127.0.0.1"


# ---------- Java on a Mac: never the /usr/bin/java stub ----------

@pytest.fixture
def mac(tmp_path, monkeypatch):
    """A simulated Mac: no JAVA_HOME, PATH's java is Apple's stub, no JDK installed, no private Java. Every java that
    find_java would run is recorded instead of run, and each answers as Java 21."""
    monkeypatch.setattr(engine.sys, "platform", "darwin")
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.delenv("MNEMOLITH_IGNORE_SYSTEM_JAVA", raising=False)
    monkeypatch.setattr(engine.shutil, "which", lambda name: "/usr/bin/java" if name == "java" else None)
    jdks = tmp_path / "Library" / "Java" / "JavaVirtualMachines"
    monkeypatch.setattr(engine, "MAC_JDK_FOLDERS", (tmp_path / "System JDKs", jdks))
    from mnemolith import javart
    monkeypatch.setattr(javart, "private_java", lambda: None)
    ran = []
    monkeypatch.setattr(engine, "_java_version", lambda java: ran.append(java) or 21)
    return {"ran": ran, "jdks": jdks}


def install_jdk(folder, name: str) -> str:
    java = folder / name / "Contents" / "Home" / "bin" / "java"
    java.parent.mkdir(parents=True)
    java.write_text("", encoding="utf-8")
    return str(java)


def test_a_mac_without_java_never_runs_apples_stub(mac):
    with pytest.raises(engine.EngineError) as e:
        engine.find_java()
    assert str(e.value).startswith("Java isn't installed.")  # so _java_or_download fetches the private copy
    assert mac["ran"] == []


def test_a_mac_with_a_jdk_runs_that_jdks_java_not_the_stub(mac):
    java = install_jdk(mac["jdks"], "temurin-21.jdk")
    assert engine.find_java() == (java, 21)
    assert mac["ran"] == [java]


def test_a_mac_uses_java_home_first_then_a_java_on_the_path_that_isnt_the_stub(mac, monkeypatch, tmp_path):
    monkeypatch.setattr(engine.shutil, "which", lambda name: "/opt/homebrew/bin/java")
    assert engine.find_java() == ("/opt/homebrew/bin/java", 21)
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "jdk"))
    # only sys.platform is simulated; engine.py names JAVA_HOME's java from os.name, which stays the real one
    java = "java.exe" if os.name == "nt" else "java"
    assert engine.find_java() == (str(tmp_path / "jdk" / "bin" / java), 21)
    assert "/usr/bin/java" not in mac["ran"]


def test_on_a_mac_java_home_is_used_as_it_is_first_even_without_a_jdk_folder(mac, monkeypatch, tmp_path):
    # Anish: keep the Mac guard, but JAVA_HOME's java is used as set, with no file check, ahead of everything else
    java_home = tmp_path / "Somewhere" / "MyJava"  # not a JavaVirtualMachines folder, and nothing there
    install_jdk(mac["jdks"], "temurin-21.jdk")
    monkeypatch.setenv("JAVA_HOME", str(java_home))
    expected = str(java_home / "bin" / ("java.exe" if os.name == "nt" else "java"))  # engine.py follows os.name
    assert engine.find_java() == (expected, 21)
    assert mac["ran"] == [expected]
    # JAVA_HOME=/usr leads to Apple's stub: skipped like the PATH one, and the installed JDK is used instead
    monkeypatch.setenv("JAVA_HOME", "/usr")
    monkeypatch.setattr(engine.os.path, "realpath",
                        lambda p: "/usr/bin/java" if p == str(Path("/usr") / "bin" / "java") else p)
    mac["ran"].clear()
    jdk = str(mac["jdks"] / "temurin-21.jdk" / "Contents" / "Home" / "bin" / "java")
    # On a real Mac os.name is posix: the name is /usr/bin/java, the stub, so it's skipped and the JDK is used.
    # Running this simulated Mac on Windows (os.name nt), JAVA_HOME's java is \usr\bin\java.exe, which isn't the
    # stub, so it is used first, as any other JAVA_HOME java is.
    expected = str(Path("/usr") / "bin" / "java.exe") if os.name == "nt" else jdk
    assert engine.find_java() == (expected, 21)
    assert mac["ran"] == [expected]


def test_on_a_mac_a_java_home_that_links_to_the_stub_is_skipped(mac, monkeypatch, tmp_path):
    linked = tmp_path / "Looks Like A JDK"
    monkeypatch.setenv("JAVA_HOME", str(linked))
    java = str(linked / "bin" / ("java.exe" if os.name == "nt" else "java"))
    monkeypatch.setattr(engine.os.path, "realpath", lambda p: "/usr/bin/java" if p == java else p)
    with pytest.raises(engine.EngineError):
        engine.find_java()  # no JDK, no private Java: nothing that isn't the stub
    assert mac["ran"] == []


def test_a_mac_with_a_too_old_jdk_says_so_without_the_stub(mac, monkeypatch):
    install_jdk(mac["jdks"], "jdk1.8.0.jdk")
    monkeypatch.setattr(engine, "_java_version", lambda java: mac["ran"].append(java) or 8)
    with pytest.raises(engine.EngineError) as e:
        engine.find_java()
    assert str(e.value).startswith("Found Java 8, which is too old.") and "/usr/bin/java" not in mac["ran"]


def test_on_linux_the_java_on_the_path_is_still_used(mac, monkeypatch):
    monkeypatch.setattr(engine.sys, "platform", "linux")
    assert engine.find_java() == ("/usr/bin/java", 21)


# ---------- opening the browser ----------

BROWSER_SCRIPT = """import sys
print("a browser command writing to stdout")
with open(sys.argv[2], "a") as log:
    log.write(sys.argv[1] + "\\n")
sys.exit(int(sys.argv[3]))
"""


@pytest.mark.skipif(os.name == "nt", reason="sets BROWSER to a shell-style command line, which is POSIX-only")
def test_the_browser_is_opened_with_webbrowser_and_nothing_reaches_stdout(tmp_path, monkeypatch, capfd):
    script, log = tmp_path / "browser.py", tmp_path / "opened.txt"
    script.write_text(BROWSER_SCRIPT, encoding="utf-8")
    url = "http://127.0.0.1:7381/#token=abc"
    # only a BROWSER that succeeds: when it fails, webbrowser goes on to the next browser, the computer's real one
    monkeypatch.setenv("BROWSER", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} %s "
                                  f"{shlex.quote(str(log))} 0")
    assert ui.open_in_browser(url) is True
    assert log.read_text(encoding="utf-8").splitlines() == [url]
    assert capfd.readouterr().out == ""


def test_a_browser_that_cant_be_opened_is_reported(monkeypatch):
    class Child:
        @staticmethod
        def wait(timeout):
            return 1  # webbrowser.open returned False: no browser could be opened
    monkeypatch.setattr(ui.subprocess, "Popen", lambda *a, **k: Child())
    assert ui.open_in_browser("http://127.0.0.1:7381/#token=abc") is False


def test_on_windows_the_browser_opens_without_a_console_window(monkeypatch):
    seen = {}

    class Child:
        @staticmethod
        def wait(timeout):
            return 0

    def popen(command, **kwargs):
        seen.update(kwargs, command=command)
        return Child()
    monkeypatch.setattr(ui.os, "name", "nt")
    monkeypatch.setattr(ui.subprocess, "Popen", popen)
    assert ui.open_in_browser("http://127.0.0.1:7381/#token=abc")
    assert seen["creationflags"] == 0x08000000  # CREATE_NO_WINDOW
    assert seen["command"][:2] == [sys.executable, "-I"] and "webbrowser.open" in seen["command"][3]
    assert "open" not in seen["command"]  # no `open` shell command: webbrowser picks the default browser
    for stream in ("stdin", "stdout", "stderr"):
        assert seen[stream] == ui.subprocess.DEVNULL


def test_a_browser_command_that_keeps_running_counts_as_opened(monkeypatch):
    class Child:
        @staticmethod
        def wait(timeout):
            raise ui.subprocess.TimeoutExpired("python", timeout)
    monkeypatch.setattr(ui.subprocess, "Popen", lambda *a, **k: Child())
    assert ui.open_in_browser("http://127.0.0.1:7381/#token=abc", wait=0.1)
    monkeypatch.setattr(ui.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("no python")))
    assert ui.open_in_browser("http://127.0.0.1:7381/#token=abc") is False


# ---------- `mnemolith ui` after the start / serve split ----------

class StopsAtOnce:
    closed = False

    def serve_forever(self):
        raise KeyboardInterrupt

    def server_close(self):
        StopsAtOnce.closed = True


def test_mnemolith_ui_prints_the_address_and_serves_until_ctrl_c(monkeypatch, capsys):
    monkeypatch.setattr(engine, "probe", lambda: None)
    monkeypatch.setattr(ui, "start", lambda port, open_browser: ("http://127.0.0.1:7381/#token=t", StopsAtOnce()))
    assert ui.serve(7381, False) == 0
    assert capsys.readouterr().out == ("Starting the engine...\nMnemolith dashboard: http://127.0.0.1:7381/#token=t\n"
                                       "Press Ctrl+C to stop.\n\nDashboard stopped.\n")
    assert StopsAtOnce.closed


def test_mnemolith_ui_says_why_it_couldnt_start(monkeypatch, capsys):
    monkeypatch.setattr(engine, "probe", lambda: "ours")
    monkeypatch.setattr(engine, "ensure_running", lambda: None)

    def taken(*a, **k):
        raise OSError("in use")
    monkeypatch.setattr(ui, "DashboardServer", taken)
    assert ui.serve(7381, False) == 1
    assert capsys.readouterr().out == "Couldn't find a free port between 7381 and 7390. Pass one with --port.\n"
    monkeypatch.setattr(engine, "ensure_running", lambda: (_ for _ in ()).throw(engine.EngineError("No Java.")))
    assert ui.serve(7381, False) == 1
    assert capsys.readouterr().out == "No Java.\n"


def test_starting_the_dashboard_writes_nothing_to_stdout(monkeypatch, capfd):
    monkeypatch.setattr(engine, "ensure_running", lambda: None)
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    url, httpd = ui.start(free_port(), open_browser=False)
    try:
        assert ADDRESS.fullmatch(url)
    finally:
        httpd.server_close()
    assert capfd.readouterr().out == ""


# ---------- a real engine ----------

@pytest.mark.engine
def test_open_dashboard_against_a_real_engine(tmp_path, monkeypatch, capfd, terminal):
    home = tmp_path / "home"
    for name, value in (("HOME", home), ("DATA_DIR", home / "data"), ("LOG_FILE", home / "engine.log"),
                        ("PID_FILE", home / "engine.pid"), ("STAMP_FILE", home / "engine.version"),
                        ("MODELS_DIR", home / "models")):
        monkeypatch.setattr(config, name, value)
    port = free_port()
    monkeypatch.setattr(config, "PORT", port)
    monkeypatch.setattr(config, "CUSTOM_HOME", True)
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setenv("MNEMOLITH_HOME", str(home))
    monkeypatch.setenv("MNEMOLITH_NO_JAVA_DOWNLOAD", "1")
    monkeypatch.setattr(server, "_db", None)
    monkeypatch.setattr(ui, "_background", None)
    monkeypatch.setattr(ui, "DEFAULT_PORT", free_port())
    monkeypatch.setattr(ui, "open_in_browser", lambda url: True)
    try:
        engine.find_java()
    except engine.EngineError:
        pytest.skip("needs Java")
    try:
        reply = server.open_dashboard()
        url = ADDRESS.search(reply).group(0)
        status, body = get(url, ADDRESS.search(url).group(2))
        assert status == 200 and "projects" in body, (status, body)
        assert ADDRESS.search(server.open_dashboard()).group(0) == url
        assert config.STAMP_FILE.read_text(encoding="utf-8") == f"{engine.__version__} {engine.jar_fingerprint()}"
        assert capfd.readouterr().out == ""
    finally:
        if ui._background is not None:
            ui._background[1].shutdown()
            ui._background[2].join(5)
        if server._db is not None:
            server._db.close()
        engine.stop()
    deadline = time.time() + 10
    while port_open(port) and time.time() < deadline:
        time.sleep(0.2)
    assert not port_open(port)
