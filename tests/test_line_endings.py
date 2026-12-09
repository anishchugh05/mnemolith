"""Line endings and personal blob hashes (server.blob_hash, lineends).

On Windows, git (core.autocrlf, Git for Windows' default, or .gitattributes) keeps a text file with CRLF in the
working copy and LF in its blob, so a hash of the raw bytes isn't git's blob. There blob_hash now hashes what git
stores; on Mac and Linux it stays the raw bytes' hash, byte for byte what it was at 394510a.

Windows is simulated by setting server.AS_GIT_STORES, and the Mac and Linux branch by clearing it, so both run on
every OS. git applies the same conversion rules everywhere once they're configured, so the Windows branch is
checked against real `git hash-object --path` on whatever machine runs this. Every file is written as bytes, so
the line endings are exactly the ones named. git's system and global config are switched off for each test.
"""
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from mnemolith import gitutil, lineends, mender, server, team

pytestmark = pytest.mark.skipif(not gitutil.usable(), reason="needs a usable git (not a Mac's shim without tools)")


@pytest.fixture(autouse=True)
def plain_git(tmp_path, monkeypatch):
    """git with no system or global config and no global or system attributes, and fresh lineends caches."""
    for k in list(os.environ):
        if k.startswith(("GIT_CONFIG", "GIT_ATTR")) or k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            monkeypatch.delenv(k)
    (tmp_path / "global.gitconfig").write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ATTR_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(lineends, "_settings", {})
    monkeypatch.setattr(lineends, "_failed", {})
    monkeypatch.setattr(lineends, "_rules", {})
    monkeypatch.setattr(server, "_hashes", {})
    monkeypatch.setattr(server, "_blobs_seen", set())
    monkeypatch.setattr(server, "_blob_check_failed", {})


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(server, "AS_GIT_STORES", True)


@pytest.fixture
def mac(monkeypatch):
    monkeypatch.setattr(server, "AS_GIT_STORES", False)


@pytest.fixture
def engine(monkeypatch):
    """An in-memory stand-in for the engine's memory commands, with each memory's history."""
    mems = {}

    def run_(*args):
        cmd = args[0]
        if cmd == "MEM.LIST":
            return [(m, d["status"], d["files"], d["text"]) for m, d in mems.items() if d["status"] == "active"]
        if cmd == "MEM.GET":
            d = mems.get(args[1])
            return None if d is None else [x for k, v in dict(d, id=args[1]).items() if k != "history"
                                           for x in (k, v)]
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


def git(root: Path, *args: str, stdin: bytes = None) -> str:
    return subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True,
                          check=True).stdout.decode("utf-8")


