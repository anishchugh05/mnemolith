"""False "was deleted" (2026-12-09): a memory's links are checked only in its project's own folder, and only a file
that is certainly gone is called deleted.

What happened: project beta-test was recorded at ~/Documents/beta-test. A session rooted at another, empty folder
also named beta-test ran check_staleness with its own folder as the root, found none of the files, and marked every
linked memory "<file> was deleted". A file (or a folder on its path) that can't be read was called deleted too.

No engine, no Java, no network: the engine is an in-memory stand-in (test_desktop_prep.Engine), the folders are in
tmp_path, and config.HOME is a tmp folder.
"""
import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mnemolith import config, mender, repos, server, team, ui
from test_desktop_prep import Engine
from test_document_parts import PLAN, docx, pdf, text_page, xlsx

PROJECT = "beta-test"
PAGE = (Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")
posix_only = pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                                reason="chmod 000 needs POSIX and a user that isn't root")


def set_home(monkeypatch, path):
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))


@pytest.fixture
def e(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    set_home(monkeypatch, tmp_path / "user")
    (tmp_path / "user").mkdir()
    monkeypatch.setattr(team, "_vectors", None)
    for var in ("MNEMOLITH_REPO", "MEMORY_REPO", "MNEMOLITH_PROJECT", "MEMORY_PROJECT", "MNEMOLITH_PORT",
                "MNEMOLITH_HOME", "GIT_DIR", "MNEMOLITH_NO_TERMINAL", "MNEMOLITH_SOURCE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(config, "SOURCE", "")
    monkeypatch.setattr(server, "MENDER_ON", False)
    monkeypatch.setattr(server, "_added_folders", {})
    monkeypatch.setattr(server, "_registered", set())
    monkeypatch.setattr(server, "_engine_flip_notice", lambda: "")
    monkeypatch.setattr(server, "_hashes", {})
    engine = Engine()
    monkeypatch.setattr(server, "run", engine)
    monkeypatch.setattr(server, "db", lambda: engine)
    from mnemolith import engine as engine_module
    monkeypatch.setattr(engine_module, "client", lambda *a, **k: engine)
    return engine


@pytest.fixture
def real(tmp_path, e):
    """beta-test as it really is: recorded (added on purpose) at Documents/beta-test, with a Word document, an
    Excel workbook, a text file and a file in a subfolder; one memory linked to each, with their real hashes."""
    root = tmp_path / "user" / "Documents" / PROJECT
    (root / "sub").mkdir(parents=True)
    docx(root / "plan.docx", PLAN)
    xlsx(root / "budget.xlsx")
    (root / "notes.txt").write_text("Deploys go out on Fridays.\n", encoding="utf-8")
    (root / "sub" / "deep.txt").write_text("deep\n", encoding="utf-8")
    assert server.git_top_of(root) is None, "tmp_path must not be inside a git repo for these tests"
    e.values[server.REPO_KEY + PROJECT] = str(root)
    e.values[server.AUTO_KEY + PROJECT] = ""
    for text, link in (("Prices start at 10.", "plan.docx#Pricing"), ("Q1 revenue is 100.", "budget.xlsx#Q1"),
                       ("Deploys go out on Fridays.", "notes.txt"), ("Deep says deep.", "sub/deep.txt")):
        add(e, text, server.link_files([link], root))
    return root


def add(e, text, files, project=PROJECT):
    mid = f"m{len(e.mems) + 1}"
    e.mems[mid] = {"id": mid, "project": project, "text": text, "status": "active", "source": "test",
                   "session": "s", "files": files, "created_at": "1", "history": []}
    return mid


def snapshot(e):
    return {mid: (m["status"], m["files"], len(m["history"])) for mid, m in e.mems.items()}


def in_folder(monkeypatch, folder):
    """A session rooted at `folder` (Claude Desktop's extension sets MNEMOLITH_REPO to the folder chosen)."""
    monkeypatch.chdir(folder)
    monkeypatch.setenv("MNEMOLITH_REPO", str(folder))


# ---------- one root per project ----------

def test_a_session_in_another_folder_with_the_same_name_marks_nothing(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT  # empty, as the scratch run's folder was
    other.mkdir(parents=True)
    in_folder(monkeypatch, other)
    assert server.project_name() == PROJECT and server.repo_root() == other
    before = snapshot(e)
    assert server.check_staleness() == []
    reply = server.recall("pricing")
    assert snapshot(e) == before and all(m["status"] == "active" for m in e.mems.values())
    assert "deleted" not in reply and "outdated" not in reply
    assert e.values[server.REPO_KEY + PROJECT] == str(real)  # the record isn't taken over either
    assert server.checked_root[0] == real  # the files were looked at in the recorded folder


def test_mnemolith_project_from_a_plain_folder_marks_nothing(tmp_path, e, real, monkeypatch):
    monkeypatch.chdir(tmp_path / "user")  # the home folder, as Claude Desktop's old entry ran
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)
    assert server.repo_root() == tmp_path / "user"
    before = snapshot(e)
    assert server.check_staleness() == [] and server.check_stale().startswith("All memories")
    assert "deleted" not in server.recall("pricing") and snapshot(e) == before


def test_mnemolith_project_from_a_git_repo_marks_nothing_and_keeps_the_record(tmp_path, e, real, monkeypatch):
    code = tmp_path / "code"
    code.mkdir()
    subprocess.run(["git", "init", "-q", str(code)], check=True, capture_output=True)
    monkeypatch.chdir(code)
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)
    before = snapshot(e)
    assert server.check_staleness() == [] and snapshot(e) == before
    assert e.values[server.REPO_KEY + PROJECT] == str(real)  # a repo of another name doesn't take it over


def test_the_dashboard_and_the_session_check_the_same_folder(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT
    other.mkdir(parents=True)
    assert server.check_staleness(PROJECT, other) == []  # an explicit root that isn't the recorded one: ignored
    assert server.checked_root[0] == real
    assert ui.api_attention({"project": PROJECT}, None)["checked_files"] is True


def test_mender_refresh_uses_the_recorded_folder(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT
    other.mkdir(parents=True)
    in_folder(monkeypatch, other)
    monkeypatch.setattr(server, "MENDER_ON", True)
    roots = []
    monkeypatch.setattr(mender, "refresh", lambda project, root: roots.append(root) or {})
    server._refresh_drafts()
    assert roots == [real]


# ---------- the recorded folder is gone ----------

def moved(real, tmp_path):
    to = tmp_path / "user" / "Moved" / PROJECT
    to.parent.mkdir(parents=True)
    shutil.move(str(real), str(to))
    return to


def test_a_gone_project_folder_marks_nothing_and_says_how_to_point_at_it(tmp_path, e, real, monkeypatch):
    to = moved(real, tmp_path)
    monkeypatch.chdir(tmp_path / "user")
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)
    before = snapshot(e)
    assert server.check_staleness() == [] and snapshot(e) == before
    assert server.folder_unchecked["gone"] is True and server.folder_unchecked["folder"] == str(real)
    note = server.check_stale()
    assert note == (f"Couldn't find beta-test's folder ({real}): 4 memories linked to files weren't checked and none "
                    f"was marked. If it moved, run `mnemolith add` in the folder's new place (it keeps the name "
                    f"beta-test), or use Add project in `mnemolith ui`.")
    reply = server.recall("pricing")
    assert note in reply and "deleted" not in reply and snapshot(e) == before
    # what the note says works: adding the folder from its new place, and its files are checked there again
    repos.add(str(to))
    assert server.check_staleness() == [] and not server.folder_unchecked and server.checked_root[0] == to
    (to / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")
    assert server.check_staleness() and e.mems["m3"]["status"] == "stale"


def test_a_gone_project_folder_in_plain_words(tmp_path, e, real, monkeypatch):
    moved(real, tmp_path)
    monkeypatch.chdir(tmp_path / "user")
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    reply = server.recall("pricing")
    line = next(x for x in reply.split("\n") if "couldn't find the folder" in x)
    assert line.startswith("Mnemolith couldn't find the folder for beta-test (")
    assert "it didn't mark any of them out of date" in line and "choose Add project and pick the folder there" in line
    assert "marked none" not in line and "marked it" not in line
    assert "`mnemolith" not in line and "terminal" not in line
    assert all(m["status"] == "active" for m in e.mems.values())


# ---------- "deleted" only when certain ----------

@posix_only
def test_a_file_that_cant_be_read_is_not_deleted(e, real, monkeypatch):
    in_folder(monkeypatch, real)
    os.chmod(real / "notes.txt", 0)
    try:
        before = snapshot(e)
        assert server.check_staleness() == [] and snapshot(e) == before
        assert server.content_hashes(["notes.txt"], real) == {"notes.txt": server.UNREADABLE}
        assert server.couldnt_read == {"m3": ["notes.txt"]}
        reply = server.check_stale()
        assert reply.startswith("Couldn't check 1 linked file (no permission to read it). It didn't change any memory")
        assert "[m3] wasn't checked against notes.txt." in reply and "up to date" not in reply
    finally:
        os.chmod(real / "notes.txt", 0o644)


@posix_only
def test_a_file_in_a_folder_that_cant_be_listed_is_not_deleted(e, real, monkeypatch):
    in_folder(monkeypatch, real)
    os.chmod(real / "sub", 0)
    try:
        before = snapshot(e)
        assert server.check_staleness() == [] and snapshot(e) == before
        assert server.content_hashes(["sub/deep.txt"], real) == {"sub/deep.txt": server.UNREADABLE}
        assert server.couldnt_read == {"m4": ["sub/deep.txt"]}
    finally:
        os.chmod(real / "sub", 0o755)


@posix_only
def test_a_project_folder_that_cant_be_opened_marks_nothing(tmp_path, e, real, monkeypatch):
    monkeypatch.chdir(tmp_path / "user")
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)
    os.chmod(real, 0)
    try:
        before = snapshot(e)
        assert server.check_staleness() == [] and snapshot(e) == before
        assert server.folder_unchecked["gone"] is False
        assert server.check_stale().startswith(f"Couldn't open beta-test's folder ({real}): 4 memories")
    finally:
        os.chmod(real, 0o755)


@pytest.mark.parametrize("error", [PermissionError(errno.EACCES, "Permission denied"),
                                   PermissionError(errno.EPERM, "Operation not permitted"),  # macOS privacy
                                   OSError(errno.EIO, "Input/output error")])
def test_a_read_error_on_any_os_is_not_deleted(e, real, monkeypatch, error):
    in_folder(monkeypatch, real)

    def refuse(*a, **k):
        raise error
    monkeypatch.setattr(server, "file_hash", refuse)  # a whole file
    monkeypatch.setattr(team, "_part_print", refuse)  # a part of a Word document or Excel workbook
    before = snapshot(e)
    assert server.check_staleness() == [] and snapshot(e) == before
    assert set(server.content_hashes(["notes.txt", "plan.docx#Pricing", "budget.xlsx#Q1"], real).values()) == {
        server.UNREADABLE}
    assert server.couldnt_read == {"m1": ["plan.docx#Pricing"], "m2": ["budget.xlsx#Q1"], "m3": ["notes.txt"],
                                   "m4": ["sub/deep.txt"]}


@pytest.mark.parametrize("error", [PermissionError(errno.EACCES, "Permission denied"),
                                   PermissionError(errno.EPERM, "Operation not permitted")])
def test_a_missing_file_whose_folder_cant_be_listed_is_not_deleted(e, real, monkeypatch, error):
    in_folder(monkeypatch, real)
    (real / "sub" / "deep.txt").unlink()
    real_scandir = os.scandir

    def scandir(path="."):
        if Path(path) == real / "sub":
            raise error
        return real_scandir(path)
    monkeypatch.setattr(os, "scandir", scandir)
    assert server.check_staleness() == [] and e.mems["m4"]["status"] == "active"
    assert server.content_hashes(["sub/deep.txt"], real) == {"sub/deep.txt": server.UNREADABLE}
    monkeypatch.setattr(os, "scandir", real_scandir)  # the folder can be listed: now it's certainly gone
    assert server.check_staleness() == ['[m4] "Deep says deep." is now marked outdated: sub/deep.txt was deleted.']


def test_a_real_deletion_in_the_recorded_folder_is_still_flagged(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT
    other.mkdir(parents=True)
    in_folder(monkeypatch, other)  # checked in the recorded folder whatever the session's folder is
    (real / "notes.txt").unlink()
    (real / "plan.docx").unlink()  # a part link whose whole file is gone
    stale = server.check_staleness()
    assert stale == ['[m1] "Prices start at 10." is now marked outdated: plan.docx was deleted.',
                     '[m3] "Deploys go out on Fridays." is now marked outdated: notes.txt was deleted.']
    assert e.mems["m1"]["status"] == e.mems["m3"]["status"] == "stale"
    assert e.mems["m2"]["status"] == e.mems["m4"]["status"] == "active"


def test_a_project_without_a_recorded_folder_still_flags_a_deletion(tmp_path, e, monkeypatch):
    loose = tmp_path / "loose"
    loose.mkdir()
    (loose / "a.txt").write_text("a\n", encoding="utf-8")
    add(e, "A says a.", server.link_files(["a.txt"], loose), project="loose")
    in_folder(monkeypatch, loose)
    assert server.db().get(server.REPO_KEY + "loose") is None
    (loose / "a.txt").unlink()
    assert server.check_staleness() == ['[m1] "A says a." is now marked outdated: a.txt was deleted.']


# ---------- nothing is saved with a hash that wasn't read ----------

def test_link_files_and_confirm_refuse_a_file_that_cant_be_read(e, real, monkeypatch):
    in_folder(monkeypatch, real)
    e.mems["m3"]["status"] = "stale"
    saved = e.mems["m3"]["files"]

    def refuse(*a, **k):
        raise PermissionError(errno.EPERM, "Operation not permitted")
    monkeypatch.setattr(server, "file_hash", refuse)
    with pytest.raises(server.FileBusy) as got:  # never saved as "notes.txt@missing"
        server.link_files(["notes.txt"], real)
    assert isinstance(got.value, server.UnreadableFile) and "couldn't be read" in str(got.value)
    with pytest.raises(server.FileBusy):
        server.confirm("m3", real)
    assert e.mems["m3"]["status"] == "stale" and e.mems["m3"]["files"] == saved  # nothing changed
    reply = server.confirm_memory("m3")
    assert reply.startswith("Not saved: notes.txt couldn't be read") and e.mems["m3"]["status"] == "stale"
    with pytest.raises(team.TeamError):  # a team memory's link isn't recorded unread either
        team._refuse_not_downloaded([("notes.txt", server.UNREADABLE)], real)


def test_mender_doesnt_draft_or_call_deleted_a_file_that_cant_be_read(e, real, monkeypatch):
    def refuse(*a, **k):
        raise PermissionError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(server, "file_hash", refuse)
    memory = {"id": "m3", "status": "stale", "text": "Deploys go out on `notes.txt` Fridays.",
              "files": e.mems["m3"]["files"]}
    assert mender.draft_with_rules(memory, real) is None
    assert mender.drifted({"file_hashes": {"notes.txt": "x" * 40}}, real) is False


@posix_only
def test_mender_evidence_says_a_file_couldnt_be_read_not_deleted(e, real):
    memory = {"id": "m3", "status": "stale", "text": "Deploys go out on Fridays.", "files": e.mems["m3"]["files"]}
    os.chmod(real / "notes.txt", 0)
    try:
        evidence = mender.change_evidence(memory, real)
    finally:
        os.chmod(real / "notes.txt", 0o644)
    assert [x["label"] for x in evidence] == ["notes.txt couldn't be read, so it wasn't compared"]


# ---------- confirm and explain_memory use the project's own folder too ----------

def test_confirm_from_another_folder_relinks_in_the_recorded_folder(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT  # a same-named folder whose notes.txt says something else
    other.mkdir(parents=True)
    (other / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")
    in_folder(monkeypatch, other)
    (real / "notes.txt").write_text("Deploys go out on Fridays, after review.\n", encoding="utf-8")
    e.mems["m3"]["status"] = "stale"
    assert server.confirm_memory("m3").startswith("Confirmed m3")
    assert e.mems["m3"]["files"] == server.link_files(["notes.txt"], real)  # hashed in the recorded folder
    assert e.mems["m3"]["files"] != server.link_files(["notes.txt"], other)


def test_confirm_refuses_when_the_project_folder_is_gone(tmp_path, e, real, monkeypatch):
    moved(real, tmp_path)
    other = tmp_path / "scratch" / PROJECT  # the session's folder has the file: it's never used instead
    other.mkdir(parents=True)
    (other / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")
    in_folder(monkeypatch, other)
    e.mems["m3"]["status"] = "stale"
    saved = e.mems["m3"]["files"]
    reply = server.confirm_memory("m3")
    assert reply == (f"Not confirmed: couldn't find beta-test's folder ({real}), so m3 can't be re-linked to its "
                     f"files. Nothing changed. If it moved, run `mnemolith add` in the folder's new place (it keeps "
                     f"the name beta-test), or use Add project in `mnemolith ui`.")
    assert e.mems["m3"]["status"] == "stale" and e.mems["m3"]["files"] == saved


def test_the_dashboard_confirm_refuses_when_the_project_folder_is_gone(tmp_path, e, real, monkeypatch):
    moved(real, tmp_path)
    (tmp_path / "dash").mkdir()
    (tmp_path / "dash" / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "dash")  # the dashboard's own folder, never used for a project's files
    e.mems["m3"]["status"] = "stale"
    saved = e.mems["m3"]["files"]
    with pytest.raises(ui.ApiError) as got:
        ui.api_confirm({}, {"id": "m3"})
    assert got.value.status == 409 and str(got.value).startswith("Not confirmed: couldn't find beta-test's folder")
    assert e.mems["m3"]["status"] == "stale" and e.mems["m3"]["files"] == saved


def test_explain_memory_reads_links_in_the_recorded_folder(tmp_path, e, real, monkeypatch):
    (real / "shop.py").write_text("def product(p):\n    return p * 2\n", encoding="utf-8")
    mid = add(e, "Product doubles the price.", server.link_files(["shop.py#product"], real))
    other = tmp_path / "scratch" / PROJECT
    other.mkdir(parents=True)
    in_folder(monkeypatch, other)
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")  # plain words: the part's kind is read from the file
    assert "linked files: function “product” in shop.py" in server.explain_memory(mid)
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL")
    moved(real, tmp_path)
    assert (f"files not checked: Couldn't find beta-test's folder ({real}): 1 memory linked to files wasn't checked"
            in server.explain_memory(mid))


def test_explain_memory_in_plain_words_says_nothing_was_marked_for_one_memory(tmp_path, e, real, monkeypatch):
    moved(real, tmp_path)
    monkeypatch.chdir(tmp_path / "user")
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    reply = server.explain_memory("m3")
    assert (f"files not checked: Mnemolith couldn't find the folder for beta-test ({server.shown_folder(real)}), so it "
            f"couldn't check whether the files its 1 linked memory depends on had changed, and it didn't mark it out "
            f"of date. If the folder was moved,") in reply
    assert "marked it out of date" not in reply


# ---------- a save links files in the folder they'll be checked in ----------

def test_a_save_from_a_same_named_folder_never_links_its_files(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT  # the scratch run's shape: a file only in the other folder
    other.mkdir(parents=True)
    (other / "extra.txt").write_text("only here\n", encoding="utf-8")
    in_folder(monkeypatch, other)
    before = snapshot(e)
    reply = server.remember("Extra says only here.", files=["extra.txt"])
    assert reply == (f"Not saved: extra.txt isn't in beta-test's folder ({server.shown_folder(real)}), where Mnemolith "
                     f"checks this project's files. This session is in another folder with the same name "
                     f"({server.shown_folder(other)}), and a file there would be called deleted at the next check. "
                     f"Link files that are in beta-test's folder, or save this from there. Nothing changed.")
    with pytest.raises(server.NotInProjectFolder):
        server.link_files([str(other / "extra.txt")])
    assert snapshot(e) == before and e.values[server.REPO_KEY + PROJECT] == str(real)
    assert server.propose_fix("m3", "Deploys go out on Mondays.", "extra.txt says so.", files=["extra.txt"]) == reply
    assert server.check_staleness() == [] and snapshot(e) == before


def test_a_save_from_a_same_named_folder_hashes_in_the_recorded_folder(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT
    other.mkdir(parents=True)
    (other / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")  # differs from the real one
    in_folder(monkeypatch, other)
    assert server.remember("Deploys are on Fridays.", files=[str(other / "notes.txt")]).startswith("Saved as m5")
    assert e.mems["m5"]["files"] == server.link_files(["notes.txt"], real)
    assert server.check_staleness() == [] and all(m["status"] == "active" for m in e.mems.values())


def test_a_save_with_files_when_the_project_folder_cant_be_used(tmp_path, e, real, monkeypatch):
    moved(real, tmp_path)
    monkeypatch.chdir(tmp_path / "user")
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)  # the session's folder has another name: not the moved folder
    (tmp_path / "user" / "notes.txt").write_text("x\n", encoding="utf-8")
    reply = server.remember("Deploys are on Fridays.", files=["notes.txt"])
    assert reply.startswith(f"Not saved: couldn't find beta-test's folder ({real}), where its files are checked")
    assert len(e.mems) == 4
    assert server.remember("A fact with no files.").startswith("Saved as m5")  # nothing to link: saved as usual


def test_a_moved_folder_is_pointed_at_only_by_add_project(tmp_path, e, real, monkeypatch):
    """Fix round 3: a session in the moved folder (same name) never re-records it, even by a save; the save with
    files is refused with how to point Mnemolith at it, one without files works, and `mnemolith add` (Add project)
    moves the project."""
    docs, docs2 = tmp_path / "user" / "Documents", tmp_path / "user" / "Docs2"
    shutil.move(str(docs), str(docs2))  # the parent renamed: the recorded folder and its parent are both gone
    new = docs2 / PROJECT
    assert server.folder_gone(real) and not server.folder_gone(new)
    in_folder(monkeypatch, new)
    before = snapshot(e)
    assert server.check_staleness() == [] and server.folder_unchecked["gone"] is True and snapshot(e) == before
    reply = server.remember("Deploys are on Fridays.", files=["notes.txt"])
    assert reply.startswith(f"Not saved: couldn't find beta-test's folder ({real})") and "mnemolith add" in reply
    assert snapshot(e) == before and e.values[server.REPO_KEY + PROJECT] == str(real)  # never re-recorded
    assert server.remember("A fact with no files.").startswith("Saved as m5")
    assert e.values[server.REPO_KEY + PROJECT] == str(real)
    repos.add(str(new))  # `mnemolith add` / Add project: the only way to move it
    assert e.values[server.REPO_KEY + PROJECT] == str(new.resolve())
    monkeypatch.setattr(server, "_registered", set())
    assert server.remember("Deploys are on Fridays.", files=["notes.txt"]).startswith("Saved as m6")
    assert server.check_staleness() == [] and not server.folder_unchecked
    assert server.checked_root[0].resolve() == new.resolve()
    (new / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")
    assert server.check_staleness() and e.mems["m3"]["status"] == "stale"


@posix_only
def test_an_unreadable_recorded_folder_is_not_taken_over_by_a_save(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT
    other.mkdir(parents=True)
    (other / "notes.txt").write_text("x\n", encoding="utf-8")
    in_folder(monkeypatch, other)
    os.chmod(real, 0)
    try:
        reply = server.remember("Deploys are on Fridays.", files=["notes.txt"])
        assert e.values[server.REPO_KEY + PROJECT] == str(real) and len(e.mems) == 4
        assert reply.startswith(f"Not saved: couldn't open beta-test's folder ({real})")
        assert not server.folder_gone(real)
    finally:
        os.chmod(real, 0o755)


# ---------- the incident's own file kinds: Word section, Excel sheet, PDF page ----------

@posix_only
@pytest.mark.parametrize("name", ["plan.docx", "budget.xlsx"])
def test_a_document_part_that_cant_be_read_is_not_deleted(e, real, monkeypatch, name):
    in_folder(monkeypatch, real)
    os.chmod(real / name, 0)
    try:
        before = snapshot(e)
        assert server.check_staleness() == [] and snapshot(e) == before
        link = {"plan.docx": "plan.docx#Pricing", "budget.xlsx": "budget.xlsx#Q1"}[name]
        assert server.content_hashes([link], real) == {link: server.UNREADABLE}
    finally:
        os.chmod(real / name, 0o644)


def test_document_parts_with_eperm_on_open_are_not_deleted(e, real, monkeypatch):
    from mnemolith import dochash, pdfpart
    pdf(real / "plan.pdf", [text_page("Introduction to widgets")])
    add(e, "Page 1 covers the introduction.", server.link_files(["plan.pdf#page-1"], real))
    in_folder(monkeypatch, real)

    def refuse(*a, **k):
        raise PermissionError(errno.EPERM, "Operation not permitted")  # macOS privacy protection
    monkeypatch.setattr(dochash, "open", refuse, raising=False)  # Word sections and Excel sheets (dochash._once)
    monkeypatch.setattr(pdfpart, "open", refuse, raising=False)  # PDF pages (pdfpart._read)
    before = snapshot(e)
    assert server.check_staleness() == [] and snapshot(e) == before
    links = ["plan.docx#Pricing", "budget.xlsx#Q1", "plan.pdf#page-1"]
    assert server.content_hashes(links, real) == dict.fromkeys(links, server.UNREADABLE)
    assert {mid: links for mid, links in server.couldnt_read.items() if mid != "m3" and mid != "m4"} == {
        "m1": ["plan.docx#Pricing"], "m2": ["budget.xlsx#Q1"], "m5": ["plan.pdf#page-1"]}


# ---------- the dashboard ----------

node = shutil.which("node")


def diff_word(f) -> str:
    """The page's diffWord, run in node on the same source the page ships."""
    at = PAGE.index("function diffWord(")
    script = PAGE[at:PAGE.index("\n}\n", at) + 2] + f"\nprocess.stdout.write(diffWord({json.dumps(f)}));"
    return subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True, timeout=30).stdout


@pytest.mark.skipif(node is None, reason="needs node")
def test_the_badge_words():
    assert diff_word({"now": "missing", "hash": "a"}) == "missing"
    assert diff_word({"now": "missing", "hash": "a", "part": "Pricing", "file_gone": True}) == "missing"
    assert diff_word({"now": "missing", "hash": "a", "part": "Pricing", "file_gone": False}) == "part not found"
    assert diff_word({"now": server.UNREADABLE, "hash": "a"}) == "couldn't check"
    assert diff_word({"now": "a", "hash": "a"}) == "unchanged"
    assert diff_word({"now": "b", "hash": "a"}) == "changed"
    assert diff_word({"now": "not downloaded", "hash": "a"}) == "not downloaded (not compared)"
    assert "deleted or moved" not in PAGE


def stale_files(e, real):
    for mid in ("m1", "m2", "m3"):
        e.mems[mid]["status"] = "stale"
        e.mems[mid]["history"].append(["2", "active -> stale", f"x changed {server.FILE_CHANGE}"])
    got = ui.api_attention({"project": PROJECT}, None)
    return {f["path"]: f for m in got["stale"] for f in m["files"]}, got


def test_the_dashboard_tells_a_gone_file_from_a_missing_part(e, real):
    (real / "plan.docx").unlink()  # the whole file behind a part link
    xlsx(real / "budget.xlsx", [("Q2", "visible", {"A1": "Revenue"})])  # the file is there, the part isn't
    files, got = stale_files(e, real)
    assert files["plan.docx#Pricing"]["now"] == "missing" and files["plan.docx#Pricing"]["file_gone"] is True
    assert files["budget.xlsx#Q1"]["now"] == "missing" and files["budget.xlsx#Q1"]["file_gone"] is False
    assert files["notes.txt"]["now"] == files["notes.txt"]["hash"]  # unchanged
    assert got["folder_missing"] is None


def test_the_dashboard_says_couldnt_check_for_a_file_that_cant_be_read(e, real, monkeypatch):
    def refuse(*a, **k):
        raise PermissionError(errno.EPERM, "Operation not permitted")
    monkeypatch.setattr(server, "file_hash", refuse)
    files, _ = stale_files(e, real)
    assert files["notes.txt"]["now"] == server.UNREADABLE and "file_gone" not in files["notes.txt"]


def test_the_dashboard_says_the_project_folder_is_gone(tmp_path, e, real, monkeypatch):
    moved(real, tmp_path)
    _, got = stale_files(e, real)
    assert got["folder_missing"] == {"path": str(real), "gone": True} and got["checked_files"] is False
    assert all("now" not in f for m in got["stale"] for f in m["files"])  # nothing compared with a gone folder


@pytest.mark.skipif(node is None, reason="needs node")
def test_the_dashboard_words_for_a_gone_folder():
    at = PAGE.index("function folderMissingText(")
    body = PAGE[at:PAGE.index("\n}\n", at) + 2]
    for plain in (False, True):
        script = (f"const PLAIN = {json.dumps(plain)}; const state = {{project: 'beta-test'}};\n{body}\n"
                  "process.stdout.write(folderMissingText({folder_missing: {path: '/x/beta-test', gone: true}})"
                  ".join(''));")
        text = subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True,
                              timeout=30).stdout
        assert text.startswith("Couldn’t find this project’s folder (/x/beta-test). ")
        assert "no memory was marked out of date" in text and "choose Add project and pick it in its new place" in text
        assert ("mnemolith add" in text) is (not plain)


# ---------- fix round 2 ----------

def git_init(folder):
    subprocess.run(["git", "init", "-q", str(folder)], check=True, capture_output=True)


def hashes_of(files):
    return dict(x.split("@") for x in files.split(","))


@pytest.mark.parametrize("simulate", [False, True], ids=["as-is", "crlf-upgrade-simulated"])
def test_a_second_git_repo_with_the_same_name_marks_nothing_and_keeps_the_record(tmp_path, e, real, monkeypatch,
                                                                                simulate):
    if simulate:  # Windows: CRLF files, memories saved with the raw-bytes hash before the folder became a git repo
        monkeypatch.setattr(server, "AS_GIT_STORES", False)
        (real / "notes.txt").write_bytes(b"Deploys go out on Fridays.\r\n")
        (real / "sub" / "deep.txt").write_bytes(b"deep\r\n")
        for mid, link in (("m3", "notes.txt"), ("m4", "sub/deep.txt")):
            e.mems[mid]["files"] = server.link_files([link], real)
    git_init(real)  # beta-test at Documents/beta-test is a git repo, and so is a second clone elsewhere
    if simulate:
        subprocess.run(["git", "-C", str(real), "config", "core.autocrlf", "true"], check=True)
        monkeypatch.setattr(server, "AS_GIT_STORES", True)
    other = tmp_path / "clones" / PROJECT
    other.mkdir(parents=True)
    git_init(other)
    monkeypatch.chdir(other)  # a session there: git, no MNEMOLITH_REPO, a repo named like the project
    assert server.git_toplevel() == other and server.project_name() == PROJECT
    before = snapshot(e)
    assert server.check_staleness() == []
    after = snapshot(e)
    assert "deleted" not in server.recall("pricing") and snapshot(e) == after
    assert "deleted" not in str([m["history"] for m in e.mems.values()])
    assert e.values[server.REPO_KEY + PROJECT] == str(real)  # never taken over by the second repo
    assert server.checked_root[0] == real
    if not (sys.platform == "win32" or server.AS_GIT_STORES):
        assert after == before  # Mac and Linux: nothing changes at all
        return
    # Windows: the quiet upgrade may swap a CRLF raw-bytes hash for the one git stores (LF). It reads the recorded
    # folder (the second clone is empty), so each hash is the saved one or exactly the recorded folder's hash now.
    # Status and history never move.
    assert {m: (v[0], v[2]) for m, v in after.items()} == {m: (v[0], v[2]) for m, v in before.items()}
    for mid, (_, saved, _) in before.items():
        was, got = hashes_of(saved), hashes_of(after[mid][1])
        now = server.content_hashes(list(was), real)
        assert all(got[k] in (was[k], now[k]) for k in was), (mid, was, got, now)
    notes = hashes_of(after["m3"][1])["notes.txt"]
    assert notes == server.content_hashes(["notes.txt"], real)["notes.txt"] == server.blob_hash(real / "notes.txt")
    if simulate:  # the upgrade really happened: CRLF raw hash became the LF blob git stores
        assert hashes_of(before["m3"][1])["notes.txt"] != notes
        lf = subprocess.run(["git", "hash-object", "--stdin"], input=b"Deploys go out on Fridays.\n",
                            capture_output=True, check=True).stdout.decode().strip()
        assert notes == lf


@pytest.mark.parametrize("how", ["git repo", "plain folder", "MNEMOLITH_PROJECT"])
def test_nothing_takes_over_a_gone_folder(tmp_path, e, real, monkeypatch, how):
    """Fix round 3: a gone recorded folder is never replaced by a same-named git repo, a same-named plain folder
    (even on a save) or MNEMOLITH_PROJECT; nothing is checked or marked, and the note says how to point at it."""
    moved(real, tmp_path)
    other = tmp_path / "clones" / (PROJECT if how != "MNEMOLITH_PROJECT" else "code")
    other.mkdir(parents=True)
    (other / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")
    if how == "git repo":
        git_init(other)
        monkeypatch.chdir(other)
    else:
        in_folder(monkeypatch, other)
    if how == "MNEMOLITH_PROJECT":
        monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)
    assert server.project_name() == PROJECT
    before = snapshot(e)
    assert server.check_staleness() == [] and snapshot(e) == before
    assert server.folder_unchecked["gone"] is True
    assert "mnemolith add" in server.check_stale() and "deleted" not in server.recall("pricing")
    assert server.remember("Deploys are on Mondays.", files=["notes.txt"]).startswith(
        "Not saved: couldn't find beta-test's folder")
    assert snapshot(e) == before and e.values[server.REPO_KEY + PROJECT] == str(real)


def test_a_project_with_no_record_is_still_recorded_on_first_use(tmp_path, e, monkeypatch):
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    git_init(fresh)
    monkeypatch.chdir(fresh)
    assert server.project_name() == "fresh" and e.values[server.REPO_KEY + "fresh"] == str(fresh)


def test_the_record_is_still_moved_on_purpose(tmp_path, e, real, monkeypatch):
    """`mnemolith add` / Add project refuses a second folder of the same name while the first is there (it says to
    rename one); removing the project first (`mnemolith remove`, Remove project) and adding the other moves it."""
    other = tmp_path / "clones" / PROJECT
    other.mkdir(parents=True)
    with pytest.raises(repos.RepoError, match="Another folder with the same name"):
        repos.add(str(other))
    repos.remove(PROJECT)
    assert repos.add(str(other))["path"] == str(other.resolve())
    assert e.values[server.REPO_KEY + PROJECT] == str(other.resolve())


def test_a_part_link_whose_path_cant_be_looked_at_is_not_an_error(e, real, monkeypatch):
    """Python before 3.14 raises PermissionError from Path.exists for a path under a folder that can't be opened;
    split_link calls it for every link with "#". Mocked, so it's tested on every OS and Python."""
    docx(real / "sub" / "plan.docx", PLAN)
    pdf(real / "plan.pdf", [text_page("Introduction to widgets")])
    add(e, "Sub pricing.", server.link_files(["sub/plan.docx#Pricing"], real))
    add(e, "Page 1 covers the introduction.", server.link_files(["plan.pdf#page-1"], real))
    in_folder(monkeypatch, real)
    real_exists = Path.exists

    def exists(self, *a, **k):
        if "#" in str(self):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_exists(self, *a, **k)
    monkeypatch.setattr(Path, "exists", exists)
    assert team.split_link(real, "sub/plan.docx#Pricing") == ("sub/plan.docx", "Pricing")
    before = snapshot(e)
    assert server.check_staleness() == [] and snapshot(e) == before


@posix_only
def test_a_part_link_under_a_folder_that_cant_be_opened_is_unreadable(e, real, monkeypatch):
    docx(real / "sub" / "plan.docx", PLAN)
    add(e, "Sub pricing.", server.link_files(["sub/plan.docx#Pricing"], real))
    in_folder(monkeypatch, real)
    os.chmod(real / "sub", 0)
    try:
        before = snapshot(e)
        assert server.check_staleness() == [] and snapshot(e) == before
        assert server.content_hashes(["sub/plan.docx#Pricing"], real) == {"sub/plan.docx#Pricing": server.UNREADABLE}
        assert server.couldnt_read["m5"] == ["sub/plan.docx#Pricing"]
    finally:
        os.chmod(real / "sub", 0o755)


@pytest.mark.skipif(node is None, reason="needs node")
def test_a_link_saved_as_missing_reads_missing_once_it_is_certainly_gone():
    assert diff_word({"now": "missing", "hash": "missing", "file_gone": True}) == "missing"
    assert diff_word({"now": "missing", "hash": "missing", "part": "Intro", "file_gone": True}) == "missing"
    assert diff_word({"now": "missing", "hash": "missing", "part": "Intro", "file_gone": False}) == "part not found"
    assert diff_word({"now": "missing", "hash": "missing", "file_gone": False}) == "unchanged"  # a folder link
    assert diff_word({"now": server.UNREADABLE, "hash": server.UNREADABLE}) == "couldn't check"


def test_the_dashboard_tells_a_gone_file_saved_as_missing_from_a_folder_link(e, real):
    e.mems["m3"]["files"] = "gone.txt@missing,sub@missing"  # saved before the file existed; a folder link
    files, _ = stale_files(e, real)
    assert files["gone.txt"]["now"] == "missing" and files["gone.txt"]["file_gone"] is True
    assert files["sub"]["now"] == "missing" and files["sub"]["file_gone"] is False


class LookupFails:
    """The engine answers everything but the recorded-folder lookup."""

    def __init__(self, engine):
        self.engine = engine

    def get(self, key):
        if key.startswith(server.REPO_KEY):
            import redis
            raise redis.ConnectionError("Connection reset by peer")
        return self.engine.get(key)

    def __getattr__(self, name):
        return getattr(self.engine, name)


def test_a_failed_folder_lookup_never_checks_the_callers_folder(tmp_path, e, real, monkeypatch):
    other = tmp_path / "scratch" / PROJECT  # empty: checked here, every file would look deleted
    other.mkdir(parents=True)
    in_folder(monkeypatch, other)
    monkeypatch.setattr(server, "db", lambda: LookupFails(e))
    before = snapshot(e)
    with pytest.raises(server.EngineDown):
        server.check_staleness()
    reply = server.recall("pricing")
    assert "deleted" not in reply and snapshot(e) == before
    assert "deleted" not in server.check_stale() and snapshot(e) == before
    assert "Saved" not in server.remember("Extra.", files=["extra.txt"]) and snapshot(e) == before
    with pytest.raises(server.EngineDown):
        server.project_root(PROJECT, other)


def test_an_empty_record_still_falls_back_to_the_callers_folder(tmp_path, e, real, monkeypatch):
    e.values[server.REPO_KEY + PROJECT] = ""  # removed from the dashboard: no folder
    assert server.project_root(PROJECT, real) == (real, "")


def test_a_save_from_a_folder_of_another_name_says_so(tmp_path, e, real, monkeypatch):
    elsewhere = tmp_path / "user" / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "extra.txt").write_text("only here\n", encoding="utf-8")
    in_folder(monkeypatch, elsewhere)
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)
    reply = server.remember("Extra says only here.", files=["extra.txt"])
    assert f"This session is in another folder ({server.shown_folder(elsewhere)}), and" in reply
    assert "same name" not in reply and len(e.mems) == 4


# ---------- fix round 3: Mender approval, folder links ----------

def stale_with_draft(e, mid, links, kind="confirm"):
    e.mems[mid]["status"] = "stale"
    e.mems[mid]["history"].append(["2", "active -> stale", f"x changed {server.FILE_CHANGE}"])
    mender.put_draft(PROJECT, {"memory_id": mid, "kind": kind, "text": e.mems[mid]["text"], "files": links,
                               "file_hashes": {}, "by": "rules", "reason": "x"})


def refuse_under(monkeypatch, folder):
    """A permission error on everything under `folder` (its files and the folder's listing), on every OS."""
    real_stat, real_scandir = Path.stat, os.scandir

    def stat(self, *a, **k):
        if folder in self.parents:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_stat(self, *a, **k)

    def scandir(path="."):
        if Path(path) == folder or folder in Path(path).parents:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_scandir(path)
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(os, "scandir", scandir)
    real_is_file = Path.is_file
    # is_file is False for a file it can't stat (as Python's is): the case approve's old filter dropped silently
    monkeypatch.setattr(Path, "is_file", lambda self, *a, **k: False if folder in self.parents else
                        real_is_file(self, *a, **k))


@pytest.mark.parametrize("kind", ["confirm", "replace"])
def test_mender_approval_refuses_a_link_that_cant_be_read(e, real, monkeypatch, kind):
    stale_with_draft(e, "m4", ["sub/deep.txt"], kind)
    refuse_under(monkeypatch, real / "sub")
    before = snapshot(e)
    with pytest.raises(mender.Refused) as got:
        mender.approve(PROJECT, "m4", real, None if kind == "confirm" else "Deep says deeper.")
    assert "sub/deep.txt couldn't be read" in str(got.value) and "Nothing changed." in str(got.value)
    assert snapshot(e) == before and e.mems["m4"]["status"] == "stale"


@posix_only
def test_mender_approval_refuses_a_link_whose_folder_cant_be_opened(e, real):
    stale_with_draft(e, "m4", ["sub/deep.txt"])
    before = snapshot(e)
    os.chmod(real / "sub", 0)
    try:
        with pytest.raises(mender.Refused):
            mender.approve(PROJECT, "m4", real)
        assert snapshot(e) == before
    finally:
        os.chmod(real / "sub", 0o755)


def test_mender_approval_still_leaves_out_a_file_that_is_certainly_gone(e, real):
    e.mems["m4"]["files"] += "," + server.link_files(["notes.txt"], real)
    stale_with_draft(e, "m4", ["sub/deep.txt", "notes.txt"])
    (real / "sub" / "deep.txt").unlink()
    assert mender.approve(PROJECT, "m4", real)["ok"]
    assert e.mems["m4"]["status"] == "active" and e.mems["m4"]["files"].startswith("notes.txt@")


def folder_tree(real):
    """docs/a.txt, docs/inner/b.txt, docs/inner/deeper/c.txt; and only/inner/b.txt (no file of its own)."""
    for rel in ("docs/a.txt", "docs/inner/b.txt", "docs/inner/deeper/c.txt", "only/inner/b.txt"):
        (real / rel).parent.mkdir(parents=True, exist_ok=True)
        (real / rel).write_text(rel + "\n", encoding="utf-8")


@posix_only
@pytest.mark.parametrize("locked", ["docs/inner", "docs/inner/deeper", "only/inner"])
def test_a_linked_folder_with_a_subfolder_that_cant_be_opened_is_unreadable(e, real, locked):
    folder_tree(real)
    link = locked.split("/")[0]
    saved = team._now(real, link)
    assert saved not in ("missing", server.UNREADABLE)
    os.chmod(real / locked, 0)
    try:
        assert team._now(real, link) == server.UNREADABLE  # never "changed" (a partial print) nor "missing"
    finally:
        os.chmod(real / locked, 0o755)
    assert team._now(real, link) == saved


@pytest.mark.parametrize("locked", ["docs/inner", "docs/inner/deeper", "only/inner"])
def test_a_linked_folder_with_a_subfolder_that_cant_be_listed_on_any_os(e, real, monkeypatch, locked):
    folder_tree(real)
    link = locked.split("/")[0]
    saved = team._now(real, link)
    real_scandir = os.scandir

    def scandir(path="."):
        if Path(path) == real / locked:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return real_scandir(path)
    monkeypatch.setattr(os, "scandir", scandir)
    assert team._now(real, link) == server.UNREADABLE
    monkeypatch.setattr(os, "scandir", real_scandir)
    assert team._now(real, link) == saved


def test_a_git_listed_file_that_cant_be_looked_at_makes_the_folder_unreadable(e, real, monkeypatch):
    folder_tree(real)
    monkeypatch.setattr(team, "_git_list", lambda root, path: ["docs/a.txt", "docs/inner/b.txt"])
    assert team._now(real, "docs") not in ("missing", server.UNREADABLE)
    refuse_under(monkeypatch, real / "docs" / "inner")
    assert team._now(real, "docs") == server.UNREADABLE


# ---------- fix round 4: a fix proposed from another project; the dashboard and a folder it can't open ----------

def stale(e, mid):
    e.mems[mid]["status"] = "stale"
    e.mems[mid]["history"].append(["2", "active -> stale", f"x changed {server.FILE_CHANGE}"])


@pytest.fixture
def in_b(tmp_path, monkeypatch):
    """A session in project B: the same relative names as beta-test, other contents, and no sub/deep.txt."""
    b = tmp_path / "work" / "other"
    b.mkdir(parents=True)
    (b / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")
    (b / "extra.txt").write_text("only in B\n", encoding="utf-8")
    in_folder(monkeypatch, b)
    assert server.project_name() == "other"
    return b


def test_a_fix_proposed_from_another_project_uses_the_memorys_own_folder(e, real, in_b):
    stale(e, "m3")
    stale(e, "m4")
    assert "m3" in server.propose_fix("m3", "Deploys go out on Fridays.", "notes.txt says so.", files=["notes.txt"])
    assert "m4" in server.propose_fix("m4", "", "deep.txt unchanged.", still_true=True)  # sub/deep.txt: not in B
    drafts = mender.load_drafts(PROJECT)
    assert drafts["m3"]["file_hashes"] == server.content_hashes(["notes.txt"], real)  # A's notes.txt, not B's
    assert drafts["m4"]["file_hashes"] == server.content_hashes(["sub/deep.txt"], real)
    assert not mender.load_drafts("other")
    reply = server.propose_fix("m3", "Extra.", "x", files=["extra.txt"])  # only in B: never hashed there
    assert reply.startswith("Not saved: extra.txt isn't in beta-test's folder") and "same name" not in reply


def test_a_fix_for_a_project_with_no_folder_is_refused_from_another_project(e, real, in_b):
    stale(e, "m3")
    e.values[server.REPO_KEY + PROJECT] = ""
    reply = server.propose_fix("m3", "Deploys go out on Fridays.", "x", files=["notes.txt"])
    assert reply.startswith("Not saved: Mnemolith doesn't know where beta-test's folder is")
    assert not mender.load_drafts(PROJECT)


def test_a_fix_for_another_projects_gone_folder_is_refused(tmp_path, e, real, in_b):
    stale(e, "m3")
    moved(real, tmp_path)
    reply = server.propose_fix("m3", "Deploys go out on Fridays.", "x", files=["notes.txt"])
    assert reply.startswith(f"Not saved: couldn't find beta-test's folder ({real})")
    assert not mender.load_drafts(PROJECT)


def test_a_fix_whose_file_cant_be_read_is_refused(e, real, in_b, monkeypatch):
    stale(e, "m4")
    refuse_under(monkeypatch, real / "sub")
    reply = server.propose_fix("m4", "", "x", still_true=True)
    assert reply.startswith("Not saved: sub/deep.txt couldn't be read") and not mender.load_drafts(PROJECT)


def refuse_is_dir(monkeypatch, folder):
    """Python before 3.14: Path.is_dir raises PermissionError when a folder above it can't be opened."""
    real_is_dir, real_scandir = Path.is_dir, os.scandir

    def is_dir(self, *a, **k):
        if self == folder:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_is_dir(self, *a, **k)

    def scandir(path="."):
        if Path(path) == folder:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_scandir(path)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    monkeypatch.setattr(os, "scandir", scandir)


def dashboard_cant_open(e, real):
    """api_attention shows the "couldn't open" notice, and confirm and approve refuse, with nothing changed."""
    stale(e, "m3")
    mender.put_draft(PROJECT, {"memory_id": "m3", "kind": "confirm", "text": e.mems["m3"]["text"],
                               "files": ["notes.txt"], "file_hashes": {}, "by": "rules", "reason": "x"})
    before = snapshot(e)
    got = ui.api_attention({"project": PROJECT}, None)
    assert got["folder_missing"] == {"path": str(real), "gone": False}
    for call in (lambda: ui.api_confirm({}, {"id": "m3"}), lambda: ui.api_mender_approve({}, {"id": "m3"})):
        with pytest.raises(ui.ApiError) as refused:
            call()
        assert refused.value.status == 409 and "couldn't open beta-test's folder" in str(refused.value)
    assert snapshot(e) == before


def test_the_dashboard_when_a_folder_above_the_project_cant_be_opened_on_any_os(e, real, monkeypatch):
    refuse_is_dir(monkeypatch, real)
    assert ui.repo_for(PROJECT) is None
    dashboard_cant_open(e, real)


@posix_only
def test_the_dashboard_with_a_locked_parent_folder(e, real):
    os.chmod(real.parent, 0)
    try:
        dashboard_cant_open(e, real)
    finally:
        os.chmod(real.parent, 0o755)
