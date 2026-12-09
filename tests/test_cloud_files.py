"""Cloud files on Windows (OneDrive and other sync engines), round 3.

A file kept online only has a reparse point (IO_REPARSE_TAG_CLOUD*) and, while its data isn't on the computer, one of
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS, RECALL_ON_OPEN or OFFLINE. Reading it downloads it, so Mnemolith never opens
it for data: its memories keep their saved hash and count as unchanged, and explanations say "not downloaded". The
walk skips only link-type reparse points (junctions, mounted folders, symlinks), so OneDrive folders are walked.

Windows is simulated on every OS: server.CLOUD_FILES with a stand-in server.file_attributes, and team.WINDOWS_WALK
with a stand-in team._reparse, as tests/test_windows_cache.py does for the change time. The tests marked
windows_only use real NTFS (a real OFFLINE attribute, a real junction) and run on the Windows CI job.
"""
import builtins
import io
import os
import subprocess
import types
from pathlib import Path

import pytest

from mnemolith import dochash, gitutil, mender, server, team

windows_only = pytest.mark.skipif(os.name != "nt", reason="needs real NTFS")

RECALL_ON_DATA_ACCESS, RECALL_ON_OPEN, OFFLINE = 0x400000, 0x40000, 0x1000
REPARSE_POINT, DIRECTORY, ARCHIVE, PINNED, UNPINNED = 0x400, 0x10, 0x20, 0x80000, 0x100000
MOUNT_POINT, SYMLINK, CLOUD, CLOUD_SEVEN, LX_SYMLINK = 0xA0000003, 0xA000000C, 0x9000001A, 0x9000701A, 0xA000001D


@pytest.fixture
def cloud(monkeypatch):
    """Windows' cloud-file checks, on any OS. online(path) makes a file one that isn't downloaded."""
    attributes = {}
    monkeypatch.setattr(server, "CLOUD_FILES", True)
    monkeypatch.setattr(server, "file_attributes", lambda p: attributes.get(os.path.abspath(p), ARCHIVE))
    monkeypatch.setattr(server, "_hashes", {})

    def online(path, flags=RECALL_ON_DATA_ACCESS):
        attributes[os.path.abspath(path)] = ARCHIVE | REPARSE_POINT | flags

    def unsure(path):  # Windows didn't give its attributes (FindFirstFileW failed)
        attributes[os.path.abspath(path)] = None
    online.unsure = unsure
    return online


@pytest.fixture
def never_opened(monkeypatch):
    """guard(path): any open of `path` for data, or a hash of it, fails the test."""
    guarded = set()

    def check(p):
        try:
            if os.path.abspath(os.fspath(p)) in guarded:
                raise AssertionError(f"{p} was opened, though it isn't downloaded")
        except TypeError:
            pass  # a file descriptor

    def wrap(real):
        def opener(file, *a, **k):
            check(file)
            return real(file, *a, **k)
        return opener
    monkeypatch.setattr(builtins, "open", wrap(builtins.open))
    monkeypatch.setattr(io, "open", wrap(io.open))
    monkeypatch.setattr(os, "open", wrap(os.open))
    for module, name in [(server, "_blob_hash_now"), (server, "_git_blob_now"), (server, "ntfs_change_time"),
                         (team, "_fingerprint_now"), (dochash, "_once")]:
        monkeypatch.setattr(module, name, wrap(getattr(module, name)))

    def guard(path):
        guarded.add(os.path.abspath(path))
    guard.release = lambda path: guarded.discard(os.path.abspath(path))  # downloaded again: may be read
    return guard


@pytest.fixture
def engine(monkeypatch):
    """An in-memory stand-in for the engine's memory commands, with each memory's history."""
    mems = {}

    def run_(*args):
        cmd = args[0]
        if cmd == "MEM.LIST":
            return [(m, d["status"], d["files"], d["text"]) for m, d in mems.items() if d["status"] == "active"]
        if cmd == "MEM.STATUS":
            mems[args[1]].update(status=args[2], reason=args[4])
            mems[args[1]].setdefault("history", []).append(("status", args[2], args[4]))
            return "OK"
        if cmd == "MEM.FILES":
            mems[args[1]]["files"] = args[2]
            mems[args[1]].setdefault("history", []).append(("re-linked", args[2], args[4]))
            return "OK"
        raise AssertionError(args)
    monkeypatch.setattr(server, "run", run_)
    return mems


