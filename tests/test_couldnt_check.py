"""Never "everything matches" when something couldn't be checked (2026-12-09, after the false-deleted fix).

When a linked file can't be read (a permission error, or another read error), or the project's recorded folder
can't be opened or is gone, the dashboard said "Nothing to decide. Every linked file still matches…", check_stale
said "All memories linked to files that could be read are still up to date." and list_stale said "every memory's
linked files still match". Now each says, in plain words in Claude Desktop, how many files couldn't be checked and
why, that this changed no memory, and what to do.

No engine, no Java, no network: the same in-memory engine and tmp folders as tests/test_false_deleted.py. Every case
runs with mocks on every OS, and again with chmod where POSIX allows it.
"""
import errno
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mnemolith import config, mender, server, ui
from test_desktop_prep import says_no_command
from test_false_deleted import PAGE, PROJECT, e, in_folder, moved, posix_only, real, snapshot  # noqa: F401

REASSURANCE = ("still up to date", "still match", "every memory", "Every linked", "Nothing to fix", "Nothing to decide")
PRIVACY = "System Settings → Privacy & Security → Files and Folders"


def refuse_files(monkeypatch, names, error=None):
    """Reading these whole files fails as macOS privacy protection does (EPERM), or with `error`."""
    original = server.file_hash

    def file_hash(path, *a, **k):
        if Path(path).name in names:
            raise error or PermissionError(errno.EPERM, "Operation not permitted")
        return original(path, *a, **k)
    monkeypatch.setattr(server, "file_hash", file_hash)


def from_elsewhere(monkeypatch, tmp_path):
    """A session outside the project's folder, naming the project (as Claude Desktop's old entry ran): the folder
    problem is then the recorded folder's, not MNEMOLITH_REPO's."""
    monkeypatch.chdir(tmp_path / "user")
    monkeypatch.setenv("MNEMOLITH_PROJECT", PROJECT)


@pytest.fixture(params=["terminal", "plain"])
def mode(request, monkeypatch):
    if request.param == "plain":
        monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    return request.param


@pytest.fixture(params=["file-mock", "file-chmod", "folder-mock", "folder-chmod", "gone"])
def case(request, tmp_path, e, real, monkeypatch):
    """What couldn't be checked: notes.txt (m3), the recorded folder (unreadable), or the folder (gone)."""
    kind = request.param
    if kind.endswith("chmod") and (os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0)):
        pytest.skip("chmod 000 needs POSIX and a user that isn't root")
    if kind == "file-mock":
        in_folder(monkeypatch, real)
        refuse_files(monkeypatch, {"notes.txt"})
    elif kind == "file-chmod":
        in_folder(monkeypatch, real)
        os.chmod(real / "notes.txt", 0)
        request.addfinalizer(lambda: os.chmod(real / "notes.txt", 0o644))
    elif kind == "folder-mock":
        from_elsewhere(monkeypatch, tmp_path)
        state = server.folder_state
        monkeypatch.setattr(server, "folder_state", lambda f: "unreadable" if Path(f) == real else state(f))
    elif kind == "folder-chmod":
        from_elsewhere(monkeypatch, tmp_path)
        os.chmod(real, 0)
        request.addfinalizer(lambda: os.chmod(real, 0o755))
    else:
        moved(real, tmp_path)
        from_elsewhere(monkeypatch, tmp_path)
    return kind.split("-")[0]


def says_what_couldnt_be_checked(reply, kind, mode, real):
    for words in REASSURANCE:
        assert words not in reply, (words, reply)
    if mode == "plain":
        assert says_no_command(reply), reply
    if kind == "file":
        assert "Couldn't check 1 linked file (no permission to read it). It didn't change any memory" in reply
        assert PRIVACY in reply
        assert "[m3] wasn't checked against notes.txt." in reply
        if mode == "terminal":
            assert "Or check its file permissions." in reply
    elif kind == "folder":
        assert (f"Mnemolith couldn't open the folder for {PROJECT} (" if mode == "plain" else
                f"Couldn't open {PROJECT}'s folder ({real})") in reply
    else:
        assert (f"Mnemolith couldn't find the folder for {PROJECT} (" if mode == "plain" else
                f"Couldn't find {PROJECT}'s folder ({real})") in reply