def repo(root: Path, autocrlf=None, attributes=None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    if autocrlf is not None:
        git(root, "config", "core.autocrlf", autocrlf)
    if attributes is not None:
        (root / ".gitattributes").write_bytes(attributes.encode())
    return root


def commit(root: Path, rel: str, data: bytes, message: str = "change") -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_bytes(data)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


def git_hashes(root: Path, rels) -> dict:
    """rel -> `git hash-object --path=rel`: the blob git would store for each file, filters and all."""
    out = git(root, "hash-object", "--stdin-paths", stdin="".join(f"{r}\n" for r in rels).encode())
    return dict(zip(rels, out.split()))


def raw(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def blob_hash_at_394510a(path: Path, stop=None) -> str:
    """server._blob_hash_settled and _blob_hash_now exactly as they were at 394510a, copied here rather than read
    with `git show 394510a:...`, because CI's checkout is shallow and has no 394510a in it."""
    for _ in range(server.HASH_ATTEMPTS):
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if isinstance(stop, server.ReadLimit) and not stop.spend(size):
                raise server.FileChanging(f"{path} changed size, and the search has no room to read it at its new size")
            h = hashlib.sha1(b"blob %d\0" % size)
            read = 0
            while read < size:
                chunk = f.read(min(server.HASH_CHUNK, size - read))
                if not chunk:
                    break
                read += len(chunk)
                h.update(chunk)
                if stop is not None and stop():
                    raise server.OutOfTime()
            if read != size or f.read(1):
                digest = ""
            else:
                digest = h.hexdigest()
        if digest:
            return digest
    raise server.FileChanging(f"{path} kept changing while it was hashed")


# Contents that cover git's conversion and its text check: lone CRs, NULs, mostly control bytes, a DOS end mark.
CONTENTS = {
    "lf.txt": b"one\ntwo\n",
    "crlf.txt": b"one\r\ntwo\r\n",
    "mixed.txt": b"one\r\ntwo\nthree\r\n",
    "binary.bin": b"PK\x03\x04\r\n\0\0data\r\n",
    "empty.txt": b"",
    "lone-cr.txt": b"one\rtwo\r\n",
    "no-newline.txt": b"one",
    "cr-at-end.txt": b"one\r\ntwo\r",
    "controls.txt": bytes(range(1, 8)) * 3 + b"\r\n",
    "eof-mark.txt": b"one\r\ntwo\r\n\x1a",
    "unicode.md": "café – naïve\r\n".encode("utf-8"),
}
AUTOCRLF = [None, "true", "false", "input"]
ATTRIBUTES = [None, "* text\n", "* -text\n", "* binary\n", "* eol=crlf\n", "* eol=lf\n", "* text=auto\n",
              "* text=auto eol=crlf\n", "*.txt text\n*.bin -text\n", "[attr]plain -text\n* plain\n",
              "* -text\n*.txt crlf\n", "* crlf=input\n"]
MATRIX = [(a, t) for a in AUTOCRLF for t in ATTRIBUTES]


def matrix_repo(tmp_path: Path, autocrlf, attributes) -> Path:
    root = repo(tmp_path / "r", autocrlf, attributes)
    for name, data in CONTENTS.items():
        (root / name).write_bytes(data)
    return root


# ---------- A. what the CRLF bug breaks today (AS_GIT_STORES off is the code before this change) ----------

def crlf_repo(tmp_path: Path) -> Path:
    """Git for Windows' default: core.autocrlf true, so CRLF in the working copy and LF in git."""
    return repo(tmp_path / "shop", autocrlf="true")


@pytest.mark.parametrize("on_windows", [False, True], ids=["raw-bytes", "as-git-stores"])
def test_an_unchanged_crlf_file_is_never_flagged_stale_on_one_machine(tmp_path, monkeypatch, engine, on_windows):
    monkeypatch.setattr(server, "AS_GIT_STORES", on_windows)
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\r\n')
    engine["m1"] = {"status": "active", "text": "The timeout is 30s", "files": server.link_files(["settings.txt"], root)}
    assert server.check_staleness("p", root) == [] and engine["m1"]["status"] == "active"
    assert "history" not in engine["m1"]
    (root / "settings.txt").write_bytes(b'timeout: "60s"\r\n')  # a real edit is still caught
    assert server.check_staleness("p", root) and engine["m1"]["reason"].startswith("settings.txt changed")


def test_before_the_fix_menders_old_version_view_finds_nothing_for_a_crlf_file(tmp_path, monkeypatch):
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\r\n')
    monkeypatch.setattr(server, "AS_GIT_STORES", False)
    saved = server.blob_hash(root / "settings.txt")
    assert saved == raw(b'timeout: "30s"\r\n') and mender.old_version(root, saved) is None
    monkeypatch.setattr(server, "AS_GIT_STORES", True)
    saved = server.blob_hash(root / "settings.txt")
    assert saved == git(root, "rev-parse", "HEAD:settings.txt").strip()
    assert mender.old_version(root, saved) == 'timeout: "30s"\n'


@pytest.mark.parametrize("on_windows", [False, True], ids=["raw-bytes", "as-git-stores"])
def test_before_the_fix_rules_drafts_and_change_evidence_are_lost(tmp_path, monkeypatch, on_windows):
    monkeypatch.setattr(server, "AS_GIT_STORES", on_windows)
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\r\n', "old")
    memory = {"id": "m1", "status": "stale", "text": "The timeout is 30s",
              "files": f"settings.txt@{server.blob_hash(root / 'settings.txt')}"}
    commit(root, "settings.txt", b'timeout: "60s"\r\n', "new")
    draft = mender.draft_with_rules(memory, root)
    evidence = mender.change_evidence(memory, root)
    if on_windows:
        assert draft["kind"] == "replace" and draft["text"] == "The timeout is 60s"
        assert evidence == [{"kind": "diff", "label": "settings.txt", "detail": '- timeout: "30s"\n+ timeout: "60s"'}]
    else:
        assert draft is None and evidence == []


@pytest.mark.parametrize("on_windows", [False, True], ids=["raw-bytes", "as-git-stores"])
def test_before_the_fix_a_committed_move_isnt_found_through_gits_index(tmp_path, monkeypatch, on_windows):
    monkeypatch.setattr(server, "AS_GIT_STORES", on_windows)
    root = crlf_repo(tmp_path)
    commit(root, "a.txt", b"alpha\r\nbeta\r\n")
    saved = server.blob_hash(root / "a.txt")
    (root / "docs").mkdir()
    git(root, "mv", "a.txt", "docs/renamed.txt")
    git(root, "commit", "-q", "-m", "move")
    assert mender.find_move(root, "a.txt", saved) == ("docs/renamed.txt" if on_windows else None)


@pytest.mark.parametrize("on_windows", [False, True], ids=["raw-bytes", "as-git-stores"])
def test_line_endings_changing_without_an_edit_flag_stale_only_with_raw_bytes(tmp_path, monkeypatch, engine,
                                                                               on_windows):
    # A file saved while it had LF (written by a tool, or before autocrlf was turned on), then checked out again
    # by git with CRLF: the same text git stores, other bytes.
    monkeypatch.setattr(server, "AS_GIT_STORES", on_windows)
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\n')
    engine["m1"] = {"status": "active", "text": "The timeout is 30s", "files": server.link_files(["settings.txt"], root)}
    (root / "settings.txt").write_bytes(b'timeout: "30s"\r\n')
    assert git(root, "diff") == ""  # git sees no change in what it stores
    stale = server.check_staleness("p", root)
    assert bool(stale) is (not on_windows)


def test_part_links_and_team_fingerprints_already_read_crlf_as_lf(tmp_path, monkeypatch, mac):
    root = crlf_repo(tmp_path)
    commit(root, "notes.md", b"# Setup\r\nRun make.\r\n\r\n# Other\r\nx\r\n")
    crlf = server.content_hashes(["notes.md#Setup"], root)["notes.md#Setup"]
    fingerprint = team.fingerprint(root / "notes.md")
    (root / "lf.md").write_bytes(b"# Setup\nRun make.\n\n# Other\nx\n")
    assert server.content_hashes(["lf.md#Setup"], root)["lf.md#Setup"] == crlf
    assert team.fingerprint(root / "lf.md") == fingerprint
    # so Mender finds a personal part link's version in history even with raw whole-file hashes
    (blob,) = [f.rsplit("@", 1)[1] for f in mender.rules_files(root, [("notes.md#Setup", crlf)], personal=True).split(",")]
    assert blob == git(root, "rev-parse", "HEAD:notes.md").strip()
    assert mender.old_version(root, blob).startswith("# Setup\nRun make.")


def test_binary_files_hash_as_git_stores_them_either_way(tmp_path, monkeypatch):
    root = crlf_repo(tmp_path)
    data = b"\x89PNG\r\n\x1a\n\0\0\r\n"
    (root / "logo.png").write_bytes(data)
    want = git_hashes(root, ["logo.png"])["logo.png"]
    for on_windows in (False, True):
        monkeypatch.setattr(server, "AS_GIT_STORES", on_windows)
        assert server.blob_hash(root / "logo.png") == raw(data) == want


# ---------- B. Mac and Linux: byte for byte what 394510a gave, for every file and setting ----------

@pytest.mark.parametrize("autocrlf, attributes", MATRIX)
def test_on_mac_and_linux_blob_hash_is_always_the_raw_bytes_hash(tmp_path, mac, engine, autocrlf, attributes):
    root = matrix_repo(tmp_path, autocrlf, attributes)
    for name, data in CONTENTS.items():
        assert server.blob_hash(root / name) == raw(data) == blob_hash_at_394510a(root / name), name
        assert server.file_hash(root / name) == raw(data), name
    # and check_staleness never rewrites a link: a raw hash is kept as it is, anything else is just a change
    engine["m1"] = {"status": "active", "text": "t", "files": server.link_files(list(CONTENTS), root)}
    files = engine["m1"]["files"]
    assert server.check_staleness("p", root) == [] and engine["m1"]["files"] == files and "history" not in engine["m1"]
    lf = raw(b"one\ntwo\n")  # what git stores for crlf.txt under autocrlf: never taken for its raw hash here
    engine["m2"] = {"status": "active", "text": "t", "files": f"crlf.txt@{lf}"}
    assert server.check_staleness("p", root) and engine["m2"]["files"] == f"crlf.txt@{lf}"
    assert [h[0] for h in engine["m2"]["history"]] == ["status"]


def test_on_mac_and_linux_a_big_file_and_a_plain_folder_keep_the_raw_hash(tmp_path, mac, monkeypatch):
    data = b"line\r\n" * 200_000  # over CACHE_MIN_SIZE, so stat_cached keeps it
    root = repo(tmp_path / "r", autocrlf="true")
    (root / "big.txt").write_bytes(data)
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / "big.txt").write_bytes(data)
    monkeypatch.setattr(server, "CACHE_SETTLE_SECONDS", -1)
    for target in (root / "big.txt", folder / "big.txt"):
        assert server.blob_hash(target) == server.blob_hash(target) == raw(data) == blob_hash_at_394510a(target)
    assert {k[0] for k in server._hashes} <= {"blob"}  # cached (where stat_cached caches) under the same kind as before


# ---------- B. Windows: what git stores, checked against git itself ----------

@pytest.mark.parametrize("autocrlf, attributes", MATRIX)
def test_on_windows_blob_hash_is_what_git_hash_object_gives(tmp_path, windows, autocrlf, attributes):
    root = matrix_repo(tmp_path, autocrlf, attributes)
    want = git_hashes(root, list(CONTENTS))
    got = {name: server.blob_hash(root / name) for name in CONTENTS}
    assert got == want


@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 7])
def test_a_crlf_split_between_chunks_is_still_read_as_one(tmp_path, windows, monkeypatch, chunk):
    monkeypatch.setattr(server, "HASH_CHUNK", chunk)
    # auto: converted only with no lone CR anywhere; *.dat is text, so converted even with lone CRs
    root = repo(tmp_path / "r", autocrlf="true", attributes="*.dat text\n")
    files = {"a.txt": b"ab\r\ncd\r\n\r\nef\r\n", "b.txt": b"\r\n" * 9 + b"x", "c.dat": b"x\r\ny\rz\r\r\n\r",
             "d.dat": b"\r\r\n\r\n\r"}
    for name, data in files.items():
        (root / name).write_bytes(data)
    want = git_hashes(root, list(files))
    assert all(want[name] != raw(data) for name, data in files.items())  # git converts every one of them
    assert {name: server.blob_hash(root / name) for name in files} == want