def project(tmp_path) -> Path:
    """A plain folder (no git) with a text file, a Markdown file with a section and a folder of two files."""
    root = tmp_path / "proj"
    (root / "docs").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"alpha\r\n")
    (root / "notes.md").write_bytes(b"# Intro\nPrices start at 10.\n\n# Other\nx\n")
    (root / "docs" / "one.txt").write_bytes(b"one\n")
    (root / "docs" / "two.txt").write_bytes(b"two\n")
    return root


# ---------- never read, kept as unchanged, and said so ----------

def test_a_memory_on_files_that_arent_downloaded_stays_unchanged_and_none_is_opened(tmp_path, cloud, never_opened,
                                                                                    engine):
    root = project(tmp_path)
    files = server.link_files(["a.txt", "notes.md#Intro"], root)  # saved while they were on this computer
    engine["m1"] = {"status": "active", "text": "Prices start at 10.", "files": files}
    (root / "a.txt").write_bytes(b"alpha changed online\r\n")  # what the cloud has now can't be seen without reading
    for name in ("a.txt", "notes.md"):
        cloud(root / name)
        never_opened(root / name)
    assert server.content_hashes(["a.txt", "notes.md#Intro"], root) == {"a.txt": server.NOT_DOWNLOADED,
                                                                         "notes.md#Intro": server.NOT_DOWNLOADED}
    assert server.check_staleness("p", root) == [] and engine["m1"]["status"] == "active"
    assert "history" not in engine["m1"] and engine["m1"]["files"] == files  # the saved hashes are kept
    assert server.not_checked == {"m1": ["a.txt", "notes.md#Intro"]}
    note = server.not_downloaded_note(server.not_checked)
    assert note == ["[m1] wasn't checked against a.txt, notes.md#Intro: not downloaded on this computer (kept online "
                    "only), so it counts as unchanged until it's downloaded."]
    explained = server._not_downloaded_lines(files, root)
    assert [line.split(" is kept")[0] for line in explained] == ["not downloaded: a.txt", "not downloaded: notes.md"]


def test_once_downloaded_a_changed_file_is_flagged_as_usual(tmp_path, cloud, engine):
    root = project(tmp_path)
    engine["m1"] = {"status": "active", "text": "t", "files": server.link_files(["a.txt"], root)}
    cloud(root / "a.txt")
    assert server.check_staleness("p", root) == []
    cloud(root / "a.txt", 0)  # downloaded again (or "Always keep on this device"): read and compared
    (root / "a.txt").write_bytes(b"beta\r\n")
    assert server.check_staleness("p", root) and engine["m1"]["status"] == "stale"
    assert server.not_checked == {}


def test_a_new_link_to_a_file_that_isnt_downloaded_is_refused_without_reading_it(tmp_path, cloud, never_opened):
    root = project(tmp_path)
    cloud(root / "a.txt")
    never_opened(root / "a.txt")
    with pytest.raises(server.NotDownloadedFile) as refused:
        server.link_files(["notes.md", "a.txt"], root)
    assert isinstance(refused.value, server.FileBusy)  # every caller that shows FileBusy's message shows this one
    assert str(refused.value).startswith("Not saved: a.txt isn't downloaded on this computer")
    assert "Always keep on this device" in str(refused.value) and str(refused.value).endswith("Nothing changed.")


@pytest.mark.parametrize("flags, online", [
    (RECALL_ON_DATA_ACCESS, True), (RECALL_ON_OPEN, True), (OFFLINE, True),
    (RECALL_ON_DATA_ACCESS | UNPINNED, True),
    (0, False),  # a cloud file that is on this computer: still a reparse point, read as usual
    (PINNED, False),  # "Always keep on this device"
    (UNPINNED, False),  # may be freed later, but is here now
], ids=["recall-on-data-access", "recall-on-open", "offline", "unpinned-online", "downloaded", "always-kept",
        "unpinned-here"])
def test_which_attributes_mean_not_downloaded(tmp_path, cloud, flags, online):
    root = project(tmp_path)
    cloud(root / "a.txt", flags)
    assert server.not_downloaded(root / "a.txt") is online


def test_on_mac_and_linux_nothing_is_asked_and_everything_is_read(tmp_path, monkeypatch, engine):
    root = project(tmp_path)
    asked = []
    monkeypatch.setattr(server, "file_attributes", lambda p: asked.append(p) or OFFLINE)
    monkeypatch.setattr(server, "CLOUD_FILES", False)
    files = server.link_files(["a.txt", "notes.md#Intro"], root)
    engine["m1"] = {"status": "active", "text": "t", "files": files}
    (root / "a.txt").write_bytes(b"beta\r\n")
    assert server.check_staleness("p", root) and asked == []