# ---------- recall, check_stale and list_stale ----------

@pytest.mark.parametrize("tool", ["recall", "check_stale", "list_stale"])
def test_no_reply_says_everything_matches_when_something_couldnt_be_checked(e, real, case, mode, tool):
    before = snapshot(e)
    reply = server.recall("deploys") if tool == "recall" else getattr(server, tool)()
    says_what_couldnt_be_checked(reply, case, mode, real)
    assert snapshot(e) == before  # nothing marked, nothing re-linked


@pytest.mark.parametrize("tool", ["recall", "check_stale", "list_stale"])
def test_with_a_stale_memory_too_the_notice_is_still_there(e, real, monkeypatch, mode, tool):
    in_folder(monkeypatch, real)
    refuse_files(monkeypatch, {"notes.txt"})
    (real / "sub" / "deep.txt").write_text("deeper\n", encoding="utf-8")  # m4 goes stale
    reply = server.recall("deep") if tool == "recall" else getattr(server, tool)()
    if tool != "list_stale":
        assert "[m4]" in reply and "outdated" in reply
    else:
        assert e.mems["m4"]["status"] == "stale" and "[m4]" in reply
    says_what_couldnt_be_checked(reply, "file", mode, real)


@pytest.mark.parametrize("error, why, todo", [
    (OSError(errno.EIO, "Input/output error"), "it couldn't be read", "Check that you can open it yourself"),
    (PermissionError(errno.EACCES, "Permission denied"), "no permission to read it", PRIVACY)])
def test_the_reason_is_the_true_one(e, real, monkeypatch, error, why, todo):
    in_folder(monkeypatch, real)
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    refuse_files(monkeypatch, {"notes.txt"}, error)
    reply = server.check_stale()
    assert reply.startswith(f"Couldn't check 1 linked file ({why}). It didn't change any memory")
    assert todo in reply
    assert (PRIVACY in reply) is isinstance(error, PermissionError)  # no Mac advice for a read error it won't fix


def test_two_files_and_two_reasons(e, real, monkeypatch):
    in_folder(monkeypatch, real)
    original = server.file_hash

    def file_hash(path, *a, **k):
        if Path(path).name == "notes.txt":
            raise PermissionError(errno.EPERM, "Operation not permitted")
        if Path(path).name == "deep.txt":
            raise OSError(errno.EIO, "Input/output error")
        return original(path, *a, **k)
    monkeypatch.setattr(server, "file_hash", file_hash)
    reply = server.check_stale()
    assert reply.startswith("Couldn't check 2 linked files (no permission to read some of them). They didn't "
                            "change any memory: those linked to them stay as they were (unless another of their files "
                            "changed), and may be out of date until they can be checked again.")
    assert "[m3] wasn't checked against notes.txt." in reply and "[m4] wasn't checked against sub/deep.txt." in reply


@pytest.mark.parametrize("tool", ["recall", "check_stale", "list_stale"])
def test_when_everything_was_checked_the_true_words_stay(e, real, monkeypatch, mode, tool):
    in_folder(monkeypatch, real)
    reply = server.recall("deploys") if tool == "recall" else getattr(server, tool)()
    assert "Couldn't check" not in reply and "wasn't checked" not in reply
    if tool == "check_stale":
        assert reply == "All memories linked to files are still up to date."
    if tool == "list_stale":
        assert reply == "No stale memories: every memory's linked files still match. Nothing to fix."


# ---------- the dashboard's API ----------

def attention():
    return ui.api_attention({"project": PROJECT}, None)


def test_the_api_says_which_files_couldnt_be_checked(e, real, case):
    got = attention()
    if case == "file":
        assert got["couldnt_check"] == {"files": 1, "links": ["notes.txt"], "reason": "permission", "memories": ["m3"],
                                        "team_failed": False}
        assert got["folder_state"] == "" and got["folder_missing"] is None and got["checked_files"] is True
    else:
        assert got["couldnt_check"] is None and got["checked_files"] is False
        assert got["folder_state"] == ("unreadable" if case == "folder" else "gone")
        assert got["folder_missing"] == {"path": str(real), "gone": case == "gone"}


