"""No false all-clear while a team memory's linked file changed.

Team memories (shared through the repo) are never marked outdated in the engine: whether their files changed is
worked out each time someone looks (team.changed). check_stale only heard about the team memories whose files
couldn't be read, so with one whose linked file had changed it still answered "All memories linked to files are
still up to date.", while recall, explain_memory and `mnemolith team` called the same memory possibly outdated.

Now check_stale lists each current team memory whose linked files changed, under a header of its own after the
personal ones, with what changed and what to do, and gives no all-clear. What changed comes from the same
team.changed call that finds unreadable links (one call per team memory, counted for the dashboard), and wording
it, in plain words too, opens or reads no linked file again (counted for a part of a code file). It writes nothing
under .mnemolith/team/ or to mnemolith.md. It names at most 20 of them, then counts the rest. The dashboard's
"Needs a decision" had the same hole ("Nothing to decide. Every linked file still matches…" above a changed team
memory's row): it now lists them too.

No engine, no Java, no network: the in-memory engine and tmp folders of tests/test_false_deleted.py.
"""
import argparse
import errno
import hashlib
import json
import shutil
import subprocess
import sys

import pytest

from mnemolith import cli, config, hints, server, team, ui
from test_couldnt_check import REASSURANCE, refuse_files, refuse_team_file
from test_desktop_prep import says_no_command
from test_false_deleted import PAGE, PROJECT, e, git_init, hashes_of, in_folder, real, snapshot  # noqa: F401

ALL_CLEAR = "All memories linked to files are still up to date."
TEXT = "Deploys go out on Fridays, says the team."
HEADER = {"terminal": "Team memories (shared with everyone on this repo) whose linked files changed since they were "
                      "confirmed, so they're possibly outdated:",
          "plain": "Memories your team shares on this project whose linked files changed since they were confirmed, "
                   "so they're possibly outdated:"}
TODO = {("terminal", False): "If one is still true, call confirm_memory with its team: id. If it's wrong, tell the "
                             "user: they can reword or retire it in the dashboard's Team memory section "
                             "(`mnemolith ui`). Either way it's a change to the memory's file in the repo, "
                             + hints.IN_GIT + ".",
        ("plain", False): "If one is still true, call confirm_memory with its team: id. If it's wrong, tell the user: "
                          "they can reword or retire it in the dashboard's Team memory section (they can ask you to "
                          "open it). Either way it's a change to the memory's file in the repo, " + hints.IN_GIT + ".",
        ("terminal", True): "Mender drafts fixes for these: call list_stale to see what changed in their files, then "
                            "propose_fix with the team: id of any without a draft. An approved fix becomes a change "
                            "to the memory's file that the user commits.",
        ("plain", True): "Mender drafts fixes for these: call list_stale to see what changed in their files, then "
                         "propose_fix with the team: id of any without a draft. An approved fix becomes a change to "
                         "the memory's file, " + hints.IN_GIT + "."}
# Mender on with personal memories listed too: the team ones go "too", and the reply's own Mender sentence ends it
TOO = {"terminal": "Mender drafts fixes for these too: list_stale shows what changed in their files, and propose_fix "
                   "takes their team: id. An approved fix becomes a change to the memory's file that the user commits.",
       "plain": "Mender drafts fixes for these too: list_stale shows what changed in their files, and propose_fix "
                "takes their team: id. An approved fix becomes a change to the memory's file, " + hints.IN_GIT + "."}
MENDER_END = "Mender drafts fixes for these: call list_stale, then propose_fix for any without a draft."


@pytest.fixture(params=["terminal", "plain"])
def mode(request, monkeypatch):
    if request.param == "plain":
        monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    return request.param


@pytest.fixture
def shared(e, real, monkeypatch, request):
    """beta-test (four personal memories, see test_false_deleted.real) as a git repo whose team memory this person
    uses, with one team memory linked to deploy.txt, a file no personal memory is linked to. With the parameter
    "crlf", Windows simulated: notes.txt and sub/deep.txt have CRLF, and their memories were saved with the raw
    bytes' hash before the folder became a git repo, which then has core.autocrlf true."""
    crlf = getattr(request, "param", None) == "crlf"
    if crlf:
        monkeypatch.setattr(server, "AS_GIT_STORES", False)
        (real / "notes.txt").write_bytes(b"Deploys go out on Fridays.\r\n")
        (real / "sub" / "deep.txt").write_bytes(b"deep\r\n")
        for mid, link in (("m3", "notes.txt"), ("m4", "sub/deep.txt")):
            e.mems[mid]["files"] = server.link_files([link], real)
    (real / "deploy.txt").write_text("Fridays\n", encoding="utf-8")
    git_init(real)
    if crlf:
        subprocess.run(["git", "-C", str(real), "config", "core.autocrlf", "true"], check=True)
        monkeypatch.setattr(server, "AS_GIT_STORES", True)
    monkeypatch.setattr(team, "_embeddings", lambda texts: [[0.0]] * len(texts), raising=False)
    team.init(real)
    mem = team.add(real, TEXT, ["deploy.txt"])
    in_folder(monkeypatch, real)
    return mem


