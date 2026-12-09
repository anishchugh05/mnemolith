"""Parts of documents: a part name can't hold "#", and in Markdown a fenced code block holds no headings.

(a) team.split_link splits a link at its last "#", so "README.md#Using C# today" would link part "today" of a file
"README.md#Using C" that doesn't exist, saved as missing from the start. Every way a part link is saved refuses it
(or, for links saved before, leaves it out), with nothing stored. Team sharing now refuses "," and "@" in a part's
name too, as personal links always have. A real file whose name holds "#" is still linked.

(b) In .md and .markdown files, a line in a fenced code block (``` or ~~~) never starts or ends a section, so a
`# comment` in a code sample doesn't cut the section short. Other files are read exactly as before.

These need no engine, no Java and no network: the engine is an in-memory stand-in, the folders are in tmp_path,
and config.HOME is a tmp folder. Run with `python -m pytest tests`.
"""
import random
import re
import subprocess
from typing import Optional

import pytest

from mnemolith import config, engine, mender, portability, server, team, ui

README = "# Notes\n\n## Using C# today\n\nIt works.\n\n## Intro\n\nHello.\n"
HASH_LINK = "README.md#Using C# today"
REFUSED = ('"README.md#Using C# today" names a part with a "#" in it, which a link can\'t hold. Link the whole file '
           '(README.md) or a part whose name has no "#".')


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


class FakeDb:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value
        return True


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    monkeypatch.setattr(team, "_vectors", None)
    for var in ("MNEMOLITH_REPO", "MEMORY_REPO", "MNEMOLITH_PROJECT", "MEMORY_PROJECT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_added_folders", {})
    monkeypatch.setattr(server, "_registered", set())
    fake = FakeDb()
    monkeypatch.setattr(server, "db", lambda: fake)
    monkeypatch.setattr(engine, "client", lambda *a, **k: fake)
    return tmp_path


@pytest.fixture
def repo(home):
    root = home / "shop"
    root.mkdir()
    (root / "README.md").write_text(README, encoding="utf-8")
    (root / "a#b.md").write_text("# Intro\n\nA file whose name holds a hash.\n", encoding="utf-8")
    (root / "app.py").write_text("def product(p):\n    return p * 1.25\n", encoding="utf-8")
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    git(root, "add", ".")
    git(root, "commit", "-qm", "one")
    return root


@pytest.fixture
def mems(monkeypatch):
    """An in-memory stand-in for the engine's memory commands."""
    mems = {}

    def run(*args):
        cmd = args[0]
        if cmd == "MEM.LIST":
            want = args[args.index("STATUS") + 1] if "STATUS" in args else "active"
            return [(m, d["status"], d["files"], d["text"]) for m, d in mems.items() if want in ("any", d["status"])]
        if cmd == "MEM.GET":
            d = mems.get(args[1])
            return None if d is None else [x for k, v in dict(d, id=args[1]).items() for x in (k, v)]
        if cmd == "MEM.STATUS":
            mems[args[1]]["status"] = args[2]
            mems[args[1]]["reason"] = args[4]
            return "OK"
        if cmd == "MEM.FILES":
            mems[args[1]]["files"] = args[2]
            return "OK"
        if cmd == "MEM.ADD":
            mid = f"m{len(mems) + 1}"
            files = args[args.index("FILES") + 1] if "FILES" in args else ""
            mems[mid] = {"status": "active", "text": args[2], "project": args[1], "files": files}
            return [mid, "stored", ""]
        if cmd in ("MEM.SEARCH", "MEM.CONFLICTS"):
            return []
        if cmd == "MEM.WHY":
            return ["history", [("1", "active->stale", mems[args[1]].get("reason", ""))]]
        raise AssertionError(args)

    monkeypatch.setattr(server, "run", run)
    return mems


def team_files(root):
    return sorted(p.name for p in (team.folder(root) / "memories").glob("*.md"))


# ---------- (a) "#" in a part's name ----------