def test_the_api_counts_files_and_reasons(e, real, monkeypatch):
    in_folder(monkeypatch, real)
    refuse_files(monkeypatch, {"notes.txt", "deep.txt"}, OSError(errno.EIO, "Input/output error"))
    got = attention()
    assert got["couldnt_check"] == {"files": 2, "links": ["notes.txt", "sub/deep.txt"], "reason": "other",
                                    "memories": ["m3", "m4"], "team_failed": False}


def test_the_api_keeps_the_notice_next_to_stale_items(e, real, monkeypatch):
    in_folder(monkeypatch, real)
    refuse_files(monkeypatch, {"notes.txt"})
    (real / "sub" / "deep.txt").write_text("deeper\n", encoding="utf-8")
    got = attention()
    assert [m["id"] for m in got["stale"]] == ["m4"] and got["couldnt_check"]["memories"] == ["m3"]


def test_the_api_when_everything_was_checked(e, real, monkeypatch):
    in_folder(monkeypatch, real)
    got = attention()
    assert got["couldnt_check"] is None and got["folder_state"] == "" and got["checked_files"] is True


# ---------- the page ----------

node = shutil.which("node")


def run_page(call: str, plain: bool) -> str:
    """Runs `call` in node on the page's own word tables and functions."""
    parts = [f"const PLAIN = {json.dumps(plain)}; const state = {{project: 'beta-test'}};"]
    for name in ("TERMINAL_WORDS", "PLAIN_WORDS"):
        at = PAGE.index(f"const {name} = {{")
        parts.append(PAGE[at:PAGE.index("\n};", at) + 3])
    for marker in ("const plural = ", "const RUNS_MNEMOLITH = ", "const TEAM_UNCHECKED = "):
        at = PAGE.index(marker)
        parts.append(PAGE[at:PAGE.index("\n", at)])
    for fn in ("couldntCheckText", "emptyAttention", "folderMissingText"):
        at = PAGE.index(f"function {fn}(")
        parts.append(PAGE[at:PAGE.index("\n}\n", at) + 2])
    script = "\n".join(parts) + f"\nprocess.stdout.write(String({call}));"
    return subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True, timeout=30).stdout


def checked(**more):
    return json.dumps({"stale": [], "conflicts": [], "checked_files": True, "folder_missing": None,
                       "couldnt_check": None, **more})


@pytest.mark.skipif(node is None, reason="needs node")
def test_the_page_says_nothing_to_decide_only_when_everything_was_checked():
    two = {"files": 2, "links": ["notes.txt", "sub/deep.txt"], "reason": "permission", "memories": ["m3", "m4"]}
    assert run_page(f"emptyAttention({checked()})", False) == "clear"
    assert run_page(f"emptyAttention({checked(couldnt_check=two)})", False) == "couldnt"
    for gone in (True, False):
        missing = checked(checked_files=False, folder_missing={"path": "/x/beta-test", "gone": gone})
        assert run_page(f"emptyAttention({missing})", False) == "folder"
    assert run_page(f"emptyAttention({checked(checked_files=False)})", False) == "unknown"
    # next to stale items too, not only when nothing waits
    assert "a.folder_missing ? folderMissing(a) : null, a.couldnt_check ? couldntCheck(a) : null," in PAGE
    assert 'emptyAttention(a) === "clear"' in PAGE and "} else if (a.checked_files) {" not in PAGE


@pytest.mark.skipif(node is None, reason="needs node")
@pytest.mark.parametrize("plain", [False, True], ids=["terminal", "plain"])
def test_the_page_words_for_files_that_couldnt_be_checked(plain):
    two = {"files": 2, "links": ["notes.txt", "sub/deep.txt"], "reason": "permission", "memories": ["m3", "m4"]}
    text = run_page(f"couldntCheckText({checked(couldnt_check=two)}).join('')", plain)
    assert text.startswith("Couldn’t check 2 linked files (no permission to read them). They didn’t change any "
                           "memory: those linked to them stay as they were (unless another of their files changed), "
                           "and may be out of date until they can be checked again. On a Mac, the app that runs "
                           "Mnemolith (")
    assert PRIVACY in text and "Or check the file’s permissions. Then open the dashboard again." in text
    if plain:
        assert says_no_command(text) and "notes.txt" not in text and "(such as Claude)" in text
    else:
        assert "(Claude, or your terminal)" in text and "Not checked: notes.txt, sub/deep.txt." in text
    one = {"files": 1, "links": ["notes.txt"], "reason": "other", "memories": ["m3"]}
    text = run_page(f"couldntCheckText({checked(couldnt_check=one)}).join('')", plain)
    assert text.startswith("Couldn’t check 1 linked file (it couldn’t be read). It didn’t change any memory: "
                           "those linked to it stay as they were (unless another of their files changed), and may be "
                           "out of date until it can be checked again. Check that you can open it, then open the "
                           "dashboard again.")
    assert PRIVACY not in text


