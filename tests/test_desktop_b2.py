"""Fixes from the Claude Desktop extension test of 0.5.0b1 (task 2026-12-09-desktop-b2-fixes, items 1 and 2).

1. recall never answers in a way that reads as "no memories" unless the project's memories were really read:
   - while warm_up is still starting the engine and loading the model, a tool waits at most server.START_WAIT
     (well under Claude Desktop's 60 s tool timeout), then says Mnemolith is still starting;
   - when MNEMOLITH_REPO names a folder that isn't there or can't be read, it says so instead of answering from the
     current folder's project;
   - an empty search says "no memories yet" only once MEM.LIST confirms it, else how many memories didn't match;
   - the likely cause on the Mac: an older Claude Desktop entry (claude_desktop_config.json, project
     "claude-desktop" in the home folder) answered next to the extension. Such a server now says it's the older,
     separate connection and refuses to save, while the extension is installed.
2. While the Mnemolith extension is installed, Mnemolith adds no Claude Desktop entry of its own (dashboard, `mnemolith
   connect`, setup), and the dashboard says Claude Desktop is connected through the extension. Without it, the
   dashboard's Connect asks for a folder.

No engine, no Java, no network: the engine is test_desktop_prep's in-memory stand-in, HOME and USERPROFILE are a tmp
folder, and Claude Desktop's files are written under tmp_path (conftest keeps the real ones out of every test).
"""
import argparse
import builtins
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from mnemolith import cli, config, connect, engine, hints, repos, server, ui
from test_beta_polish_server import set_home
from test_desktop_prep import Engine