# ---------- searches, team memories, Mender ----------

def test_a_moved_file_search_never_reads_a_file_that_isnt_downloaded(tmp_path, cloud, never_opened):
    root = project(tmp_path)
    saved = server.link_files(["a.txt"], root).split("@")[1]
    data = (root / "a.txt").read_bytes()
    (root / "a.txt").unlink()
    (root / "b.txt").write_bytes(data)
    cloud(root / "b.txt")
    never_opened(root / "b.txt")
    assert server.moved_to("a.txt", saved, root) is None  # the same file, but it can't be known without reading
    (root / "c.txt").write_bytes(data)
    assert server.moved_to("a.txt", saved, root) == "c.txt"


def test_a_team_memory_on_a_file_that_isnt_downloaded_counts_as_unchanged_and_isnt_shared_anew(tmp_path, cloud,
                                                                                              never_opened):
    root = project(tmp_path)
    links = ["a.txt", "notes.md#Intro", "docs"]
    saved = {link: team._now(root, link) for link in links}
    for name in ("a.txt", "notes.md", "docs/two.txt"):
        cloud(root / name)
        never_opened(root / name)
    assert {link: team._now(root, link) for link in links} == dict.fromkeys(links, server.NOT_DOWNLOADED)
    assert team._changed(types.SimpleNamespace(files=list(saved.items())), root) == []
    with pytest.raises(team.TeamError, match="a.txt isn't downloaded on this computer"):
        team._refuse_not_downloaded([("a.txt", team._now(root, "a.txt"))])


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.mark.skipif(not gitutil.usable(), reason="needs a usable git")
def test_mender_never_reads_a_file_that_isnt_downloaded_and_says_so(tmp_path, cloud, never_opened):
    root = project(tmp_path)
    git(root, "init", "-q")
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A")
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "start")
    files = server.link_files(["a.txt", "notes.md"], root)
    memory = {"id": "m1", "text": "Prices start at 10.", "files": files}
    (root / "a.txt").write_bytes(b"alpha\r\nan unrelated line\r\n")  # a change the rules can judge
    cloud(root / "notes.md")
    never_opened(root / "notes.md")
    said = "notes.md isn't downloaded on this computer"
    assert mender.current_version(root, "notes.md") is None
    assert not mender.drifted({"file_hashes": {"notes.md": files.split(",")[1].split("@")[1]}}, root)
    assert said in [e["label"] for e in mender.change_evidence(memory, root)]
    draft = mender.draft_with_rules(memory, root)
    assert draft["kind"] == "confirm" and said in [e["label"] for e in draft["evidence"]]
    assert draft["file_hashes"]["notes.md"] == server.NOT_DOWNLOADED


def test_the_dashboard_says_not_downloaded():
    from mnemolith import ui
    page = ui.PAGE.read_bytes().decode("utf-8")
    assert 'f.now === "not downloaded"' in page and "not downloaded (not compared)" in page


# ---------- the walk: only links are skipped ----------

def test_the_walk_lists_cloud_files_and_walks_cloud_folders_but_skips_links(tmp_path, monkeypatch, cloud,
                                                                         never_opened):
    root = tmp_path / "proj"
    for folder in ("OneDrive", "junction", "mounted", "linked", "wsl"):
        (root / folder).mkdir(parents=True)
        (root / folder / "inside.txt").write_bytes(b"x\n")
    (root / "online.docx").write_bytes(b"PK")
    tags = {"OneDrive": (DIRECTORY | REPARSE_POINT, CLOUD_SEVEN), "online.docx": (ARCHIVE | REPARSE_POINT, CLOUD),
            "junction": (DIRECTORY | REPARSE_POINT, MOUNT_POINT), "mounted": (DIRECTORY | REPARSE_POINT, MOUNT_POINT),
            "linked": (DIRECTORY | REPARSE_POINT, SYMLINK), "wsl": (DIRECTORY | REPARSE_POINT, LX_SYMLINK)}
    monkeypatch.setattr(team, "WINDOWS_WALK", True)
    monkeypatch.setattr(team, "_reparse", lambda e: tags.get(e.name, (DIRECTORY if e.is_dir() else ARCHIVE, 0)))
    cloud(root / "online.docx")
    never_opened(root / "online.docx")
    found, walked, complete = team._walk(root, "", 0, team._clock() + 60)
    assert walked and complete and sorted(found) == ["OneDrive/inside.txt", "online.docx"]