@pytest.mark.skipif(node is None, reason="needs node")
@pytest.mark.parametrize("plain", [False, True], ids=["terminal", "plain"])
def test_the_page_words_for_a_folder_that_cant_be_opened(plain):
    a = checked(checked_files=False, folder_missing={"path": "/x/beta-test", "gone": False})
    text = run_page(f"folderMissingText({a}).join('')", plain)
    assert text.startswith("Couldn’t open this project’s folder (/x/beta-test). Its files weren’t checked, and no "
                           "memory was marked out of date. On a Mac, the app that runs Mnemolith")
    assert PRIVACY in text and text.endswith("Then open the dashboard again.")
    if plain:
        assert says_no_command(text)


# ---------- fix round 1: team memories, one snapshot per request, mend ----------

from mnemolith import cli, team  # noqa: E402
from test_false_deleted import add, git_init  # noqa: E402


@pytest.fixture
def shared(e, real, monkeypatch):
    """beta-test as a git repo whose team memory this person uses, with one team memory linked to notes.txt."""
    git_init(real)
    monkeypatch.setattr(team, "_embeddings", lambda texts: [[0.0]] * len(texts), raising=False)
    team.init(real)
    mem = team.add(real, "Deploys go out on Fridays, says the team.", ["notes.txt"])
    in_folder(monkeypatch, real)
    return mem


def refuse_team_file(monkeypatch, name="notes.txt"):
    """Only the team memory's read of `name` fails (team._file_print); the personal memory's read still works."""
    original = team._file_print

    def file_print(path, *a, **k):
        if Path(path).name == name:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return original(path, *a, **k)
    monkeypatch.setattr(team, "_file_print", file_print)


@pytest.mark.parametrize("tool", ["check_stale", "list_stale"])
def test_a_team_memory_that_couldnt_be_checked_is_in_the_notice(e, real, shared, monkeypatch, mode, tool):
    refuse_team_file(monkeypatch)
    reply = getattr(server, tool)()
    for words in REASSURANCE:
        assert words not in reply, (words, reply)
    # the mock fails only inside team.py, so the reason is asked again (read_problem): the file reads, so "other"
    assert reply.startswith("Couldn't check 1 linked file (it couldn't be read). It didn't change any memory")
    assert f"[{shared.id}] wasn't checked against notes.txt." in reply and "[m3]" not in reply
    if mode == "plain":
        assert says_no_command(reply)


@posix_only
def test_a_team_memory_with_a_file_that_cant_be_read(e, real, shared):
    os.chmod(real / "notes.txt", 0)
    try:
        reply = server.list_stale()
    finally:
        os.chmod(real / "notes.txt", 0o644)
    assert reply.startswith("Couldn't check 1 linked file (no permission to read it).")
    assert "[m3] wasn't checked against notes.txt." in reply
    assert f"[{shared.id}] wasn't checked against notes.txt." in reply and "still match" not in reply


def test_a_team_memory_that_couldnt_be_checked_on_the_dashboard(e, real, shared, monkeypatch):
    refuse_team_file(monkeypatch)
    got = attention()
    assert got["couldnt_check"]["memories"] == [shared.id] and got["couldnt_check"]["links"] == ["notes.txt"]
    row = next(m for m in ui.api_team({"project": PROJECT}, None)["memories"] if m["id"] == shared.id)
    assert row["unchecked"] == ["notes.txt"] and row["changed"] == [] and row["status"] == "active"


