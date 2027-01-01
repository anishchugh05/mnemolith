"""Fixes from the Claude Desktop extension test of 0.5.0b1 (task 2026-12-09-desktop-b2-fixes, items 3 to 6, and the
older-connection line in recall).

3. In Claude Desktop nothing writes AGENTS.md, CLAUDE.md or a pointer file into the person's folder: sync_to_files is
   not a tool there, sync_files refuses, and the other writers (team.add_pointer, mnemolith.md, the merge rule, the
   workflow, the dashboard's team routes) do nothing or refuse.
4. Plain words show no similarity numbers (recall, remember, list_conflicts, team lines, the dashboard's chips).
5. The extension's folder field reads "Your work folder".
6. recall's brief history says what differs when a retired note has the same text as a current one.
Extra. The extension's own server tells Claude, once a session, that the older Claude Desktop entry is still there.

No engine, no Java, no network: stand-ins for the engine, HOME and USERPROFILE a tmp folder.
"""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mnemolith import config, connect, hints, server, team, ui
from test_beta_polish_server import set_home
from test_desktop_b2 import PAGE, desktop, desktop_files, home, quiet, terminal  # noqa: F401  (fixtures)

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((ROOT / "desktop-extension" / "manifest.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """HOME and USERPROFILE are a tmp folder, and so is everything Mnemolith derives from the home folder when it
    is imported (config.HOME, config.SETTINGS_FILE): a guard that regressed in these tests would write into tmp, never
    into the real ~/.mnemolith."""
    fake = tmp_path.parent / f"{tmp_path.name}-home"  # beside the test's own folder, so that one stays empty
    fake.mkdir()
    set_home(monkeypatch, fake)
    monkeypatch.setattr(config, "HOME", fake / ".mnemolith")
    monkeypatch.setattr(config, "SETTINGS_FILE", fake / ".mnemolith" / "settings.json")
    return fake


def listing(tmp_path, source):
    """The tools a server started for `source` registers, in a fresh process (they're chosen when it starts)."""
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "MNEMOLITH_HOME": str(tmp_path / "mh"),
           "MNEMOLITH_EMBEDDER": "fake", "PYTHONPATH": str(ROOT), "MNEMOLITH_SOURCE": source}
    for var in ("MNEMOLITH_NO_TERMINAL", "AETHER_NO_TERMINAL", "MNEMOLITH_REPO", "MNEMOLITH_PROJECT"):
        env.pop(var, None)
    code = ("import asyncio, json\nfrom mnemolith import server\n"
            "print(json.dumps(sorted(t.name for t in asyncio.run(server.mcp.list_tools()))))")
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True,
                         encoding="utf-8",
                         timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


# ---------- 3. no notes or pointer files in the person's folder ----------

def test_a_claude_desktop_server_has_no_sync_to_files_tool_and_others_do(tmp_path):
    assert "sync_to_files" not in listing(tmp_path, "claude-desktop")
    assert "sync_to_files" in listing(tmp_path, "claude-code")
    assert "recall" in listing(tmp_path, "claude-desktop")


def test_the_manifest_no_longer_lists_sync_to_files():
    names = [t["name"] for t in MANIFEST["tools"]]
    assert "sync_to_files" not in names and "recall" in names and "open_dashboard" in names
    assert MANIFEST["tools_generated"] is True
    assert "AGENTS.md" not in json.dumps(MANIFEST["tools"])


def written(folder: Path):
    return sorted(p.name for p in folder.iterdir())


def test_sync_files_refuses_in_claude_desktop_and_writes_nothing(tmp_path, monkeypatch, desktop):
    monkeypatch.setattr(server, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(server, "run", lambda *a: pytest.fail(f"the engine was asked {a[:1]}"))
    assert server.sync_files() == server.NO_FILES_IN_DESKTOP
    assert server.sync_to_files() == server.NO_FILES_IN_DESKTOP  # called directly: refused before anything else
    assert written(tmp_path) == []
    (tmp_path / "CLAUDE.md").write_text("# Notes\n", encoding="utf-8")  # an existing file isn't touched either
    server.sync_files()
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == "# Notes\n"
    assert "doesn" in server.NO_FILES_IN_DESKTOP and "terminal" not in server.NO_FILES_IN_DESKTOP


def test_sync_files_still_writes_for_a_terminal(tmp_path, monkeypatch, terminal):
    monkeypatch.setattr(server, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "run", lambda *a: [("m1", "active", "", "Deploys go out on Fridays.")])
    assert server.sync_files() == "AGENTS.md: created"
    assert "Deploys go out on Fridays." in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")


def test_the_pointer_the_team_adds_to_notes_files_is_never_added_in_claude_desktop(tmp_path, desktop):
    (tmp_path / "CLAUDE.md").write_text("# Notes\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    assert team.add_pointer(tmp_path) == []
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == "# Notes\n"
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == "# Agents\n"


def test_the_pointer_is_still_added_for_a_terminal(tmp_path, terminal):
    (tmp_path / "CLAUDE.md").write_text("# Notes\n", encoding="utf-8")
    assert [p.name for p in team.add_pointer(tmp_path)] == ["CLAUDE.md"]
    assert team.POINTER_MARK in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")


def test_the_team_index_merge_rule_and_workflow_are_not_created_in_claude_desktop(tmp_path, desktop):
    assert team.write_index(tmp_path) is False
    assert team.ensure_merge_rule(tmp_path) is False
    assert team.write_workflow(tmp_path) is False
    assert written(tmp_path) == []


def test_the_dashboards_team_routes_refuse_to_write_files_in_claude_desktop(tmp_path, monkeypatch, desktop):
    monkeypatch.setattr(ui, "_team_repo", lambda body: tmp_path)
    monkeypatch.setattr(ui.repo_tools, "git_top", lambda repo: repo)
    with pytest.raises(ui.ApiError) as sync:
        ui.api_team_sync({}, {"project": "shop"})
    with pytest.raises(ui.ApiError) as join:  # starting a team memory writes .mnemolith/ and mnemolith.md
        ui.api_team_join({}, {"project": "shop"})
    assert sync.value.status == 409 and join.value.status == 409
    assert written(tmp_path) == []
    assert not (tmp_path / "AGENTS.md").exists() and not (tmp_path / "CLAUDE.md").exists()
    assert not config.SETTINGS_FILE.exists()  # nothing was joined or saved in the settings


def test_a_desktop_session_leaves_the_folder_without_notes_files(tmp_path, monkeypatch, desktop, quiet):
    """Every writer found, one after the other, in one folder: it ends up as empty as it began."""
    monkeypatch.setattr(server, "repo_root", lambda: tmp_path)
    server.sync_files()
    server.sync_to_files()
    team.add_pointer(tmp_path)
    team.write_index(tmp_path)
    team.ensure_merge_rule(tmp_path)
    team.write_workflow(tmp_path)
    assert written(tmp_path) == []


# ---------- 4. no similarity numbers in plain words ----------

def stand_in_for_remember(monkeypatch):
    def run(*args):
        if args[0] == "MEM.GET":
            return ["text", "Deploys go out on Fridays."]
        return []
    for name, value in (("run", run), ("embed", lambda text: ["0.1"]), ("project_name", lambda: "shop"),
                        ("root_for_save", lambda: ""), ("_team_hits", lambda *a: []),
                        ("add_memory", lambda *a, **k: ("m9", "possible_conflict", "m2")),
                        ("nearby", lambda *a: (0.91, [("m4", 0.73, "Fridays are deploy days.")],
                                               [("m5", 0.41, "Deploys use the blue pipeline.")])),
                        ("link_problem", lambda files, root=None: ""), ("_remember_repo_location", lambda *a, **k: None)):
        monkeypatch.setattr(server, name, value)


def test_remember_shows_no_similarity_in_plain_words_and_keeps_the_rest(monkeypatch, desktop):
    stand_in_for_remember(monkeypatch)
    reply = server.remember("We deploy on Fridays.")
    assert "similarity" not in reply
    assert "0.91" not in reply and "0.73" not in reply and "0.41" not in reply
    assert "Possible duplicate of [m2]: Deploys go out on Fridays." in reply
    assert "Possible duplicate of [m4]: Fridays are deploy days." in reply
    assert "Related existing memories:\n[m5] Deploys use the blue pipeline." in reply
    assert reply.index("[m2]") < reply.index("[m4]") < reply.index("[m5]")  # the order stays


def test_remember_still_shows_similarity_for_a_terminal(monkeypatch, terminal):
    stand_in_for_remember(monkeypatch)
    reply = server.remember("We deploy on Fridays.")
    assert "Possible duplicate of [m2] (similarity 0.91): Deploys go out on Fridays." in reply
    assert "Possible duplicate of [m4] (similarity 0.73): Fridays are deploy days." in reply
    assert "[m5] (similarity 0.41) Deploys use the blue pipeline." in reply


def recall_with(monkeypatch, hits):
    real = server.run
    monkeypatch.setattr(server, "run", lambda *a: hits if a[0] == "MEM.SEARCH" and "STATUS" not in a else real(*a))


def test_recall_shows_no_similarity_in_plain_words_but_does_for_a_terminal(monkeypatch, desktop, quiet):
    recall_with(monkeypatch, [("m1", "0.91", "Deploys go out on Fridays."), ("m2", "0.52", "We use Postgres.")])
    plain = server.recall("deploys")
    assert "similarity" not in plain and "0.91" not in plain
    assert plain.index("[m1] Deploys go out on Fridays.") < plain.index("[m2] We use Postgres.")
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    loud = server.recall("deploys")
    assert "[m1] (similarity 0.91) Deploys go out on Fridays." in loud and "[m2] (similarity 0.52)" in loud


def test_list_conflicts_shows_no_similarity_in_plain_words_but_does_for_a_terminal(monkeypatch, desktop):
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "run", lambda *a: [("m9", "New one.", "m2", "Old one.", "0.88")])
    plain = server.list_conflicts()
    assert "similarity" not in plain and "0.88" not in plain
    assert 'm9 "New one." is a possible duplicate or contradiction of m2 "Old one."' in plain
    assert "resolve_conflict(new_id, old_id, replaces_old=True)" in plain
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    assert 'm2 "Old one." (similarity 0.88)' in server.list_conflicts()


def test_a_team_line_has_no_similarity_in_plain_words(tmp_path, monkeypatch, desktop):
    mem = team.Memory("deploy", tmp_path / "deploy.md", "Deploys go out on Fridays.", {}, [])
    monkeypatch.setattr(team, "changed", lambda m, root, unread=None: [])
    assert team.line(mem, tmp_path, 0.83) == "[team:deploy] Deploys go out on Fridays."
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    assert team.line(mem, tmp_path, 0.83) == "[team:deploy] (similarity 0.83) Deploys go out on Fridays."


def test_the_dashboard_hides_scores_and_similarity_in_plain_mode():
    assert "m.score !== undefined && !PLAIN ?" in PAGE
    assert "${PLAIN ? \"\" : ` (similarity ${c.similarity.toFixed(2)})`}" in PAGE


# ---------- 5. the extension's folder field ----------

def test_the_folder_field_is_called_your_work_folder_and_explained_in_one_line():
    folder = MANIFEST["user_config"]["folder"]
    assert folder["title"] == "Your work folder" and folder["type"] == "directory" and folder["required"] is True
    assert folder["description"].count(".") == 2 and "\n" not in folder["description"]  # two short sentences, one line
    assert "memories" in folder["description"] and "linked to files" in folder["description"]
    assert "Folder to remember" not in json.dumps(MANIFEST)
    assert MANIFEST["server"]["mcp_config"]["env"]["MNEMOLITH_REPO"] == "${user_config.folder}"


def test_no_text_in_the_repo_still_calls_the_field_folder_to_remember():
    for path in list(ROOT.glob("*.md")) + list((ROOT / "docs").glob("**/*")) + list((ROOT / "website").glob("**/*")) \
            + list((ROOT / "desktop-extension").glob("*.json")):
        if path.is_file() and path.suffix in (".md", ".html", ".json", ".txt"):
            assert "Folder to remember" not in path.read_text(encoding="utf-8", errors="replace"), path


# ---------- 6. recall's history says what differs between a retired note and a current one with the same text ----------

TEXT = "Deploys go out on Fridays."


def history_engine(monkeypatch, old_files="x.pdf@h1", new_files="x.pdf#page-1@h2", old_text=TEXT, broken=False,
                   reason="replaced by m5"):
    def run(*args):
        if args[0] == "MEM.SEARCH":
            return [("m3", "0.9", old_text)] if args[args.index("STATUS") + 1] == "superseded" else []
        if args[0] == "MEM.GET":
            if broken:
                raise RuntimeError("engine hiccup")
            data = {"m3": {"text": old_text, "files": old_files}, "m5": {"text": TEXT, "files": new_files}}[args[1]]
            return [x for kv in data.items() for x in kv]
        if args[0] == "MEM.LIST" and args[2:] == ("STATUS", "stale"):
            return []  # m3 is replaced and m5 current: none is marked outdated
        raise AssertionError(args)
    monkeypatch.setattr(server, "run", run)
    monkeypatch.setattr(server, "status_reason", lambda mid: reason)
    monkeypatch.setattr(server, "repo_root", lambda: Path("/work/shop"))


def test_history_says_how_the_links_differ_in_plain_words(monkeypatch, desktop):
    history_engine(monkeypatch)
    [line] = server.past_versions("shop", ["0.1"], 3, [("m5", "Deploys  go out\non Fridays.")])  # spacing differs
    assert line == ('[m3] "Deploys go out on Fridays." (replaced by m5; linked to the whole of x.pdf; '
                    'the current [m5] is linked to page 1 in x.pdf)')
    assert "#" not in line and "`" not in line


def test_history_says_how_the_links_differ_with_the_link_syntax_for_a_terminal(monkeypatch, terminal):
    history_engine(monkeypatch)
    [line] = server.past_versions("shop", ["0.1"], 3, [("m5", TEXT)])
    assert line == ('[m3] "Deploys go out on Fridays." (replaced by m5; linked to x.pdf; '
                    'the current [m5] is linked to x.pdf#page-1)')


def test_history_with_the_same_links_says_so(monkeypatch, terminal):
    history_engine(monkeypatch, old_files="x.pdf@h1", new_files="x.pdf@h9")
    [line] = server.past_versions("shop", ["0.1"], 3, [("m5", TEXT)])
    assert line.endswith("(replaced by m5; same text and links as the current [m5])")


def test_history_for_different_text_or_without_current_notes_is_as_before(monkeypatch, terminal):
    history_engine(monkeypatch, old_text="Deploys go out on Thursdays.")
    assert server.past_versions("shop", ["0.1"], 3, [("m5", TEXT)]) == \
        ['[m3] "Deploys go out on Thursdays." (replaced by m5)']
    history_engine(monkeypatch)
    assert server.past_versions("shop", ["0.1"]) == ['[m3] "Deploys go out on Fridays." (replaced by m5)']


def test_history_is_best_effort_when_a_lookup_fails(monkeypatch, terminal):
    history_engine(monkeypatch, broken=True)
    assert server.past_versions("shop", ["0.1"], 3, [("m5", TEXT)]) == \
        ['[m3] "Deploys go out on Fridays." (replaced by m5)']


REAL_PAST_VERSIONS = server.past_versions  # taken at import, before any fixture replaces it


def test_recall_passes_its_own_hits_so_the_history_names_the_difference(monkeypatch, desktop, quiet):
    history_engine(monkeypatch)
    monkeypatch.setattr(server, "past_versions", REAL_PAST_VERSIONS)  # `quiet` stood it in
    run = server.run
    monkeypatch.setattr(server, "run", lambda *a: [("m5", "0.95", TEXT)]
                        if a[0] == "MEM.SEARCH" and "STATUS" not in a else run(*a))
    reply = server.recall("deploys")
    assert "(replaced by m5; linked to the whole of x.pdf; the current [m5] is linked to page 1 in x.pdf)" in reply




# ---------- Extra: the extension's server mentions the older Claude Desktop entry, once ----------

def write_old_entry(user_data: Path):
    (user_data / "claude_desktop_config.json").write_text(
        json.dumps({"mcpServers": {"mnemolith": {"command": "mnemolith", "args": ["serve"]}}}), encoding="utf-8")


@pytest.fixture
def extension_server(monkeypatch, desktop_files):
    monkeypatch.setenv("MNEMOLITH_EXTENSION", "1")
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    monkeypatch.setattr(server, "_OLD_ENTRY_CHECKED", False)
    return desktop_files


def test_the_extension_says_once_that_the_older_connection_is_still_there(monkeypatch, extension_server, quiet):
    write_old_entry(extension_server)
    first = server.recall("anything")
    assert hints.old_connection_also() in first
    assert "older, separate Mnemolith connection" in first and "two memory stores" in first
    assert "Settings → AI tools → Claude Desktop → Remove the older connection" in first
    assert "`" not in hints.old_connection_also()  # plain words: no commands
    assert hints.old_connection_also() not in server.recall("anything")  # once per session


def test_the_extension_says_nothing_when_the_older_entry_is_gone(monkeypatch, extension_server, quiet):
    assert "older, separate" not in server.recall("anything")  # no config file at all
    (extension_server / "claude_desktop_config.json").write_text(json.dumps({"mcpServers": {"other": {}}}),
                                                                 encoding="utf-8")
    assert "older, separate" not in server.recall("anything")


def test_an_unreadable_desktop_config_never_breaks_recall(monkeypatch, extension_server, quiet):
    (extension_server / "claude_desktop_config.json").write_text("{not json", encoding="utf-8")
    assert "older, separate" not in server.recall("anything")
    monkeypatch.setattr(server, "_OLD_ENTRY_CHECKED", False)
    monkeypatch.setattr(connect, "claude_desktop_connected", lambda: (_ for _ in ()).throw(OSError("boom")))
    assert server._old_entry_note() == ""


def test_only_the_extensions_own_server_makes_that_check(monkeypatch, desktop_files, quiet):
    write_old_entry(desktop_files)
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    monkeypatch.delenv("MNEMOLITH_EXTENSION", raising=False)
    monkeypatch.setattr(server, "_OLD_ENTRY_CHECKED", False)
    assert server._old_entry_note() == ""


# ---------- 3b. an index that's already there is kept up to date; one that isn't is never created ----------

def team_folder(tmp_path, monkeypatch):
    """A repo whose team memory was started from a terminal (so it has mnemolith.md), then used from Desktop."""
    repo = tmp_path / "shop"
    repo.mkdir()
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    monkeypatch.delenv("MNEMOLITH_EXTENSION", raising=False)
    team.init(repo)
    monkeypatch.setattr(team, "_embeddings", lambda texts: [[0.0]] * len(texts), raising=False)
    return repo


def test_hints_desktop_is_the_source_or_the_extension_not_the_words(monkeypatch):
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    monkeypatch.delenv("MNEMOLITH_EXTENSION", raising=False)
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    assert not hints.desktop() and not hints.plain()
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")  # plain words, but this isn't Claude Desktop
    assert hints.plain() and not hints.desktop()
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL")
    monkeypatch.setenv("MNEMOLITH_EXTENSION", "1")
    assert hints.desktop()
    monkeypatch.delenv("MNEMOLITH_EXTENSION")
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    assert hints.desktop() and hints.plain()


def test_plain_words_alone_do_not_stop_a_terminal_from_syncing(tmp_path, monkeypatch, terminal):
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    monkeypatch.setattr(server, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "run", lambda *a: [("m1", "active", "", "A fact.")])
    assert server.sync_files() == "AGENTS.md: created"


def test_desktop_keeps_an_existing_index_up_to_date_when_it_shares(tmp_path, monkeypatch):
    repo = team_folder(tmp_path, monkeypatch)
    assert (repo / team.INDEX).exists()
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    mem = team.add(repo, "Deploys go out on Fridays.", [])
    assert mem.name in (repo / team.INDEX).read_text(encoding="utf-8")
    assert team.index_outdated(repo) is False
    monkeypatch.setattr(ui, "_team_repo", lambda body: repo)
    assert ui._and_index(repo) == f" and {team.INDEX}"
    assert f"Commit {mem.path.relative_to(repo).as_posix()} and {team.INDEX} " in \
        ui.api_team_edit({}, {"project": "shop", "name": mem.name, "text": "Deploys go out on Mondays."})["message"]
    assert "mnemolith.md was updated too" in hints.team_shared(mem.id, "x.md", "", index=True)
    assert team.POINTER_MARK not in "".join(p.read_text(encoding="utf-8") for p in repo.glob("*.md"))


def test_desktop_shows_the_out_of_date_prompt_only_when_the_index_exists(tmp_path, monkeypatch):
    repo = team_folder(tmp_path, monkeypatch)
    team.add(repo, "Deploys go out on Fridays.", [])
    (repo / team.INDEX).write_text("old\n", encoding="utf-8")
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    monkeypatch.setattr(ui, "_team_repo", lambda body: repo)
    assert team.index_outdated(repo)
    assert "Updated" in ui.api_team_sync({}, {"project": "shop"})["message"]  # Sync works on an existing index
    assert not team.index_outdated(repo)


def test_desktop_never_creates_the_index_and_says_nothing_about_updating_it(tmp_path, monkeypatch):
    repo = team_folder(tmp_path, monkeypatch)
    (repo / team.INDEX).unlink()
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    mem = team.add(repo, "Deploys go out on Fridays.", [])
    assert not (repo / team.INDEX).exists() and not (repo / ".github").exists()
    monkeypatch.setattr(ui, "_team_repo", lambda body: repo)
    assert ui._and_index(repo) == ""
    for message in (ui.api_team_edit({}, {"project": "shop", "name": mem.name, "text": "Deploys go out on Mondays."})
                    ["message"],
                    hints.team_shared(mem.id, "x.md", "", index=False)):
        assert "mnemolith.md" not in message and "updated too" not in message
    with pytest.raises(ui.ApiError) as sync:
        ui.api_team_sync({}, {"project": "shop"})
    assert sync.value.status == 409 and not (repo / team.INDEX).exists()


def test_the_terminal_message_still_names_the_index_when_it_is_missing(tmp_path, monkeypatch, terminal):
    assert ui._and_index(tmp_path) == f" and {team.INDEX}"


def test_history_asks_the_engine_for_links_only_when_the_text_matches(monkeypatch, terminal):
    history_engine(monkeypatch, old_text="Deploys go out on Thursdays.")
    asked = []
    inner = server.run
    monkeypatch.setattr(server, "run", lambda *a: asked.append(a[0]) or inner(*a))
    server.past_versions("shop", ["0.1"], 3, [("m5", TEXT)])
    assert "MEM.GET" not in asked
    history_engine(monkeypatch)
    inner = server.run
    asked.clear()
    monkeypatch.setattr(server, "run", lambda *a: asked.append(a[0]) or inner(*a))
    server.past_versions("shop", ["0.1"], 3, [("m5", TEXT)])
    assert asked.count("MEM.GET") == 2