def change(real, name="deploy.txt"):
    (real / name).write_text("Thursdays now\n", encoding="utf-8")


def team_files(real):
    """Every file of the team memory, with a hash of its bytes: the team folder and mnemolith.md."""
    found = {p.relative_to(real).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(team.folder(real).rglob("*")) if p.is_file()}
    index = real / "mnemolith.md"
    found["mnemolith.md"] = hashlib.sha256(index.read_bytes()).hexdigest() if index.exists() else None
    return found


def line_for(mem, what="deploy.txt changed"):
    return f"[{mem.id}] \"{mem.one_line}\" is possibly outdated: {what} since it was confirmed."


def says_no_all_clear(reply):
    for words in REASSURANCE:
        assert words not in reply, (words, reply)


def says_team_changed(reply, mem, mode, mender=False):
    says_no_all_clear(reply)
    assert HEADER[mode] in reply and line_for(mem) in reply, reply
    assert mem.id.startswith("team:") and mem.one_line == TEXT
    assert TODO[(mode, mender)] in reply, reply
    assert "retired" not in reply and "marked outdated" not in reply.split(HEADER[mode], 1)[1]
    if mode == "plain":
        assert says_no_command(reply), reply
    assert reply.index(HEADER[mode]) < reply.index(line_for(mem)) < reply.index(TODO[(mode, mender)])


def no_personal_memory_moved(e, real, before):
    """After a check with no personal memory's file changed (`before`: test_false_deleted.snapshot): on Mac and
    Linux nothing changed at all. On Windows a check may re-save an unchanged CRLF file's raw-bytes hash as the
    blob git stores (LF), so there each hash is the saved one or exactly the file's hash now; status and history
    never move, and nothing says a memory went outdated. Returns the snapshot after."""
    after = snapshot(e)
    if not (sys.platform == "win32" or server.AS_GIT_STORES):
        assert after == before  # no personal memory touched
        return after
    assert {m: (v[0], v[2]) for m, v in after.items()} == {m: (v[0], v[2]) for m, v in before.items()}
    assert "stale" not in str([m["history"] for m in e.mems.values()])
    for mid, (_, saved, _) in before.items():
        was, got = hashes_of(saved), hashes_of(after[mid][1])
        now = server.content_hashes(list(was), real)
        assert all(got[k] in (was[k], now[k]) for k in was), (mid, was, got, now)
    return after


# (a) a changed file: named, no all-clear
def test_a_team_memory_whose_file_changed_is_named_and_there_is_no_all_clear(e, real, shared, mode):
    change(real)
    before = snapshot(e)
    reply = server.check_stale()
    print(reply)
    says_team_changed(reply, shared, mode)
    assert reply.startswith(HEADER[mode])  # no personal memory went outdated: the team ones come first
    no_personal_memory_moved(e, real, before)


# the same on Windows, simulated on any machine: the two CRLF links are only re-hashed as git stores them
@pytest.mark.parametrize("shared", ["crlf"], indirect=True)
def test_on_windows_a_changed_team_memory_is_named_and_crlf_links_are_only_rehashed(e, real, shared, monkeypatch,
                                                                                   mode):
    change(real)
    before = snapshot(e)
    relinked = []

    def run(*args):  # the in-memory engine keeps no history for MEM.FILES: its reason is kept here
        if args[0] == "MEM.FILES":
            relinked.append((args[1], args[-1]))
        return e(*args)
    monkeypatch.setattr(server, "run", run)
    reply = server.check_stale()
    print(reply)
    says_team_changed(reply, shared, mode)
    assert reply.startswith(HEADER[mode])
    after = no_personal_memory_moved(e, real, before)
    assert [v[0] for v in after.values()] == ["active"] * 4
    for mid, link, lf in (("m3", "notes.txt", b"Deploys go out on Fridays.\n"), ("m4", "sub/deep.txt", b"deep\n")):
        blob = subprocess.run(["git", "hash-object", "--stdin"], input=lf, capture_output=True,
                              check=True).stdout.decode().strip()
        assert hashes_of(before[mid][1])[link] != blob == hashes_of(after[mid][1])[link], (mid, before, after)
    assert sorted(relinked) == [("m3", "notes.txt is now hashed as git stores it; unchanged"),
                                ("m4", "sub/deep.txt is now hashed as git stores it; unchanged")]


