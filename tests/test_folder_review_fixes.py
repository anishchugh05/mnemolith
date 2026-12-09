"""Folder mode, review fixes: Claude Desktop keeps its folder on a reconnect, only folders added on purpose own the
folders below them, a hung engine is asked at most every few seconds, one staleness check has one time and size
budget for moved files, files are hashed in chunks, and a plain folder's linked folders read as before.

These need no engine, no Java and no network: the engine is an in-memory stand-in, the folders are in tmp_path, and
config.HOME is a tmp folder. Run with `python -m pytest tests`.
"""
import argparse
import hashlib
import json
import os
import sys
import types
from pathlib import Path

import pytest

from mnemolith import cli, config, connect, engine, repos, server, team, ui


class FakeDb:
    def __init__(self):
        self.values = {}
        self.gets = 0

    def get(self, key):
        self.gets += 1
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
    for var in ("MNEMOLITH_REPO", "MEMORY_REPO", "MNEMOLITH_PROJECT", "MEMORY_PROJECT", "MNEMOLITH_PORT",
                "MNEMOLITH_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_added_folders", {})
    monkeypatch.setattr(server, "_registered", set())
    monkeypatch.setattr(server, "_lookup_failed_at", None)
    return tmp_path


@pytest.fixture
def db(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(server, "db", lambda: fake)
    monkeypatch.setattr(engine, "client", lambda *a, **k: fake)
    monkeypatch.setattr(engine, "ensure_running", lambda *a, **k: None)
    return fake


@pytest.fixture
def mems(monkeypatch):
    mems = {}

    def run(*args):
        cmd = args[0]
        if cmd == "MEM.LIST":
            want = args[args.index("STATUS") + 1] if "STATUS" in args else "active"
            return [(m, d["status"], d["files"], d["text"]) for m, d in mems.items() if want in ("any", d["status"])]
        if cmd == "MEM.STATUS":
            mems[args[1]]["status"] = args[2]
            mems[args[1]]["reason"] = args[4]
            return "OK"
        if cmd == "MEM.ADD":
            mid = f"m{len(mems) + 1}"
            files = args[args.index("FILES") + 1] if "FILES" in args else ""
            mems[mid] = {"status": "active", "text": args[2], "project": args[1], "files": files}
            return [mid, "stored", ""]
        if cmd in ("MEM.SEARCH", "MEM.CONFLICTS"):
            return []
        raise AssertionError(args)

    monkeypatch.setattr(server, "run", run)
    return mems


def need_symlinks(folder):
    """Skip the test where this system can't make symlinks (Windows without the right to)."""
    try:
        (folder / "probe-target").mkdir(exist_ok=True)
        os.symlink(folder / "probe-target", folder / "probe-link", target_is_directory=True)
    except OSError:
        pytest.skip("this system can't make symlinks")
    finally:
        (folder / "probe-link").unlink(missing_ok=True)
        (folder / "probe-target").rmdir()


def plain(home, name):
    root = home / name
    root.mkdir(parents=True)
    assert server.git_top_of(root) is None, "tmp_path must not be inside a git repo for these tests"
    return root


# ---------- finding 1: Claude Desktop keeps its folder on a reconnect ----------

@pytest.fixture
def desktop(home, db, monkeypatch):
    config_file = home / "Claude" / "claude_desktop_config.json"
    monkeypatch.setattr(connect, "claude_desktop_config", lambda: config_file)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    return config_file


def desktop_env(config_file):
    return json.loads(config_file.read_text(encoding="utf-8"))["mcpServers"]["mnemolith"]["env"]


def chosen(desktop, home):
    notes = plain(home, "notes")
    done, _ = connect.connect_claude_desktop(str(notes))
    assert done
    env = desktop_env(desktop)
    assert env == {"MEMORY_SOURCE": "claude-desktop", "MNEMOLITH_REPO": str(notes.resolve())}
    return env


def test_the_dashboard_connects_claude_desktop_only_with_a_folder(desktop, home):
    # Without one, the dashboard used to add the home folder's "claude-desktop" project: a second, empty store
    # (task 2026-12-09-desktop-b2-fixes, item 2). The page asks for the folder; the entry is left as it was.
    env = chosen(desktop, home)
    with pytest.raises(ui.ApiError) as refused:
        ui.api_tool_connect(None, {"tool": "claude-desktop"})
    assert refused.value.status == 400 and "Choose the folder" in str(refused.value)
    assert desktop_env(desktop) == env
    reply = ui.api_tool_connect(None, {"tool": "claude-desktop", "folder": env["MNEMOLITH_REPO"]})
    assert desktop_env(desktop) == env
    assert "project \"notes\"" in reply["message"]


def test_reconnecting_without_a_terminal_keeps_claude_desktops_folder(desktop, home):
    env = chosen(desktop, home)
    assert cli.cmd_connect(argparse.Namespace(print=False, tools=["claude-desktop"], folder=None)) == 0
    assert desktop_env(desktop) == env
    done, _ = cli._connect_tool("claude-desktop", argparse.Namespace())  # what setup calls, with no --folder
    assert done and desktop_env(desktop) == env


def test_a_new_entry_gets_the_default_and_an_old_default_or_custom_project_is_kept(desktop, home):
    done, _ = connect.connect_claude_desktop()
    assert done and desktop_env(desktop) == {"MEMORY_SOURCE": "claude-desktop", "MNEMOLITH_REPO": str(Path.home()),
                                             "MNEMOLITH_PROJECT": "claude-desktop"}
    data = json.loads(desktop.read_text(encoding="utf-8"))
    data["mcpServers"]["mnemolith"]["env"]["MNEMOLITH_PROJECT"] = "my-desk"
    desktop.write_text(json.dumps(data), encoding="utf-8")
    connect.connect_claude_desktop()
    assert desktop_env(desktop)["MNEMOLITH_PROJECT"] == "my-desk"


def test_a_new_folder_given_on_purpose_still_replaces_the_old_one(desktop, home):
    chosen(desktop, home)
    other = plain(home, "papers")
    assert connect.connect_claude_desktop(str(other))[0]
    assert desktop_env(desktop)["MNEMOLITH_REPO"] == str(other.resolve())


# ---------- findings 3 and 4: only folders added on purpose own the folders below them ----------

def test_a_folder_registered_on_save_does_not_capture_its_subfolders(home, db, mems, monkeypatch):
    documents = plain(home, "Documents")
    (documents / "taxes").mkdir()
    (documents / "list.md").write_text("milk\n", encoding="utf-8")
    monkeypatch.chdir(documents)
    assert server.remember("The shopping list is in list.md.", files=["list.md"]).startswith("Saved as")
    assert db.values[server.REPO_KEY + "Documents"] == str(documents)  # the dashboard can still check its files
    assert db.values[server.AUTO_KEY + "Documents"] == "1"
    monkeypatch.setattr(server, "_added_folders", {})  # a new session
    monkeypatch.chdir(documents / "taxes")
    assert server.repo_root().resolve() == (documents / "taxes").resolve()
    assert server.project_name() == "taxes"


def test_a_folder_added_on_purpose_owns_its_subfolders(home, db, mems, monkeypatch):
    documents = plain(home, "Documents")
    (documents / "taxes").mkdir()
    (documents / "list.md").write_text("milk\n", encoding="utf-8")
    monkeypatch.chdir(documents)
    server.remember("The shopping list is in list.md.", files=["list.md"])
    repos.add(str(documents))  # `mnemolith add`, the dashboard and Desktop's --folder all go through repos.add
    assert db.values[server.AUTO_KEY + "Documents"] == ""
    monkeypatch.setattr(server, "_added_folders", {})
    monkeypatch.chdir(documents / "taxes")
    assert server.repo_root().resolve() == documents.resolve()


def test_saving_again_never_marks_a_folder_that_was_added_on_purpose(home, db, mems, monkeypatch):
    documents = plain(home, "Documents")
    (documents / "list.md").write_text("milk\n", encoding="utf-8")
    repos.add(str(documents))
    monkeypatch.chdir(documents)
    server.remember("The shopping list is in list.md.", files=["list.md"])
    assert db.values[server.AUTO_KEY + "Documents"] == ""


def test_a_hung_engine_is_asked_at_most_once_every_few_seconds(home, monkeypatch):
    folder = plain(home, "notes")
    asked = []

    class Hung:
        def get(self, key):
            asked.append(key)
            raise TimeoutError("no answer in 0.5 s")

    monkeypatch.setattr(engine, "client", lambda *a, **k: Hung())
    now = [100.0]
    monkeypatch.setattr(server, "_clock", lambda: now[0])
    monkeypatch.chdir(folder)
    assert server.repo_root().resolve() == folder.resolve() and len(asked) == 1
    for t in (100.5, 101.0, 104.9):
        now[0] = t
        server.repo_root()
    assert len(asked) == 1  # not asked again within LOOKUP_RETRY_SECONDS
    now[0] = 105.1
    server.repo_root()
    assert len(asked) == 2
    assert server._added_folders == {}  # failures are never kept for the session


class HungProbe:
    def get(self, key):
        raise TimeoutError("no answer in 0.5 s")


def failed_at_startup(home, db, monkeypatch):
    """An added Documents folder, a session started in Documents/taxes while the engine didn't answer."""
    documents = plain(home, "Documents")
    (documents / "taxes").mkdir()
    (documents / "taxes" / "2026.md").write_text("Filed in April.\n", encoding="utf-8")
    repos.add(str(documents))
    monkeypatch.setattr(engine, "client", lambda *a, **k: HungProbe())  # the quick lookup times out
    monkeypatch.setattr(server, "_clock", lambda: 100.0)  # and the clock stays inside the retry wait
    monkeypatch.chdir(documents / "taxes")
    assert server.project_name() == "taxes"  # reads fall back to the current folder for now
    assert server._lookup_failed_at == 100.0
    return documents


def test_a_save_asks_again_after_a_failed_lookup_and_lands_in_the_added_folders_project(home, db, mems,
                                                                                       monkeypatch):
    documents = failed_at_startup(home, db, monkeypatch)
    reply = server.remember("Taxes for 2026 were filed in April.",
                            files=[str(documents / "taxes" / "2026.md")])  # as an AI tool may pass it
    assert reply.startswith("Saved as m1"), reply
    assert mems["m1"]["project"] == "Documents"
    path, saved = mems["m1"]["files"].split("@")
    assert path == "taxes/2026.md" and saved != "missing"  # relative to the added folder, and found there
    assert server.repo_root().resolve() == documents.resolve()  # and the session now knows it
    assert server._lookup_failed_at is None


def test_a_save_is_refused_when_the_lookup_still_fails(home, db, mems, monkeypatch):
    failed_at_startup(home, db, monkeypatch)

    class Down:
        def get(self, key):
            raise server.redis.ConnectionError("connection refused")

    def cannot_start():
        raise engine.EngineError("the port is taken")

    monkeypatch.setattr(server, "db", lambda: Down())
    monkeypatch.setattr(engine, "ensure_running", cannot_start)
    reply = server.remember("Taxes for 2026 were filed in April.", files=["2026.md"])
    assert reply.startswith("Mnemolith hit a problem:") and "couldn't be started" in reply
    assert mems == {}  # nothing saved, and above all not into the "taxes" project
    for call in (lambda: server.mark_outdated("m9", "wrong"), lambda: server.replace_memory("m8", "m9"),
                 lambda: server.resolve_conflict("m9", "m8", True), lambda: server.confirm_memory("m9"),
                 lambda: server.propose_fix("m9", "new", "why")):
        assert call().startswith("Mnemolith hit a problem:")


# ---------- finding 5: one budget per staleness check, hashing in chunks ----------

def big_case(home, mems, n=30):
    folder = plain(home, "notes")
    for i in range(n):
        (folder / f"doc{i:02}.pdf").write_bytes(os.urandom(700_000))
        mems[f"m{i + 1}"] = {"status": "active", "text": f"doc {i}", "project": "notes",
                             "files": server.link_files([f"doc{i:02}.pdf"], folder)}
    for i in range(n):
        (folder / f"doc{i:02}.pdf").unlink()
        (folder / f"decoy{i:02}.pdf").write_bytes(os.urandom(700_000))  # same suffix, other contents
    return folder


def counting(monkeypatch):
    hashed = []
    real = server._blob_hash_now
    monkeypatch.setattr(server, "_blob_hash_now", lambda path, stop=None: hashed.append(path) or real(path, stop))
    return hashed


def test_thirty_missing_documents_share_one_byte_budget(home, mems, monkeypatch):
    folder = big_case(home, mems)
    monkeypatch.setattr(team, "MAX_MOVE_HASH", 3_000_000)  # room for 4 of the 700 KB decoys
    hashed = counting(monkeypatch)
    server.check_staleness("notes", folder)
    assert all(m["status"] == "stale" and m["reason"].endswith(f"was deleted {server.FILE_CHANGE}")
               for m in mems.values())
    assert len(hashed) <= 4  # one budget in all; one budget per missing file would have hashed up to 120


def test_thirty_missing_documents_share_one_deadline(home, mems, monkeypatch):
    folder = big_case(home, mems)
    now = [0.0]

    def clock():
        now[0] += 0.25  # every look at the clock costs a quarter of a second
        return now[0]
    monkeypatch.setattr(team, "_clock", clock)
    hashed = counting(monkeypatch)
    server.check_staleness("notes", folder)
    assert all(m["status"] == "stale" for m in mems.values())
    assert len(hashed) <= 8  # SEARCH_SECONDS (2 s) in all, not 2 s for each of the 30


def test_small_files_in_a_moved_file_search_are_bounded_by_the_deadline(home, monkeypatch):
    folder = plain(home, "notes")
    for i in range(50):
        (folder / f"n{i:02}.md").write_text(f"note {i}\n", encoding="utf-8")
    now = [0.0]

    def clock():
        now[0] += 0.25
        return now[0]
    monkeypatch.setattr(team, "_clock", clock)
    hashed = counting(monkeypatch)
    assert team.moved_to(folder, "gone.md", "0" * 40, same=server.blob_hash) is None
    assert len(hashed) <= 8


@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 64])
def test_chunked_hashes_are_the_same_as_hashing_the_whole_file(home, monkeypatch, chunk):
    f = home / "mixed.txt"
    data = b"a\r\nb\r\r\nc\r\n\r\n\rd\r" + os.urandom(300) + b"\r\n\r"
    f.write_bytes(data)
    monkeypatch.setattr(server, "HASH_CHUNK", chunk)
    assert server.blob_hash(f) == hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    assert team.fingerprint(f) == hashlib.sha1(data.replace(b"\r\n", b"\n")).hexdigest()[:12]