def test_the_message_names_the_real_file_and_says_what_to_do(repo):
    assert server.link_problem([HASH_LINK], repo) == REFUSED
    # a part name ending in "#" isn't split into a part at all, but it's the same mistake
    assert server.link_problem(["README.md#Using C#"], repo).startswith(
        '"README.md#Using C#" names a part with a "#" in it')
    # an absolute path is shown as given, and the file named relative to the repo
    problem = server.link_problem([str(repo / HASH_LINK)], repo)
    assert "Link the whole file (README.md)" in problem


def test_with_no_real_file_before_a_hash_the_message_names_none(repo):
    assert server.link_problem(["nope.md#C# x"], repo) == (
        '"nope.md#C# x" names a part with a "#" in it, which a link can\'t hold. Link the whole file or a part '
        'whose name has no "#".')


def test_still_refused_whether_or_not_the_file_is_there(repo):
    assert server.link_problem([HASH_LINK], repo) == REFUSED
    (repo / "README.md").unlink()
    assert server.link_problem([HASH_LINK], repo).startswith(
        '"README.md#Using C# today" names a part with a "#" in it')


@pytest.mark.parametrize("link", ["nope.md#C#", "nope.md##", "nope.md#C# x", "x#y#z"])
def test_a_new_link_to_a_missing_file_with_a_hash_in_the_part_is_refused(repo, link):
    # "nope.md#C#": split_link sees an empty name after the last "#" and would save it as a missing whole file
    assert server.link_problem([link], repo) == (
        f'"{link}" names a part with a "#" in it, which a link can\'t hold. Link the whole file or a part whose '
        f'name has no "#".')


@pytest.mark.parametrize("link", ["nope.md#", "nope.md#Intro", "d#x/nope.md#Intro"])
def test_a_new_link_to_a_missing_file_with_no_hash_in_the_part_is_saved_as_missing_as_before(repo, link):
    assert server.link_problem([link], repo) == ""


def test_a_real_file_whose_name_ends_in_a_hash_is_still_linked_whole(repo):
    (repo / "notes#").write_text("notes\n", encoding="utf-8")
    assert server.link_problem(["notes#"], repo) == ""
    assert server.link_files(["notes#"], repo).startswith("notes#@") and not server.link_files(
        ["notes#"], repo).endswith("@missing")


@pytest.mark.parametrize("link", ["a#b.md#Intro", HASH_LINK])
def test_a_stored_link_with_nothing_on_disk_is_not_judged(repo, link):
    # Only a real file before a "#" proves the "#" is in the part's name; with none, a stored link is kept.
    (repo / "a#b.md").unlink()
    (repo / "README.md").unlink()
    assert server.hash_in_part(link, repo, proven=True) == ""
    assert server.hash_in_part(link, repo) != ""  # a new one is still refused


@pytest.mark.parametrize("folder_made", [True, False])
def test_a_missing_file_in_a_folder_whose_name_holds_a_hash_is_saved_as_missing_as_before(repo, folder_made):
    # the "#" has a "/" after it, so it's in a folder's name, not in the part's
    if folder_made:
        (repo / "d#x").mkdir()
    assert server.link_problem(["d#x/nofile.md#Intro"], repo) == ""
    assert server.link_files(["d#x/nofile.md#Intro"], repo) == "d#x/nofile.md#Intro@missing"
    # while a "#" in the last part of the path is still refused
    assert server.link_problem(["d#x/nofile.md#C# x"], repo).startswith('"d#x/nofile.md#C# x" names a part with')


@pytest.mark.parametrize("link", ["README.md", "README.md#Intro", "a#b.md", "a#b.md#Intro", "app.py#product",
                                  "gone.py#product"])
def test_links_without_a_hash_in_the_part_name_are_still_accepted(repo, link):
    assert server.link_problem([link], repo) == ""


def test_a_real_file_whose_name_holds_a_hash_is_still_linked_whole_and_by_part(repo):
    linked = server.link_files(["a#b.md", "a#b.md#Intro"], repo)
    whole, part = linked.split(",")
    assert whole.startswith("a#b.md@") and part.startswith("a#b.md#Intro@")
    assert not part.endswith("@missing")
    # and a part of it whose own name holds "#" is refused, naming that file
    assert "Link the whole file (a#b.md)" in server.link_problem(["a#b.md#C# x"], repo)