# (b) the file unchanged: the all-clear exactly as before
def test_an_unchanged_team_memory_keeps_the_all_clear(e, real, shared, mode):
    assert server.check_stale() == ALL_CLEAR


# (c) team memory not joined: as before, even with the file changed
def test_team_memory_not_used_here_keeps_the_all_clear(e, real, shared, mode):
    team.leave(real)
    change(real)
    assert server.check_stale() == ALL_CLEAR


# (d) an unreadable team link: the couldn't-check notice, unchanged, and no all-clear
def test_an_unreadable_team_link_is_the_couldnt_check_notice_unchanged(e, real, shared, monkeypatch, mode):
    refuse_team_file(monkeypatch, "deploy.txt")
    reply = server.check_stale()
    says_no_all_clear(reply)
    assert reply.startswith("Couldn't check 1 linked file (it couldn't be read). It didn't change any memory")
    assert f"[{shared.id}] wasn't checked against deploy.txt." in reply
    assert HEADER[mode] not in reply and "possibly outdated" not in reply
    snap = {}
    server.check_staleness(report=snap)
    server.add_team_unread(snap)
    assert snap["team"] == {shared.id: ["deploy.txt"]} and not snap.get("team_changed")


def test_a_changed_team_memory_is_never_reported_as_unreadable(e, real, shared):
    change(real)
    snap = {}
    server.check_staleness(report=snap)
    server.add_team_unread(snap)
    assert snap["team_changed"] == {shared.id: {"text": TEXT, "changed": ["deploy.txt changed"],
                                                "links": ["deploy.txt"]}}
    assert snap["team"] == {} and server.couldnt_check(snap) is None and server.couldnt_check_note(snap=snap) == []


# (e) a personal memory marked outdated earlier and waiting, plus a changed team memory
def test_a_waiting_personal_memory_and_a_changed_team_memory_are_both_listed(e, real, shared, mode):
    reason = f"{server.what_happened('notes.txt', 'x', 'y', real)} {server.FILE_CHANGE}"
    e.mems["m3"]["status"] = "stale"
    e.mems["m3"]["history"].append(["2", "active -> stale", reason])
    change(real)
    reply = server.check_stale()
    print(reply)
    says_team_changed(reply, shared, mode)
    waiting = "No memory went outdated in this check, but these were marked outdated earlier"
    assert reply.startswith(waiting) and "[m3] \"Deploys go out on Fridays.\" was marked outdated earlier" in reply
    assert reply.index("[m3]") < reply.index(HEADER[mode])


# (f) a personal memory that goes outdated in this call, plus a changed team memory
def test_a_personal_memory_going_outdated_now_and_a_changed_team_memory(e, real, shared, mode):
    change(real)
    change(real, "notes.txt")
    reply = server.check_stale()
    says_team_changed(reply, shared, mode)
    assert reply.startswith("[m3] \"Deploys go out on Fridays.\" is now marked outdated: notes.txt changed")
    assert e.mems["m3"]["status"] == "stale"
    assert reply.index("[m3]") < reply.index(HEADER[mode])


# (g) Mender on: what to do names list_stale and propose_fix, which take team: ids
def test_with_mender_on_the_team_memories_point_at_list_stale_and_propose_fix(e, real, shared, monkeypatch, mode):
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    change(real)
    reply = server.check_stale()
    print(reply)
    says_team_changed(reply, shared, mode, mender=True)
    # only team memories listed: one Mender sentence, said once, and no "too" (nothing else is listed)
    assert "confirm_memory" not in reply and reply.endswith(TODO[(mode, True)])
    assert reply.count("Mender drafts fixes") == 1 and " too" not in reply and MENDER_END not in reply
    assert f"[{shared.id}] \"{TEXT}\"" in server.list_stale()  # what the reply points at does list it


def test_with_mender_on_and_a_personal_memory_too_both_sentences_read_right(e, real, shared, monkeypatch, mode):
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    change(real)
    change(real, "notes.txt")
    reply = server.check_stale()
    print(reply)
    assert reply.startswith("[m3] \"Deploys go out on Fridays.\" is now marked outdated: notes.txt changed")
    assert TOO[mode] in reply and reply.endswith(MENDER_END) and reply.count("Mender drafts fixes") == 2
    assert reply.index("[m3]") < reply.index(HEADER[mode]) < reply.index(TOO[mode]) < reply.index(MENDER_END)
    says_no_all_clear(reply)


def test_confirm_memory_with_the_team_id_brings_the_all_clear_back(e, real, shared, mode):
    change(real)
    assert HEADER[mode] in server.check_stale()
    assert server.confirm_memory(shared.id).startswith(f"Confirmed {shared.id}:")
    assert server.check_stale() == ALL_CLEAR