def test_hashing_stops_between_chunks_when_the_search_is_out_of_time(home, monkeypatch):
    f = home / "big.pdf"
    f.write_bytes(os.urandom(5000))
    monkeypatch.setattr(server, "HASH_CHUNK", 1000)
    asked = []
    with pytest.raises(server.OutOfTime):
        server.blob_hash(f, stop=lambda: asked.append(1) or len(asked) >= 2)
    assert len(asked) == 2
    with pytest.raises(server.OutOfTime):
        team.fingerprint(f, stop=lambda: True)


# ---------- finding 6: a plain folder's linked folders read as before ----------

def test_personal_memories_cannot_link_folders(home):
    folder = plain(home, "notes")
    (folder / "sub").mkdir()
    (folder / "sub" / "a.md").write_text("a\n", encoding="utf-8")
    assert server.content_hashes(["sub"], folder) == {"sub": "missing"}  # saved as missing, never fingerprinted


def test_a_plain_folders_linked_folder_lists_every_file_that_is_not_hidden_as_before(home):
    folder = plain(home, "notes")
    need_symlinks(folder)
    for name in ("docs/a.md", "docs/build/out.txt", "docs/node_modules/x.js", "docs/.hidden.md"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("x\n", encoding="utf-8")
    os.symlink(folder / "docs" / "a.md", folder / "docs" / "link.md")
    old = sorted(p.relative_to(folder).as_posix() for p in (folder / "docs").rglob("*")
                 if p.is_file() and not any(part.startswith(".") for part in p.relative_to(folder / "docs").parts))
    assert team._folder_files(folder, "docs") == old
    assert "docs/build/out.txt" in old and "docs/link.md" in old


def test_team_memory_cannot_start_in_a_plain_folder(home, monkeypatch, capsys):
    folder = plain(home, "notes")
    monkeypatch.chdir(folder)
    assert cli._team_root() is None
    with pytest.raises(team.TeamError):
        team.add(folder, "A fact.", [])  # no team folder: nothing to add to


# ---------- findings 7 and 8: Windows ----------

def test_nothing_is_cached_on_windows_when_the_change_time_cant_be_read(home, monkeypatch):
    # st_ctime is the creation time there, so without NTFS's ChangeTime (FAT, some network shares) every hash is
    # fresh, as before; with it the cache works (tests/test_windows_cache.py)
    f = home / "big.pdf"
    f.write_bytes(os.urandom(1_200_000))
    old = f.stat().st_mtime - 60
    os.utime(f, (old, old))
    monkeypatch.setattr(server, "CACHE_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(server, "NO_CTIME", True)
    monkeypatch.setattr(server, "ntfs_change_time", lambda path: None)
    calls = []
    real = server._blob_hash_now
    monkeypatch.setattr(server, "_blob_hash_now", lambda *a: calls.append(1) or real(*a))
    server.blob_hash(f)
    server.blob_hash(f)
    assert len(calls) == 2


class Entry:
    def __init__(self, dev=1, attrs=0, junction=False, tag=0):
        self._dev, self._attrs, self._junction, self._tag = dev, attrs, junction, tag

    def is_symlink(self):
        return False

    def is_junction(self):
        return self._junction

    def is_dir(self, follow_symlinks=True):
        return True

    def stat(self, follow_symlinks=True):
        return types.SimpleNamespace(st_dev=self._dev, st_file_attributes=self._attrs, st_reparse_tag=self._tag)


def test_the_walk_does_not_enter_junctions_reparse_points_or_mount_points(monkeypatch):
    assert team._not_a_real_folder(Entry(junction=True), 1)
    monkeypatch.setattr(team, "WINDOWS_WALK", False)  # Mac and Linux: a mount point is a folder on another device
    assert team._not_a_real_folder(Entry(dev=2), 1)
    assert not team._not_a_real_folder(Entry(dev=1), 1)
    monkeypatch.setattr(team, "WINDOWS_WALK", True)  # round 3: by reparse tag, not every reparse point
    assert team._not_a_real_folder(Entry(attrs=0x400, tag=0xA0000003), None)  # a junction or mounted folder
    assert team._not_a_real_folder(Entry(dev=2, attrs=0x410, tag=0xA0000003), 1)  # a mount folder
    assert team._not_a_real_folder(Entry(attrs=0x400, tag=0xA000000C), None)  # a symlink
    assert not team._not_a_real_folder(Entry(attrs=0x410, tag=0x9000701A), None)  # a OneDrive folder: walked
    assert not team._not_a_real_folder(Entry(dev=2, attrs=0x10), 1)  # st_dev alone says nothing on Windows
    assert not team._not_a_real_folder(Entry(attrs=0x10), None)  # a plain directory


# ---------- review fix round 2 ----------

def wide(home, hidden=5_000, files=300):
    folder = plain(home, "wide")
    for i in range(hidden):
        (folder / f".h{i:05}").write_bytes(b"")
    for i in range(files):
        (folder / f"f{i:05}.txt").write_bytes(b"")
    return folder


def test_a_walk_stops_at_the_deadline_inside_one_wide_folder(home, monkeypatch):
    folder = wide(home)
    looks = []

    def clock():
        looks.append(1)
        return 11.0  # already past the deadline below

    read = []
    real_scandir = os.scandir

    class Counted:
        def __init__(self, path):
            self.inner = real_scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.inner.close()

        def __iter__(self):
            for e in self.inner:
                read.append(e.name)
                yield e

    monkeypatch.setattr(team, "_clock", clock)
    monkeypatch.setattr(team.os, "scandir", Counted)
    found, _, complete = team._walk(folder, "", 0, 10.0)
    assert not complete
    assert len(read) == team.WALK_CHECK_EVERY  # 256 of the 5,300 entries read, then the clock said stop
    assert len(looks) <= 2 and len(found) <= team.WALK_CHECK_EVERY < 300


def test_a_wide_folder_read_within_the_budget_gives_the_same_files_in_the_same_order(home, monkeypatch):
    folder = wide(home)
    monkeypatch.setattr(team, "_clock", lambda: 0.0)
    found, _, complete = team._walk(folder, "", 0, 10.0)
    assert complete and found == [f"f{i:05}.txt" for i in range(300)]
    found, _, complete = team._walk(folder, "", 50, 10.0)  # the file limit is checked while reading, too
    assert not complete and len(found) == 50


def test_a_failed_location_write_after_the_marker_never_makes_a_folder_look_added(home, db, mems, monkeypatch):
    documents = plain(home, "Documents")
    (documents / "taxes").mkdir()
    (documents / "list.md").write_text("milk\n", encoding="utf-8")
    real_set = db.set

    def set_fails_for_the_location(key, value):
        if key.startswith(server.REPO_KEY):
            raise server.redis.ConnectionError("lost the engine between the two writes")
        return real_set(key, value)

    monkeypatch.setattr(db, "set", set_fails_for_the_location)
    monkeypatch.chdir(documents)
    assert server.remember("The shopping list is in list.md.", files=["list.md"]).startswith("Saved as")
    assert db.values == {server.AUTO_KEY + "Documents": "1"}  # the marker went first
    db.values[server.REPO_KEY + "Documents"] = str(documents)  # even if the location got there some other way
    monkeypatch.setattr(server, "_added_folders", {})
    monkeypatch.chdir(documents / "taxes")
    assert server.repo_root().resolve() == (documents / "taxes").resolve()  # not treated as added


# ---------- review fix round 3: git's listing doesn't use up the search's 2 seconds ----------

def git_init(root):
    import subprocess
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def slow_git(monkeypatch):
    """`git ls-files` "takes" 3 seconds on a fake clock."""
    now = [0.0]
    real = team._git_list

    def slow(*args, **kwargs):
        now[0] += 3.0
        return real(*args, **kwargs)

    monkeypatch.setattr(team, "_clock", lambda: now[0])
    monkeypatch.setattr(team, "_git_list", slow)
    return now


def test_a_slow_git_listing_still_leaves_the_search_its_two_seconds(home, monkeypatch):
    root = git_init(home / "shop")
    (root / "renamed.txt").write_text("The deploy key lives in the vault.\n", encoding="utf-8")
    (root / "other.txt").write_text("Something else.\n", encoding="utf-8")
    saved = team.fingerprint(root / "renamed.txt")
    now = slow_git(monkeypatch)
    with team.search_pass():
        assert team.moved_to(root, "notes.txt", saved) == "renamed.txt"  # found by its contents, after 3 s of git
    assert now[0] == 3.0


def test_a_second_listing_in_the_same_check_does_not_restart_the_clock(home, monkeypatch):
    first, second = git_init(home / "one"), git_init(home / "two")
    slow_git(monkeypatch)
    with team.search_pass() as budget:
        budget.files(first)  # 3 s of git, then the clock starts
        assert budget.deadline == 3.0 + team.SEARCH_SECONDS
        budget.files(second)  # another 3 s of git: the deadline stays
        assert budget.deadline == 3.0 + team.SEARCH_SECONDS and budget.out_of_time()