def test_attribute_files_at_every_level_are_read_as_git_reads_them(tmp_path, windows):
    root = repo(tmp_path / "r", autocrlf="false", attributes=(
        "# root\n*.txt text\n/top.dat text\ndocs/*.md -text\n**/gen/** text\n\"quoted name.txt\" -text\n"
        "[attr]keep -text\n*.keep keep\n*.TXT -text\n"))
    (root / "src" / "deep" / "gen").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "src" / ".gitattributes").write_bytes(b"*.txt -text\nlocal/*.dat text\n*.cfg eol=crlf\n")
    git(root, "config", "core.attributesFile", str(tmp_path / "global-attributes"))
    (tmp_path / "global-attributes").write_bytes(b"*.ini text\n*.txt -text\n")
    (root / ".git" / "info").mkdir(exist_ok=True)
    (root / ".git" / "info" / "attributes").write_bytes(b"src/override.txt text\n")
    data = b"x\r\ny\r\n"
    rels = ["a.txt", "top.dat", "src/top.dat", "docs/readme.md", "docs/sub/readme.md", "src/deep/gen/out.c",
            "quoted name.txt", "x.keep", "src/a.txt", "src/override.txt", "src/local/x.dat", "src/deep/x.cfg",
            "conf.ini", "src/deep/b.txt", "UPPER.TXT", "other.c"]
    for rel in rels:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    want = git_hashes(root, rels)
    got = {rel: server.blob_hash(root / rel) for rel in rels}
    assert got == want
    assert len(set(got.values())) == 2  # some converted, some not: the case is a real test


