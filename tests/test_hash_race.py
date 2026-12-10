"""A file that changes while it's hashed: blob_hash reads it again, chunked and stop-checked, at most HASH_ATTEMPTS
times, and never whole. A file that keeps changing raises FileChanging: a moved-file search skips it, and a
staleness check leaves its memory alone until the next check.

These need no engine, no Java and no network: the engine is an in-memory stand-in, the files are in tmp_path, and
config.HOME is a tmp folder. Run with `python -m pytest tests`.
"""
import builtins
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from mnemolith import config, server, team


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    monkeypatch.setattr(server, "HASH_CHUNK", 1000)
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail(f"read {self} whole"))  # (b), in every test
    return tmp_path


def changing(monkeypatch, path: Path, times: int) -> list:
    """Stands in a writer for `path`: during each of its first `times` reads (opens, as blob_hash makes them),
    100 bytes are appended after the first chunk, between fstat and the end of the read. Returns the list of
    opens, so a test can count the reads."""
    opens = []
    real_open = builtins.open

    class Growing:
        def __init__(self, f):
            self.f, self.grown = f, False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def fileno(self):
            return self.f.fileno()

        def read(self, n=-1):
            chunk = self.f.read(n)
            if not self.grown and len(opens) <= times:
                self.grown = True
                with real_open(path, "ab") as w:
                    w.write(os.urandom(100))
            return chunk

    def fake_open(file, mode="r", *args, **kwargs):
        f = real_open(file, mode, *args, **kwargs)
        if Path(file) != path:
            return f
        opens.append(file)
        return Growing(f)

    monkeypatch.setattr(server, "open", fake_open, raising=False)
    return opens


def git_hash(path: Path) -> str:
    return subprocess.run(["git", "hash-object", str(path)], capture_output=True, text=True, check=True, encoding="utf-8").stdout.strip()


def test_a_file_that_settles_on_the_second_read_gets_the_hash_of_its_final_bytes(home, monkeypatch):  # (a), (b)
    f = home / "report.pdf"
    f.write_bytes(os.urandom(2500))
    opens = changing(monkeypatch, f, times=1)
    got = server.blob_hash(f)
    assert len(opens) == 2  # the first read saw it grow; the second was stable
    with open(f, "rb") as r:
        data = r.read()
    assert len(data) == 2600
    assert got == hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == git_hash(f)


def test_a_file_that_keeps_changing_raises_file_changing_after_three_reads(home, monkeypatch):  # (c), (b)
    f = home / "busy.pdf"
    f.write_bytes(os.urandom(2500))
    opens = changing(monkeypatch, f, times=99)
    with pytest.raises(server.FileChanging):
        server.blob_hash(f)
    assert len(opens) == server.HASH_ATTEMPTS == 3
    assert isinstance(server.FileChanging("x"), OSError)


def test_a_search_skips_a_file_that_keeps_changing_and_finds_the_next_one(home, monkeypatch):  # (c)
    busy, match = home / "a" / "notes.pdf", home / "b" / "notes.pdf"
    for p in (busy, match):
        p.parent.mkdir()
    data = os.urandom(3000)
    busy.write_bytes(os.urandom(2500))
    match.write_bytes(data)
    saved = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    opens = changing(monkeypatch, busy, times=99)
    budget = team.SearchBudget()
    assert team.same_contents(home, ["a/notes.pdf", "b/notes.pdf"], saved, server.blob_hash, budget) == "b/notes.pdf"
    assert len(opens) == 3


def test_re_reads_are_charged_to_the_search_byte_budget(home, monkeypatch):
    f = home / "busy.pdf"
    f.write_bytes(os.urandom(2500))
    opens = changing(monkeypatch, f, times=99)
    budget = team.SearchBudget()
    budget.big_bytes = 2600 + 2700 - 1  # room for the second read (2,600 bytes), not the third (2,700)
    with pytest.raises(server.FileChanging):
        server.blob_hash(f, stop=budget.read_limit(2500))  # the first read, at the checked 2,500 bytes, is free
    # The third read was charged with the fstat of the file it opened (2,700 bytes), refused, and read nothing.
    assert len(opens) == 3 and budget.big_bytes == 2700 - 1


def test_stop_during_a_re_read_raises_out_of_time(home, monkeypatch):  # (d)
    f = home / "report.pdf"
    f.write_bytes(os.urandom(2500))
    opens = changing(monkeypatch, f, times=99)
    with pytest.raises(server.OutOfTime):
        server.blob_hash(f, stop=lambda: len(opens) >= 2)  # out of time once the second read has started
    assert len(opens) == 2