# (h) the team lookup raising: the team_failed path unchanged, no all-clear
def test_a_team_check_that_fails_is_said_and_never_all_clear(e, real, shared, monkeypatch, mode):
    change(real)
    original = team.changed

    def changed(mem, root, *a, **k):  # only the check in add_team_unread (it collects unreadable links) fails
        if "unread" in k:
            raise OSError(errno.EIO, "Input/output error")
        return original(mem, root, *a, **k)
    monkeypatch.setattr(team, "changed", changed)
    reply = server.check_stale()
    says_no_all_clear(reply)
    assert reply == hints.team_files_unchecked()
    assert HEADER[mode] not in reply


# (i) a team memory that isn't current (retired) isn't listed
def test_a_retired_team_memory_with_a_changed_file_is_not_listed(e, real, shared, mode):
    team.retire(real, shared.name)
    change(real)
    assert server.check_stale() == ALL_CLEAR


def test_two_changed_team_memories_each_get_a_line(e, real, shared, mode):
    (real / "ports.txt").write_text("8080\n", encoding="utf-8")
    other = team.add(real, "The app listens on port 8080.", ["ports.txt"])
    change(real)
    (real / "ports.txt").unlink()
    reply = server.check_stale()
    assert line_for(shared) in reply and line_for(other, "ports.txt was deleted") in reply
    assert reply.count(HEADER[mode]) == 1 and reply.count(TODO[(mode, False)]) == 1


# (j) nothing under .mnemolith/team/ and no mnemolith.md is created, changed or deleted
def test_check_stale_writes_no_team_memory_file(e, real, shared, monkeypatch, mode):
    change(real)
    before = team_files(real)
    assert before["mnemolith.md"] is not None and any(k.endswith(f"{shared.name}.md") for k in before)
    server.check_stale()
    monkeypatch.setattr(server, "MENDER_ON", True)
    server.check_stale()
    assert team_files(real) == before


def test_the_folder_problem_path_is_unchanged(e, real, shared, monkeypatch):
    change(real)
    monkeypatch.setattr(server, "folder_state", lambda f: "unreadable")
    reply = server.check_stale()
    says_no_all_clear(reply)
    assert "possibly outdated" not in reply and "team memories" not in reply.lower()


# `mnemolith mend` had the same hole: "No stale memories ... Nothing to fix." with a changed team memory
def mend(capsys):
    assert cli.cmd_mend(argparse.Namespace()) == 0
    return capsys.readouterr().out


def test_mend_names_a_changed_team_memory_and_no_all_clear(e, real, shared, monkeypatch, capsys):
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    change(real)
    before = team_files(real)
    out = mend(capsys)
    print(out)
    assert "Nothing to fix" not in out
    assert f"{shared.id}  \"{TEXT}\"\n       -> possibly outdated: deploy.txt changed" in out
    assert "`mnemolith team confirm <name>`" in out and "`mnemolith team edit <name> \"...\"`" in out
    assert team_files(real) == before


def test_mend_with_team_memories_unchanged_is_as_before(e, real, shared, monkeypatch, capsys):
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    out = mend(capsys)
    assert out.rstrip().endswith(f"No stale memories in {PROJECT}. Nothing to fix.") and "possibly" not in out


def test_mend_lists_a_stale_personal_memory_and_a_changed_team_memory(e, real, shared, monkeypatch, capsys):
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    change(real)
    change(real, "notes.txt")
    out = mend(capsys)
    print(out)
    assert "Nothing to fix" not in out
    personal = "   m3  \"Deploys go out on Fridays.\""
    team_line = f"{shared.id}  \"{TEXT}\"\n       -> possibly outdated: deploy.txt changed"
    assert personal in out and team_line in out
    assert out.index(personal) < out.index("drafted. Approve them in `mnemolith ui`") < out.index(team_line)
    assert e.mems["m3"]["status"] == "stale"


# ---------- more than one thing in one reply ----------

def test_an_unreadable_personal_link_and_a_changed_team_memory_are_both_said(e, real, shared, monkeypatch, mode):
    refuse_files(monkeypatch, {"notes.txt"})
    change(real)
    reply = server.check_stale()
    print(reply)
    says_team_changed(reply, shared, mode)
    assert "Couldn't check 1 linked file (no permission to read it)." in reply
    if mode == "terminal":
        assert "[m3] wasn't checked against notes.txt." in reply
    assert reply.index(HEADER[mode]) < reply.index("Couldn't check 1 linked file")
    assert e.mems["m3"]["status"] == "active"  # not read, so not marked