def test_on_windows_a_plain_folder_or_unusable_git_keeps_raw_bytes_and_runs_no_git(tmp_path, windows, monkeypatch):
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / "a.txt").write_bytes(b"a\r\n")
    root = repo(tmp_path / "r", autocrlf="true")
    (root / "a.txt").write_bytes(b"a\r\n")
    calls = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: calls.append(argv) or real(argv, *a, **k))
    assert server.blob_hash(folder / "a.txt") == raw(b"a\r\n") and calls == []
    monkeypatch.setattr(gitutil, "_usable", False)  # a repo where git can't run (gitutil.blocked)
    assert server.blob_hash(root / "a.txt") == raw(b"a\r\n") and calls == []
    monkeypatch.setattr(gitutil, "_usable", True)
    assert server.blob_hash(root / "a.txt") == raw(b"a\n")
    assert [c[1] for c in calls] == ["config"]


def test_on_windows_git_settings_are_asked_once_per_repo(tmp_path, windows, monkeypatch):
    roots = [repo(tmp_path / n, autocrlf="true") for n in ("one", "two")]
    calls = []
    real = gitutil.run
    monkeypatch.setattr(gitutil, "run", lambda *a, **k: calls.append(a) or real(*a, **k))
    for root in roots:
        for i in range(20):
            (root / f"f{i}.txt").write_bytes(b"x\r\n")
            assert server.blob_hash(root / f"f{i}.txt") == raw(b"x\n")
    assert len(calls) == 2


# ---------- B. Windows: hashes saved before the fix ----------

def test_on_windows_an_old_raw_crlf_hash_counts_as_unchanged_and_is_upgraded_once(tmp_path, windows, engine):
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\r\n')
    (root / "notes.md").write_bytes(b"notes\r\n")
    old = f"settings.txt@{raw(open(root / 'settings.txt', 'rb').read())},notes.md@{raw(b'notes' + bytes([13, 10]))}"
    engine["m1"] = {"status": "active", "text": "The timeout is 30s", "files": old + ",loose.txt"}
    assert server.check_staleness("p", root) == [] and engine["m1"]["status"] == "active"
    now = git_hashes(root, ["settings.txt", "notes.md"])
    assert engine["m1"]["files"] == f"settings.txt@{now['settings.txt']},notes.md@{now['notes.md']},loose.txt"
    assert engine["m1"]["history"] == [("re-linked", engine["m1"]["files"],
                                        "settings.txt and notes.md are now hashed as git stores them; unchanged")]
    assert server.check_staleness("p", root) == [] and len(engine["m1"]["history"]) == 1  # once
    assert mender.old_version(root, now["settings.txt"]) == 'timeout: "30s"\n'
    (root / "settings.txt").write_bytes(b'timeout: "60s"\r\n')  # then a real edit is flagged
    assert server.check_staleness("p", root) and engine["m1"]["status"] == "stale"


def test_on_windows_an_old_raw_hash_of_an_edited_file_is_flagged_not_upgraded(tmp_path, windows, engine):
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\r\n')
    engine["m1"] = {"status": "active", "text": "t", "files": f"settings.txt@{raw(b'other' + bytes([13, 10]))}"}
    assert server.check_staleness("p", root) and engine["m1"]["status"] == "stale"
    assert [h[0] for h in engine["m1"]["history"]] == ["status"]