def test_a_team_memory_in_recall_says_it_couldnt_be_checked(e, real, shared, monkeypatch):
    refuse_team_file(monkeypatch)
    line = team.line(shared, real)
    assert "(couldn't check notes.txt: it may be out of date until it can be read)" in line


def test_team_memories_that_were_read_add_nothing(e, real, shared):
    assert server.check_stale() == "All memories linked to files are still up to date."
    row = next(m for m in ui.api_team({"project": PROJECT}, None)["memories"] if m["id"] == shared.id)
    assert row["unchecked"] == [] and attention()["couldnt_check"] is None


@pytest.mark.skipif(node is None, reason="needs node")
@pytest.mark.parametrize("plain", [False, True], ids=["terminal", "plain"])
def test_the_team_row_is_never_green_when_a_file_couldnt_be_checked(plain):
    def run(call):
        parts = [f"const PLAIN = {json.dumps(plain)};"]
        for fn in ("teamRowKind", "uncheckedText"):
            at = PAGE.index(f"function {fn}(")
            parts.append(PAGE[at:PAGE.index("\n}\n", at) + 2])
        script = "\n".join(parts) + f"\nprocess.stdout.write(String({call}));"
        return subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True,
                              timeout=30).stdout
    row = {"status": "active", "changed": [], "unchecked": ["notes.txt"]}
    assert run(f"teamRowKind({json.dumps(row)})") == "unchecked"
    assert run(f"teamRowKind({json.dumps({**row, 'unchecked': []})})") == "active"
    assert run(f"teamRowKind({json.dumps({**row, 'changed': ['notes.txt changed']})})") == "stale"
    text = run(f"uncheckedText({json.dumps(row)})")
    assert text.startswith("Couldn’t check " + ("a linked file" if plain else "notes.txt") + ": it couldn’t be read.")
    assert "may be out of date" in text and says_no_command(text)
    assert 'const look = kind === "unchecked" ? "stale" : kind;' in PAGE  # amber pip, never the green one


def test_one_snapshot_per_request_not_the_module_state(e, real, monkeypatch):
    """Another request clearing the module's copies between the check and the reply changes nothing."""
    in_folder(monkeypatch, real)
    refuse_files(monkeypatch, {"notes.txt"})
    add = server.add_team_unread

    def meanwhile(snap):
        server.couldnt_read.clear()  # what a recall from the AI tool does in the same process
        server.couldnt_read_why.clear()
        server.folder_unchecked.clear()
        return add(snap)
    monkeypatch.setattr(server, "add_team_unread", meanwhile)
    assert attention()["couldnt_check"]["memories"] == ["m3"]
    assert server.check_stale().startswith("Couldn't check 1 linked file")
    assert server.list_stale().startswith("Couldn't check 1 linked file")
    snap = {}
    server.check_staleness(report=snap)
    assert snap["read"] == {"m3": ["notes.txt"]} and snap["why"] == {"notes.txt": "permission"}


def mend(capsys):
    import argparse
    assert cli.cmd_mend(argparse.Namespace()) == 0
    return capsys.readouterr().out


def test_mend_says_what_it_couldnt_check_and_no_all_clear(e, real, monkeypatch, capsys):
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    in_folder(monkeypatch, real)
    refuse_files(monkeypatch, {"notes.txt"})
    out = mend(capsys)
    assert "Couldn't check 1 linked file (no permission to read it)." in out
    assert "[m3] wasn't checked against notes.txt." in out
    assert out.rstrip().endswith(mender.NOTHING_WAITING) and "Nothing to fix" not in out


def test_mend_when_everything_was_checked(e, real, monkeypatch, capsys):
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    in_folder(monkeypatch, real)
    out = mend(capsys)
    assert "Couldn't check" not in out and out.rstrip().endswith(f"No stale memories in {PROJECT}. Nothing to fix.")