def test_a_team_memory_changed_in_one_link_and_unreadable_in_another(e, real, shared, monkeypatch, mode):
    (real / "a.txt").write_text("a\n", encoding="utf-8")
    (real / "b.txt").write_text("b\n", encoding="utf-8")
    both = team.add(real, "The a and b files hold the release steps.", ["a.txt", "b.txt"])
    change(real, "a.txt")
    refuse_team_file(monkeypatch, "b.txt")
    reply = server.check_stale()
    print(reply)
    says_no_all_clear(reply)
    assert HEADER[mode] in reply and line_for(both, "a.txt changed") in reply  # listed as changed
    assert "Couldn't check 1 linked file" in reply and f"[{both.id}] wasn't checked against b.txt." in reply
    assert line_for(shared) not in reply  # deploy.txt didn't change


# ---------- the team block reads no linked file again ----------

CODE = "def product():\n    return 1\n\n\ndef other():\n    return 2\n"


def count_reads(monkeypatch, name):
    """Counts every open or read of a file called `name` from here on: [paths]."""
    import builtins
    import io
    import pathlib
    seen = []

    def wrap(fn, path_of):
        def counted(*a, **k):
            if str(path_of(a)).replace("\\", "/").rsplit("/", 1)[-1] == name:
                seen.append(str(path_of(a)))
            return fn(*a, **k)
        return counted
    monkeypatch.setattr(builtins, "open", wrap(builtins.open, lambda a: a[0]))
    monkeypatch.setattr(io, "open", wrap(io.open, lambda a: a[0]))
    for method in ("open", "read_bytes", "read_text"):
        monkeypatch.setattr(pathlib.Path, method, wrap(getattr(pathlib.Path, method), lambda a: a[0]))
    return seen