def test_on_windows_a_moved_file_with_an_old_raw_hash_is_still_found(tmp_path, windows):
    root = crlf_repo(tmp_path)
    data = b"alpha\r\nbeta\r\n"
    commit(root, "a.txt", data)
    (root / "a.txt").rename(root / "renamed.txt")
    assert server.moved_to("a.txt", raw(data), root) == "renamed.txt"
    assert server.what_happened("a.txt", raw(data), "missing", root) == "a.txt moved to renamed.txt"


# ---------- Windows: git failing for a moment (review finding 1) ----------

def flaky_git_config(monkeypatch, failure):
    """gitutil.run whose first `git config` fails (`failure`: an exception to raise, or an exit code); every git
    call is recorded by its subcommand."""
    calls, real = [], gitutil.run

    def run(cwd, *args, **kwargs):
        calls.append(args[0])
        if args[0] == "config" and calls.count("config") == 1:
            if isinstance(failure, Exception):
                raise failure
            return subprocess.CompletedProcess(["git", *args], failure, b"", b"fatal: boom")
        return real(cwd, *args, **kwargs)
    monkeypatch.setattr(gitutil, "run", run)
    return calls


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["git"], 5), 128], ids=["timeout", "exit-code"])
def test_on_windows_a_failed_git_config_is_never_kept_and_flags_nothing(tmp_path, windows, engine, monkeypatch,
                                                                         failure):
    # the reviewer's case: core.autocrlf true, a CRLF file saved as git stores it, and git's first call times out
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\r\n')
    lf = git(root, "rev-parse", "HEAD:settings.txt").strip()
    engine["m1"] = {"status": "active", "text": "The timeout is 30s", "files": f"settings.txt@{lf}"}
    calls = flaky_git_config(monkeypatch, failure)
    assert server.check_staleness("p", root) == [] and engine["m1"]["status"] == "active"  # no false stale
    assert "history" not in engine["m1"]  # and nothing rewritten
    assert lineends.rule(root / "settings.txt") == lineends.UNKNOWN
    assert calls.count("config") == 1  # not asked again within RETRY_SECONDS
    monkeypatch.setattr(lineends, "RETRY_SECONDS", 0.0)
    assert server.blob_hash(root / "settings.txt") == lf and calls.count("config") == 2  # asked again: right
    assert server.blob_hash(root / "settings.txt") == lf and calls.count("config") == 2  # and then kept


def test_on_windows_git_answering_that_nothing_is_set_is_kept(tmp_path, windows, monkeypatch):
    root = repo(tmp_path / "shop")  # no core.autocrlf, ignorecase or attributesFile: `git config` exits 1
    commit(root, "a.txt", b"x\r\n")
    calls = counting_git(monkeypatch)
    assert lineends.rule(root / "a.txt") == lineends.RAW and lineends.rule(root / "a.txt") == lineends.RAW
    assert calls.count("config") == 1


def test_on_windows_a_real_edit_is_still_flagged_while_git_is_failing(tmp_path, windows, engine, monkeypatch):
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\r\n')
    lf = git(root, "rev-parse", "HEAD:settings.txt").strip()
    engine["m1"] = {"status": "active", "text": "The timeout is 30s", "files": f"settings.txt@{lf}"}
    (root / "settings.txt").write_bytes(b'timeout: "60s"\r\n')
    flaky_git_config(monkeypatch, subprocess.TimeoutExpired(["git"], 5))
    assert server.check_staleness("p", root) and engine["m1"]["status"] == "stale"


# ---------- Windows: CRLF already in git's index (review finding 2) ----------

def crlf_in_the_index(tmp_path) -> Path:
    """A file committed with CRLF (autocrlf off), then autocrlf turned on: git keeps CRLF for it (convert.c,
    has_crlf_in_index), so its blob is the raw bytes' hash, not the LF one."""
    root = repo(tmp_path / "shop", autocrlf="false")
    commit(root, "a.txt", b"x\r\ny\r\n", "crlf in the blob")
    git(root, "config", "core.autocrlf", "true")
    return root


def counting_git(monkeypatch):
    calls, real = [], gitutil.run
    monkeypatch.setattr(gitutil, "run", lambda cwd, *a, **k: calls.append(a[0]) or real(cwd, *a, **k))
    return calls


def test_crlf_in_the_index_is_kept_by_git(tmp_path):
    # the case itself, from git: `git add` stores the raw bytes, though hash-object (no index) would convert them
    root = crlf_in_the_index(tmp_path)
    (root / "a.txt").write_bytes(b"x\r\ny\r\nz\r\n")
    git(root, "add", "a.txt")
    assert git(root, "ls-files", "-s", "a.txt").split()[1] == raw(b"x\r\ny\r\nz\r\n")
    assert git_hashes(root, ["a.txt"])["a.txt"] == raw(b"x\ny\nz\n")


