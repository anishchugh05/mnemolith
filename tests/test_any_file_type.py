"""Any file type can be linked as a whole file; only text files can be linked by part. Mender's rules don't
compare files that aren't text (in git repos too), and Mender works in a plain folder as far as it can without git
history.

These need no engine, no Java and no network: the engine is an in-memory stand-in, the folders are in tmp_path, and
config.HOME is a tmp folder. Run with `python -m pytest tests`.
"""
import argparse
import subprocess
import sys

import pytest

from mnemolith import cli, config, engine, mender, server, team

xfail_on_windows = pytest.mark.xfail(
    sys.platform == "win32", strict=False,
    reason="Windows: personal blob hashes use raw CRLF bytes but git stores LF (autocrlf); product bug, separate task")

PDF = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n\x00\x01\x02"
DOCX = b"PK\x03\x04\x14\x00\x06\x00word/document.xml\x00\x00\x8a\x91"
XLSX = b"PK\x03\x04\x14\x00\x06\x00xl/workbook.xml\x00\x00\x13\x37"
CODE = "def product(p):\n    return p * 1.25\n"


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


def write_files(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "report.pdf").write_bytes(PDF)
    (root / "plan.docx").write_bytes(DOCX)
    (root / "budget.xlsx").write_bytes(XLSX)
    (root / "data").write_bytes(b"no suffix\x00but a NUL byte")
    (root / "app.py").write_text(CODE)
    (root / "README.md").write_text("# Notes\n\n## Releasing\n\nTag it.\n")
    (root / "config.yml").write_text("timeout: 30\n")
    (root / "notes-utf16.txt").write_bytes("## Intro\n\nHello\n".encode("utf-16"))


@pytest.fixture
def folder(home):
    root = home / "notes"
    write_files(root)
    assert server.git_top_of(root) is None, "tmp_path must not be inside a git repo for these tests"
    return root


@pytest.fixture
def repo(home):
    root = home / "shop"
    write_files(root)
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


# ---------- (a) parts only of text files ----------

ONLY_PARTS_OF = "Only text files, Word (.docx) sections, Excel (.xlsx) sheets and PDF pages can be linked by part."


# A Word section, an Excel sheet and a PDF page can be linked now (tests/test_document_parts.py); these files aren't
# real documents, so their parts are refused, each with its own reason. Any other file that isn't text still can't.
@pytest.mark.parametrize("link,said", [
    ("report.pdf#Intro", "\"Intro\" isn't a page: link a page of report.pdf as report.pdf#page-3"),
    ("report.pdf#page-1", "report.pdf can't be read as a PDF"),
    ("plan.docx#Scope", "plan.docx can't be read as a Word document"),
    ("budget.xlsx#Totals", "budget.xlsx can't be read as an Excel workbook"),
    ("data#header", ONLY_PARTS_OF)])
def test_a_part_of_a_file_that_is_not_text_is_refused(folder, link, said):
    problem = server.link_problem([link], folder)
    assert "link the whole file" in problem and said in problem
    assert server.link_problem([link.split("#")[0]], folder) == ""  # the whole file is fine


@pytest.mark.parametrize("link", ["app.py#product", "README.md#Releasing", "config.yml#timeout"])
def test_a_part_of_a_text_file_is_still_accepted(folder, repo, link):
    assert server.link_problem([link], folder) == ""
    assert server.link_problem([link], repo) == ""


def test_utf16_text_is_linked_whole(folder):
    # UTF-16 has a NUL byte in every ASCII character, and parts are found in UTF-8 text, so a part of it
    # couldn't be followed: it's linked as a whole file, and Mender's rules don't compare it.
    assert team.is_binary(folder / "notes-utf16.txt")
    assert ONLY_PARTS_OF in server.link_problem(["notes-utf16.txt#Intro"], folder)
    assert server.link_problem(["notes-utf16.txt"], folder) == ""


def test_a_real_file_whose_name_holds_a_hash_is_still_linked_whole(folder):
    (folder / "scan#1.pdf").write_bytes(PDF)
    assert server.link_problem(["scan#1.pdf"], folder) == ""
    assert server.link_files(["scan#1.pdf"], folder).startswith("scan#1.pdf@")


def test_remember_refuses_a_part_of_a_pdf_and_stores_nothing(folder, mems, monkeypatch):
    monkeypatch.chdir(folder)
    reply = server.remember("The intro says hello.", files=["report.pdf#Intro"])
    assert reply.startswith("Not saved:") and "isn't a page" in reply
    assert mems == {}
    assert server.remember("The report is the source.", files=["report.pdf"]).startswith("Saved as m1.")