def test_the_team_block_reads_no_linked_file_again_in_plain_words(e, real, shared, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    (real / "a.py").write_text(CODE, encoding="utf-8")
    code = team.add(real, "The product function returns one.", ["a.py#product"])
    (real / "a.py").write_text(CODE.replace("return 1", "return 3"), encoding="utf-8")
    snap = {}
    server.check_staleness(report=snap)
    server.add_team_unread(snap)  # the one look at the team's linked files
    assert snap["team_changed"][code.id]["changed"] == ["`product` in a.py changed"]
    seen = count_reads(monkeypatch, "a.py")
    lines = server._team_changed_lines(snap)
    print("\n".join(lines))
    assert seen == []  # nothing opened or read again to word it
    assert line_for(code, "part “product” in a.py changed") in lines


# how each kind of link reads in plain words in the team block, with nothing read to say it
@pytest.mark.parametrize("stored, plain", [
    ("deploy.txt changed", "deploy.txt changed"),
    ("`Setup` in README.md changed", "section “Setup” in README.md changed"),
    ("`Pricing` in plan.docx changed", "section “Pricing” in plan.docx changed"),
    ("`Q3` in budget.xlsx changed", "sheet “Q3” in budget.xlsx changed"),
    ("page 3 in report.pdf changed", "page 3 in report.pdf changed"),
    ("`product` in a.py changed", "part “product” in a.py changed"),
    ("`product` is no longer in a.py", "part “product” is no longer in a.py"),
    ("deploy.txt moved to ops/deploy.txt", "deploy.txt moved to ops/deploy.txt"),
    ("deploy.txt was deleted", "deploy.txt was deleted"),
])
def test_each_kind_of_link_in_plain_words(monkeypatch, stored, plain):
    monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    snap = {"root": None, "team_changed": {"team:x": {"text": "X.", "changed": [stored]}}}
    assert server._team_changed_lines(snap)[1] == f"[team:x] \"X.\" is possibly outdated: {plain} since it was confirmed."


# ---------- check_stale names at most TEAM_CHANGED_LIMIT team memories ----------

def many(real, n):
    """n more team memories, each linked to a file of its own, all changed: [their ids] in id order."""
    mems = []
    for i in range(n):
        (real / f"f{i:02}.txt").write_text(f"{i}\n", encoding="utf-8")
        mems.append(team.add(real, f"Fact {i:02} lives in its own file.", [f"f{i:02}.txt"]))
    for i in range(n):
        change(real, f"f{i:02}.txt")
    return sorted(m.id for m in mems)


MORE = {"terminal": "the user sees them all in the dashboard's Team memory section (`mnemolith ui`))",
        "plain": "the user sees them all in the dashboard's Team memory section (they can ask you to open it))"}


@pytest.mark.parametrize("n, more", [(20, 0), (21, 1), (25, 5)])
def test_check_stale_caps_the_team_list(e, real, shared, mode, n, more):
    assert server.TEAM_CHANGED_LIMIT == 20
    ids = many(real, n)
    reply = server.check_stale()
    print(reply)
    says_no_all_clear(reply)
    lines = reply.splitlines()
    named = [line for line in lines if line.startswith("[team:")]
    assert [line.split("]", 1)[0][1:] for line in named] == ids[:20]  # by team id, the first 20
    assert reply.count(HEADER[mode]) == 1 and TODO[(mode, False)] in reply
    if more:
        assert f"(and {more} more: {MORE[mode]}" in lines and lines.index(f"(and {more} more: {MORE[mode]}") == 21
    else:
        assert "more:" not in reply and len(named) == 20
    if mode == "plain":
        assert says_no_command(reply)


def test_with_mender_on_the_count_line_comes_before_the_mender_sentence(e, real, shared, monkeypatch, mode):
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    many(real, 21)
    reply = server.check_stale()
    print("\n".join(reply.splitlines()[-3:]))
    assert reply.splitlines()[-2:] == [f"(and 1 more: {MORE[mode]}", SOME[(mode, True)]]


# list_stale names at most 10 team memories: with more changed, the Mender sentence says so
SOME = {(mode, alone): ("Mender drafts fixes for these: list_stale shows what changed in up to 10 of them; for the "
                        "others read their linked files yourself, then propose_fix with the team: id of any without "
                        "a draft. " if alone else
                        "Mender drafts fixes for these too: list_stale shows what changed in up to 10 of them; for "
                        "the others read their linked files yourself, and propose_fix takes their team: id. ")
        + ("An approved fix becomes a change to the memory's file that the user commits." if mode == "terminal" else
           "An approved fix becomes a change to the memory's file, " + hints.IN_GIT + ".")
        for mode in ("terminal", "plain") for alone in (True, False)}


def test_list_stale_names_as_many_team_memories_as_the_sentence_says():
    import inspect
    from mnemolith import mender
    assert server.LIST_STALE_TEAM == inspect.signature(mender.describe_team_stale).parameters["limit"].default
    assert inspect.signature(mender.describe_stale).parameters["limit"].default == server.LIST_STALE_TEAM


@pytest.mark.parametrize("personal", [False, True])
def test_with_mender_on_and_eleven_changed_the_sentence_says_list_stale_shows_ten(e, real, shared, monkeypatch, mode,
                                                                                 personal):
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    many(real, 10)  # with `shared`, 11 changed
    change(real)
    if personal:
        change(real, "notes.txt")
    reply = server.check_stale()
    print(reply)
    assert len([line for line in reply.splitlines() if line.startswith("[team:")]) == 11 and "more:" not in reply
    assert SOME[(mode, not personal)] in reply
    assert TODO[(mode, True)] not in reply and TOO[mode] not in reply
    if personal:
        assert reply.endswith(MENDER_END) and reply.count("Mender drafts fixes") == 2
    else:
        assert reply.endswith(SOME[(mode, True)]) and reply.count("Mender drafts fixes") == 1
    if mode == "plain":
        assert says_no_command(reply)
    listed = server.list_stale()
    assert listed.count("[team:") == 10  # what the sentence says list_stale shows


def test_with_mender_on_and_ten_changed_the_short_sentence_stays(e, real, shared, monkeypatch, mode):
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(config, "mender_enabled", lambda: True)
    many(real, 9)
    change(real)
    reply = server.check_stale()
    assert reply.endswith(TODO[(mode, True)]) and "up to 10" not in reply


# ---------- the dashboard's "Needs a decision" ----------

def test_the_dashboard_api_carries_the_changed_team_memories(e, real, shared, monkeypatch):
    change(real)
    calls = []
    original = team.changed

    def changed(mem, root, *a, **k):
        calls.append(mem.id)
        return original(mem, root, *a, **k)
    monkeypatch.setattr(team, "changed", changed)
    got = ui.api_attention({"project": PROJECT}, None)
    assert got["team_changed"] == [{"id": shared.id, "name": shared.name, "text": TEXT,
                                    "changed": ["deploy.txt changed"], "files": [ui.describe_link("deploy.txt")]}]
    assert got["team_changed"][0]["files"] == [{"file": "deploy.txt", "name": "deploy.txt", "folder": "",
                                                "kind": "Text", "part": "", "part_kind": ""}]
    assert calls == [shared.id]  # the one look add_team_unread already takes: no second pass over the files
    assert got["stale"] == [] and got["couldnt_check"] is None and got["checked_files"] is True


def test_the_dashboard_api_with_nothing_changed_not_joined_or_no_folder(e, real, shared, monkeypatch):
    assert ui.api_attention({"project": PROJECT}, None)["team_changed"] == []
    change(real)
    team.leave(real)
    assert ui.api_attention({"project": PROJECT}, None)["team_changed"] == []
    team.init(real)
    monkeypatch.setattr(server, "folder_state", lambda f: "gone")
    got = ui.api_attention({"project": PROJECT}, None)
    assert got["team_changed"] == [] and got["folder_state"] == "gone" and got["checked_files"] is False


node = shutil.which("node")


def render_attention(attention: dict, counts: dict) -> str:
    """Runs the page's own renderAttention in node, with h and put reduced to text, and returns what it shows."""
    parts = [f"const PLAIN = false; const REDUCED = true; const state = {{project: 'beta-test', "
             f"attention: {json.dumps(attention)}, projects: [{{name: 'beta-test', counts: {json.dumps(counts)}}}]}};",
             "const document = {getElementById: () => ({})}; let shown = '';",
             "function h(tag, attrs, ...kids) { const text = kids.flat(Infinity).filter((k) => k != null && k !== false)"
             ".map((k) => typeof k === 'object' ? k.text : String(k)).join(''); "
             "const a = attrs || {}; if (String(a.class || '').startsWith('pip')) return {text: `[${a.class}]`}; "
             "if (a.class === 'count') return {text: `(${text})`}; return {text: tag === 'button' ? `<${text}>` : text}; }",
             "function put(el, ...kids) { shown = h('div', {}, ...kids).text; }"]
    for name in ("TERMINAL_WORDS", "PLAIN_WORDS"):
        at = PAGE.index(f"const {name} = {{")
        parts.append(PAGE[at:PAGE.index("\n};", at) + 3])
    for marker in ("const plural = ", "const pip = ", "const totalOf = ", "const RUNS_MNEMOLITH = ",
                   "const TEAM_UNCHECKED = ", "const PART_WORD = ", "const plainDetails = ", "const AFTER_PART = "):
        at = PAGE.index(marker)
        parts.append(PAGE[at:PAGE.index("\n", at)])
    for fn in ("couldntCheckText", "couldntCheck", "emptyAttention", "folderMissingText", "folderMissing",
               "renderAttention", "showTeamRow", "plainReason", "pathNodes", "richText"):
        at = PAGE.index(f"function {fn}(")
        parts.append(PAGE[at:PAGE.index("\n}\n", at) + 2])
    script = "\n".join(parts) + "\nrenderAttention(); process.stdout.write(shown);"
    return subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True, timeout=30).stdout


