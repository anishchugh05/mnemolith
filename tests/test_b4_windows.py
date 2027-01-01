"""Fixes from a Windows 11 test of 0.5.0b4 in Claude Desktop:

- what Claude reads says "marked outdated", never "retired", for a memory whose linked file changed
  ("retire" stays the word for a memory someone replaces or retires on purpose);
- the extension's own server names, on the first recall of a session, the folder it keeps memories for, so
  someone whose reinstall kept an older folder setting sees it. Not in other tools, and not when the folder is gone.

No engine, no Java, no network: the engine is an in-memory stand-in, HOME a tmp folder.
"""
import asyncio
import os

import pytest

from mnemolith import config, hints, server
from test_desktop_b2 import desktop, desktop_files, home, quiet, terminal  # noqa: F401  (fixtures)


def tool_descriptions() -> dict:
    """What Claude receives for each tool: the descriptions the MCP server registers, whitespace flattened."""
    return {t.name: " ".join(t.description.split()) for t in asyncio.run(server.mcp.list_tools())}


@pytest.fixture
def folder(home, monkeypatch):
    """The extension's folder setting (MNEMOLITH_REPO), a made-up folder "work" in the test's home, not in git."""
    f = home / "work"
    f.mkdir(parents=True)
    monkeypatch.setenv("MNEMOLITH_REPO", str(f))
    for var in ("MNEMOLITH_PROJECT", "MEMORY_PROJECT", "MEMORY_REPO"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(home)
    monkeypatch.setattr(server, "git_toplevel", lambda: None)
    monkeypatch.setattr(server, "_added_folders", {})
    return f


# ---------- a file change is "marked outdated" ----------

def test_what_claude_reads_never_says_retired_for_a_file_change():
    tools = tool_descriptions()
    for text in (server.INSTRUCTIONS, tools["check_stale"], tools["confirm_memory"]):
        assert "retire" not in text.lower(), text
    assert "marked outdated automatically when they change" in server.INSTRUCTIONS
    assert "and mark those memories outdated" in tools["check_stale"]
    assert "Also lists memories marked outdated earlier and still waiting for a decision." in tools["check_stale"]
    assert "after it was marked outdated because a linked file changed" in tools["confirm_memory"]


STALE = '[m7] "Deploys go out on Fridays." is now marked outdated: notes.txt changed since this was saved.'


def test_recall_says_marked_outdated_for_memories_whose_files_changed(monkeypatch, folder, desktop, quiet):
    monkeypatch.setattr(server, "check_staleness", lambda *a, **k: [STALE])
    reply = server.recall("deploys")
    assert "These memories were just marked outdated because files they depend on changed. If one is" in reply
    assert "retired" not in reply


def test_recall_with_mender_on_says_marked_outdated_too(monkeypatch, folder, desktop, quiet):
    monkeypatch.setattr(server, "check_staleness", lambda *a, **k: [STALE])
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(server, "_refresh_drafts", lambda: None)
    monkeypatch.setattr(server, "_waiting_fixes", lambda: 0)
    reply = server.recall("deploys")
    assert "These memories were just marked outdated because files they depend on changed. Mender drafts" in reply
    assert "retired" not in reply


# ---------- the extension names its folder once a session ----------

@pytest.fixture
def extension(monkeypatch, desktop_files):
    monkeypatch.setenv("MNEMOLITH_EXTENSION", "1")
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    monkeypatch.setattr(server, "_OLD_ENTRY_CHECKED", False)
    monkeypatch.setattr(server, "_FOLDER_TOLD", False)


def test_the_first_recall_of_a_session_names_the_folder_and_the_second_does_not(folder, extension, quiet):
    first = server.recall("anything")
    shown = "the folder “work” in your home folder"
    sentence = hints.extension_folder(shown)
    assert sentence in first
    assert first.startswith("Project “work”, from " + shown + ".")  # where_from names the same folder
    assert ("Tell the user once, in passing, that Mnemolith keeps memories for " + shown + ", which is “Your work "
            "folder” in the Mnemolith extension's settings in Claude Desktop and can be changed there.") == sentence
    assert "`" not in sentence and "MNEMOLITH_REPO" not in sentence  # plain words
    assert "Your work folder" not in server.recall("anything")  # once per session


def test_a_folder_inside_a_git_repository_names_the_repository_recall_reads(monkeypatch, home, extension, quiet):
    repo = home / "code"
    chosen = repo / "notes"
    chosen.mkdir(parents=True)
    monkeypatch.setenv("MNEMOLITH_REPO", str(chosen))
    monkeypatch.chdir(home)
    monkeypatch.setattr(server, "git_toplevel", lambda: repo)  # the git top is the chosen folder's parent
    monkeypatch.setattr(server, "_added_folders", {})
    reply = server.recall("anything")
    top = "the folder “code” in your home folder"
    inside = "the folder “" + os.path.join("code", "notes") + "” in your home folder"
    assert reply.startswith("Project “code”, from " + top + ".")
    sentence = ("Tell the user once, in passing, that Mnemolith keeps memories for " + top + ", the repository that "
                + inside + " is in; " + inside + " is “Your work folder” in the Mnemolith extension's settings in "
                "Claude Desktop and can be changed there.")
    assert sentence == hints.extension_folder(top, inside) and sentence in reply
    assert "keeps memories for " + inside not in reply  # never the subfolder as where memories are kept


def test_other_tools_never_name_the_folder_this_way(monkeypatch, folder, terminal, quiet):
    monkeypatch.setattr(server, "_FOLDER_TOLD", False)
    assert "Your work folder" not in server.recall("anything")
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")  # the old claude_desktop_config.json entry
    monkeypatch.delenv("MNEMOLITH_EXTENSION", raising=False)
    assert "Your work folder" not in server.recall("anything")
    assert server._FOLDER_TOLD is False


def test_a_folder_that_is_gone_gets_only_the_folder_notice_and_the_name_comes_later(monkeypatch, home, extension,
                                                                                      quiet):
    gone = home / "work"
    monkeypatch.setenv("MNEMOLITH_REPO", str(gone))
    monkeypatch.chdir(home)
    reply = server.recall("anything")
    assert "Your work folder" not in reply and reply == server._folder_problem()  # one notice, not two
    assert server._FOLDER_TOLD is False  # not used up: said once the folder can be read
    gone.mkdir(parents=True)
    monkeypatch.setattr(server, "git_toplevel", lambda: None)
    monkeypatch.setattr(server, "_added_folders", {})
    assert "Your work folder" in server.recall("anything")


def test_still_starting_or_engine_down_leaves_the_name_unused(monkeypatch, folder, extension, quiet):
    real_starting, real_check = server._starting, server.check_staleness
    monkeypatch.setattr(server, "_starting", lambda *a, **k: "Mnemolith is still starting.")
    assert server.recall("anything") == "Mnemolith is still starting."
    assert server._FOLDER_TOLD is False
    monkeypatch.setattr(server, "_starting", real_starting)

    def down(*a, **k):
        raise server.EngineDown("its engine isn't running")
    monkeypatch.setattr(server, "check_staleness", down)
    assert "Your work folder" not in server.recall("anything")
    assert server._FOLDER_TOLD is False
    monkeypatch.setattr(server, "check_staleness", real_check)
    assert "Your work folder" in server.recall("anything")  # the next good recall names it
    assert server._FOLDER_TOLD is True


def test_no_folder_setting_names_nothing(monkeypatch, extension):
    monkeypatch.delenv("MNEMOLITH_REPO", raising=False)
    monkeypatch.delenv("MEMORY_REPO", raising=False)
    assert server._folder_note() == ""
    monkeypatch.setenv("MNEMOLITH_REPO", "${user_config.folder}")  # Claude Desktop didn't fill it in
    assert server._folder_note() == ""
    assert server._FOLDER_TOLD is False