def test_a_folder_that_turns_unreadable_mid_request_is_not_an_all_clear(e, real, tmp_path, monkeypatch):
    """The dashboard asks for the folder first, then check_staleness asks again: when the second look fails, the
    check's own finding is what the page gets, never "checked_files" with nothing said."""
    from_elsewhere(monkeypatch, tmp_path)
    state, looks = server.folder_state, []

    def folder_state(f):
        if Path(f) != real:
            return state(f)
        looks.append(f)
        return "" if len(looks) <= 2 else "unreadable"  # repo_for and the dashboard's own look find it fine
    monkeypatch.setattr(server, "folder_state", folder_state)
    got = attention()
    assert len(looks) == 3  # the third look is check_staleness's
    assert got["checked_files"] is False and got["couldnt_check"] is None and got["folder_state"] == "unreadable"
    assert got["folder_missing"] == {"path": str(real), "gone": False}


# ---------- fix round 2: team-only projects, a team check that fails, a memory with both kinds of link ----------

@pytest.fixture
def team_only(e, tmp_path, monkeypatch):
    """A project with no personal memories at all: only one team memory, linked to notes.txt."""
    root = tmp_path / "user" / "Documents" / "team-only"
    root.mkdir(parents=True)
    (root / "notes.txt").write_text("Deploys go out on Fridays.\n", encoding="utf-8")
    git_init(root)
    e.values[server.REPO_KEY + "team-only"] = str(root)
    monkeypatch.setattr(team, "_embeddings", lambda texts: [[0.0]] * len(texts), raising=False)
    team.init(root)
    mem = team.add(root, "Deploys go out on Fridays, says the team.", ["notes.txt"])
    in_folder(monkeypatch, root)
    assert server.project_name() == "team-only" and not e.mems
    return root, mem


@pytest.mark.parametrize("tool", ["check_stale", "list_stale"])
def test_a_team_only_project_with_an_unreadable_link_is_never_all_clear(team_only, monkeypatch, mode, tool):
    _root, mem = team_only
    refuse_team_file(monkeypatch)
    reply = getattr(server, tool)()
    for words in REASSURANCE:
        assert words not in reply, (words, reply)
    assert reply.startswith("Couldn't check 1 linked file")
    assert f"[{mem.id}] wasn't checked against notes.txt." in reply
    if mode == "plain":
        assert says_no_command(reply)


def test_a_team_only_project_on_the_dashboard(team_only, monkeypatch):
    _root, mem = team_only
    refuse_team_file(monkeypatch)
    got = ui.api_attention({"project": "team-only"}, None)
    assert got["checked_files"] is True
    assert got["couldnt_check"]["memories"] == [mem.id] and got["couldnt_check"]["links"] == ["notes.txt"]


def test_a_team_only_project_with_everything_read_stays_all_clear(team_only):
    assert server.check_stale() == "All memories linked to files are still up to date."
    assert ui.api_attention({"project": "team-only"}, None)["couldnt_check"] is None


@pytest.mark.parametrize("tool", ["check_stale", "list_stale", "dashboard"])
def test_a_team_check_that_fails_is_said_never_all_clear(team_only, monkeypatch, mode, tool):
    original = team.changed

    def changed(mem, root, *a, **k):  # only the check that collects unreadable links (add_team_unread) fails
        if "unread" in k:
            raise OSError(errno.EIO, "Input/output error")
        return original(mem, root, *a, **k)
    monkeypatch.setattr(team, "changed", changed)
    if tool == "dashboard":
        got = ui.api_attention({"project": "team-only"}, None)["couldnt_check"]
        assert got == {"files": 0, "links": [], "reason": "other", "memories": [], "team_failed": True}
        return
    reply = getattr(server, tool)()
    for words in REASSURANCE:
        assert words not in reply, (words, reply)
    assert ("Couldn't check the " + ("memories your team shares" if mode == "plain" else
                                     "team memories (.mnemolith/ in the repo)")) in reply
    assert "may be out of date" in reply
    if mode == "plain":
        assert says_no_command(reply)


