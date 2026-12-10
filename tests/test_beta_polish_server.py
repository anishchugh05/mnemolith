"""The beta polish on the server's side (task 2026-12-08-beta-polish, items 3-7):

- the server instructions and the recall / remember descriptions say to call recall first when the user asks what the
  AI remembers or knows, or about their project, folder or files, and remember when told to remember something;
  the instructions stay short, because `mnemolith connect` also writes them into CLAUDE.md / AGENTS.md;
- recall's reply starts by naming the project and the folder it read;
- older memories (retired, replaced, possibly outdated) come after the current ones as brief history: the id, the
  start of the text and what happened, at most 3, with explain_memory for the rest;
- in plain mode (Claude Desktop, or MNEMOLITH_NO_TERMINAL) no reply shows a link's raw syntax (path#part@hash),
  a hash, backticks or a port number: a link reads as section “Pricing” in plan.docx or function “product” in
  shop.py. Outside plain mode the developer wording is unchanged (the exact texts are pinned in the other tests).

No engine, no Java, no network: the engine is an in-memory stand-in (test_desktop_prep.Engine) and config.HOME is a
tmp folder. Run with `python -m pytest tests`.
"""
import asyncio
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemolith import config, connect, hints, server, team, ui
from test_desktop_prep import Engine
from test_document_parts import PLAN, docx, edited


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    monkeypatch.delenv("AETHER_NO_TERMINAL", raising=False)


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)


def flat(text: str) -> str:
    return " ".join(text.split())


# ---------- (4) instructions and descriptions ----------

def test_the_instructions_say_when_to_recall_and_remember_and_stay_short():
    text = flat(server.INSTRUCTIONS)
    assert text.startswith("Mnemolith is this project's shared memory")
    assert "checked against the files it's linked to, so it doesn't go stale silently" in text
    assert "checked against the code" not in text
    assert ("- Call recall at the start of every task, and when the user asks what you remember or know about this "
            "project, before answering from your own memory.") in text
    # calm for developers: the wider "folder or files" trigger is only in recall's description (Lead, fix round)
    assert "folder or files" not in text
    assert "When the user asks you to remember, save, or note something" in text and "call remember" in text
    assert "instead of any built-in memory" in text
    # calm, for developers reading their CLAUDE.md / AGENTS.md: no shouting, no "must"
    assert not re.search(r"\b(ALWAYS|NEVER|MUST|IMPORTANT)\b", server.instructions(True, True))
    assert "must" not in text.lower()
    assert len(server.INSTRUCTIONS) < 1000
    # well under the 4,096-character limit on server instructions at https://code.claude.com/docs/en/mcp
    assert len(server.instructions(True, True)) < 2000
    assert "check the files" in server.MENDER_INSTRUCTIONS


def test_connect_writes_the_same_short_instructions(tmp_path):
    scratch = tmp_path / "scratch-instructions.md"  # never a real CLAUDE.md or AGENTS.md
    connect.add_instructions(scratch)
    written = scratch.read_text(encoding="utf-8")
    assert server.INSTRUCTIONS in written and "Call recall at the start of every task" in written


def tool_descriptions() -> dict:
    return {t.name: flat(t.description) for t in asyncio.run(server.mcp.list_tools())}


def test_recall_says_to_call_it_first_when_asked_what_the_ai_remembers():
    recall = tool_descriptions()["recall"]
    assert recall.startswith("Search this project's shared memory by meaning")
    assert ("Call it first, before answering from your own built-in memory, whenever the user asks what you "
            "remember or know, or asks about their project, folder or files.") in recall
    assert "at the start of every task" in recall
    assert "names the project and folder it read" in recall
    assert "Current memories come first" in recall and "never rely on those" in recall
    assert "explain_memory <id> shows a memory's full history" in recall
    assert recall.index("Call it first") < 400  # key text first


def test_remember_says_to_use_it_when_told_to_remember_save_or_note():
    remember = tool_descriptions()["remember"]
    assert remember.startswith("Save a durable fact to this project's shared memory")
    assert ("Use this, not your own built-in memory or a notes file, whenever the user asks you to remember, save "
            "or note something about their project, folder or files") in remember
    assert "replaces:" in remember and "files:" in remember  # the parameters are still explained
    assert len(remember) < 4096