def test_a_reparse_point_without_the_name_surrogate_bit_is_walked(monkeypatch):
    class Entry:
        def __init__(self, attributes, tag):
            self.name, self._st = "x", types.SimpleNamespace(st_file_attributes=attributes, st_reparse_tag=tag)

        def is_symlink(self):
            return False

        def is_junction(self):
            return False

        def stat(self, follow_symlinks=True):
            return self._st
    monkeypatch.setattr(team, "WINDOWS_WALK", True)
    for tag in [CLOUD, CLOUD_SEVEN, 0x9000001C, 0x80000013, 0x8000001B]:  # cloud, ProjFS, dedup, app exec link
        assert not team._not_a_real_folder(Entry(DIRECTORY | REPARSE_POINT, tag), None), hex(tag)
    for tag in [MOUNT_POINT, SYMLINK, LX_SYMLINK, 0xA0000027]:  # junction or mounted folder, symlink, WSL, WCI link
        assert team._not_a_real_folder(Entry(DIRECTORY | REPARSE_POINT, tag), None), hex(tag)
    assert not team._not_a_real_folder(Entry(DIRECTORY, MOUNT_POINT), None)  # a tag counts only on a reparse point


# ---------- round 3 fixes: the dashboard, every is_binary caller, attributes files, failing closed ----------

def test_is_binary_says_not_downloaded_instead_of_text(tmp_path, cloud, never_opened):
    root = project(tmp_path)
    (root / "plan.docx").write_bytes(b"PK")
    for name in ("notes.md", "plan.docx"):
        cloud(root / name)
        never_opened(root / name)
    with pytest.raises(server.NotDownloaded):
        team.is_binary(root / "notes.md")  # never "text", which a caller would then read
    assert team.is_binary(root / "plan.docx")  # known by its name: nothing to read


def test_the_part_picker_shows_a_file_that_isnt_downloaded_and_never_reads_it(tmp_path, monkeypatch, cloud,
                                                                            never_opened):
    from mnemolith import ui
    root = project(tmp_path)
    (root / "app.py").write_bytes(b"def total():\n    return 1\n")
    (root / "plan.docx").write_bytes(b"PK")
    monkeypatch.setattr(ui, "repo_for", lambda project: root)
    monkeypatch.setattr(ui, "_kinds", {})
    for name in ("notes.md", "app.py", "plan.docx"):
        cloud(root / name)
        never_opened(root / name)
    for name in ("notes.md", "plan.docx"):
        entry = ui._file_entry(root, name)
        assert entry["downloaded"] is False and entry["has_parts"] is False and entry["text"] is False
        out = ui.api_parts({"project": "p", "path": name}, {})
        assert out["parts"] == [] and "isn't downloaded on this computer" in out["message"]
    assert ui._file_entry(root, "a.txt")["downloaded"] is True
    assert ui._part_kind(root, "app.py", "total", {}) == "part"  # describing a part link to it: not read
    assert ui._kinds == {}  # and not kept: once downloaded it's read
    cloud(root / "app.py", 0)
    never_opened.release(root / "app.py")
    assert ui._part_kind(root, "app.py", "total", {}) == "function"
    page = ui.PAGE.read_bytes().decode("utf-8")
    assert "f.downloaded === false" in page and "l.downloaded === false" in page


def test_a_part_link_to_a_file_that_isnt_downloaded_is_refused_without_reading_it(tmp_path, cloud, never_opened):
    root = project(tmp_path)
    (root / "plan.docx").write_bytes(b"PK")
    for name in ("notes.md", "plan.docx"):
        cloud(root / name)
        never_opened(root / name)
    for link in ("notes.md#Intro", "plan.docx#Budget"):
        problem = server.link_problem([link], root)
        assert problem.startswith(f"Not saved: {link.split('#')[0]} isn't downloaded on this computer"), problem


def test_mender_s_binary_check_never_reads_a_file_that_isnt_downloaded(tmp_path, cloud, never_opened):
    root = project(tmp_path)
    (root / "data.bin").write_bytes(b"a\0b")
    saved = server.link_files(["data.bin"], root).split("@")[1]
    for name in ("data.bin", "a.txt"):
        cloud(root / name)
        never_opened(root / name)
    assert mender._binary_changed(root, "data.bin", saved) is False
    assert mender._binary_changed(root, "a.txt", "0" * 40) is False