@pytest.mark.skipif(node is None, reason="needs node")
@pytest.mark.parametrize("plain", [False, True], ids=["terminal", "plain"])
def test_the_page_says_when_the_team_memories_couldnt_be_checked(plain):
    failed = {"files": 0, "links": [], "reason": "other", "memories": [], "team_failed": True}
    assert run_page(f"emptyAttention({checked(couldnt_check=failed)})", plain) == "couldnt"
    text = run_page(f"couldntCheckText({checked(couldnt_check=failed)}).join('')", plain)
    assert text.startswith("Couldn’t check the team memories. They stay as they were, and may be out of date.")
    assert says_no_command(text)
    both = {"files": 1, "links": ["notes.txt"], "reason": "other", "memories": ["m3"], "team_failed": True}
    text = run_page(f"couldntCheckText({checked(couldnt_check=both)}).join('')", plain)
    assert text.startswith("Couldn’t check 1 linked file") and "Couldn’t check the team memories (" in text


def test_a_memory_with_a_changed_file_and_an_unreadable_one(e, real, monkeypatch, mode):
    """It goes stale (the changed file), and the notice says only that the unreadable file changed nothing."""
    in_folder(monkeypatch, real)
    (real / "a.txt").write_text("a\n", encoding="utf-8")
    mid = add(e, "A and notes agree.", server.link_files(["a.txt", "notes.txt"], real))
    (real / "a.txt").write_text("a, changed\n", encoding="utf-8")
    refuse_files(monkeypatch, {"notes.txt"})
    reply = server.check_stale()
    assert e.mems[mid]["status"] == "stale"
    assert "Couldn't check 1 linked file (no permission to read it). It didn't change any memory: those linked " \
           "to it stay as they were (unless another of their files changed)" in reply
    assert "still in use" not in reply and "weren't changed" not in reply
    assert f"[{mid}] wasn't checked against notes.txt." in reply
    got = ui.api_attention({"project": PROJECT}, None)  # the dashboard, on a fresh check
    assert mid in [m["id"] for m in got["stale"]]


# ---------- fix round 3: a team-only project's folder, the real page path, recall, the logged failure ----------

def team_only_from_elsewhere(monkeypatch, tmp_path, root, problem):
    """The team-only project's recorded folder gone (moved away) or unreadable, from a session elsewhere."""
    monkeypatch.chdir(tmp_path / "user")
    monkeypatch.delenv("MNEMOLITH_REPO", raising=False)
    monkeypatch.setenv("MNEMOLITH_PROJECT", "team-only")
    if problem == "gone":
        root.rename(root.parent / "team-only-moved")
    else:
        state = server.folder_state
        monkeypatch.setattr(server, "folder_state", lambda f: "unreadable" if Path(f) == root else state(f))


@pytest.mark.parametrize("problem", ["gone", "unreadable"])
@pytest.mark.parametrize("tool", ["check_stale", "list_stale", "mend"])
def test_a_team_only_projects_folder_that_cant_be_looked_at_is_never_all_clear(team_only, tmp_path, monkeypatch,
                                                                               capsys, mode, tool, problem):
    root, _mem = team_only
    team_only_from_elsewhere(monkeypatch, tmp_path, root, problem)
    if tool == "mend":
        monkeypatch.setattr(config, "mender_enabled", lambda: True)
        reply = mend(capsys)
    else:
        reply = getattr(server, tool)()
    for words in REASSURANCE:
        assert words not in reply, (words, reply)
    where = "find" if problem == "gone" else "open"
    if mode == "plain":
        assert f"Mnemolith couldn't {where} the folder for team-only (" in reply
        assert "so it couldn't check the files in it, such as the ones the team's memories depend on." in reply
        assert says_no_command(reply)
    else:
        assert f"Couldn't {where} team-only's folder ({root}): its files weren't checked (the team memories' " \
               "linked files too), and nothing was marked out of date." in reply
    assert "0 memor" not in reply


@pytest.mark.parametrize("gone", [True, False])
def test_the_folder_notice_with_no_personal_links_reads_right(gone, monkeypatch):
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    from mnemolith import hints
    text = hints.project_folder_unchecked("p", "/x/p", "the folder p", gone, 0)
    assert "0 " not in text and "nothing was marked out of date" in text
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    text = hints.project_folder_unchecked("p", "/x/p", "the folder p", gone, 0)
    assert "0 " not in text and "Nothing was marked out of date." in text and says_no_command(text)