def test_on_windows_a_link_to_a_file_with_crlf_in_the_index_saves_the_blob_git_has(tmp_path, windows, monkeypatch):
    root = crlf_in_the_index(tmp_path)
    head = git(root, "rev-parse", "HEAD:a.txt").strip()
    assert head == raw(b"x\r\ny\r\n") and server.blob_hash(root / "a.txt") != head  # blob_hash alone can't tell
    calls = counting_git(monkeypatch)
    assert server.link_files(["a.txt"], root) == f"a.txt@{head}"
    assert calls.count("cat-file") == 1
    assert mender.old_version(root, head) == "x\ny\n"  # Mender's old-version view finds it (shown with LF)


def test_on_windows_a_link_to_a_converted_file_still_saves_the_lf_blob(tmp_path, windows, monkeypatch):
    root = crlf_repo(tmp_path)
    commit(root, "a.txt", b"x\r\ny\r\n")
    head = git(root, "rev-parse", "HEAD:a.txt").strip()
    assert head == raw(b"x\ny\n") and server.link_files(["a.txt"], root) == f"a.txt@{head}"


def test_on_windows_a_file_with_crlf_in_the_index_is_unchanged_and_its_hash_is_kept(tmp_path, windows, engine,
                                                                                    monkeypatch):
    root = crlf_in_the_index(tmp_path)
    head = git(root, "rev-parse", "HEAD:a.txt").strip()
    engine["m1"] = {"status": "active", "text": "t", "files": f"a.txt@{head}"}  # saved before, or by link_files
    calls = counting_git(monkeypatch)
    assert server.check_staleness("p", root) == [] and "history" not in engine["m1"]  # kept, not "upgraded"
    assert server.check_staleness("p", root) == [] and engine["m1"]["files"] == f"a.txt@{head}"
    assert calls.count("cat-file") == 1  # one process for the file, not one per check
    (root / "a.txt").rename(root / "b.txt")
    assert server.moved_to("a.txt", head, root) == "b.txt"
    assert server.what_happened("a.txt", head, "missing", root) == "a.txt moved to b.txt"
    (root / "b.txt").rename(root / "a.txt")
    (root / "a.txt").write_bytes(b"x\r\nchanged\r\n")  # a real edit is still flagged
    assert server.check_staleness("p", root) and engine["m1"]["status"] == "stale"


def test_on_windows_a_committed_move_of_a_file_with_crlf_in_the_index_is_found(tmp_path, windows):
    root = crlf_in_the_index(tmp_path)
    saved = server.link_files(["a.txt"], root).split("@")[1]
    git(root, "mv", "a.txt", "b.txt")
    git(root, "commit", "-q", "-m", "move")
    assert mender.find_move(root, "a.txt", saved) == "b.txt"


def test_on_mac_and_linux_saving_a_link_never_asks_git(tmp_path, mac, monkeypatch):
    root = crlf_in_the_index(tmp_path)
    calls = counting_git(monkeypatch)
    assert server.link_files(["a.txt"], root) == f"a.txt@{raw(b'x' + bytes([13, 10]) + b'y' + bytes([13, 10]))}"
    assert calls == []


# ---------- Fix round 2: config files git really read, quoted and "**" patterns, unreadable attributes ----------

def test_on_windows_autocrlf_in_an_included_config_file_is_followed_when_it_changes(tmp_path, windows):
    root = repo(tmp_path / "shop")
    commit(root, "a.txt", b"x\r\ny\r\n")
    included = tmp_path / "shared" / "line-endings.cfg"
    git(root, "config", "include.path", str(included))  # not there yet: an include git skips
    assert server.blob_hash(root / "a.txt") == raw(b"x\r\ny\r\n")
    included.parent.mkdir()
    included.write_bytes(b"[core]\n\tautocrlf = true\n")
    assert server.blob_hash(root / "a.txt") == raw(b"x\ny\n") == git_hashes(root, ["a.txt"])["a.txt"]
    included.write_bytes(b"[core]\n\tautocrlf = false\n")
    assert server.blob_hash(root / "a.txt") == raw(b"x\r\ny\r\n") == git_hashes(root, ["a.txt"])["a.txt"]


def test_on_windows_an_include_if_with_a_relative_path_and_a_nested_include_are_followed(tmp_path, windows):
    root = repo(tmp_path / "shop")
    commit(root, "a.txt", b"x\r\ny\r\n")
    (tmp_path / "outer.cfg").write_bytes(b"[include]\n\tpath = inner.cfg\n")  # relative to outer.cfg's folder
    (tmp_path / "inner.cfg").write_bytes(b"[core]\n\tautocrlf = false\n")
    git(root, "config", f"includeIf.gitdir:{root.resolve().as_posix()}/.path", str(tmp_path / "outer.cfg"))
    assert server.blob_hash(root / "a.txt") == raw(b"x\r\ny\r\n") == git_hashes(root, ["a.txt"])["a.txt"]
    (tmp_path / "inner.cfg").write_bytes(b"[core]\n\tautocrlf = true\n")
    assert server.blob_hash(root / "a.txt") == raw(b"x\ny\n") == git_hashes(root, ["a.txt"])["a.txt"]