def test_a_file_that_keeps_changing_is_not_missing_and_its_memory_is_not_flagged(home, monkeypatch):  # (e)
    f = home / "plan.pdf"
    f.write_bytes(os.urandom(2500))
    link = f"plan.pdf@{server.blob_hash(f)}"
    mems = {"m1": {"status": "active", "files": link, "text": "The plan is in plan.pdf"}}

    def run(*args):
        if args[0] == "MEM.LIST":
            return [(m, d["status"], d["files"], d["text"]) for m, d in mems.items() if d["status"] == "active"]
        if args[0] == "MEM.STATUS":
            mems[args[1]]["status"] = args[2]
            return "OK"
        raise AssertionError(args)

    monkeypatch.setattr(server, "run", run)
    changing(monkeypatch, f, times=99)
    assert server.content_hashes(["plan.pdf"], home, changing=True) == {"plan.pdf": server.CHANGING}
    # other callers: a file being written may well be there, so it's never "missing" (false-deleted fix)
    assert server.content_hashes(["plan.pdf"], home) == {"plan.pdf": server.UNREADABLE}
    assert server.check_staleness("notes", home) == [] and mems["m1"]["status"] == "active"
    monkeypatch.setattr(server, "open", builtins.open)  # the writer is done: the next check decides
    assert server.check_staleness("notes", home) and mems["m1"]["status"] == "stale"


def test_a_failed_hash_is_never_cached(home, monkeypatch):
    f = home / "big.pdf"
    f.write_bytes(os.urandom(server.CACHE_MIN_SIZE + 10))
    old = f.stat().st_mtime - 60
    os.utime(f, (old, old))
    monkeypatch.setattr(server, "CACHE_SETTLE_SECONDS", -1e9)  # ctime is now; let the cache take it anyway
    monkeypatch.setattr(server, "_hashes", {})
    changing(monkeypatch, f, times=99)
    with pytest.raises(server.FileChanging):
        server.blob_hash(f)
    assert server._hashes == {}


# ---------- fix round 1: a file being written is never saved with a made-up hash ----------

BUSY = "Not saved: plan.pdf is being written right now; try again in a moment. Nothing changed."


@pytest.fixture
def stale_memory(home, monkeypatch):
    """m1, stale, linked to plan.pdf as it was saved; the engine is an in-memory stand-in that fails on any write."""
    f = home / "plan.pdf"
    f.write_bytes(os.urandom(2500))
    mems = {"m1": {"status": "stale", "text": "The plan is in plan.pdf", "project": "notes",
                   "files": f"plan.pdf@{server.blob_hash(f)}"}}

    def run(*args):
        if args[0] == "MEM.GET":
            d = mems.get(args[1])
            return None if d is None else [x for k, v in dict(d, id=args[1]).items() for x in (k, v)]
        raise AssertionError(f"nothing may be written: {args}")

    monkeypatch.setattr(server, "run", run)
    monkeypatch.setattr(server, "repo_root", lambda: home)
    monkeypatch.setattr(server, "project_name", lambda: "notes")
    monkeypatch.setattr(server, "root_for_save", lambda: None)
    monkeypatch.setattr(server, "_in_project", lambda m: True)
    changing(monkeypatch, f, times=99)
    return mems


def test_link_files_refuses_a_file_that_keeps_changing(stale_memory, home):
    with pytest.raises(server.FileBusy) as e:
        server.link_files(["plan.pdf"], home)
    assert str(e.value) == BUSY


def test_remember_is_refused_and_stores_nothing(stale_memory, monkeypatch):
    monkeypatch.setattr(server, "embed", lambda *a, **k: ["0"])
    monkeypatch.setattr(server, "add_memory", lambda *a, **k: pytest.fail("a refused fact shouldn't be stored"))
    assert server.remember("The plan is in plan.pdf", files=["plan.pdf"]) == BUSY


def test_confirm_is_refused_and_changes_nothing(stale_memory, home, monkeypatch):
    from mnemolith import ui
    before = dict(stale_memory["m1"])
    with pytest.raises(server.FileBusy):
        server.confirm("m1", home)
    assert server.confirm_memory("m1") == BUSY  # not "no longer exists": the file is there
    monkeypatch.setattr(ui, "repo_for", lambda p: home)
    with pytest.raises(ui.ApiError) as e:
        ui.api_confirm({}, {"id": "m1"})
    assert e.value.status == 409 and str(e.value) == BUSY
    assert stale_memory["m1"] == before


def test_dashboard_retire_with_a_new_fact_is_refused(stale_memory, home, monkeypatch):
    from mnemolith import ui
    monkeypatch.setattr(ui, "repo_for", lambda p: home)
    monkeypatch.setattr(server, "add_memory", lambda *a, **k: pytest.fail("a refused fact shouldn't be stored"))
    with pytest.raises(ui.ApiError) as e:
        ui.api_retire({}, {"id": "m1", "replacement": "The plan is in plan2.pdf"})
    assert e.value.status == 409 and str(e.value) == BUSY