EXT_ID = "local.mcpb.anish-chugh.mnemolith"  # the id Claude Desktop gave the .mcpb on the Mac (01-researcher.md)
PAGE = (Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")
REAL_CLAUDE_DESKTOP_CONFIG = connect.claude_desktop_config  # before conftest's stand-in (it patches per test)


def flat(text: str) -> str:
    return " ".join(text.split())


@pytest.fixture
def home(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    return tmp_path / "home"


@pytest.fixture
def desktop_files(tmp_path, monkeypatch):
    """Claude Desktop's userData folder, in tmp_path: claude_desktop_config.json and the extension files beside it."""
    user_data = tmp_path / "Claude"
    user_data.mkdir()
    monkeypatch.setattr(connect, "claude_desktop_config", lambda: user_data / "claude_desktop_config.json")
    # connect.CHECKS["claude-code"] runs `claude mcp get mnemolith`, and Claude Code answers by starting the real
    # configured Mnemolith server, which starts an engine on the real home (what ui.api_tools did in these tests)
    monkeypatch.setitem(connect.CHECKS, "claude-code", lambda: False)
    return user_data


def install_extension(user_data: Path, enabled=True, folder="", settings=True, ext_id=EXT_ID):
    """Writes what Claude Desktop writes when it installs an extension (extensions-installations.json) and when it
    saves its settings ("Claude Extensions Settings/<id>.json")."""
    listing = {"extensions": {ext_id: {"id": ext_id, "source": "local", "installedAt": "2026-12-09T07:02:38.381Z"}}}
    (user_data / "extensions-installations.json").write_text(json.dumps(listing), encoding="utf-8")
    if settings:
        folder_dir = user_data / "Claude Extensions Settings"
        folder_dir.mkdir(exist_ok=True)
        values = {"isEnabled": enabled, "userConfig": {"folder": folder} if folder else {}}
        (folder_dir / f"{ext_id}.json").write_text(json.dumps(values), encoding="utf-8")


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    monkeypatch.delenv("MNEMOLITH_EXTENSION", raising=False)


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    monkeypatch.delenv("MNEMOLITH_EXTENSION", raising=False)


@pytest.fixture
def quiet(monkeypatch):
    """recall with the extras stood in; the engine is the in-memory stand-in (its MEM.SEARCH finds nothing)."""
    e = Engine()
    for name, value in (("check_staleness", lambda *a, **k: []), ("embed", lambda text: ["0.1"]), ("run", e),
                        ("db", lambda: e), ("_team_hits", lambda *args: []), ("_team_on_hold", lambda: []),
                        ("_team_invite", lambda: []), ("_team_needs_git", lambda: []),
                        ("_setup_memories", lambda *args: []), ("past_versions", lambda *args: []),
                        ("_engine_flip_notice", lambda: ""), ("MENDER_ON", False),
                        ("_remember_repo_location", lambda *a, **k: None)):
        monkeypatch.setattr(server, name, value)
    return e


@pytest.fixture
def folder(home, monkeypatch):
    """A folder opened as Claude Desktop's extension opens one: MNEMOLITH_REPO, no project name."""
    f = home / "Documents" / "beta-test"
    f.mkdir(parents=True)
    monkeypatch.setenv("MNEMOLITH_REPO", str(f))
    for var in ("MNEMOLITH_PROJECT", "MEMORY_PROJECT", "MEMORY_REPO"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(home)
    monkeypatch.setattr(server, "git_toplevel", lambda: None)
    monkeypatch.setattr(server, "_added_folders", {})
    return f


def no_engine(*args):
    raise AssertionError(f"the engine was asked {args[:1]}")


# ---------- 1. start-up: wait a bounded time, then "still starting" ----------

@pytest.fixture
def starting(monkeypatch):
    """warm_up ran (as serve() runs it) and hasn't finished; the wait is shrunk so the test is quick."""
    monkeypatch.setattr(server, "_warming", True)
    monkeypatch.setattr(server, "_started", threading.Event())
    monkeypatch.setattr(server, "_start_problem", "")
    monkeypatch.setattr(server, "START_WAIT", 0.2)


def test_the_wait_stays_well_under_claude_desktops_tool_timeout():
    assert 0 < server.START_WAIT <= 30  # Claude Desktop's default is 60 s (01-researcher.md, from its code)


@pytest.mark.parametrize("mode", ["terminal", "desktop"])
def test_recall_during_a_slow_start_says_still_starting_within_the_bound(mode, starting, quiet, folder, request):
    request.getfixturevalue(mode)
    quiet.mems["m1"] = {"id": "m1", "project": "beta-test", "text": "x", "status": "active", "files": ""}
    began = time.monotonic()
    reply = server.recall("what do you remember about this project?")
    took = time.monotonic() - began
    assert 0.15 <= took < 2
    assert reply == hints.still_starting()
    assert "still starting" in reply and "doesn't mean there are no memories" in reply
    assert "No current memories" not in reply and "no memories yet" not in reply


def test_the_other_read_tools_and_remember_say_still_starting_too(starting, quiet, folder, desktop):
    for reply in (server.explain_memory("m1"), server.check_stale(), server.list_stale(), server.list_conflicts()):
        assert reply == hints.still_starting()
    for reply in (server.mark_outdated("m1", "wrong"), server.replace_memory("m1", "m2"),
                  server.confirm_memory("m1"), server.resolve_conflict("m2", "m1", True),
                  server.propose_fix("m1", "new text", "why")):
        assert reply == hints.still_starting(saving=True)
    saved = server.remember("Deploys go out on Fridays.")
    assert saved == hints.still_starting(saving=True) and saved.startswith("Not saved yet")
    assert quiet.mems == {}  # nothing stored


def test_once_start_up_is_done_recall_answers(starting, quiet, folder, terminal):
    server._started.set()
    assert server.recall("x").endswith("No current memories match this: project beta-test has no memories yet.")


@pytest.fixture
def warm(monkeypatch):
    """A real warm_up (as serve() runs it), its state put back after the test; the wait is shrunk."""
    monkeypatch.setattr(server, "_warming", False)
    monkeypatch.setattr(server, "_started", threading.Event())
    monkeypatch.setattr(server, "_start_problem", "")
    monkeypatch.setattr(server, "START_WAIT", 0.2)
    yield
    server._started.wait(5)  # let a background retry finish before the patches are undone


def test_warm_up_marks_start_up_done_when_its_work_ends_even_if_it_failed(warm, monkeypatch, quiet, folder, terminal):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    release = threading.Event()
    calls = []

    def slow_engine():  # an engine start (or Java download) that takes longer than the wait, then fails
        calls.append(threading.current_thread() is threading.main_thread())
        release.wait(5)
        raise engine.EngineError("couldn't start")
    monkeypatch.setattr(engine, "ensure_running", slow_engine)
    server.warm_up()
    assert server.recall("x") == hints.still_starting()
    release.set()
    assert server._started.wait(5)
    began = time.monotonic()
    reply = server.recall("x")  # start-up failed: said at once, and tried again in the background, not inline
    assert time.monotonic() - began < 1
    assert reply == server.store_down(server.EngineDown("its engine isn't running and couldn't be started. "
                                                        "couldn't start"))
    assert "no memories" not in reply.lower()
    assert server._started.wait(5)  # the background retry ran (and failed again)
    assert len(calls) == 2 and not any(calls)  # never on the tool's own thread
    monkeypatch.setattr(engine, "ensure_running", lambda *a, **k: None)  # say the network is back
    server.recall("x")  # still the old failure, and one more retry, which works
    assert server._started.wait(5) and server._start_problem == ""
    assert "no memories yet" in server.recall("x")


def test_a_model_that_couldnt_be_downloaded_isnt_downloaded_again_inside_a_tool(warm, monkeypatch, quiet, folder,
                                                                                desktop):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", False)
    monkeypatch.setattr(engine, "ensure_running", lambda *a, **k: None)
    tries = []

    def no_model():
        tries.append(threading.current_thread() is threading.main_thread())
        raise OSError("network unreachable")
    monkeypatch.setattr(server, "embedder", no_model)
    server.warm_up()
    assert server._started.wait(5)
    for tool in (lambda: server.recall("x"), lambda: server.remember("Deploys go out on Fridays."),
                 server.check_stale, lambda: server.explain_memory("m1"), server.list_conflicts):
        began = time.monotonic()
        reply = tool()
        assert time.monotonic() - began < 1
        assert "the embedding model couldn't be loaded (network unreachable)" in reply
        assert server._started.wait(5)
    assert tries and not any(tries)  # every try was warm_up's, in the background
    assert quiet.mems == {}


def test_without_warm_up_tools_dont_wait(monkeypatch, quiet, folder, terminal):
    # tests and `mnemolith` commands call the tools directly: nothing is loading in the background to wait for
    monkeypatch.setattr(server, "_warming", False)
    monkeypatch.setattr(server, "_started", threading.Event())
    monkeypatch.setattr(server, "START_WAIT", 30)
    began = time.monotonic()
    server.recall("x")
    assert time.monotonic() - began < 5


# ---------- 1. a folder that isn't there or can't be read ----------

def test_a_missing_folder_is_named_instead_of_answering_from_the_current_folder(home, quiet, desktop, monkeypatch):
    gone = home / "Documents" / "beta-test"
    monkeypatch.setenv("MNEMOLITH_REPO", str(gone))
    monkeypatch.delenv("MNEMOLITH_PROJECT", raising=False)
    monkeypatch.chdir(home)
    monkeypatch.setattr(server, "run", no_engine)
    reply = server.recall("what do you remember?")
    assert reply == hints.folder_unreadable(str(gone), "the folder “Documents/beta-test” in your home folder".replace(
        "/", os.sep))
    assert "beta-test" in reply and "Privacy & Security → Files and Folders" in reply
    assert "No current memories" not in reply and "doesn't mean there are no memories" in reply
    saved = server.remember("Deploys go out on Fridays.")
    assert saved.startswith("Mnemolith can't open") and "Not saved: nothing was stored." in saved
    assert server.check_stale() == reply  # nothing is checked (or retired) against files it can't see


def test_the_terminal_wording_names_mnemolith_repo(home, quiet, terminal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_REPO", str(home / "nowhere"))
    reply = server.recall("x")
    assert reply.startswith(f"Mnemolith can't open the folder MNEMOLITH_REPO names ({home / 'nowhere'})")


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs a folder this user can't read (POSIX permissions, not root)")
def test_a_folder_that_cant_be_read_is_named_too(quiet, folder, desktop, monkeypatch):
    monkeypatch.setattr(server, "run", no_engine)
    folder.chmod(0)
    try:
        reply = server.recall("x")
    finally:
        folder.chmod(0o755)
    assert reply.startswith("Mnemolith can't open the folder it keeps memories for")


def test_an_unfilled_placeholder_is_not_a_folder_problem(quiet, home, terminal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_REPO", "${user_config.folder}")  # ignored, as config.repo_override always did
    monkeypatch.chdir(home)
    assert server._folder_problem() == ""


# ---------- 1. an empty search says "no memories yet" only when it's true ----------

def add(e: Engine, project: str, n: int):
    for i in range(n):
        mid = f"m{len(e.mems) + 1}"
        e.mems[mid] = {"id": mid, "project": project, "text": f"fact {i}", "status": "active", "files": ""}


def test_an_empty_search_on_a_project_with_memories_says_how_many_didnt_match(quiet, folder, terminal):
    add(quiet, "beta-test", 5)
    add(quiet, "other", 2)
    reply = server.recall("something unrelated")
    assert reply.split("\n")[1] == "None of this project's 5 memories match this."
    assert "No current memories" not in reply and "no memories yet" not in reply


def test_one_memory_and_plain_words(quiet, folder, desktop):
    add(quiet, "beta-test", 1)
    assert server.recall("x").split("\n")[1] == "The one memory in the project “beta-test” doesn't match this."
    add(quiet, "beta-test", 2)
    assert server.recall("x").split("\n")[1] == "None of the 3 memories in the project “beta-test” match this."


def test_a_truly_empty_project_says_no_memories_yet_and_names_it(quiet, folder, desktop):
    add(quiet, "other", 4)  # other projects' memories don't count
    lines = server.recall("x").split("\n")
    assert lines[0] == "Project “beta-test”, from the folder “" + os.path.join("Documents", "beta-test") + \
        "” in your home folder."
    assert lines[1] == "No current memories match this: the project “beta-test” has no memories yet."


def test_a_project_with_only_older_memories_doesnt_say_no_memories_yet(quiet, folder, terminal):
    add(quiet, "beta-test", 2)
    for m in quiet.mems.values():
        m["status"] = "stale"
    reply = server.recall("x")
    assert reply.split("\n")[1] == ("No current memories match this: project beta-test has no current memories, "
                                    "only 2 older memories that were retired, replaced or marked possibly outdated.")
    assert "no memories yet" not in reply
    quiet.mems["m2"]["status"] = "superseded"
    del quiet.mems["m1"]
    assert "only one older memory that was retired, replaced or marked possibly outdated" in server.recall("x")


def test_when_the_count_cant_be_checked_it_says_still_starting(quiet, folder, terminal, monkeypatch):
    def run(*args):
        if args[0] == "MEM.LIST":
            raise server.EngineDown("the engine stopped answering")
        return quiet(*args)
    monkeypatch.setattr(server, "run", run)
    assert server.recall("x") == hints.still_starting()


# ---------- 1. the likely cause: the older Claude Desktop entry answered next to the extension ----------

def test_the_extensions_own_server_is_marked_in_its_manifest():
    manifest = json.loads((Path(__file__).parent.parent / "desktop-extension" / "manifest.json").read_text(
        encoding="utf-8"))
    assert manifest["server"]["mcp_config"]["env"]["MNEMOLITH_EXTENSION"] == "1"


@pytest.fixture
def old_entry(home, desktop_files, desktop, quiet, monkeypatch):
    """A server started from the old claude_desktop_config.json entry: the home folder, project "claude-desktop"
    (connect._desktop_entry's default), the way it ran on the Mac next to the extension."""
    monkeypatch.setenv("MNEMOLITH_REPO", str(home))
    monkeypatch.setenv("MNEMOLITH_PROJECT", "claude-desktop")
    monkeypatch.chdir(home)
    monkeypatch.setattr(server, "git_toplevel", lambda: None)
    add(quiet, "beta-test", 5)  # the extension's project, in the same engine
    return desktop_files


def test_the_old_entry_says_it_is_the_older_connection_while_the_extension_is_installed(old_entry, home, quiet,
                                                                                        monkeypatch):
    folder = home / "Documents" / "beta-test"
    install_extension(old_entry, folder=str(folder))
    monkeypatch.setattr(server, "run", no_engine)
    reply = server.recall("what do you remember about this project?")
    assert reply == hints.old_desktop_connection(
        "the folder “" + os.path.join("Documents", "beta-test") + "” in your home folder")
    assert flat(reply).startswith("This is an older, separate Mnemolith connection in Claude Desktop")
    assert "Mnemolith extension for the folder “" in reply and "Remove the older connection" in reply
    assert "No current memories" not in reply and "no memories yet" not in reply
    saved = server.remember("Deploys go out on Fridays.")
    assert "Nothing was saved here." in saved and "older, separate Mnemolith connection" in saved


def test_without_the_extension_the_old_entry_answers_as_before(old_entry, quiet):
    assert "project “claude-desktop” has no memories yet" in server.recall("x")
    assert server.remember("Deploys go out on Fridays.").startswith("Saved as")
    assert [m["project"] for m in quiet.mems.values()].count("claude-desktop") == 1


def test_the_old_entry_answers_when_the_extension_is_turned_off_or_unknown(old_entry, quiet):
    install_extension(old_entry, enabled=False)
    assert "has no memories yet" in server.recall("x")
    (old_entry / "extensions-installations.json").write_text("{not json", encoding="utf-8")
    assert "has no memories yet" in server.recall("x")  # unknown: the tools keep working


def test_the_plain_notice_speaks_in_one_voice(desktop):
    text = flat(hints.old_desktop_connection("the folder “notes” in your home folder"))
    assert "ask you" not in text
    assert ("Tell the user, once, how to remove this older connection: they open the Mnemolith dashboard (you can "
            "open it for them), go to Settings, then AI tools, Claude Desktop, and choose Remove the older "
            "connection, then quit and reopen Claude Desktop.") in text


def test_the_extensions_own_server_answers_normally(old_entry, quiet, monkeypatch):
    install_extension(old_entry, folder="/somewhere")
    monkeypatch.setenv("MNEMOLITH_EXTENSION", "1")
    assert "has no memories yet" in server.recall("x")


def test_other_tools_never_get_the_notice(old_entry, quiet, monkeypatch):
    install_extension(old_entry)
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    assert server._old_desktop_entry() == ""


# ---------- 2. telling whether the extension is installed ----------

def test_no_listing_means_no_extension(desktop_files):
    assert connect.claude_desktop_extension() is None
    assert connect.desktop_extension_refusal() == ""


def test_installed_and_enabled_with_its_folder(desktop_files):
    install_extension(desktop_files, folder="/work/Documents/beta-test")
    assert connect.claude_desktop_extension() == {"installed": True, "enabled": True,
                                                  "folder": "/work/Documents/beta-test", "id": EXT_ID}


def test_installed_but_turned_off(desktop_files):
    install_extension(desktop_files, enabled=False)
    assert connect.claude_desktop_extension()["enabled"] is False


def test_installed_but_never_set_up_counts_as_not_enabled(desktop_files):
    # Desktop doesn't start an extension whose required settings are missing (main.log, 01-researcher.md)
    install_extension(desktop_files, settings=False)
    assert connect.claude_desktop_extension() == {"installed": True, "enabled": False, "folder": "", "id": EXT_ID}


def test_only_other_extensions_installed(desktop_files):
    install_extension(desktop_files, ext_id="ant.dir.gh.someone.other-tool")
    assert connect.claude_desktop_extension() is None


def test_a_directory_install_of_ours_is_recognised_by_its_name(desktop_files):
    install_extension(desktop_files, ext_id="ant.dir.gh.anishchugh05.mnemolith")
    assert connect.claude_desktop_extension()["installed"] is True


@pytest.mark.parametrize("text", ["{not json", "[]", '{"extensions": []}', "\xff"])
def test_a_garbled_listing_is_unknown(desktop_files, text):
    (desktop_files / "extensions-installations.json").write_bytes(text.encode("latin-1"))
    assert connect.claude_desktop_extension() == {"installed": None, "enabled": None, "folder": "", "id": ""}
    assert "couldn't read Claude Desktop's list of extensions" in connect.desktop_extension_refusal()


def test_garbled_settings_leave_enabled_unknown(desktop_files):
    install_extension(desktop_files)
    (desktop_files / "Claude Extensions Settings" / f"{EXT_ID}.json").write_text("{oops", encoding="utf-8")
    assert connect.claude_desktop_extension() == {"installed": True, "enabled": None, "folder": "", "id": EXT_ID}


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_claude_desktops_config_is_where_each_os_keeps_it(platform, tmp_path, monkeypatch):
    # conftest stands in for claude_desktop_config in every test; this checks the real one. It branches on
    # sys.platform only (not os.name), so patching sys.platform is enough on any OS (m1768).
    set_home(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    expected = {"darwin": tmp_path / "Library" / "Application Support", "win32": tmp_path / "Roaming",
                "linux": tmp_path / "xdg"}[platform] / "Claude" / "claude_desktop_config.json"
    assert REAL_CLAUDE_DESKTOP_CONFIG() == expected
    monkeypatch.delenv("APPDATA")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    fallback = {"darwin": tmp_path / "Library" / "Application Support", "win32": tmp_path / "AppData" / "Roaming",
                "linux": tmp_path / ".config"}[platform] / "Claude" / "claude_desktop_config.json"
    assert REAL_CLAUDE_DESKTOP_CONFIG() == fallback


def test_with_two_installations_an_enabled_one_wins(desktop_files):
    install_extension(desktop_files, ext_id="ant.dir.gh.anishchugh05.mnemolith", enabled=False, folder="/work/old")
    install_extension(desktop_files, enabled=True, folder="/work/beta-test")  # sorts after the first id
    listing = {"extensions": {"ant.dir.gh.anishchugh05.mnemolith": {}, EXT_ID: {}}}
    (desktop_files / "extensions-installations.json").write_text(json.dumps(listing), encoding="utf-8")
    assert connect.claude_desktop_extension() == {"installed": True, "enabled": True, "folder": "/work/beta-test",
                                                  "id": EXT_ID}
    install_extension(desktop_files, enabled=False, folder="/work/beta-test")
    (desktop_files / "extensions-installations.json").write_text(json.dumps(listing), encoding="utf-8")
    assert connect.claude_desktop_extension()["enabled"] is False  # all turned off: off


def test_userdata_is_where_claude_desktop_config_lives(desktop_files):
    assert connect.claude_desktop_config().parent == desktop_files


# ---------- 2. no second Claude Desktop entry while the extension is installed ----------

def test_connect_refuses_while_the_extension_is_installed(desktop_files):
    install_extension(desktop_files, folder="/work/Documents/beta-test")
    done, message = connect.connect_claude_desktop("/work/Documents/beta-test")
    assert done is False
    assert "already uses the Mnemolith extension for the folder /work/Documents/beta-test" in message
    assert "two separate memory stores" in message
    assert not (desktop_files / "claude_desktop_config.json").exists()
    install_extension(desktop_files, enabled=False)
    done, message = connect.connect_claude_desktop()
    assert done is False and "(turned off)" in message
    assert not (desktop_files / "claude_desktop_config.json").exists()


def test_the_cli_and_setup_leave_claude_desktop_alone_without_asking(desktop_files, monkeypatch, capsys):
    install_extension(desktop_files)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: pytest.fail("asked for a folder"))
    done, message = cli._connect_tool("claude-desktop", argparse.Namespace(folder=None))
    assert done is None and "already uses the Mnemolith extension" in message
    assert cli.cmd_connect(argparse.Namespace(print=False, tools=["claude-desktop"], folder=None)) == 0
    out = capsys.readouterr().out
    assert cli.WARN in out and cli.FAIL not in out
    assert not (desktop_files / "claude_desktop_config.json").exists()


def test_api_tools_says_claude_desktop_is_connected_through_the_extension(desktop_files, monkeypatch):
    monkeypatch.setattr(ui, "_uninstall_command", lambda: "")
    install_extension(desktop_files, folder="/work/Documents/beta-test")
    tool = next(t for t in ui.api_tools(None, None)["tools"] if t["id"] == "claude-desktop")
    assert tool["via"] == "extension" and tool["enabled"] is True and tool["installed"] is True
    assert tool["folder"] == "/work/Documents/beta-test" and tool["folder_name"] == "beta-test"
    assert tool["old_entry"] is False
    # the older entry too: the page offers to remove it
    (desktop_files / "claude_desktop_config.json").write_text(json.dumps(
        {"mcpServers": {"mnemolith": {"command": "x", "env": {"MNEMOLITH_PROJECT": "claude-desktop"}},
                        "other": {"command": "y"}}}), encoding="utf-8")
    tool = next(t for t in ui.api_tools(None, None)["tools"] if t["id"] == "claude-desktop")
    assert tool["via"] == "extension" and tool["old_entry"] is True
    with pytest.raises(ui.ApiError) as refused:
        ui.api_tool_connect(None, {"tool": "claude-desktop", "folder": "/work/Documents/beta-test"})
    assert refused.value.status == 409 and "Mnemolith extension" in str(refused.value)
    ui.api_tool_disconnect(None, {"tool": "claude-desktop"})  # "Remove the older connection"
    servers = json.loads((desktop_files / "claude_desktop_config.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers == {"other": {"command": "y"}}  # only our entry went


def test_api_tools_without_the_extension_or_with_an_unreadable_list(desktop_files, monkeypatch):
    monkeypatch.setattr(ui, "_uninstall_command", lambda: "")
    tool = next(t for t in ui.api_tools(None, None)["tools"] if t["id"] == "claude-desktop")
    assert tool["via"] == "config" and tool["old_entry"] is False
    (desktop_files / "extensions-installations.json").write_text("{oops", encoding="utf-8")
    tool = next(t for t in ui.api_tools(None, None)["tools"] if t["id"] == "claude-desktop")
    assert tool["via"] == "unknown"


def test_without_the_extension_the_dashboard_connects_only_with_a_folder(desktop_files, home, monkeypatch):
    with pytest.raises(ui.ApiError) as refused:
        ui.api_tool_connect(None, {"tool": "claude-desktop"})
    assert refused.value.status == 400 and "Choose the folder" in str(refused.value)
    with pytest.raises(ui.ApiError):
        ui.api_tool_connect(None, {"tool": "claude-desktop", "folder": "   "})
    assert not (desktop_files / "claude_desktop_config.json").exists()
    chosen = home / "Documents" / "beta-test"
    chosen.mkdir(parents=True)
    monkeypatch.setattr(engine, "ensure_running", lambda *a, **k: None)
    monkeypatch.setattr(repos, "add", lambda path: {"name": Path(path).name, "path": str(Path(path).resolve()),
                                                    "github": None})
    reply = ui.api_tool_connect(None, {"tool": "claude-desktop", "folder": str(chosen)})
    assert "project \"beta-test\"" in reply["message"]
    env = json.loads((desktop_files / "claude_desktop_config.json").read_text(encoding="utf-8"))[
        "mcpServers"]["mnemolith"]["env"]
    assert env["MNEMOLITH_REPO"] == str(chosen.resolve()) and "MNEMOLITH_PROJECT" not in env


# ---------- 2. the dashboard's words ----------

def test_the_dashboard_says_connected_through_the_extension_and_offers_no_connect_then():
    start = PAGE.index("function desktopExtensionRow(")
    row = PAGE[start:PAGE.index("\n}\n", start)]
    assert "Claude Desktop is connected through the Mnemolith extension${where}." in row
    assert "for the folder “${tool.folder_name}”" in row
    assert "\"Connect\"" not in row and "toolAction(tool, \"connect\"" not in row
    assert "There’s also an older Mnemolith connection in Claude Desktop, so Claude sees two separate memory " \
           "stores." in row
    assert "\"Remove the older connection\"" in row and "toolAction(tool, \"disconnect\", remove)" in row
    assert "tool.via === \"extension\" || tool.via === \"unknown\")) return desktopExtensionRow(tool)" in PAGE


def test_the_dashboards_connect_for_claude_desktop_asks_for_a_folder():
    start = PAGE.index("function desktopFolderForm(")
    form = PAGE[start:PAGE.index("\n}\n", start)]
    assert "Which folder should Claude Desktop’s memories belong to?" in form
    assert "/api/pick-folder" in form and "Choose a folder…" in form  # the same picker as Add a project folder
    assert "{ folder: input.value.trim() }" in form
    assert "if (desktop) { state.desktopFolder = \"\"; renderTools();" in PAGE


def test_a_failed_check_for_the_older_connection_is_tried_again(monkeypatch, desktop):
    monkeypatch.setenv("MNEMOLITH_EXTENSION", "1")
    monkeypatch.setattr(server, "_OLD_ENTRY_CHECKED", False)
    answers = iter([OSError("config busy"), True, True])

    def connected():
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(connect, "claude_desktop_connected", connected)
    assert server._old_entry_note() == ""  # the check failed: nothing said, not counted
    assert server._old_entry_note() == hints.old_connection_also()  # tried again, and said
    assert server._old_entry_note() == ""  # once a session


# ---------- doctor and status: never suggest `mnemolith connect claude-desktop` next to the extension ----------

OLD_ENTRY = {"mcpServers": {"mnemolith": {"command": "x", "env": {"MNEMOLITH_PROJECT": "claude-desktop"}}}}


def doctor_says(desktop_files, monkeypatch, capsys) -> str:
    """Runs `mnemolith doctor` with Claude Desktop as the only tool, detected as installed, and nothing else touched."""
    monkeypatch.setattr(engine, "find_java", lambda: ("java", 17))
    monkeypatch.setattr(engine, "probe", lambda: None)
    monkeypatch.setattr(config, "mender_enabled", lambda: False)
    monkeypatch.setattr(connect, "TOOLS", ["claude-desktop"])
    monkeypatch.setattr(connect, "detected", lambda: ["claude-desktop"])
    monkeypatch.setattr(server, "project_name", lambda: "demo")
    monkeypatch.setattr(server, "git_toplevel", lambda: None)
    cli.cmd_doctor(argparse.Namespace())
    return capsys.readouterr().out


@pytest.mark.parametrize("enabled, wording", [(True, "uses the Mnemolith extension"),
                                              (False, "turned off in Claude Desktop's settings")])
def test_doctor_with_the_extension_installed_never_suggests_connecting_claude_desktop(
        desktop_files, monkeypatch, capsys, enabled, wording):
    install_extension(desktop_files, enabled=enabled, folder="/work/notes")
    out = doctor_says(desktop_files, monkeypatch, capsys)
    assert "Claude Desktop uses the Mnemolith extension" in out and wording in out
    assert "connect claude-desktop" not in out and "not connected" not in out


def test_doctor_when_it_cant_tell_whether_the_extension_is_installed_says_so_and_suggests_nothing(
        desktop_files, monkeypatch, capsys):
    (desktop_files / "extensions-installations.json").write_text("{oops", encoding="utf-8")
    out = doctor_says(desktop_files, monkeypatch, capsys)
    assert "Couldn't read Claude Desktop's list of extensions" in out and "unknown" in out
    assert "connect claude-desktop" not in out


def test_doctor_without_the_extension_still_suggests_the_old_connection(desktop_files, monkeypatch, capsys):
    out = doctor_says(desktop_files, monkeypatch, capsys)
    assert "claude-desktop is installed but not connected. Run `mnemolith connect claude-desktop`." in out


def test_doctor_with_the_extension_and_the_old_entry_warns_about_two_stores(desktop_files, monkeypatch, capsys):
    install_extension(desktop_files, folder="/work/notes")
    (desktop_files / "claude_desktop_config.json").write_text(json.dumps(OLD_ENTRY), encoding="utf-8")
    out = doctor_says(desktop_files, monkeypatch, capsys)
    assert "Claude Desktop uses the Mnemolith extension" in out
    assert "also has an older Mnemolith entry" in out and "two memory stores" in out
    assert "connect claude-desktop" not in out


@pytest.mark.parametrize("files", ["enabled", "disabled", "unknown"])
def test_setup_never_fails_or_suggests_connect_claude_desktop_next_to_the_extension(desktop_files, monkeypatch, files):
    if files == "unknown":
        (desktop_files / "extensions-installations.json").write_text("{oops", encoding="utf-8")
    else:
        install_extension(desktop_files, enabled=files == "enabled")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: pytest.fail("asked for a folder"))
    done, message = cli._connect_tool("claude-desktop", argparse.Namespace(folder=None))
    assert done is None  # left as it is: not a failure, so setup's "run `mnemolith connect ...`" line doesn't name it
    assert "mnemolith connect" not in message
    assert not (desktop_files / "claude_desktop_config.json").exists()


def test_status_counts_the_extension_as_a_connection(desktop_files, monkeypatch, capsys):
    install_extension(desktop_files, folder="/work/notes")
    monkeypatch.setattr(connect, "TOOLS", ["claude-desktop"])
    monkeypatch.setattr(engine, "probe", lambda: None)
    monkeypatch.setattr(config, "mender_enabled", lambda: False)
    cli.cmd_status(argparse.Namespace())
    out = capsys.readouterr().out
    assert "Connected tools: claude-desktop (the Mnemolith extension)" in out and "run `mnemolith connect`" not in out