def test_a_search_for_a_big_moved_file_skips_one_that_isnt_downloaded(tmp_path, monkeypatch, cloud, never_opened):
    monkeypatch.setattr(team, "MAX_MOVE_SIZE", 1)  # every file is "big": is_binary is asked before reading
    root = project(tmp_path)
    data = b"a\0b" * 10
    (root / "data.dat").write_bytes(data)
    saved = server.link_files(["data.dat"], root).split("@")[1]
    (root / "data.dat").unlink()
    (root / "b.dat").write_bytes(data)
    cloud(root / "b.dat")
    never_opened(root / "b.dat")
    assert server.moved_to("data.dat", saved, root) is None
    (root / "c.dat").write_bytes(data)
    assert server.moved_to("data.dat", saved, root) == "c.dat"


@pytest.mark.skipif(not gitutil.usable(), reason="needs a usable git")
@pytest.mark.parametrize("where", ["gitattributes", "info", "global"])
def test_an_attributes_file_that_isnt_downloaded_is_never_read_and_the_saved_hash_is_kept(tmp_path, monkeypatch,
                                                                                         cloud, never_opened,
                                                                                         engine, where):
    from mnemolith import lineends
    monkeypatch.setattr(server, "AS_GIT_STORES", True)
    root = project(tmp_path)
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "true")
    rules = {"gitattributes": root / ".gitattributes", "info": root / ".git" / "info" / "attributes",
             "global": tmp_path / "global-attributes"}[where]
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_bytes(b"*.txt text\n")
    if where == "global":
        git(root, "config", "core.attributesFile", str(rules))
    files = server.link_files(["a.txt"], root)  # saved while the attributes file was on this computer
    engine["m1"] = {"status": "active", "text": "t", "files": files}
    cloud(rules)
    never_opened(rules)
    monkeypatch.setattr(lineends, "_rules", {})
    assert lineends.rule(root / "a.txt") == lineends.UNKNOWN
    assert server.check_staleness("p", root) == [] and "history" not in engine["m1"]


def test_when_windows_cant_say_a_file_isnt_read_and_counts_as_unchanged(tmp_path, cloud, never_opened, engine):
    root = project(tmp_path)
    files = server.link_files(["a.txt", "notes.md"], root)
    engine["m1"] = {"status": "active", "text": "t", "files": files}
    (root / "a.txt").write_bytes(b"changed\r\n")
    cloud.unsure(root / "a.txt")
    cloud(root / "notes.md")
    never_opened(root / "a.txt")
    never_opened(root / "notes.md")
    assert server.cloud_state(root / "a.txt") == server.UNSURE and server.not_downloaded(root / "a.txt")
    cloud.unsure(root / "gone.txt")
    assert server.cloud_state(root / "gone.txt") == ""  # not there: found missing as usual
    assert server.check_staleness("p", root) == [] and "history" not in engine["m1"]
    note = server.not_downloaded_note(server.not_checked, server.couldnt_tell)
    assert note == ["[m1] wasn't checked against notes.md: not downloaded on this computer (kept online only), so "
                    "it counts as unchanged until it's downloaded.",
                    "[m1] wasn't checked against a.txt: Windows couldn't say whether it's downloaded, so it wasn't "
                    "read and counts as unchanged until it can be checked."]
    lines = server._not_downloaded_lines(files, root)
    assert lines[0].startswith("couldn't check whether it's downloaded: Windows didn't say for a.txt")
    assert lines[1].startswith("not downloaded: notes.md")
    with pytest.raises(server.NotDownloadedFile) as refused:
        server.link_files(["a.txt"], root)
    assert str(refused.value) == ("Not saved: Windows couldn't say whether a.txt is downloaded on this computer, and "
                                  "Mnemolith never reads a file that may be kept online only. Try again in a moment. "
                                  "Nothing changed.")
    with pytest.raises(team.TeamError, match="Windows couldn't say whether a.txt"):
        team._refuse_not_downloaded([("a.txt", team._now(root, "a.txt"))], root)
    assert mender._not_downloaded_evidence(root, "a.txt")["label"] == "Windows couldn't say whether a.txt is downloaded"


def test_on_mac_and_linux_cloud_state_asks_nothing(tmp_path, monkeypatch):
    root = project(tmp_path)
    monkeypatch.setattr(server, "CLOUD_FILES", False)
    monkeypatch.setattr(server, "file_attributes", lambda p: pytest.fail("asked on Mac or Linux"))
    assert server.cloud_state(root / "a.txt") == "" and not server.not_downloaded(root / "a.txt")
    assert server.link_problem(["notes.md#Intro"], root) == ""


