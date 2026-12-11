"""Personal links that point outside the project's folder (backlog, "From fix/false-deleted", item 2).

An absolute path outside the folder, or a link whose ".." leaves it, used to pass links_root and relative, and
content_hashes then read root / path: a file outside the folder the memory is checked in. Now:
- remember and propose_fix resolve a link with ".." from the session's folder (workdir: the folder the session runs
  in). Inside the project's folder it's saved relative to the project root (../README.md from a src/ session saves
  as README.md); outside it, the save is refused with a "Not saved" message that names the link, and nothing is
  saved. An absolute path inside the folder is saved in its relative form, as before.
- A plain relative link (no "..") still means a path from the project root, as before.
- A link already saved that points outside the folder is never read at check time: check_staleness reports it as
  couldn't check, never changed, deleted or matching.

No engine, no Java, no network: the engine is an in-memory stand-in (test_desktop_prep.Engine), the folders are in
tmp_path, and config.HOME is a tmp folder.
"""
import builtins
import io
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mnemolith import config, mender, server, team
from test_desktop_prep import Engine

PROJECT = "proj"


@pytest.fixture
def e(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    (tmp_path / "user").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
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
def root(tmp_path, e):
    """proj, a plain folder added to Mnemolith on purpose, with files at its top and in src/; and files with the
    same names just outside it (so a link that leaves the folder would find something to read)."""
    top = tmp_path / "user" / PROJECT
    (top / "src").mkdir(parents=True)
    (top / "README.md").write_text("# Proj\n\nReleases go out on Fridays.\n", encoding="utf-8")
    (top / "notes.txt").write_text("Deploys go out on Fridays.\n", encoding="utf-8")
    (top / "b.py").write_text("B = 1\n", encoding="utf-8")
    (top / "a.py").write_text("def name():\n    return 1\n", encoding="utf-8")
    (top / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
    (tmp_path / "user" / "outside.txt").write_text("not the project's\n", encoding="utf-8")
    (tmp_path / "user" / "x.py").write_text("def name():\n    return 2\n", encoding="utf-8")
    assert server.git_top_of(top) is None, "tmp_path must not be inside a git repo for these tests"
    e.values[server.REPO_KEY + PROJECT] = str(top)
    e.values[server.AUTO_KEY + PROJECT] = ""
    return top


def session_in(monkeypatch, folder):
    monkeypatch.chdir(folder)


def saved_links(e, mid):
    return [f.rsplit("@", 1)[0] for f in e.mems[mid]["files"].split(",") if f]


def stale_memory(e, files="notes.txt@" + "0" * 40):
    mid = f"m{len(e.mems) + 1}"
    e.mems[mid] = {"id": mid, "project": PROJECT, "text": "Deploys go out on Fridays.", "status": "stale",
                   "source": "test", "session": "s", "files": files, "created_at": "1",
                   "history": [["2", "active -> stale", f"notes.txt changed {server.FILE_CHANGE}"]]}
    assert mender.needs_decision(mender.get_memory(mid))
    return mid


def refused(reply, link):
    return reply.startswith("Not saved:") and link in reply and "outside" in reply and "Nothing changed" in reply


# ---------- (i) remember refuses links that land outside the folder ----------

@pytest.mark.parametrize("link", ["ABS", "../x.py", "a/../../x.py"])
def test_remember_refuses_a_link_outside_the_project_folder(tmp_path, e, root, monkeypatch, link):
    link = str(tmp_path / "user" / "outside.txt") if link == "ABS" else link
    session_in(monkeypatch, root)
    assert server.repo_root() == root
    reply = server.remember("Deploys go out on Fridays.", files=[link])
    assert refused(reply, link), reply
    assert e.mems == {}


def test_remember_refuses_the_whole_save_when_one_link_is_outside(e, root, monkeypatch):
    session_in(monkeypatch, root)
    reply = server.remember("Deploys go out on Fridays.", files=["notes.txt", "../x.py"])
    assert refused(reply, "../x.py"), reply
    assert e.mems == {}


def test_the_refusal_says_where_the_folder_is_and_where_dotdot_was_read_from(tmp_path, e, root, monkeypatch):
    session_in(monkeypatch, root / "src")
    reply = server.remember("X is 2.", files=["../../x.py", "notes.txt"])
    assert reply == (f"Not saved: ../../x.py is outside proj's folder ({server.shown_folder(root)}), and Mnemolith only "
                     f"links files inside it (a link with \"..\" is read from this session's folder, "
                     f"{server.shown_folder(root / 'src')}). Link files inside the folder, as paths from its top "
                     f"folder. Nothing changed.")
    outside = str(tmp_path / "user" / "outside.txt")
    assert server.remember("Outside.", files=[outside]) == (
        f"Not saved: {outside} is outside proj's folder ({server.shown_folder(root)}), and Mnemolith only links files "
        f"inside it. Link files inside the folder, as paths from its top folder. Nothing changed.")
    with pytest.raises(server.OutsideProjectFolder):  # the dashboard's and Mender's path: a root given
        server.link_files(["../x.py"], root)
    assert e.mems == {}


# ---------- (ii) propose_fix refuses them too ----------

@pytest.mark.parametrize("link", ["ABS", "../x.py", "a/../../x.py"])
def test_propose_fix_refuses_a_link_outside_the_project_folder(tmp_path, e, root, monkeypatch, link):
    link = str(tmp_path / "user" / "outside.txt") if link == "ABS" else link
    session_in(monkeypatch, root)
    mid = stale_memory(e)
    before = dict(e.mems[mid])
    reply = server.propose_fix(mid, "Deploys go out on Mondays.", "notes.txt says so.", files=[link])
    assert refused(reply, link), reply
    assert mender.load_drafts(PROJECT) == {} and e.mems[mid] == before


# ---------- (iii) an absolute path inside the folder is saved relative ----------

def test_an_absolute_path_inside_the_folder_is_saved_relative(e, root, monkeypatch):
    session_in(monkeypatch, root)
    reply = server.remember("Deploys go out on Fridays.", files=[str(root / "notes.txt"), str(root / "src" / "b.py")])
    assert reply.startswith("Saved as m1"), reply
    assert saved_links(e, "m1") == ["notes.txt", "src/b.py"]
    assert e.mems["m1"]["files"] == server.link_files(["notes.txt", "src/b.py"], root)


# ---------- (iv) from a session in src/, ".." is resolved from there ----------

def test_dotdot_from_a_subfolder_session_is_saved_from_the_project_root(e, root, monkeypatch):
    session_in(monkeypatch, root / "src")
    assert server.repo_root() == root  # the session's project is proj, opened in its src/ folder
    assert server.remember("Releases go out on Fridays.", files=["../README.md"]).startswith("Saved as m1")
    assert saved_links(e, "m1") == ["README.md"]
    assert e.mems["m1"]["files"] == server.link_files(["README.md"], root)


def test_dotdot_that_stays_inside_is_saved_normalized(e, root, monkeypatch):
    session_in(monkeypatch, root / "src")
    assert server.remember("B is 2.", files=["a/../b.py"]).startswith("Saved as m1")
    assert saved_links(e, "m1") == ["src/b.py"]  # src/a/../b.py, from the session's folder
    session_in(monkeypatch, root)
    assert server.remember("B is 1.", files=["src/../b.py", "./notes.txt"]).startswith("Saved as m2")
    assert saved_links(e, "m2") == ["b.py", "notes.txt"]


def test_a_plain_link_from_a_subfolder_session_still_means_the_project_root(e, root, monkeypatch):
    session_in(monkeypatch, root / "src")
    assert server.remember("B is 1.", files=["b.py"]).startswith("Saved as m1")
    assert e.mems["m1"]["files"] == server.link_files(["b.py"], root)  # proj/b.py, as before: not src/b.py


def test_dotdot_from_a_subfolder_session_that_leaves_the_folder_is_refused(e, root, monkeypatch):
    session_in(monkeypatch, root / "src")
    reply = server.remember("X is 2.", files=["../../x.py"])
    assert refused(reply, "../../x.py"), reply
    assert e.mems == {}


def test_propose_fix_from_a_subfolder_session_saves_dotdot_from_the_project_root(e, root, monkeypatch):
    session_in(monkeypatch, root / "src")
    mid = stale_memory(e)
    reply = server.propose_fix(mid, "Releases go out on Fridays.", "README.md says so.", files=["../README.md"])
    assert "Not saved" not in reply, reply
    assert mender.load_drafts(PROJECT)[mid]["files"] == ["README.md"]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_dotdot_from_a_subfolder_of_a_git_repo(tmp_path, e, monkeypatch):
    top = tmp_path / "user" / "gitproj"
    (top / "src").mkdir(parents=True)
    (top / "README.md").write_text("# Git proj\n", encoding="utf-8")
    (tmp_path / "user" / "x.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(top)], check=True)
    session_in(monkeypatch, top / "src")
    assert server.repo_root() == top
    assert server.remember("Git proj has a README.", files=["../README.md"]).startswith("Saved as m1")
    assert saved_links(e, "m1") == ["README.md"]
    assert refused(server.remember("X is 1.", files=["../../x.py"]), "../../x.py")
    assert list(e.mems) == ["m1"]


# ---------- (v) a saved link outside the folder is never read at check time ----------

@pytest.fixture
def no_reads_of(monkeypatch):
    """Makes opening or stat-ing any of the given paths fail the test (raises AssertionError, which no reader
    catches as a read error), and records each attempt."""
    forbidden, seen = set(), []

    def check(p):
        try:
            name = os.path.normpath(os.fspath(p))
        except TypeError:
            return
        if name in forbidden:
            seen.append(name)
            raise AssertionError(f"read outside the project folder: {name}")

    real_open, real_os_open, real_stat = builtins.open, os.open, os.stat

    def guarded_open(file, *a, **k):
        if not isinstance(file, int):
            check(file)
        return real_open(file, *a, **k)

    def guarded_os_open(path, *a, **k):
        check(path)
        return real_os_open(path, *a, **k)

    def guarded_stat(path, *a, **k):
        if not isinstance(path, int):
            check(path)
        return real_stat(path, *a, **k)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    monkeypatch.setattr(os, "stat", guarded_stat)

    def forbid(*paths):
        forbidden.update(os.path.normpath(str(p)) for p in paths)
        return seen
    return forbid


def test_a_saved_outside_link_is_reported_couldnt_check_and_never_read(tmp_path, e, root, monkeypatch, no_reads_of):
    session_in(monkeypatch, root)
    outside, x = tmp_path / "user" / "outside.txt", tmp_path / "user" / "x.py"
    inside = server.link_files(["notes.txt"], root)
    files = ",".join([inside, f"{outside}@{'0' * 40}", f"../x.py@{'0' * 40}", f"src/../../x.py#name@{'0' * 12}"])
    e.mems["m1"] = {"id": "m1", "project": PROJECT, "text": "Deploys go out on Fridays.", "status": "active",
                    "source": "test", "session": "s", "files": files, "created_at": "1", "history": []}
    seen = no_reads_of(outside, x)
    report = {}
    assert server.check_staleness(report=report) == []
    assert seen == []
    assert e.mems["m1"]["status"] == "active" and e.mems["m1"]["files"] == files and e.mems["m1"]["history"] == []
    assert sorted(report["read"]["m1"]) == sorted([str(outside), "../x.py", "src/../../x.py#name"])
    what = server.couldnt_check(report)
    assert what and what["memories"] == ["m1"] and set(what["links"]) == set(report["read"]["m1"])
    note = "\n".join(server.couldnt_check_note(root, report))
    assert "[m1] wasn't checked against" in note and "outside" in note and "../x.py" in note
    assert "notes.txt" not in note  # the inside link was checked as usual
    assert "deleted" not in note and "changed" not in note.split("[m1]")[1]


def test_a_saved_outside_link_doesnt_hide_a_change_to_an_inside_one(tmp_path, e, root, monkeypatch, no_reads_of):
    session_in(monkeypatch, root)
    inside = server.link_files(["notes.txt"], root)
    e.mems["m1"] = {"id": "m1", "project": PROJECT, "text": "Deploys go out on Fridays.", "status": "active",
                    "source": "test", "session": "s", "files": f"{inside},../x.py@{'0' * 40}", "created_at": "1",
                    "history": []}
    (root / "notes.txt").write_text("Deploys go out on Mondays.\n", encoding="utf-8")
    seen = no_reads_of(tmp_path / "user" / "x.py")
    stale = server.check_staleness()
    assert seen == [] and len(stale) == 1 and "notes.txt changed" in stale[0] and "x.py" not in stale[0]
    assert e.mems["m1"]["status"] == "stale"


def test_content_hashes_never_reads_an_outside_link(tmp_path, root, no_reads_of):
    seen = no_reads_of(tmp_path / "user" / "outside.txt", tmp_path / "user" / "x.py")
    links = [str(tmp_path / "user" / "outside.txt"), "../x.py", "a/../../x.py", "../x.py#name"]
    why = {}
    got = server.content_hashes(links + ["notes.txt"], root, why=why)
    assert seen == []
    assert all(got[p] == server.UNREADABLE for p in links) and server.BLOB.fullmatch(got["notes.txt"])
    assert all(why[p] == server.OTHER_ERROR for p in links)


# ---------- (vi) part links ----------

def test_a_part_link_that_leaves_the_folder_is_refused(e, root, monkeypatch):
    session_in(monkeypatch, root / "src")
    reply = server.remember("x.name returns 2.", files=["../../x.py#name"])
    assert refused(reply, "../../x.py#name"), reply
    assert e.mems == {}
    session_in(monkeypatch, root)
    assert refused(server.remember("x.name returns 2.", files=["../x.py#name"]), "../x.py#name")
    assert e.mems == {}


def test_a_part_link_that_stays_inside_is_saved_relative_with_its_name(e, root, monkeypatch):
    session_in(monkeypatch, root / "src")
    reply = server.remember("a.name returns 1.", files=["../a.py#name"])
    assert reply.startswith("Saved as m1"), reply
    assert saved_links(e, "m1") == ["a.py#name"]
    assert e.mems["m1"]["files"] == server.link_files(["a.py#name"], root)
    session_in(monkeypatch, root)
    assert server.remember("a.name returns 1, still.", files=[str(root / "a.py") + "#name"]).startswith("Saved as m2")
    assert saved_links(e, "m2") == ["a.py#name"]