def render_attention(attention: dict, counts: dict) -> str:
    """Runs the page's own renderAttention in node, with h and put reduced to text, and returns what it shows."""
    parts = [f"const PLAIN = false; const state = {{project: 'team-only', attention: {json.dumps(attention)}, "
             f"projects: [{{name: 'team-only', counts: {json.dumps(counts)}}}]}};",
             "const document = {getElementById: () => ({})}; let shown = '';",
             "function h(tag, attrs, ...kids) { const text = kids.flat(Infinity).filter((k) => k != null && k !== false)"
             ".map((k) => typeof k === 'object' ? k.text : String(k)).join(''); "
             "return {text: attrs && String(attrs.class || '').startsWith('pip') ? `[${attrs.class}]` : text}; }",
             "function put(el, ...kids) { shown = h('div', {}, ...kids).text; }"]
    for name in ("TERMINAL_WORDS", "PLAIN_WORDS"):
        at = PAGE.index(f"const {name} = {{")
        parts.append(PAGE[at:PAGE.index("\n};", at) + 3])
    for marker in ("const plural = ", "const pip = ", "const totalOf = ", "const RUNS_MNEMOLITH = ",
                   "const TEAM_UNCHECKED = "):
        at = PAGE.index(marker)
        parts.append(PAGE[at:PAGE.index("\n", at)])
    for fn in ("couldntCheckText", "couldntCheck", "emptyAttention", "folderMissingText", "folderMissing",
               "renderAttention"):
        at = PAGE.index(f"function {fn}(")
        parts.append(PAGE[at:PAGE.index("\n}\n", at) + 2])
    script = "\n".join(parts) + "\nrenderAttention(); process.stdout.write(shown);"
    return subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True, timeout=30).stdout


@pytest.mark.skipif(node is None, reason="needs node")
def test_the_real_page_shows_the_warnings_for_a_project_with_only_team_memories():
    zero = {"active": 0, "stale": 0, "retired": 0, "superseded": 0}
    unread = {"files": 1, "links": ["notes.txt"], "reason": "permission", "memories": ["team:x"], "team_failed": False}
    shown = render_attention(json.loads(checked(couldnt_check=unread)), zero)
    assert "Couldn’t check 1 linked file" in shown and "Nothing to decide" not in shown and "[pip stale]" in shown
    missing = json.loads(checked(checked_files=False, folder_missing={"path": "/x/team-only", "gone": True}))
    shown = render_attention(missing, zero)
    assert "Couldn’t find this project’s folder (/x/team-only)." in shown and "Nothing to decide" not in shown
    failed = {"files": 0, "links": [], "reason": "other", "memories": [], "team_failed": True}
    shown = render_attention(json.loads(checked(couldnt_check=failed)), zero)
    assert shown.startswith("Needs a decision[pip stale]Couldn’t check the team memories.")
    # with nothing to warn about, an empty project still says "Nothing to decide yet", and a checked one the all-clear
    assert "Nothing to decide yet." in render_attention(json.loads(checked()), zero)
    assert "Nothing to decide. Every linked file" in render_attention(json.loads(checked()), {**zero, "active": 2})


def test_recall_counts_an_unreadable_team_memory_that_isnt_in_the_results(team_only, monkeypatch, mode):
    _root, mem = team_only
    refuse_team_file(monkeypatch)
    monkeypatch.setattr(server, "_team_hits", lambda *a, **k: [])  # the team memory is not among the results
    reply = server.recall("something else entirely")
    assert "Couldn't check 1 linked file (it couldn't be read). It didn't change any memory" in reply
    assert f"[{mem.id}] wasn't checked against notes.txt." in reply
    assert mem.one_line not in reply  # not shown as a result: only the notice names it
    if mode == "plain":
        assert says_no_command(reply)


def test_a_team_check_that_fails_is_logged_for_a_developer(team_only, monkeypatch, capsys):
    original = team.changed

    def changed(mem, root, *a, **k):
        if "unread" in k:
            raise TypeError("a bug in the team check")
        return original(mem, root, *a, **k)
    monkeypatch.setattr(team, "changed", changed)
    reply = server.check_stale()
    out, err = capsys.readouterr()
    assert "a bug in the team check" not in reply and "a bug in the team check" not in out  # never to the user
    assert "Mnemolith couldn't check the team memories' linked files: TypeError: a bug in the team check" in err
    assert "Traceback" in err