# ---------- (5) recall names its project and folder ----------

@pytest.fixture
def quiet_recall(monkeypatch):
    """recall with the engine and the extras stood in: nothing matches unless a test says so."""
    for name, value in (("check_staleness", lambda *a, **k: []), ("embed", lambda text: ["0.1"]),
                        ("run", lambda *args: []), ("_team_hits", lambda *args: []), ("_team_on_hold", lambda: []),
                        ("_team_invite", lambda: []), ("_team_needs_git", lambda: []),
                        ("_setup_memories", lambda *args: []), ("past_versions", lambda *args: []),
                        ("_engine_flip_notice", lambda: ""), ("MENDER_ON", False)):
        monkeypatch.setattr(server, name, value)


def set_home(monkeypatch, path):
    """Make `path` the home folder the way each OS reads it: Path.home() uses HOME on Mac and Linux, and USERPROFILE
    on Windows (where HOME is ignored, and the temp folder lies under the real home)."""
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    assert Path.home() == Path(path)


# The folder below the home folder, written with this OS's separator, as replies show it ("code\checkout-service" on
# Windows).
CODE = os.path.join("code", "checkout-service")


@pytest.fixture
def home_folder(tmp_path, monkeypatch):
    """A folder ~/code/checkout-service, opened as Claude Desktop opens a folder (MNEMOLITH_REPO, no project
    name: the project is the folder's name, m1707)."""
    set_home(monkeypatch, tmp_path)
    folder = tmp_path / "code" / "checkout-service"
    folder.mkdir(parents=True)
    monkeypatch.chdir(folder)
    monkeypatch.setenv("MNEMOLITH_REPO", str(folder))
    for var in ("MNEMOLITH_PROJECT", "MEMORY_PROJECT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_remember_repo_location", lambda *a, **k: None)
    return folder


def test_recall_names_the_project_and_folder_for_a_terminal(quiet_recall, home_folder, terminal):
    assert server.repo_root() == home_folder and server.project_name() == "checkout-service"
    assert server.recall("anything") == f"Project checkout-service (folder ~{os.sep}{CODE})\n" \
                                         "No current memories match this: project checkout-service has no " \
                                         "memories yet."


def test_recall_names_the_project_and_folder_in_plain_words_in_claude_desktop(quiet_recall, home_folder, desktop,
                                                                             monkeypatch):
    reply = server.recall("anything")
    assert reply == (f"Project “checkout-service”, from the folder “{CODE}” in your home folder.\n"
                     "No current memories match this: the project “checkout-service” has no memories yet.")
    monkeypatch.setattr(server, "run", lambda *a: [("m1", "0.91", "Deploys go out on Fridays.")]
                        if a[0] == "MEM.SEARCH" else [])
    assert server.recall("deploys").split("\n") == [
        f"Project “checkout-service”, from the folder “{CODE}” in your home folder.",
        "[m1] Deploys go out on Fridays."]  # no similarity number in plain words


def test_the_folder_is_named_as_it_is_outside_the_home_folder(tmp_path, monkeypatch, terminal):
    set_home(monkeypatch, tmp_path / "someone")
    elsewhere = tmp_path / "shared" / "plans"
    assert server.shown_folder(elsewhere) == str(elsewhere)
    assert server.shown_folder(tmp_path / "someone") == "~"
    monkeypatch.setattr(config, "SOURCE", "claude-desktop")
    assert server.shown_folder(elsewhere) == f"the folder “{elsewhere}”"
    assert server.shown_folder(tmp_path / "someone") == "your home folder"