def attention(**more):
    return {"stale": [], "conflicts": [], "checked_files": True, "folder_missing": None, "couldnt_check": None,
            "team_changed": [], **more}


ONE = {"id": "team:deploys", "name": "deploys", "text": TEXT, "changed": ["deploy.txt changed"]}
COUNTS = {"active": 4, "stale": 0, "retired": 0, "superseded": 0}
SHOWN = ("Needs a decision(1)Files that team memories depend on changed, so they may be out of date for everyone. "
         "Decide each one in Team memory below.[pip stale]" + TEXT + "Possibly outdated for everyone: deploy.txt "
         "changed since this was confirmed.Shared with everyone on this repo as deploys<Go to it in Team memory>")


@pytest.mark.skipif(node is None, reason="needs node")
def test_the_page_lists_a_changed_team_memory_and_never_says_everything_matches():
    shown = render_attention(attention(team_changed=[ONE]), COUNTS)
    print(shown)
    assert shown == SHOWN
    for words in REASSURANCE:
        assert words not in shown, (words, shown)
    # a project with no personal memories at all: listed too, never "Nothing to decide yet"
    assert render_attention(attention(team_changed=[ONE]), {**COUNTS, "active": 0}) == SHOWN
    # next to the couldn't-check notice, both are shown
    unread = {"files": 1, "links": ["notes.txt"], "reason": "permission", "memories": ["m3"], "team_failed": False}
    shown = render_attention(attention(team_changed=[ONE], couldnt_check=unread), COUNTS)
    assert "Couldn’t check 1 linked file" in shown and "Possibly outdated for everyone" in shown
    assert "Nothing to decide" not in shown


@pytest.mark.skipif(node is None, reason="needs node")
def test_the_page_words_a_part_and_a_move_as_the_team_row_does():
    # the links as api_attention sends them (describe_link with no root: nothing read)
    part = {**ONE, "changed": ["`Setup` in README.md changed"], "files": [ui.describe_link("README.md#Setup")]}
    assert "Possibly outdated for everyone: section “Setup” in README.md changed since this was confirmed." in \
        render_attention(attention(team_changed=[part]), COUNTS)
    # a part of a code file: its kind isn't read, so it reads as the row does when it can't tell ("part" is left out)
    code = {**ONE, "changed": ["`product` in a.py changed"], "files": [ui.describe_link("a.py#product")]}
    assert code["files"][0]["part_kind"] == "part"
    assert "Possibly outdated for everyone: “product” in a.py changed since this was confirmed." in \
        render_attention(attention(team_changed=[code]), COUNTS)
    # an older server sends no "files": as before
    bare = {**ONE, "changed": ["`Setup` in README.md changed"]}
    assert "Possibly outdated for everyone: “Setup” in README.md changed since this was confirmed." in \
        render_attention(attention(team_changed=[bare]), COUNTS)
    moved = {**ONE, "changed": ["deploy.txt moved to ops/deploy.txt"]}
    shown = render_attention(attention(team_changed=[moved]), COUNTS)
    assert "deploy.txt moved to ops/deploy.txt." in shown and "Possibly outdated" not in shown