@pytest.mark.parametrize("bad", ["README.md#x,y", "README.md#x@y"])
def test_comma_and_at_are_still_refused_with_the_same_message(repo, bad):
    assert server.link_problem([bad], repo) == (
        f'"{bad}" names a part of README.md with a "," or "@" in it, which a link can\'t hold. Link the whole file '
        f'(README.md) or a part whose name has neither.')


def test_remember_refuses_it_and_stores_nothing(repo, mems, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(server, "embed", lambda *a, **k: pytest.fail("a refused fact shouldn't be embedded"))
    assert server.remember("C# works today.", files=[HASH_LINK]) == "Not saved: " + REFUSED
    assert mems == {}


def test_mender_propose_refuses_it_and_saves_no_draft(repo, mems, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(mender, "put_draft", lambda *a: pytest.fail("a refused draft shouldn't be saved"))
    mems["m1"] = {"status": "stale", "text": "C# works.", "project": "shop",
                  "files": server.link_files(["README.md"], repo), "reason": f"README.md changed {server.FILE_CHANGE}"}
    reply = mender.propose("m1", "C# works today.", "edited", False, "test", [HASH_LINK], repo)
    assert reply == "Not saved: " + REFUSED


def test_mender_approve_never_saves_such_a_link_from_a_draft(repo, mems, monkeypatch):
    # A draft can only hold one through a link saved before (propose checks the links it's given); approving
    # leaves it out, as it leaves out any link whose file doesn't exist.
    mems["m1"] = {"status": "stale", "text": "C# works.", "project": "shop",
                  "files": f"{HASH_LINK}@missing,README.md@x", "reason": f"README.md changed {server.FILE_CHANGE}"}
    draft = {"memory_id": "m1", "kind": "confirm", "text": "C# works.", "reason": "still true",
             "files": [HASH_LINK, "README.md"], "file_hashes": {}, "evidence": [], "by": "test", "warnings": []}
    monkeypatch.setattr(mender, "load_drafts", lambda p: {"m1": draft})
    monkeypatch.setattr(mender, "save_drafts", lambda p, d: None)
    assert mender.approve("shop", "m1", repo)["ok"]
    assert mems["m1"]["files"].startswith("README.md@") and "#" not in mems["m1"]["files"]


def test_team_add_refuses_it_and_writes_nothing(repo):
    team.init(repo)
    with pytest.raises(team.TeamError) as e:
        team.add(repo, "C# works today.", [HASH_LINK])
    assert str(e.value) == "Not shared: " + REFUSED
    assert team_files(repo) == []


@pytest.mark.parametrize("bad", ["README.md#x,y", "README.md#x@y"])
def test_team_add_now_refuses_comma_and_at_too(repo, bad):
    # new: team sharing checked only for parts of documents before, so these were shared (a part that doesn't
    # exist, so the link was left out). Now it's the same check, and message, as personal links.
    team.init(repo)
    with pytest.raises(team.TeamError) as e:
        team.add(repo, "A fact.", [bad])
    assert str(e.value) == "Not shared: " + server.link_problem([bad], repo)
    assert '"," or "@"' in str(e.value)
    assert team_files(repo) == []


def test_team_add_still_links_a_real_file_whose_name_holds_a_hash(repo):
    team.init(repo)
    mem = team.add(repo, "The a#b notes start with an intro.", ["a#b.md", "a#b.md#Intro"])
    assert [link for link, _ in mem.files] == ["a#b.md#Intro"]  # a part of a file replaces the whole file
    mem = team.add(repo, "The a#b file is the notes.", ["a#b.md"])
    assert [link for link, _ in mem.files] == ["a#b.md"]


def test_share_with_team_tool_refuses_it(repo, monkeypatch):
    team.init(repo)
    monkeypatch.setattr(server, "root_for_save", lambda: "")
    monkeypatch.setattr(server, "repo_root", lambda: repo)
    monkeypatch.setattr(team, "joined", lambda root: True)
    monkeypatch.setattr(team, "ai_allowed", lambda root: True)
    assert server.share_with_team(fact="C# works today.", files=[HASH_LINK]) == "Not shared: " + REFUSED
    assert team_files(repo) == []


DROPPED_NOTE = ('Left out the link README.md#Using C# today: a part\'s name can\'t hold "#" (a link is split at its '
                'last "#"), so it never pointed at anything. Add the right file to the team memory\'s `files:` if it '
                'depends on one.')


@pytest.fixture
def old_memory(repo, mems):
    """A personal memory saved before "#" was refused: its broken link next to a good one."""
    team.init(repo)
    mems["m1"] = {"status": "active", "text": "C# works today.", "project": "shop",
                  "files": f"{HASH_LINK}@missing," + server.link_files(["README.md#Intro"], repo)}
    return mems


def shared_without_the_link(repo, mems):
    [name] = team_files(repo)
    mem = team._need(repo, name[:-3])
    assert [link for link, _ in mem.files] == ["README.md#Intro"]
    assert "Using C#" not in mem.path.read_text(encoding="utf-8")
    assert mems["m1"]["status"] == "superseded"
    return mem


def test_promote_shares_an_old_memory_without_its_broken_link_and_says_so(repo, old_memory):
    # Anish's decision: a link saved before the fix is left out (it never pointed at anything) and the reply says
    # so; only links typed in new are refused.
    mem = team.promote(repo, "shop", "m1")
    assert mem.note == DROPPED_NOTE
    shared_without_the_link(repo, old_memory)


def test_a_memory_with_no_broken_link_is_shared_with_no_note(repo, mems):
    team.init(repo)
    mems["m1"] = {"status": "active", "text": "Intro says hello.", "project": "shop",
                  "files": server.link_files(["README.md#Intro"], repo)}
    assert team.promote(repo, "shop", "m1").note == ""


# Stored links with nothing on disk to prove a "#" is in the part's name are kept (missing, as before): a file
# in a "#" folder that went, a file whose name holds "#" that was deleted, and even "README.md#Using C# today"
# once README.md is gone too.
KEPT = ["d#x/gone.md#Intro", "a#b.md#Intro", HASH_LINK]


def no_files_on_disk(repo):
    (repo / "a#b.md").unlink()
    (repo / "README.md").unlink()


@pytest.mark.parametrize("link", KEPT)
def test_promote_keeps_a_stored_link_with_nothing_on_disk_and_says_nothing(repo, mems, monkeypatch, link):
    team.init(repo)
    no_files_on_disk(repo)
    mems["m1"] = {"status": "active", "text": "Intro says hello.", "project": "shop", "files": f"{link}@abc123def456"}
    passed, real_add = [], team.add

    def add(root, text, files, *args, **kwargs):
        passed.append(files)
        return real_add(root, text, files, *args, **kwargs)

    monkeypatch.setattr(team, "add", add)
    assert team.promote(repo, "shop", "m1").note == ""
    assert passed == [[link]]


def test_share_with_team_tool_shares_it_and_says_what_was_left_out(repo, old_memory, monkeypatch):
    monkeypatch.setattr(server, "root_for_save", lambda: "")
    monkeypatch.setattr(server, "repo_root", lambda: repo)
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(team, "joined", lambda root: True)
    monkeypatch.setattr(team, "ai_allowed", lambda root: True)
    reply = server.share_with_team(memory_id="m1")
    assert reply.startswith("Shared as team:") and reply.endswith(" " + DROPPED_NOTE)
    shared_without_the_link(repo, old_memory)


def test_cli_promote_shares_it_and_prints_what_was_left_out(repo, old_memory, monkeypatch, capsys):
    import argparse
    from mnemolith import cli
    monkeypatch.setattr(cli, "_team_root", lambda: repo)
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    assert cli.cmd_promote(argparse.Namespace(id="m1", yes=True)) == 0
    assert capsys.readouterr().out.rstrip("\n").endswith("\n" + DROPPED_NOTE)
    shared_without_the_link(repo, old_memory)


def test_dashboard_share_shares_it_and_says_what_was_left_out(repo, old_memory, monkeypatch):
    monkeypatch.setattr(ui, "repo_for", lambda project: repo)
    monkeypatch.setattr(team, "joined", lambda root: True)
    reply = ui.api_team_share({}, {"id": "m1"})
    assert reply["ok"] and reply["message"].endswith(" " + DROPPED_NOTE)
    shared_without_the_link(repo, old_memory)


def test_dashboard_retire_with_a_new_fact_leaves_such_a_link_out(repo, mems, monkeypatch):
    mems["m1"] = {"status": "stale", "text": "C# works.", "project": "shop",
                  "files": f"{HASH_LINK}@missing,README.md#Intro@x", "reason": "retired"}
    monkeypatch.setattr(ui, "repo_for", lambda project: repo)
    reply = ui.api_retire({}, {"id": "m1", "replacement": "C# works today."})
    assert mems[reply["new_id"]]["files"].startswith("README.md#Intro@") and "," not in mems[reply["new_id"]]["files"]
    # and says so, for the dashboard to show
    assert reply["note"] == ('Left out the link README.md#Using C# today: a part\'s name can\'t hold "#" (a link is '
                             'split at its last "#"), so it never pointed at anything.')


@pytest.mark.parametrize("link", KEPT)
def test_dashboard_retire_keeps_a_stored_link_with_nothing_on_disk_and_says_nothing(repo, mems, monkeypatch, link):
    no_files_on_disk(repo)
    mems["m1"] = {"status": "stale", "text": "Intro says hello.", "project": "shop",
                  "files": f"{link}@abc123def456", "reason": "retired"}
    monkeypatch.setattr(ui, "repo_for", lambda project: repo)
    reply = ui.api_retire({}, {"id": "m1", "replacement": "Intro says hi."})
    assert mems[reply["new_id"]]["files"] == f"{link}@missing" and "note" not in reply


def test_notes_import_never_links_such_a_part(repo):
    linked, _missing = portability.mentioned_paths("See `README.md#Using C# today` and README.md.", repo)
    assert linked == ["README.md"]


# ---------- (b) code fences in Markdown ----------

def section(text, name, markdown=True):
    return team.section_text(text, name, markdown)


FENCED = """# Install

Run this:

```sh
# install it
pip install mnemolith
```

~~~
# also a comment
~~~

Then restart.

# Use
"""


def test_a_fenced_hash_line_doesnt_end_the_section():
    part = section(FENCED, "Install")
    assert part.endswith("Then restart.") and "# install it" in part and "# also a comment" in part
    assert section(FENCED, "Use") == "# Use"


def test_without_markdown_the_section_is_cut_as_before():
    assert team.section_text(FENCED, "Install") == "# Install\n\nRun this:\n\n```sh"
    assert team.section_text(FENCED, "Install") == old_section_text(FENCED, "Install")


def test_a_heading_inside_a_fence_isnt_taken_as_the_heading():
    text = "# Intro\n\n```md\n# Setup\nnot this\n```\n\n# Setup\n\nthis one\n"
    assert section(text, "Setup") == "# Setup\n\nthis one"
    assert section("# Intro\n\n```\n# Setup\n```\n", "Setup") is None


def test_a_four_backtick_fence_isnt_closed_by_three():
    text = "## A\n\n````\n```\n# x\n```\n# y\n````\n\nend of A\n\n## B\n"
    assert section(text, "A").endswith("end of A")


def test_a_tilde_fence_isnt_closed_by_backticks_and_a_close_with_text_after_isnt_one():
    assert section("# A\n~~~\n```\n# x\n~~~\nend\n# B\n", "A").endswith("end")
    assert section("# A\n```\n``` not a close\n# x\n```\nend\n# B\n", "A").endswith("end")


def test_an_unclosed_fence_runs_to_the_end_of_the_file():
    text = "# A\n\n```\n# x\n\n# B\nstill code\n"
    assert section(text, "A") == text.strip()
    assert section(text, "B") is None


def test_a_fence_indented_up_to_three_spaces_counts_and_four_doesnt():
    assert section("# A\n   ```\n# x\n   ```\nend\n# B\n", "A").endswith("end")
    assert section("# A\n    ```\n# x\n    ```\nend\n# B\n", "A") == "# A\n    ```"


def test_a_backtick_fence_whose_info_string_holds_a_backtick_isnt_a_fence():
    assert section("# A\n``` a`b\n# x\n```\n", "A") == "# A\n``` a`b"
    assert section("# A\n~~~ a`b\n# x\n~~~\nend\n", "A").endswith("end")  # a tilde fence's may


def test_crlf_text_is_read_the_same():
    assert section(FENCED.replace("\n", "\r\n"), "Install") == section(FENCED, "Install")


@pytest.mark.parametrize("path, md", [("README.md", True), ("docs/x.MD", True), ("a.markdown", True),
                                      ("b.Markdown", True), ("a#b.md", True), ("x.mdx", False), ("x.txt", False),
                                      ("config.py", False), ("md", False)])
def test_is_markdown(path, md):
    assert team.is_markdown(path) is md


PY = '''"""Settings.

```
# Settings
example = 1
```
"""
# Settings
timeout = 30
# Other
retries = 3
'''


def test_a_python_file_with_backticks_in_a_docstring_gives_exactly_todays_section(tmp_path):
    (tmp_path / "config.py").write_text(PY, encoding="utf-8")
    # today's section: the first `# Settings` line, the one in the docstring's ``` block, through the next `# `
    assert team.section_text(PY, "Settings") == old_section_text(PY, "Settings") == '# Settings\nexample = 1\n```\n"""'
    assert team._now(tmp_path, "config.py#Settings") == old_print(PY, "Settings")
    assert team._now(tmp_path, "config.py#Other") == old_print(PY, "Other")


def test_a_markdown_link_is_read_with_fences_by_now(tmp_path):
    # what personal and team part hashes are made of: an edit after the fence changes the part now
    (tmp_path / "guide.md").write_text(FENCED, encoding="utf-8")
    (tmp_path / "guide.txt").write_text(FENCED, encoding="utf-8")
    before = team._now(tmp_path, "guide.md#Install")
    (tmp_path / "guide.md").write_text(FENCED.replace("Then restart.", "Then restart twice."), encoding="utf-8")
    assert team._now(tmp_path, "guide.md#Install") != before
    assert team._now(tmp_path, "guide.txt#Install") == old_print(FENCED, "Install")  # not Markdown: as before


def test_the_moved_part_search_reads_markdown_with_fences(tmp_path):
    (tmp_path / "moved.md").write_text(FENCED, encoding="utf-8")
    saved = team._section_print(FENCED, "Install", True)
    assert team._has_part(tmp_path, "moved.md", "Install", saved)


def test_mender_compares_the_whole_markdown_section(tmp_path):
    new = FENCED.replace("Then restart.", "Then restart twice.")
    old_part, new_part, why = mender._part_versions(tmp_path, "guide.md#Install", FENCED, new, "guide.md")
    assert why is None and old_part.endswith("Then restart.") and new_part.endswith("Then restart twice.")


def test_team_pr_check_sees_an_edit_after_a_fence(repo):
    (repo / "guide.md").write_text(FENCED, encoding="utf-8")
    team.init(repo)
    team.add(repo, "Install runs pip, then a restart.", ["guide.md#Install"])
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "two")
    (repo / "guide.md").write_text(FENCED.replace("Then restart.", "Then restart twice."), encoding="utf-8")
    found = team.pr_check(repo, "HEAD")
    assert [f["why"] for f in found] == [["`Install` in `guide.md` changed"]]


def test_mender_finds_the_old_version_of_a_markdown_part(repo):
    (repo / "guide.md").write_text(FENCED, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "two")
    saved = team._now(repo, "guide.md#Install")
    (repo / "guide.md").write_text(FENCED.replace("Then restart.", "Then restart twice."), encoding="utf-8")
    assert mender.team_old_blob(repo, "guide.md#Install", saved) is not None


# ---------- before/after: Markdown with no fences reads exactly as before ----------

# team.section_text as it was before fences were read (git show 63809be:mnemolith/team.py), kept to compare.
def old_section_text(text: str, name: str) -> Optional[str]:
    lines = text.replace("\r\n", "\n").split("\n")
    word = re.escape(name)
    heading = re.compile(r"^(#{1,6})\s+" + word + r"\s*#*\s*$", re.I)
    for i, line in enumerate(lines):
        m = heading.match(line)
        if m:
            level = len(m.group(1))
            end = next((j for j in range(i + 1, len(lines))
                        if re.match(r"^#{1," + str(level) + r"}\s", lines[j])), len(lines))
            return "\n".join(l.rstrip() for l in lines[i:end]).strip()
    tries = [re.compile(r"^(\s*)" + team._LEAD + r"[\w.<>\[\]*&\s]*?\b" + word + r"\b"),
             re.compile(r"^(\s*)[\"']?" + word + r"[\"']?\s*(?::|=|\+=)"),
             re.compile(r"^(\s*)[\w<>\[\],*&\s]*?\b" + word + r"\s*\(")]
    for pattern in tries:
        for i, line in enumerate(lines):
            m = pattern.match(line)
            if not m or team._NOT_A_DEFINITION.match(line):
                continue
            indent = len(m.group(1).expandtabs(4))
            end = i + 1
            while end < len(lines):
                nxt = lines[end]
                if nxt.strip() and len(nxt.expandtabs(4)) - len(nxt.expandtabs(4).lstrip()) <= indent:
                    if nxt.strip()[0] in "})]":
                        end += 1
                    break
                end += 1
            return "\n".join(l.rstrip() for l in lines[i:end]).strip()
    return None


def old_print(text, name):
    import hashlib
    part = old_section_text(text, name)
    return "missing" if part is None else hashlib.sha1(part.encode("utf-8")).hexdigest()[:12]


WORDS = ["Install", "Setup", "Usage", "API", "Notes", "FAQ", "Release", "Config", "Testing", "Intro"]
BODY = ["Some text.", "", "- a list item", "  indented text", "`inline code`", "1. step", "> a quote",
        "#hashtag not a heading", "text with a # in it", "    four-space indented code", "| a | b |", "~~ strike ~~",
        "``inline``", "# ", "####### seven", "\tTabbed"]


def random_markdown(rng):
    lines = []
    for _ in range(rng.randint(1, 40)):
        if rng.random() < 0.3:
            lines.append("#" * rng.randint(1, 6) + " " + rng.choice(WORDS) + rng.choice(["", " #", " ##", "  "]))
        else:
            lines.append(rng.choice(BODY))
    return rng.choice(["\n", "\r\n"]).join(lines) + rng.choice(["", "\n"])


def test_markdown_with_no_fences_gives_every_section_exactly_as_before():
    rng = random.Random(20261205)
    for _ in range(3000):
        text = random_markdown(rng)
        assert "```" not in text and "~~~" not in text
        for name in WORDS + ["nothing_here"]:
            assert team.section_text(text, name, True) == old_section_text(text, name), (text, name)


def test_the_repos_own_markdown_without_fences_reads_as_before():
    from pathlib import Path
    docs = [p for p in Path(__file__).resolve().parents[1].rglob("*.md")
            if ".git" not in p.parts and ".venv" not in p.parts]
    checked = 0
    for doc in docs:
        text = doc.read_text(encoding="utf-8", errors="replace")
        if "```" in text or "~~~" in text:
            continue
        for name in {m.group(1).strip() for m in re.finditer(r"(?m)^#{1,6}\s+(.+?)\s*#*\s*$", text)}:
            assert team.section_text(text, name, True) == old_section_text(text, name), (doc, name)
            checked += 1
    assert checked > 0