def test_a_team_share_with_a_part_of_a_pdf_is_refused(repo):
    team.init(repo)
    with pytest.raises(team.TeamError) as e:
        team.add(repo, "The intro says hello.", ["report.pdf#Intro"])
    assert "isn't a page" in str(e.value)
    assert team.add(repo, "The report is the source.", ["report.pdf"]).files[0][0] == "report.pdf"


def test_propose_fix_refuses_a_part_of_a_pdf_passed_as_files(repo, mems, monkeypatch):
    monkeypatch.chdir(repo)
    mems["m1"] = {"status": "stale", "text": "The report is the source.", "project": "shop",
                  "files": server.link_files(["report.pdf"], repo), "reason": f"report.pdf changed {server.FILE_CHANGE}"}
    reply = mender.propose("m1", "The new report is the source.", "edited", False, "test", ["report.pdf#Intro"], repo)
    assert reply.startswith("Not saved:") and "isn't a page" in reply


def test_a_part_of_a_pdf_saved_before_behaves_exactly_as_before(folder, mems):
    # The old code saved such a link as "report.pdf#Intro@missing" (no such part in the decoded bytes; see
    # 04-tester.md). It's still read the old way, so nothing is flagged at the upgrade, or on an edit that
    # still has no such part, just as before.
    link = "report.pdf#Intro"
    old_way = team._section_print((folder / "report.pdf").read_bytes().decode("utf-8", errors="replace"), "Intro")
    assert old_way == "missing" == server.content_hashes([link], folder)[link]
    mems["m1"] = {"status": "active", "text": "The intro says hello.", "project": "notes", "files": f"{link}@missing"}
    server.check_staleness("notes", folder)
    assert mems["m1"]["status"] == "active"
    (folder / "report.pdf").write_bytes(PDF + b"more")
    server.check_staleness("notes", folder)
    assert mems["m1"]["status"] == "active"


# ---------- (b) Mender's rules skip files that aren't text ----------

def test_mender_rules_give_no_draft_for_a_changed_pdf_and_say_why(repo):
    memory = {"id": "m1", "status": "stale", "text": "The report says the price is 1.25.",
              "files": server.link_files(["report.pdf"], repo)}
    (repo / "report.pdf").write_bytes(PDF.replace(b"1 0 obj", b"2 0 obj"))
    assert mender.draft_with_rules(memory, repo) is None
    assert mender.change_evidence(memory, repo) == [
        {"kind": "file", "label": "report.pdf changed (binary file, not compared)", "detail": ""}]


@xfail_on_windows
def test_mender_rules_still_draft_text_files_next_to_the_pdf(repo):
    memory = {"id": "m1", "status": "stale", "text": "The price is multiplied by 1.25 in app.py.",
              "files": server.link_files(["app.py", "report.pdf"], repo)}
    (repo / "app.py").write_text(CODE.replace("1.25", "1.30"))
    draft = mender.draft_with_rules(memory, repo)
    assert draft and draft["text"] == "The price is multiplied by 1.30 in app.py."


def test_mender_rules_give_no_draft_for_a_changed_team_linked_pdf(repo):
    saved = team.fingerprint(repo / "report.pdf")
    (repo / "report.pdf").write_bytes(PDF + b"edited")
    git(repo, "commit", "-qam", "two")
    memory = {"id": "team:report", "status": "stale", "text": "The report is final.",
              "files": mender.rules_files(repo, [("report.pdf", saved)])}
    assert memory["files"].startswith("report.pdf@") and memory["files"] != "report.pdf@"
    assert mender.draft_with_rules(memory, repo) is None
    assert {"kind": "file", "label": "report.pdf changed (binary file, not compared)", "detail": ""} in \
        mender.change_evidence(memory, repo)


def test_list_stale_says_a_changed_pdf_was_not_compared(repo, mems, monkeypatch):
    monkeypatch.setattr(mender, "enabled", lambda: True)
    mems["m1"] = {"status": "stale", "text": "The report is final.", "project": "shop",
                  "files": server.link_files(["report.pdf"], repo), "reason": f"report.pdf changed {server.FILE_CHANGE}"}
    (repo / "report.pdf").write_bytes(PDF + b"edited")
    out = mender.describe_stale("shop", repo)
    assert "report.pdf changed (binary file, not compared)" in out
    assert "\\x00" not in out and "\x00" not in out


# ---------- Mender in a plain folder ----------