def test_a_named_project_keeps_its_name_in_the_header(quiet_recall, home_folder, terminal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_PROJECT", "claude-desktop")
    assert server.recall("x").split("\n")[0] == f"Project claude-desktop (folder ~{os.sep}{CODE})"


# ---------- (6) current memories first, older ones as brief history ----------

LONG = ("We deploy from the release branch every Friday afternoon, after the full test suite and the smoke tests "
        "pass on staging, and only with two reviews.")


def history_engine(monkeypatch, n: int = 4):
    """MEM.SEARCH finds n older memories of each kind; their reasons are as the engine stores them."""
    reasons = {}

    def run(*args):
        if args[0] == "MEM.SEARCH" and "STATUS" in args:
            status = args[args.index("STATUS") + 1]
            hits = []
            for i in range(n):
                mid = f"m{(10 if status == 'stale' else 20) + i}"
                reasons[mid] = ("`deploy` in ops.py changed since this was saved" if status == "stale" else
                                f"replaced by m9: \"{LONG}\"")
                hits.append((mid, str(0.9 - i / 50 - (0.01 if status == "superseded" else 0)), LONG))  # alternating
            return hits
        return []
    monkeypatch.setattr(server, "run", run)
    monkeypatch.setattr(server, "status_reason", lambda mid: reasons.get(mid, ""))
    monkeypatch.setattr(server, "repo_root", lambda: Path("."))


def test_older_memories_are_brief_and_at_most_three(monkeypatch, terminal):
    history_engine(monkeypatch)
    lines = server.past_versions("shop", ["0.1"])
    assert len(lines) == 3
    for line in lines:
        text = re.match(r'\[m\d+\] "(.*)" \(', line).group(1)
        assert text.endswith("…") and len(text) <= server.BRIEF and LONG.startswith(text[:-1])
        assert LONG not in line
    assert lines[0] == f"[m10] \"{LONG[:99].rstrip()}…\" (possibly outdated: `deploy` in ops.py changed since this " \
                       "was saved)"
    assert lines[1].endswith("(replaced by m9)")  # the newer memory's id, not its whole text again


def test_recall_lists_brief_history_after_the_current_memories_and_points_to_explain_memory(monkeypatch, terminal):
    history_engine(monkeypatch)
    real_run = server.run
    monkeypatch.setattr(server, "run", lambda *a: [("m9", "0.95", "Deploys go out on Fridays.")]
                        if a[0] == "MEM.SEARCH" and "STATUS" not in a else real_run(*a))
    for name, value in (("check_staleness", lambda *a, **k: []), ("embed", lambda text: ["0.1"]),
                        ("project_name", lambda: "shop"), ("where_from", lambda: "Project shop (folder ~/shop)"),
                        ("_team_hits", lambda *args: []), ("_team_on_hold", lambda: []), ("_team_invite", lambda: []),
                        ("_team_needs_git", lambda: []), ("_setup_memories", lambda *args: []),
                        ("_engine_flip_notice", lambda: ""), ("MENDER_ON", False)):
        monkeypatch.setattr(server, name, value)
    lines = server.recall("deploys").split("\n")
    assert lines[:3] == ["Project shop (folder ~/shop)", "[m9] (similarity 0.95) Deploys go out on Fridays.", ""]
    assert lines[3] == server.HISTORY_HEADER
    assert "don't rely on them" in lines[3] and "explain_memory <id> shows the full history" in lines[3]
    assert len(lines) == 7 and all(line.startswith("[m") for line in lines[4:])


def test_brief_history_reads_in_plain_words_in_claude_desktop(monkeypatch, desktop):
    history_engine(monkeypatch)
    first = server.past_versions("shop", ["0.1"])[0]
    assert "(possibly outdated: part “deploy” in ops.py changed since this was saved)" in first
    assert "`" not in first


def test_a_retired_memory_says_why_briefly(monkeypatch, terminal):
    monkeypatch.setattr(server, "run", lambda *a: [("m3", "0.9", "Old fact.")]
                        if a[0] == "MEM.SEARCH" and a[a.index("STATUS") + 1] == "stale" else [])
    monkeypatch.setattr(server, "status_reason", lambda mid: "wrong: " + "x" * 300)
    line = server.past_versions("shop", ["0.1"])[0]
    assert line.startswith('[m3] "Old fact." (retired: wrong: xxx') and line.endswith("…)")
    assert len(line) < 140


# ---------- (3, 7) plain words in Claude Desktop: every reply that can show a link ----------

class LinkEngine(Engine):
    """The stand-in engine, plus what these replies need: searches that find memories by status, and history
    entries as the real engine writes them ("created ... linked to <links>", "re-linked to <links> (reason)")."""

    def __call__(self, *args):
        if args[0] == "MEM.SEARCH":
            status = args[args.index("STATUS") + 1] if "STATUS" in args else "active"
            return [(m["id"], "0.9", m["text"]) for m in self.mems.values()
                    if m["project"] == args[1] and m["status"] == status]
        if args[0] == "MEM.ADD":
            reply = super().__call__(*args)
            m = self.mems[reply[0]]
            links = m["files"].split(",") if m["files"] else []
            m["history"].append(["1", "created", "by test (session s)" + (", linked to " + ", ".join(links)
                                                                          if links else "")])
            return reply
        if args[0] == "MEM.FILES":
            reason = args[args.index("REASON") + 1] if "REASON" in args else ""
            self.mems[args[1]]["history"].append(["3", "re-linked", "to " + ", ".join(args[2].split(","))
                                                  + (f" ({reason})" if reason else "")])
        return super().__call__(*args)


SHOP = "def product(p):\n    return p * 2\n\n\ndef helper():\n    return 1\n"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A plain folder with a Word document and a Python file, opened in an AI tool, with Mender on."""
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    # a home folder of its own, so the project folder is outside it on every OS (on Windows the temp folder is
    # otherwise under the real home)
    set_home(monkeypatch, tmp_path / "user")
    monkeypatch.setattr(team, "_vectors", None)
    for var in ("MNEMOLITH_REPO", "MEMORY_REPO", "MNEMOLITH_PROJECT", "MEMORY_PROJECT", "MNEMOLITH_PORT",
                "MNEMOLITH_HOME", "GIT_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(server, "_added_folders", {})
    monkeypatch.setattr(server, "_registered", set())
    monkeypatch.setattr(server, "_engine_flip_notice", lambda: "")
    e = LinkEngine()
    monkeypatch.setattr(server, "run", e)
    monkeypatch.setattr(server, "db", lambda: e)
    root = tmp_path / "shop"
    root.mkdir()
    docx(root / "plan.docx")
    (root / "shop.py").write_text(SHOP, encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setenv("MNEMOLITH_REPO", str(root))
    return root


def stale_replies(root: Path, monkeypatch) -> dict:
    """Saves memories linked to a Word section and a function, changes both, and collects every reply that can
    show a link: remember, recall, check_stale, list_stale, explain_memory, confirm_memory (refused: a part is
    gone), propose_fix, the not-downloaded note, open_dashboard and a team memory's line."""
    out = {"remember": server.remember("Prices start at 10 for every plan.",
                                       files=["plan.docx#Pricing", "shop.py#product"])}
    assert out["remember"].startswith("Saved as m1"), out["remember"]
    assert server.remember("The helper returns one.", files=["shop.py#helper"]).startswith("Saved as m2")
    assert server.remember("Prices started at 8.", files=["plan.docx#Pricing"]).startswith("Saved as m3")
    server.run("MEM.STATUS", "m3", "superseded", "REASON", "replaced by m1: \"Prices start at 10 for every plan.\"")
    out["recall before"] = server.recall("prices")
    docx(root / "plan.docx", edited(PLAN, "Prices start at 10.", "Prices start at 12."))
    (root / "shop.py").write_text(SHOP.replace("p * 2", "p * 3").replace("def helper():\n    return 1\n", ""),
                                  encoding="utf-8")
    out["check_stale"] = server.check_stale()
    out["recall"] = server.recall("prices")
    out["list_stale"] = server.list_stale()
    out["explain_memory"] = server.explain_memory("m1")
    out["confirm_memory (part gone)"] = server.confirm_memory("m2")
    out["propose_fix"] = server.propose_fix("m1", "Prices start at 12 for every plan.",
                                            "plan.docx's Pricing section now says 12.")
    out["not downloaded"] = "\n".join(server.not_downloaded_note({"m1": ["plan.docx#Pricing", "shop.py#product"]}))
    monkeypatch.setattr(ui, "in_background", lambda: "http://127.0.0.1:7381/#token=t")
    monkeypatch.setattr(ui, "open_in_browser", lambda url: True)
    out["open_dashboard"] = server.open_dashboard()
    monkeypatch.setattr(team, "changed", lambda m, r, unread=None: ["`Pricing` in plan.docx changed"])  # as team.changed says it
    out["team line"] = team.line(SimpleNamespace(id="team:pricing", one_line="Prices start at 10."), root)
    return out


RAW = {"a hash": re.compile(r"@(?:c1-)?[0-9a-f]{6,}|\bc1-[0-9a-f]{6,}"),
       "link syntax": re.compile(r"\.\w+#\S"),
       "a backtick": re.compile("`"),
       "a port": re.compile(r"127\.0\.0\.1|localhost|:\d{4,5}\b|\bport\b", re.I)}  # not a time like 10:00


def test_no_reply_shows_link_syntax_hashes_backticks_or_ports_in_claude_desktop(folder, monkeypatch, desktop):
    replies = stale_replies(folder, monkeypatch)
    for name, reply in replies.items():
        for what, pattern in RAW.items():
            assert not pattern.search(reply), (name, what, reply)
    assert replies["check_stale"].startswith("[m1] \"Prices start at 10 for every plan.\" is now marked outdated: "
                                             "section “Pricing” in plan.docx changed, function “product” in shop.py "
                                             "changed.")
    assert "section “Pricing” in plan.docx changed" in replies["recall"]
    # a part that's gone can't be read to tell its kind: it's a "part"
    assert "[m2] \"The helper returns one.\" is now marked outdated: part “helper” is no longer in shop.py." in \
           replies["check_stale"]
    assert "Why stale: section “Pricing” in plan.docx changed, function “product” in shop.py changed since this " \
           "was saved." in replies["list_stale"]
    assert "linked files: section “Pricing” in plan.docx, function “product” in shop.py" in \
           replies["explain_memory"]
    assert "active -> stale: section “Pricing” in plan.docx changed" in replies["explain_memory"]
    assert "created: by test, linked to section “Pricing” in plan.docx, function “product” in shop.py" in \
           replies["explain_memory"]
    assert replies["confirm_memory (part gone)"].startswith("m2 depends on part “helper” in shop.py, which no "
                                                             "longer exists. Nothing changed.")
    assert "wasn't checked against section “Pricing” in plan.docx, function “product” in shop.py" in \
           replies["not downloaded"]
    assert replies["open_dashboard"].startswith("Opened the Mnemolith dashboard in the default browser.\n")
    assert "possibly outdated: section “Pricing” in plan.docx changed" in replies["team line"]
    # what the AI needs to act is still there: memory ids and file names
    for name in ("recall", "check_stale", "list_stale", "explain_memory"):
        assert "m1" in replies[name] and "plan.docx" in replies[name] and "shop.py" in replies[name], name
    assert replies["recall before"].split("\n")[0] == "Project “shop”, from the folder “" + str(folder) + "”."
    assert "[m3] \"Prices started at 8.\" (replaced by m1)" in replies["recall before"]


def test_the_same_replies_keep_the_developer_wording_outside_claude_desktop(folder, monkeypatch, terminal):
    replies = stale_replies(folder, monkeypatch)
    assert replies["check_stale"].startswith("[m1] \"Prices start at 10 for every plan.\" is now marked outdated: "
                                             "`Pricing` in plan.docx changed, `product` in shop.py changed.")
    assert "Why stale: `Pricing` in plan.docx changed, `product` in shop.py changed since this was saved." in \
           replies["list_stale"]
    assert re.search(r"linked files: plan\.docx#Pricing@c1-[0-9a-f]{12},shop\.py#product@[0-9a-f]{12}",
                     replies["explain_memory"])
    assert "(session s)" in replies["explain_memory"]
    assert replies["confirm_memory (part gone)"].startswith("m2 depends on `helper` in shop.py, which no longer "
                                                             "exists.")
    assert "wasn't checked against plan.docx#Pricing, shop.py#product" in replies["not downloaded"]
    assert replies["open_dashboard"].startswith("Opened the Mnemolith dashboard in the default browser: "
                                                "http://127.0.0.1:7381/#token=t\n")
    assert "possibly outdated: `Pricing` in plan.docx changed since this was confirmed; check the files before " \
           "relying on it" in replies["team line"]
    assert "check the files, then call propose_fix" in replies["list_stale"]
    assert replies["recall before"].split("\n")[0] == f"Project shop (folder {folder})"


def test_stored_reasons_keep_the_developer_wording(folder, monkeypatch, desktop):
    """Plain words are only for showing: what's saved in the engine stays as describe writes it, so a terminal (or
    an older version) reading the same memory later sees what it always did."""
    stale_replies(folder, monkeypatch)
    assert server.status_reason("m1") == ("`Pricing` in plan.docx changed, `product` in shop.py changed since this "
                                          "was saved")


@pytest.mark.parametrize("link, plain", [
    ("plan.docx#Pricing", "section “Pricing” in plan.docx"),
    ("budget.xlsx#Q3", "sheet “Q3” in budget.xlsx"),
    ("report.pdf#page-3", "page 3 in report.pdf"),
    ("report.pdf#Intro", "part “Intro” in report.pdf"),
    ("README.md#Setup", "section “Setup” in README.md"),
    ("shop.py#product", "function “product” in shop.py"),
    ("shop.py#nothing_here", "part “nothing_here” in shop.py"),
    ("gone.py#product", "part “product” in gone.py"),
    ("plan.docx", "plan.docx"),
])
def test_a_link_in_plain_words(tmp_path, link, plain):
    (tmp_path / "shop.py").write_text(SHOP, encoding="utf-8")
    assert team.plain_link(link, tmp_path) == plain


def test_a_stored_reason_in_plain_words(tmp_path):
    (tmp_path / "shop.py").write_text(SHOP + "\nclass Cart:\n    pass\n", encoding="utf-8")
    assert team.plain_reason("`Pricing` in docs/plan.docx changed, `Cart` is no longer in shop.py, a.py was deleted "
                             "since this was saved", tmp_path) == (
        "section “Pricing” in docs/plan.docx changed, class “Cart” is no longer in shop.py, a.py was deleted since "
        "this was saved")
    assert team.plain_reason("`Q1` in my budget.xlsx changed.", tmp_path) == "sheet “Q1” in my budget.xlsx changed."
    assert team.plain_reason("no parts here: a.py changed") == "no parts here: a.py changed"


def test_a_reason_saved_with_a_hash_by_an_older_version_loses_the_hash(tmp_path):
    """As the dashboard's plainDetails does: "@<hex>", "@c1-<hex>", "@missing" and "@changing" are left out."""
    assert team.plain_reason("`Pricing@c1-abcdef123456` in plan.docx changed", tmp_path) == \
        "section “Pricing” in plan.docx changed"
    assert team.plain_reason("`Pricing` in plan.docx@c1-abcdef123456 changed", tmp_path) == \
        "section “Pricing” in plan.docx changed"
    assert team.plain_reason("a.py@0123456789abcdef0123 changed, b.md@missing and c.md@changing", tmp_path) == \
        "a.py changed, b.md and c.md"


def test_menders_saved_version_wording_reads_in_plain_words(tmp_path):
    assert team.plain_reason("`Pricing` wasn't in the saved version of plan.docx", tmp_path) == \
        "section “Pricing” wasn't in the saved version of plan.docx"


README = "# Tools\n\n## Install `uv`\n\nRun the installer.\n\n## Other\n\nNothing.\n"


def test_a_heading_with_backticks_reads_as_the_dashboard_shows_it(folder, monkeypatch, desktop):
    """A Markdown heading with its own backticks: describe stores "`Install `uv`` in README.md"; plain words keep the
    heading's backticks and drop only the delimiters (as the dashboard's plainReason does)."""
    (folder / "README.md").write_text(README, encoding="utf-8")
    monkeypatch.setattr(server, "MENDER_ON", False)
    said = server.remember("Install uv with the official installer.", files=["README.md#Install `uv`"])
    assert said.startswith("Saved as m1"), said
    (folder / "README.md").write_text(README.replace("Run the installer.", "Use brew."), encoding="utf-8")
    plain = "section “Install `uv`” in README.md changed"
    assert server.check_stale() == f"[m1] \"Install uv with the official installer.\" is now marked outdated: {plain}."
    assert server.status_reason("m1") == "`Install `uv`` in README.md changed since this was saved"  # stored as is
    assert f"(possibly outdated: {plain} since this was saved)" in server.recall("install")
    explained = server.explain_memory("m1")
    assert "linked files: section “Install `uv`” in README.md" in explained
    assert f"active -> stale: {plain} since this was saved" in explained


def test_a_heading_with_backticks_in_a_newly_stale_line_of_recall(folder, monkeypatch, desktop):
    (folder / "README.md").write_text(README, encoding="utf-8")
    monkeypatch.setattr(server, "MENDER_ON", False)
    server.remember("Install uv with the official installer.", files=["README.md#Install `uv`"])
    (folder / "README.md").write_text(README.replace("Run the installer.", "Use brew."), encoding="utf-8")
    assert ("[m1] \"Install uv with the official installer.\" is now marked outdated: section “Install `uv`” in "
            "README.md changed.") in server.recall("install")


def test_every_newly_stale_memory_is_listed_short_in_recall(folder, monkeypatch, terminal):
    """Newly stale memories are work to do, so recall lists all of them (no cap of 3), each shortened like the brief
    history, and points to list_stale for the whole of each."""
    long_texts = [f"Fact {i}: " + LONG for i in range(4)]
    for i, text in enumerate(long_texts):
        assert server.remember(text, files=["shop.py#product"]).startswith(f"Saved as m{i + 1}")
    (folder / "shop.py").write_text(SHOP.replace("p * 2", "p * 3"), encoding="utf-8")
    reply = server.recall("deploys")
    stale = [line for line in reply.split("\n") if "is now marked outdated" in line]
    assert [line.split("]", 1)[0] for line in stale] == ["[m1", "[m2", "[m3", "[m4"]
    for line, text in zip(stale, long_texts):
        shown = re.match(r'\[m\d\] "(.*)" is now', line).group(1)
        assert shown.endswith("…") and len(shown) <= server.BRIEF and text.startswith(shown[:-1])
        assert text not in reply
        assert line.endswith("is now marked outdated: `product` in shop.py changed.")
    assert "call list_stale to see what changed" in reply
    assert all(text in server.list_stale() for text in long_texts)  # list_stale shows them whole


def test_a_newly_stale_line_without_mender_says_where_to_read_it_whole(monkeypatch, terminal):
    for name, value in (("check_staleness", lambda *a, **k: ['[m1] "' + LONG + '" is now marked outdated: a.py changed.']),
                        ("embed", lambda text: ["0.1"]), ("run", lambda *a: []), ("project_name", lambda: "shop"),
                        ("where_from", lambda: "Project shop (folder ~/shop)"), ("_team_hits", lambda *a: []),
                        ("_team_on_hold", lambda: []), ("_team_invite", lambda: []), ("_team_needs_git", lambda: []),
                        ("_setup_memories", lambda *a: []), ("past_versions", lambda *a: []),
                        ("_engine_flip_notice", lambda: ""), ("MENDER_ON", False)):
        monkeypatch.setattr(server, name, value)
    reply = server.recall("x")
    assert "(explain_memory <id> shows one whole):" in reply
    assert f"[m1] \"{LONG[:99].rstrip()}…\" is now marked outdated: a.py changed." in reply


def test_kind_of_part_says_part_for_files_it_cant_read_but_raises_a_bug(tmp_path, monkeypatch):
    (tmp_path / "shop.py").write_text(SHOP, encoding="utf-8")
    assert team.kind_of_part("gone.py", "x", tmp_path) == "part"  # no such file

    def unreadable(self):
        raise PermissionError("no access")
    monkeypatch.setattr(Path, "read_bytes", unreadable)
    assert team.kind_of_part("shop.py", "product", tmp_path) == "part"
    monkeypatch.undo()

    def broken(text, name, markdown=False):
        raise RuntimeError("a bug")
    monkeypatch.setattr(team, "section_text", broken)
    with pytest.raises(RuntimeError):
        team.kind_of_part("shop.py", "product", tmp_path)


def test_list_stale_keeps_a_drafts_own_words(folder, monkeypatch, desktop):
    """Only Mender's lines about links get plain words; a draft's text is the AI's, kept as written."""
    stale_replies(folder, monkeypatch)
    from mnemolith import mender
    real = mender.describe_stale

    def with_a_draft(project, root, limit=10):
        return real(project, root, limit).replace(
            "  Why stale:", "  A draft is already waiting for the user's approval (Claude): \"Use `x` in y.py now.\". "
                            "Skip this one unless you think the draft is wrong.\n  Why stale:", 1)
    monkeypatch.setattr(mender, "describe_stale", with_a_draft)
    reply = server.list_stale()
    assert "\"Use `x` in y.py now.\"" in reply  # untouched
    assert "Why stale: section “Pricing” in plan.docx changed" in reply