def test_team_import_skips_a_notes_file_that_isnt_downloaded_and_says_so(tmp_path, cloud, never_opened, capsys):
    from mnemolith import cli
    root = project(tmp_path)
    (root / "CLAUDE.md").write_bytes(b"# Notes\n- Deploys go through the staging server first.\n")
    (root / "AGENTS.md").write_bytes(b"# Notes\n- Prices are stored in cents, never as floats.\n")
    cloud(root / "CLAUDE.md")
    never_opened(root / "CLAUDE.md")
    found = team.notes_to_import(root)
    assert found["not_downloaded"] == ["CLAUDE.md"]
    assert [n["from"] for n in found["notes"]] == ["AGENTS.md"]  # the downloaded one is still read
    cli._offer_import(root, types.SimpleNamespace(yes=False), asked_for=True)
    assert "Skipped: not downloaded: CLAUDE.md" in capsys.readouterr().out


def test_the_pointer_line_is_never_read_or_written_in_a_file_that_isnt_downloaded(tmp_path, cloud, never_opened,
                                                                                    capsys):
    from mnemolith import cli
    root = project(tmp_path)
    (root / "CLAUDE.md").write_bytes(b"# Notes\n")
    (root / "AGENTS.md").write_bytes(b"# Notes\n")
    cloud(root / "CLAUDE.md")
    never_opened(root / "CLAUDE.md")
    assert team.pointer_files(root) == [root / "AGENTS.md"]
    assert team.pointer_files_not_downloaded(root) == [root / "CLAUDE.md"]
    assert team.add_pointer(root) == [root / "AGENTS.md"]  # the rest goes on
    never_opened.release(root / "CLAUDE.md")  # only to look at it here
    assert (root / "CLAUDE.md").read_bytes() == b"# Notes\n"
    never_opened(root / "CLAUDE.md")
    assert cli._offer_pointer(root, types.SimpleNamespace(yes=True)) is False
    said = capsys.readouterr().out
    assert "Skipped CLAUDE.md: not downloaded on this computer" in said and "The rest of the setup goes on" in said


def test_the_merge_rule_isnt_added_to_a_gitattributes_that_isnt_downloaded(tmp_path, cloud, never_opened):
    root = project(tmp_path)
    (root / ".gitattributes").write_bytes(b"*.txt text\n")
    cloud(root / ".gitattributes")
    never_opened(root / ".gitattributes")
    assert team.ensure_merge_rule(root) is False

# ---------- real NTFS ----------

@windows_only
def test_on_ntfs_a_file_marked_offline_is_never_hashed_and_a_new_link_is_refused(tmp_path, engine):
    import ctypes
    root = project(tmp_path)
    assert server.CLOUD_FILES and not server.not_downloaded(root / "a.txt")
    files = server.link_files(["a.txt"], root)
    engine["m1"] = {"status": "active", "text": "t", "files": files}
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    assert k32.SetFileAttributesW(str(root / "a.txt"), ARCHIVE | OFFLINE), ctypes.get_last_error()  # attrib +O
    try:
        assert server.not_downloaded(root / "a.txt")  # read from the folder's listing (FindFirstFileW)
        assert server.check_staleness("p", root) == [] and "history" not in engine["m1"]
        with pytest.raises(server.NotDownloadedFile):
            server.link_files(["a.txt"], root)
    finally:
        k32.SetFileAttributesW(str(root / "a.txt"), ARCHIVE)


@windows_only
def test_on_ntfs_a_junction_is_skipped_by_its_tag_and_a_plain_folder_is_walked(tmp_path):
    import _winapi
    root = tmp_path / "proj"
    (root / "real").mkdir(parents=True)
    (root / "real" / "inside.txt").write_bytes(b"x\n")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "outside.txt").write_bytes(b"x\n")
    _winapi.CreateJunction(str(tmp_path / "elsewhere"), str(root / "junction"))
    entry = next(e for e in os.scandir(root) if e.name == "junction")
    attributes, tag = team._reparse(entry)  # from the listing: no extra call
    assert attributes & REPARSE_POINT and tag == MOUNT_POINT
    found = team._walk(root, "", 0, team._clock() + 60)[0]
    assert found == ["real/inside.txt"]