def test_mender_drafts_nothing_while_a_linked_file_is_being_written(stale_memory, home, monkeypatch):
    from mnemolith import mender
    memory = dict(stale_memory["m1"], id="m1")
    # Read as "missing", plan.pdf would be looked for as moved and drafted as deleted (and dropped from the links).
    monkeypatch.setattr(mender, "find_move", lambda *a: pytest.fail("a file being written isn't gone"))
    assert mender.draft_with_rules(memory, home) is None  # no draft now; the next refresh tries again


def test_confirm_never_looks_for_a_move_of_a_file_being_written(stale_memory, home, monkeypatch):
    # A byte-identical copy of plan.pdf as it was saved, which a move search would match (and re-link m1 to).
    saved = stale_memory["m1"]["files"]
    with open(home / "plan.pdf", "rb") as r:
        data = r.read()
    (home / "copy").mkdir()
    (home / "copy" / "plan.pdf").write_bytes(data)
    assert f"plan.pdf@{hashlib.sha1(b'blob %d' % len(data) + bytes(1) + data).hexdigest()}" == saved
    monkeypatch.setattr(server, "moved_to", lambda *a: pytest.fail("a file being written isn't gone"))
    with pytest.raises(server.FileBusy):
        server.confirm("m1", home)
    assert stale_memory["m1"]["files"] == saved


# ---------- fix round 3: a file that grows between a search's stat and its open ----------

def grows_before_open(monkeypatch, path: Path, extra: int) -> list:
    """Stands in a writer that adds `extra` bytes to `path` after a search stat'ed it and before the hash opens it
    (blob_hash or fingerprint). Returns [bytes read from path], counted across every open."""
    got = [0]
    real_open = builtins.open

    class Counting:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def fileno(self):
            return self.f.fileno()

        def read(self, n=-1):
            chunk = self.f.read(n)
            got[0] += len(chunk)
            return chunk

    def fake_open(file, mode="r", *args, **kwargs):
        if Path(file) != path:
            return real_open(file, mode, *args, **kwargs)
        with real_open(path, "ab") as w:
            w.write(bytes(extra))
        return Counting(real_open(file, mode, *args, **kwargs))

    monkeypatch.setattr(server, "open", fake_open, raising=False)
    monkeypatch.setattr(team, "open", fake_open, raising=False)
    return got


@pytest.mark.parametrize("same", [server.blob_hash, team.fingerprint])
def test_a_big_candidate_that_grows_before_it_is_opened_is_not_read(home, monkeypatch, same):
    monkeypatch.setattr(team, "MAX_MOVE_SIZE", 1000)
    big, match = home / "a" / "notes.pdf", home / "b" / "notes.pdf"
    for p in (big, match):
        p.parent.mkdir()
    big.write_bytes(os.urandom(2000))  # over MAX_MOVE_SIZE: 2,000 bytes are charged when it's stat'ed
    match.write_bytes(b"the moved file")
    saved = same(match)
    got = grows_before_open(monkeypatch, big, extra=100_000)
    budget = team.SearchBudget()
    budget.big_bytes = 2500  # room for the 2,000 checked, not for the 100,000 it grew by
    assert team.same_contents(home, ["a/notes.pdf", "b/notes.pdf"], saved, same, budget) == "b/notes.pdf"
    assert got[0] == 0 and budget.big_bytes == 500  # refused before reading; only the checked 2,000 charged


@pytest.mark.parametrize("same", [server.blob_hash, team.fingerprint])
def test_a_small_candidate_that_grows_before_it_is_opened_is_read_only_if_charged(home, monkeypatch, same):
    monkeypatch.setattr(team, "MAX_MOVE_SIZE", 1000)
    small = home / "notes.md"
    small.write_bytes(bytes(500))  # under MAX_MOVE_SIZE: its checked 500 bytes cost nothing, as before
    got = grows_before_open(monkeypatch, small, extra=100_000)
    budget = team.SearchBudget()
    budget.big_bytes = 50_000  # can't cover the 100,000 it grew by
    assert team.same_contents(home, ["notes.md"], "0" * 40, same, budget) is None
    assert got[0] == 0 and budget.big_bytes == 50_000
    small.write_bytes(bytes(500))
    got = grows_before_open(monkeypatch, small, extra=100_000)
    budget.big_bytes = 1_000_000  # room for the growth: it's read, and only the growth is charged
    assert team.same_contents(home, ["notes.md"], "0" * 40, same, budget) is None
    assert got[0] == 100_500 and budget.big_bytes == 1_000_000 - 100_000