def test_mend_in_a_plain_folder_explains_itself(folder, mems, monkeypatch, capsys):
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    monkeypatch.chdir(folder)
    mems["m1"] = {"status": "active", "text": "The report is final.", "project": "notes",
                  "files": server.link_files(["report.pdf"], folder)}
    (folder / "report.pdf").write_bytes(PDF + b"edited")
    assert cli.cmd_mend(argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "isn't in a git repo" in out and "git history" in out and "propose_fix" in out
    assert "no draft yet" in out  # the memory went stale and waits for the AI tool's draft


def test_an_ai_draft_works_in_a_plain_folder_and_mend_lists_it(folder, mems, monkeypatch, capsys):
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    monkeypatch.chdir(folder)
    mems["m1"] = {"status": "active", "text": "The deploy notes are in readme.md.", "project": "notes",
                  "files": server.link_files(["README.md"], folder)}
    (folder / "README.md").write_text("# Notes\n\n## Releasing\n\nTag it, then push the tag.\n")
    server.check_staleness()
    reply = server.propose_fix("m1", "Releasing: tag it, then push the tag.", 'README.md says "push the tag"')
    assert reply.startswith("Draft saved for m1.") and "Unverified" not in reply  # ground found the quote
    assert cli.cmd_mend(argparse.Namespace()) == 0
    assert "Releasing: tag it, then push the tag." in capsys.readouterr().out


def test_ground_flags_a_quote_that_is_not_in_a_plain_folder(folder, mems):
    memory = {"id": "m1", "text": "Tag it.", "files": server.link_files(["README.md"], folder)}
    assert mender.ground(memory, "Tag it.", 'the docs say "push the tag"', folder) == [
        "The reason quotes “push the tag”, which isn't in the linked files or the repo."]
    assert mender.ground(memory, "Tag it.", 'config.yml says "timeout: 30"', folder) == []


# ---------- the project folder, not only a git repo (step 3) ----------

def test_list_stale_in_a_plain_folder_shows_what_changed_in_each_file(folder, mems, monkeypatch):
    monkeypatch.setattr(mender, "enabled", lambda: True)
    monkeypatch.chdir(folder)
    mems["m1"] = {"status": "active", "text": "Releasing: tag it.", "project": "notes",
                  "files": server.link_files(["README.md", "report.pdf", "plan.docx"], folder)}
    (folder / "README.md").write_text("# Notes\n\n## Releasing\n\nTag it, then push the tag.\n")
    (folder / "report.pdf").write_bytes(PDF + b"edited")
    (folder / "sub").mkdir()
    (folder / "plan.docx").rename(folder / "sub" / "plan.docx")
    out = server.list_stale()
    assert "[m1]" in out
    assert "README.md: changed; the saved version isn't in git, so read the file as it is now." in out
    assert "report.pdf changed (binary file, not compared)" in out
    assert "plan.docx: deleted (looks moved to sub/plan.docx)" in out


def test_the_rules_draft_nothing_in_a_plain_folder_even_for_a_move(folder, mems, monkeypatch):
    # in a git repo a moved file gets a rules draft; without git history the rules stay out of it entirely
    monkeypatch.setattr(mender, "enabled", lambda: True)
    monkeypatch.chdir(folder)
    mems["m1"] = {"status": "active", "text": "The plan is in plan.docx.", "project": "notes",
                  "files": server.link_files(["plan.docx"], folder)}
    (folder / "sub").mkdir()
    (folder / "plan.docx").rename(folder / "sub" / "plan.docx")
    server.check_staleness()
    assert mems["m1"]["status"] == "stale"
    assert mender.refresh("notes", folder) == {}


def test_doctor_is_ok_in_a_plain_folder_and_says_what_needs_git(folder, monkeypatch, capsys):
    monkeypatch.chdir(folder)
    monkeypatch.setattr(engine, "find_java", lambda: ("java", 17))
    monkeypatch.setattr(engine, "probe", lambda: "none")
    monkeypatch.setattr(cli.connect, "TOOLS", [])
    cli.cmd_doctor(argparse.Namespace())
    line = next(l for l in capsys.readouterr().out.splitlines() if "This folder's project" in l)
    assert line.startswith(f"[{cli.OK}]")
    assert "notes" in line and "plain folder" in line and "need git history" in line


def test_team_commands_outside_a_git_repo_say_why_and_that_own_memories_still_work(folder, monkeypatch, capsys):
    monkeypatch.chdir(folder)
    assert cli._team_root() is None
    out = capsys.readouterr().out
    assert "Team memory needs one" in out and "Your own memories work in any folder." in out


def test_the_folder_pickers_no_longer_ask_for_a_git_repo():
    import inspect
    from mnemolith import repos
    assert "git repo" not in inspect.getsource(repos.pick_folder)