def test_on_windows_autocrlf_in_the_worktree_config_is_followed_when_it_changes(tmp_path, windows):
    root = repo(tmp_path / "shop")
    commit(root, "a.txt", b"x\r\ny\r\n")
    git(root, "config", "extensions.worktreeConfig", "true")
    assert server.blob_hash(root / "a.txt") == raw(b"x\r\ny\r\n")
    git(root, "config", "--worktree", "core.autocrlf", "true")
    assert server.blob_hash(root / "a.txt") == raw(b"x\ny\n") == git_hashes(root, ["a.txt"])["a.txt"]
    git(root, "config", "--worktree", "core.autocrlf", "false")
    assert server.blob_hash(root / "a.txt") == raw(b"x\r\ny\r\n") == git_hashes(root, ["a.txt"])["a.txt"]


CAFE = "café.txt"
PATTERNS = {  # an attributes line -> files to compare with git; "text" under autocrlf false converts only matches
    "**/**/x.txt text": ["x.txt", "a/x.txt", "a/b/x.txt", "y.txt"],
    "a/**/**/x.txt text": ["a/x.txt", "a/b/c/x.txt", "x.txt", "b/a/x.txt"],
    "**/**/a/**/**/x.txt text": ["a/x.txt", "b/a/c/x.txt", "x.txt", "a.txt"],
    "**/** text": ["x.txt", "a/x.txt"],
    "**/a/** text": ["a/x.txt", "b/a/c/x.txt", "x.txt"],
    "a/**/** text": ["a/x.txt", "a/b/x.txt", "x.txt"],
    "/**/x.txt text": ["x.txt", "a/x.txt", "y.txt"],
    '"caf\\303\\251.txt" text': [CAFE, "cafe.txt"],
    '"\\143af\\303\\251.txt" text': [CAFE, "cafe.txt"],
    '"a b\\t\\303\\251.txt" text': ["a b\té.txt", "a b.txt"],
    '"bad\\q.txt" text': ['"badq.txt"', "bad\\q.txt", "badq.txt"],  # not valid C quoting: read as written
    '"unclosed.txt text': ['"unclosed.txt', "unclosed.txt"],
    '"\\443.txt" text': ['"443.txt"', "#.txt"],  # \4xx isn't an octal escape to git: read as written
    # round 3: bracket expressions as git's wildmatch reads them
    "[[:alpha:]].txt text": ["a.txt", "1.txt", "_.txt"],
    "[[:digit:]x].txt text": ["7.txt", "x.txt", "y.txt"],
    "[[:upper:]].txt text": ["B.txt", "1.txt"],
    "[[:lower:]].txt text": ["c.txt", "2.txt"],
    "[[:alnum:]]-[[:punct:]].txt text": ["a-_.txt", "a-b.txt", "_-_.txt"],
    "[[:space:]]x.txt text": [" x.txt", "ax.txt"],
    "[[:xdigit:]].txt text": ["f.txt", "g.txt"],
    "[[:graph:]][[:print:]].txt text": ["ab.txt", "a .txt", " a.txt"],
    "[[:blank:]]y.txt text": [" y.txt", "zy.txt"],
    "[!a-c].txt text": ["a.txt", "d.txt"],
    "[^a-c].txt text": ["b.txt", "e.txt"],
    "[]a].txt text": ["].txt", "a.txt", "b.txt"],
    "[!]a].txt text": ["].txt", "a.txt", "b.txt"],
    "[a-].txt text": ["-.txt", "a.txt", "b.txt"],
    "[-a].txt text": ["-.txt", "a.txt", "b.txt"],
    "[a-c-e].txt text": ["b.txt", "d.txt", "e.txt", "-.txt"],
    "[[:alpha].txt text": ["a.txt", "[.txt", "b.txt"],
    "[\\]].txt text": ["].txt", "a.txt"],
    "[a/]x.txt text": ["ax.txt", "x.txt"],
    # a range that runs backwards adds nothing, but its first character was already one of the set: only z.txt
    "[z-a].txt text": ["a.txt", "z.txt", "m.txt"],
    "*.md text\n[a-a-z].txt text": ["b.md", "a.txt", "-.txt", "m.txt"],
}
NOTHING_MATCHES = {  # lines git gives up on: nothing converts, and hashing other files never crashes
    "[[:bogus:]].txt text": ["a.txt", "b.txt"],
    "[ab.txt text": ["[ab.txt", "a.txt"],
    "x\\ text": ["x", "x.txt"],
    "[\\ text": ["a", "[.txt"],
    "[[:alpha:].txt text": ["a.txt", "[.txt"],
}


@pytest.mark.parametrize("line", list(PATTERNS))
def test_on_windows_quoted_and_double_star_patterns_match_as_git_matches_them(tmp_path, windows, line):
    want = compared_with_git(tmp_path, line, PATTERNS[line])
    assert raw(b"x\ny\n") in want.values()  # each case converts something: it really tests the pattern