@pytest.mark.skipif(node is None, reason="needs node")
def test_the_page_with_no_changed_team_memory_is_as_before():
    for a in (attention(), {k: v for k, v in attention().items() if k != "team_changed"}):  # an older server too
        assert render_attention(a, COUNTS) == ("Needs a decision[pip active]Nothing to decide. Every linked file "
                                               "still matches what its memory was based on.")
    gone = attention(checked_files=False, folder_missing={"path": "/x/beta-test", "gone": True})
    assert render_attention(gone, COUNTS).startswith("Needs a decision[pip stale]Couldn’t find this project’s folder")


@pytest.mark.skipif(node is None, reason="needs node")
def test_the_page_counts_personal_and_team_items_together():
    pair = {"new_id": "m5", "old_id": "m3", "new_text": "Deploys are on Thursdays.", "old_text": "Deploys go out on "
            "Fridays.", "similarity": 0.91}
    shown = render_attention(attention(conflicts=[pair], team_changed=[ONE, {**ONE, "id": "team:b", "name": "b"}]),
                             COUNTS)
    print(shown)
    assert shown.startswith("Needs a decision(3)Files that team memories depend on changed")
    assert "Your AI also saved facts that may be duplicates or contradict each other" in shown
    assert shown.count("<Go to it in Team memory>") == 2 and "Nothing to decide" not in shown
    # (this harness's put shows only the section: the pair's own fold is filled by put, so its words aren't here)


def show_team_row(ids: list) -> dict:
    """Runs the page's own showTeamRow("deploys") in node with only the elements in `ids` on the page: what it did."""
    at = PAGE.index("function showTeamRow(")
    script = "\n".join([
        "const REDUCED = true; const did = {notify: [], scrolled: null, focused: null};",
        f"const on = {json.dumps(ids)};",
        "const document = {getElementById: (id) => on.includes(id) ? {scrollIntoView: () => { did.scrolled = id; }, "
        "focus: () => { did.focused = id; }} : null};",
        "function notify(text) { did.notify.push(text); }",
        PAGE[at:PAGE.index("\n}\n", at) + 2],
        "showTeamRow('deploys'); process.stdout.write(JSON.stringify(did));"])
    return json.loads(subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True,
                                     timeout=30).stdout)


@pytest.mark.skipif(node is None, reason="needs node")
def test_go_to_it_with_no_team_section_on_the_page_says_so():
    assert show_team_row([]) == {"notify": ["The Team memory section isn’t on this page right now, so this memory "
                                            "can’t be shown there."], "scrolled": None, "focused": None}
    assert show_team_row(["team-h", "team-row-deploys"]) == {"notify": [], "scrolled": "team-row-deploys",
                                                              "focused": "team-row-deploys"}
    assert show_team_row(["team-h"]) == {"notify": [], "scrolled": "team-h", "focused": None}  # its row just went


def test_the_dashboard_reads_no_linked_file_beyond_the_one_look(e, real, shared, monkeypatch):
    (real / "a.py").write_text(CODE, encoding="utf-8")
    code = team.add(real, "The product function returns one.", ["a.py#product"])
    (real / "a.py").write_text(CODE.replace("return 1", "return 3"), encoding="utf-8")
    seen = count_reads(monkeypatch, "a.py")
    snap = {}
    server.check_staleness(report=snap)
    server.add_team_unread(snap)
    one_look = len(seen)
    seen.clear()
    got = ui.api_attention({"project": PROJECT}, None)
    assert [m["id"] for m in got["team_changed"]] == [code.id]
    assert got["team_changed"][0]["files"] == [ui.describe_link("a.py#product")]
    assert one_look > 0 and len(seen) == one_look  # the same one look, nothing more to word it


def test_the_page_builds_the_team_items_with_text_nodes_and_links_them_to_their_row():
    for fn in ("renderAttention", "showTeamRow", "renderTeam"):  # memory text only through h (text nodes)
        at = PAGE.index(f"function {fn}(")
        assert "innerHTML" not in PAGE[at:PAGE.index("\n}\n", at)]
    assert "onclick: () => showTeamRow(m.name)" in PAGE and "id: `team-row-${m.name}`, tabindex: \"-1\"" in PAGE
    assert "if ((a.team_changed || []).length) return \"team\";" in PAGE