@pytest.mark.parametrize("line", list(NOTHING_MATCHES))
def test_on_windows_a_pattern_git_gives_up_on_matches_nothing_and_never_crashes(tmp_path, windows, line):
    want = compared_with_git(tmp_path, line, NOTHING_MATCHES[line])
    assert set(want.values()) == {raw(b"x\r\ny\r\n")}  # git converted none of them


def compared_with_git(tmp_path, line, rels):
    """Writes each file (CRLF) under a repo whose only attributes line is `line`, autocrlf off, and checks that
    blob_hash gives what git stores for each. Returns git's hashes."""
    if os.name == "nt" and any(c in rel for rel in rels for c in "\t\\\":*?<>|"):
        pytest.skip("not a name Windows allows")
    root = repo(tmp_path / "r", autocrlf="false", attributes=line + "\n")
    for rel in rels:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"x\r\ny\r\n")
    # one hash-object per file: --stdin-paths would C-unquote a name that starts with a quote
    want = {rel: git(root, "hash-object", f"--path={rel}", "--", rel).strip() for rel in rels}
    assert {rel: server.blob_hash(root / rel) for rel in rels} == want
    return want


def test_on_windows_a_folder_named_gitattributes_is_no_attributes_file_as_in_git(tmp_path, windows):
    root = repo(tmp_path / "shop", autocrlf="true")
    (root / ".gitattributes").mkdir()
    (root / ".gitattributes" / "x").write_bytes(b"")
    (root / "a.txt").write_bytes(b"x\r\ny\r\n")
    assert lineends.rule(root / "a.txt") == lineends.AUTO
    assert server.blob_hash(root / "a.txt") == git_hashes(root, ["a.txt"])["a.txt"] == raw(b"x\ny\n")


def test_on_windows_an_old_raw_hash_whose_second_read_fails_is_left_for_the_next_check(tmp_path, windows, engine,
                                                                                       monkeypatch):
    root = crlf_repo(tmp_path)
    commit(root, "settings.txt", b'timeout: "30s"\r\n')
    old = raw(b'timeout: "30s"\r\n')
    engine["m1"] = {"status": "active", "text": "t", "files": f"settings.txt@{old}"}

    def unreadable_raw(path, stop=None):
        raise PermissionError(13, "Permission denied", str(path))
    monkeypatch.setattr(server, "raw_blob_hash", unreadable_raw)  # blob_hash itself (the LF form) still reads
    assert server.check_staleness("p", root) == [] and "history" not in engine["m1"]


def unreadable(monkeypatch, name):
    real = Path.read_bytes

    def read_bytes(self):
        if self.name == name:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def test_on_windows_an_attributes_file_that_cant_be_read_is_unknown_and_flags_nothing(tmp_path, windows, engine,
                                                                                       monkeypatch):
    root = repo(tmp_path / "shop", autocrlf="true", attributes="*.txt -text\n")  # git keeps the CRLF
    commit(root, "a.txt", b"x\r\ny\r\n")
    head = git(root, "rev-parse", "HEAD:a.txt").strip()
    assert head == raw(b"x\r\ny\r\n") == server.blob_hash(root / "a.txt")
    (root / "b.txt").write_bytes(b"x\r\nz\r\n")
    engine["m1"] = {"status": "active", "text": "t", "files": server.link_files(["a.txt", "b.txt"], root)}
    lineends._rules.clear()
    unreadable(monkeypatch, ".gitattributes")
    assert lineends.rule(root / "a.txt") == lineends.UNKNOWN  # never read as "no attributes", so never converted
    assert server.check_staleness("p", root) == [] and "history" not in engine["m1"]
    (root / "a.txt").write_bytes(b"x\r\nchanged\r\n")  # a real edit is still flagged
    assert server.check_staleness("p", root) and engine["m1"]["status"] == "stale"


def test_an_attributes_file_that_isnt_there_is_no_attributes(tmp_path, windows):
    root = repo(tmp_path / "shop", autocrlf="true")
    commit(root, "a.txt", b"x\r\ny\r\n")
    assert lineends.rule(root / "a.txt") == lineends.AUTO  # no .gitattributes, no info/attributes, no global one


def test_on_windows_an_include_on_one_branch_is_followed_when_the_branch_changes(tmp_path, windows):
    root = repo(tmp_path / "shop")
    commit(root, "a.txt", b"x\r\ny\r\n")
    (tmp_path / "feature.cfg").write_bytes(b"[core]\n\tautocrlf = true\n")
    git(root, "config", "includeIf.onbranch:feature.path", str(tmp_path / "feature.cfg"))
    assert server.blob_hash(root / "a.txt") == raw(b"x\r\ny\r\n") == git_hashes(root, ["a.txt"])["a.txt"]
    git(root, "checkout", "-q", "-b", "feature")
    assert server.blob_hash(root / "a.txt") == raw(b"x\ny\n") == git_hashes(root, ["a.txt"])["a.txt"]
