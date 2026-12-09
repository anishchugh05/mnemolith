"""Folder mode: Mnemolith in a plain folder (no git repo). The project folder is the nearest folder added to
Mnemolith, files are listed by a bounded walk, moved files (big documents too) are found, and Claude Desktop gets
the folder chosen at setup. Git repos keep their exact behaviour.

These need no engine, no Java and no network: the engine is an in-memory stand-in, the folders are in tmp_path, and
config.HOME is a tmp folder. Run with `python -m pytest tests`.
"""
import argparse
import builtins
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mnemolith import cli, config, connect, engine, mender, repos, server, team

PDF = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n\x00\x01\x02"
DOCX = b"PK\x03\x04\x14\x00\x06\x00word/document.xml\x00\x00\x8a\x91"
XLSX = b"PK\x03\x04\x14\x00\x06\x00xl/workbook.xml\x00\x00\x13\x37"


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


class FakeDb:
    """The engine's plain GET/SET, in memory."""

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
    return tmp_path


@pytest.fixture
def db(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(server, "db", lambda: fake)
    monkeypatch.setattr(engine, "client", lambda *a, **k: fake)
    return fake


@pytest.fixture
def folder(home):
    """A plain folder (not in any git repo) with a few documents."""
    root = home / "notes"
    (root / "a" / "b").mkdir(parents=True)
    (root / "report.pdf").write_bytes(PDF)
    (root / "plan.docx").write_bytes(DOCX)
    (root / "budget.xlsx").write_bytes(XLSX)
    (root / "readme.md").write_text("# Notes\n\nThe deploy key lives in the vault.\n", encoding="utf-8")
    assert server.git_top_of(root) is None, "tmp_path must not be inside a git repo for these tests"
    return root


@pytest.fixture
def mems(monkeypatch):
    """An in-memory stand-in for the engine's memory commands (as in test_personal_anchors)."""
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


def stale(mems, root, mid="m1"):
    server.check_staleness("notes", root)
    return mems[mid]["status"], mems[mid].get("reason")


# ---------- the project folder ----------

def test_a_subfolder_of_an_added_plain_folder_is_the_same_project_with_the_same_links(folder, db, monkeypatch):
    db.values[server.REPO_KEY + "notes"] = str(folder)
    monkeypatch.chdir(folder / "a" / "b")
    assert server.repo_root().resolve() == folder.resolve()
    assert server.project_name() == "notes"
    assert server.relative(str(folder / "a" / "b" / "x.pdf")) == "a/b/x.pdf"


def test_the_lookup_is_asked_once_per_session(folder, db, monkeypatch):
    db.values[server.REPO_KEY + "notes"] = str(folder)
    monkeypatch.chdir(folder / "a" / "b")
    server.repo_root()
    asked = db.gets
    assert asked == 4  # b, a, notes: one lookup per folder until the added one, plus its "auto" marker
    server.repo_root()
    server.project_name()
    assert db.gets == asked


def test_without_an_added_folder_the_root_is_the_current_folder(folder, db, monkeypatch):
    monkeypatch.chdir(folder / "a")
    assert server.repo_root().resolve() == (folder / "a").resolve()
    assert server.project_name() == "a"


def test_a_folder_with_the_same_name_somewhere_else_is_not_taken_for_the_added_one(folder, db, home, monkeypatch):
    other = home / "elsewhere" / "notes"
    other.mkdir(parents=True)
    db.values[server.REPO_KEY + "notes"] = str(other)
    monkeypatch.chdir(folder / "a")
    assert server.repo_root().resolve() == (folder / "a").resolve()


def test_an_engine_that_cannot_be_asked_falls_back_to_the_current_folder_and_is_asked_again(folder, monkeypatch):
    def down(*a, **k):
        raise ConnectionError("engine down")
    monkeypatch.setattr(engine, "client", down)
    monkeypatch.chdir(folder / "a")
    assert server.repo_root().resolve() == (folder / "a").resolve()
    assert server._added_folders == {}  # not cached: next time the engine may be up


def test_mnemolith_repo_still_wins_over_an_added_parent(folder, db, monkeypatch):
    db.values[server.REPO_KEY + "notes"] = str(folder)
    monkeypatch.setenv("MNEMOLITH_REPO", str(folder / "a"))
    monkeypatch.chdir(folder / "a" / "b")
    assert server.repo_root() == folder / "a"
    assert db.gets == 0


def test_a_git_repo_root_is_unchanged_and_needs_no_lookup(home, db, monkeypatch):
    root = home / "shop"
    (root / "sub").mkdir(parents=True)
    git(root, "init", "-q")
    monkeypatch.chdir(root / "sub")
    assert server.repo_root().resolve() == root.resolve()
    assert db.gets == 0


# ---------- registering a plain folder ----------

def test_a_plain_folder_is_registered_only_when_a_memory_with_linked_files_is_saved(folder, db, mems, monkeypatch):
    monkeypatch.chdir(folder)
    server.recall("where is the deploy key")
    server.remember("The deploy key lives in the vault.")
    assert server.REPO_KEY + "notes" not in db.values
    server.remember("The budget is in budget.xlsx.", files=["budget.xlsx"])
    assert Path(db.values[server.REPO_KEY + "notes"]).resolve() == folder.resolve()


def test_registering_a_plain_folder_never_takes_the_name_of_another_existing_folder(folder, db, mems, home,
                                                                                    monkeypatch):
    other = home / "code" / "notes"
    other.mkdir(parents=True)
    db.values[server.REPO_KEY + "notes"] = str(other)
    monkeypatch.chdir(folder)
    server.remember("The budget is in budget.xlsx.", files=["budget.xlsx"])
    assert db.values[server.REPO_KEY + "notes"] == str(other)


# ---------- any file type, whole file ----------

def test_whole_file_links_to_documents_are_flagged_after_an_edit(folder, mems):
    mems["m1"] = {"status": "active", "text": "plans", "project": "notes",
                  "files": server.link_files(["report.pdf", "plan.docx", "budget.xlsx"], folder)}
    assert stale(mems, folder) == ("active", None)
    for name in ("report.pdf", "plan.docx", "budget.xlsx"):
        assert team.is_binary(folder / name)
    (folder / "plan.docx").write_bytes(DOCX + b"\x00more")
    status, reason = stale(mems, folder)
    assert status == "stale" and reason.startswith("plan.docx changed")


def test_is_binary_knows_document_suffixes_and_nul_bytes_but_not_text(folder):
    (folder / "data").write_bytes(b"abc\x00def")
    (folder / "notes.txt").write_text("plain text\n", encoding="utf-8")
    assert team.is_binary(folder / "report.pdf")
    assert team.is_binary(folder / "data")
    assert not team.is_binary(folder / "notes.txt")
    assert not team.is_binary(folder / "readme.md")


# ---------- moved files in a plain folder ----------

def test_a_moved_document_is_found_by_its_contents_and_confirm_relinks_it(folder, mems):
    mems["m1"] = {"status": "active", "text": "the report", "project": "notes",
                  "files": server.link_files(["report.pdf"], folder)}
    (folder / "a" / "q3-report.pdf").write_bytes(PDF)
    (folder / "report.pdf").unlink()
    status, reason = stale(mems, folder)
    assert reason.startswith("report.pdf moved to a/q3-report.pdf")
    assert server.confirm("m1", folder) is True
    assert mems["m1"]["files"].startswith("a/q3-report.pdf@")


def test_a_moved_and_edited_document_is_found_by_its_unique_name(folder, mems):
    mems["m1"] = {"status": "active", "text": "the budget", "project": "notes",
                  "files": server.link_files(["budget.xlsx"], folder)}
    (folder / "a" / "budget.xlsx").write_bytes(XLSX + b"\x00edited")
    (folder / "budget.xlsx").unlink()
    assert stale(mems, folder)[1].startswith("budget.xlsx moved to a/budget.xlsx")


def test_a_big_moved_document_is_found_among_same_name_and_same_suffix_decoys(folder):
    big = os.urandom(700_000)
    (folder / "big.pdf").write_bytes(big)
    saved = server.blob_hash(folder / "big.pdf")
    (folder / "big.pdf").unlink()
    for decoy in ("a/big.pdf", "a/b/big.pdf"):
        (folder / decoy).write_bytes(os.urandom(700_000))
    (folder / "zz").mkdir()
    (folder / "zz" / "big.pdf").write_bytes(big)
    assert team.moved_to(folder, "big.pdf", saved, same=server.blob_hash) == "zz/big.pdf"
    # renamed too: then it's one of the same-suffix files
    (folder / "zz" / "big.pdf").rename(folder / "zz" / "renamed.pdf")
    assert team.moved_to(folder, "big.pdf", saved, same=server.blob_hash) == "zz/renamed.pdf"


def test_a_big_moved_text_file_keeps_the_old_size_cap(folder):
    text = ("x = 1\n" * 100_000).encode()  # 600 KB, no NUL byte
    (folder / "big.txt").write_bytes(text)
    saved = server.blob_hash(folder / "big.txt")
    (folder / "big.txt").unlink()
    (folder / "a" / "renamed.txt").write_bytes(text)
    assert team.moved_to(folder, "big.txt", saved, same=server.blob_hash) is None


def test_big_documents_are_hashed_only_within_the_byte_budget(folder, monkeypatch):
    big = os.urandom(700_000)
    (folder / "big.pdf").write_bytes(big)
    saved = server.blob_hash(folder / "big.pdf")
    (folder / "big.pdf").unlink()
    (folder / "a" / "renamed.pdf").write_bytes(big)
    monkeypatch.setattr(team, "MAX_MOVE_HASH", 600_000)
    assert team.moved_to(folder, "big.pdf", saved, same=server.blob_hash) is None


def test_mender_finds_a_move_in_a_plain_folder_by_same_contents(folder):
    saved = server.blob_hash(folder / "report.pdf")
    (folder / "report.pdf").rename(folder / "a" / "renamed.pdf")
    assert mender.find_move(folder, "report.pdf", saved) == "a/renamed.pdf"
    assert mender.find_move(folder, "report.pdf", "0" * 40) is None


def test_mender_ground_searches_a_plain_folders_text_files(folder):
    assert mender._in_repo(folder, "THE DEPLOY KEY")
    assert not mender._in_repo(folder, "workbook.xml")  # only inside a binary file
    assert not mender._in_repo(folder, "nowhere to be found")


# ---------- listing a plain folder ----------

def test_files_in_skips_hidden_entries_and_junk_folders(folder):
    for junk in ("node_modules/x.js", ".cache/y.txt", "build/z.o", "__pycache__/m.pyc", ".venv/lib.py"):
        (folder / junk).parent.mkdir(parents=True, exist_ok=True)
        (folder / junk).write_text("junk", encoding="utf-8")
    (folder / ".env").write_text("SECRET=1", encoding="utf-8")
    (folder / "a" / "b" / "deep.md").write_text("deep", encoding="utf-8")
    assert sorted(team.files_in(folder)) == ["a/b/deep.md", "budget.xlsx", "plan.docx", "readme.md", "report.pdf"]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
def test_files_in_does_not_follow_symlinks_and_survives_a_loop(folder):
    os.symlink(folder, folder / "a" / "loop")
    os.symlink(folder / "readme.md", folder / "link.md")
    files = team.files_in(folder)
    assert "link.md" not in files and not any(f.startswith("a/loop") for f in files)
    assert "readme.md" in files


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="chmod 0 doesn't lock out Windows or root")
def test_files_in_skips_unreadable_folders_quietly(folder):
    locked = folder / "locked"
    locked.mkdir()
    (locked / "secret.md").write_text("x", encoding="utf-8")
    locked.chmod(0)
    try:
        assert "readme.md" in team.files_in(folder)
    finally:
        locked.chmod(0o755)


def test_a_walk_stops_at_the_time_budget(folder, monkeypatch):
    for i in range(20):
        (folder / f"d{i:02}").mkdir()
        (folder / f"d{i:02}" / "f.md").write_text("x", encoding="utf-8")
    ticks = iter(range(10_000))
    monkeypatch.setattr(team, "_clock", lambda: float(next(ticks)))  # one second passes per look at the clock
    files, walked, complete = team._listing(folder)
    assert walked and not complete
    assert 0 < len(files) < 25
    # a linked folder's files don't depend on the walk or its clock: every file that isn't hidden, as before
    assert team._folder_files(folder, "") == sorted(
        p.relative_to(folder).as_posix() for p in folder.rglob("*")
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(folder).parts))


def test_a_walk_stops_at_the_file_limit(folder):
    files, walked, complete = team._listing(folder, limit=2)
    assert len(files) == 2 and walked and not complete


# ---------- git repos: exactly as before ----------

@pytest.fixture
def repo(home):
    root = home / "shop"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    (root / ".gitignore").write_text("ignored/\n*.log\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("print(1)\n", encoding="utf-8")
    (root / "src" / "gone.py").write_text("print(2)\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "kept.js").write_text("tracked even here\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "one")
    (root / "src" / "gone.py").unlink()  # tracked but deleted: git still lists it
    (root / "untracked.md").write_text("new\n", encoding="utf-8")
    (root / "ignored").mkdir()
    (root / "ignored" / "x.md").write_text("only-in-ignored-files\n", encoding="utf-8")
    (root / "debug.log").write_text("ignored\n", encoding="utf-8")
    return root


def ls_files(root, *extra):
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", *extra], cwd=root, capture_output=True,
                         text=True, check=True, encoding="utf-8")
    return [f for f in out.stdout.splitlines() if f]


def test_in_a_git_repo_files_in_is_exactly_git_ls_files(repo):
    assert team.files_in(repo) == ls_files(repo)
    assert team.files_in(repo, "src") == ls_files(repo, "--", "src")
    assert "src/gone.py" in team.files_in(repo) and "node_modules/kept.js" in team.files_in(repo)
    assert team._listing(repo)[1:] == (False, True)


def test_in_a_git_repo_folder_files_are_git_ls_files(repo):
    expected = sorted(n for n in ls_files(repo, "--", "src") if (repo / n).is_file())
    assert team._folder_files(repo, "src") == expected == ["src/a.py"]


def test_in_a_git_repo_moved_to_searches_git_ls_files_only(repo):
    saved = server.blob_hash(repo / "src" / "a.py")
    (repo / "ignored" / "a.py").write_text("print(1)\n", encoding="utf-8")  # same contents, but ignored by git
    (repo / "src" / "a.py").unlink()
    assert team.moved_to(repo, "src/a.py", saved, same=server.blob_hash) is None
    (repo / "lib").mkdir()
    (repo / "lib" / "b.py").write_text("print(1)\n", encoding="utf-8")
    assert team.moved_to(repo, "src/a.py", saved, same=server.blob_hash) == "lib/b.py"


def test_in_a_git_repo_mender_ground_still_uses_git_grep(repo):
    assert mender._in_repo(repo, "PRINT(1)")
    assert not mender._in_repo(repo, "only-in-ignored")  # only in an ignored file, which git grep doesn't search


def old_folder_files(root, path):
    """team._folder_files as it was before folder mode (HEAD at 453658f), for comparison."""
    try:
        out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "--", path], cwd=root,
                             capture_output=True, text=True, timeout=10, encoding="utf-8")
        names = sorted(n for n in out.stdout.splitlines() if n) if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        names = None
    if names is None:
        base = root / path
        names = sorted(p.relative_to(root).as_posix() for p in base.rglob("*")
                       if p.is_file() and not any(part.startswith(".") for part in p.relative_to(base).parts))
    names = [n for n in names if not n.startswith(team.FOLDER + "/") and (root / n).is_file()]
    return names if len(names) <= team.MAX_FOLDER_FILES else None


@pytest.mark.parametrize("failure", ["timeout", "error"])
def test_in_a_git_repo_whose_listing_fails_a_linked_folder_reads_as_before(repo, monkeypatch, failure):
    # a linked folder with a hidden file and junk folders, which the old fallback (unlike the plain walk) counts
    (repo / "src" / ".hidden.py").write_text("hidden\n", encoding="utf-8")
    (repo / "src" / "node_modules").mkdir()
    (repo / "src" / "node_modules" / "dep.js").write_text("dep\n", encoding="utf-8")
    (repo / "src" / "build").mkdir()
    (repo / "src" / "build" / "out.txt").write_text("out\n", encoding="utf-8")
    real_run = subprocess.run

    def slow_git(cmd, *a, **k):
        if cmd[:2] == ["git", "ls-files"]:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 10)
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: something went wrong")
        return real_run(cmd, *a, **k)
    monkeypatch.setattr(subprocess, "run", slow_git)

    expected = old_folder_files(repo, "src")
    assert expected == ["src/a.py", "src/build/out.txt", "src/node_modules/dep.js"]
    assert team._folder_files(repo, "src") == expected
    old_print = team.hashlib.sha1()
    for file in expected:
        old_print.update(f"{file}\0{team.fingerprint(repo / file)}\n".encode("utf-8"))
    assert team._now(repo, "src") == old_print.hexdigest()[:12]
    # moved_to keeps finding nothing in that case, as before
    saved = server.blob_hash(repo / "src" / "a.py")
    (repo / "src" / "a.py").rename(repo / "src" / "b.py")
    assert team.moved_to(repo, "src/a.py", saved, same=server.blob_hash) is None


# ---------- the hash cache ----------

def test_big_file_hashes_are_reused_only_while_stat_is_unchanged(home, monkeypatch):
    f = home / "big.pdf"
    f.write_bytes(os.urandom(1_200_000))
    old = f.stat().st_mtime - 60
    os.utime(f, (old, old))
    monkeypatch.setattr(server, "CACHE_SETTLE_SECONDS", 0.0)  # ctime is now; settled for this test
    reads = []
    real_blob, real_print = server._blob_hash_now, team._fingerprint_now
    monkeypatch.setattr(server, "_blob_hash_now", lambda *a: reads.append("blob") or real_blob(*a))
    monkeypatch.setattr(team, "_fingerprint_now", lambda *a: reads.append("print") or real_print(*a))
    first = server.blob_hash(f)
    assert server.blob_hash(f) == first and reads == ["blob"]  # the second came from the cache
    assert team.fingerprint(f) and team.fingerprint(f) and reads == ["blob", "print"]  # cached separately
    data = bytearray(f.read_bytes())
    data[0] ^= 0xFF
    f.write_bytes(bytes(data))
    os.utime(f, (old, old))  # same size and mtime: ctime still tells
    assert server.blob_hash(f) != first
    assert server.blob_hash(f) == subprocess.run(["git", "hash-object", str(f)], capture_output=True, text=True,
                                                 check=True, encoding="utf-8").stdout.strip()


def test_a_just_changed_big_file_is_always_hashed_again(home):
    f = home / "big.pdf"
    f.write_bytes(b"a" * 1_200_000)
    first = server.blob_hash(f)
    f.write_bytes(b"b" * 1_200_000)
    assert server.blob_hash(f) != first


# ---------- Claude Desktop's folder ----------

@pytest.fixture
def desktop(home, db, monkeypatch):
    config_file = home / "Claude" / "claude_desktop_config.json"
    monkeypatch.setattr(connect, "claude_desktop_config", lambda: config_file)
    monkeypatch.setattr(engine, "ensure_running", lambda *a, **k: None)
    return config_file


def entry(config_file):
    return json.loads(config_file.read_text(encoding="utf-8"))["mcpServers"]["mnemolith"]


def test_claude_desktop_without_a_folder_gets_exactly_the_old_entry(desktop, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(builtins, "input", lambda *a: pytest.fail("asked without a terminal"))
    assert cli.cmd_connect(argparse.Namespace(print=False, tools=["claude-desktop"], folder=None)) == 0
    assert entry(desktop) == {"command": sys.executable, "args": ["-m", "mnemolith", "serve"],
                              "env": {"MEMORY_SOURCE": "claude-desktop", "MNEMOLITH_REPO": str(Path.home()),
                                      "MNEMOLITH_PROJECT": "claude-desktop"}}
    assert connect.claude_desktop_folder() == str(Path.home())


def test_claude_desktop_with_a_folder_uses_it_as_root_and_project_and_adds_it(desktop, folder, db, capsys):
    assert cli.cmd_connect(argparse.Namespace(print=False, tools=["claude-desktop"], folder=str(folder))) == 0
    env = entry(desktop)["env"]
    assert env == {"MEMORY_SOURCE": "claude-desktop", "MNEMOLITH_REPO": str(folder.resolve())}
    assert db.values[server.REPO_KEY + "notes"] == str(folder.resolve())
    assert connect.claude_desktop_folder() == str(folder.resolve())
    out = capsys.readouterr().out
    assert "project \"notes\"" in out and str(folder.resolve()) in out


def test_claude_desktop_asks_for_the_folder_in_a_terminal(desktop, folder, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: str(folder))
    assert cli.cmd_connect(argparse.Namespace(print=False, tools=["claude-desktop"], folder=None)) == 0
    assert entry(desktop)["env"]["MNEMOLITH_REPO"] == str(folder.resolve())
    prompts = []
    monkeypatch.setattr(builtins, "input", lambda *a: prompts.append(a[0]) or "")  # Enter keeps the folder
    assert cli.cmd_connect(argparse.Namespace(print=False, tools=["claude-desktop"], folder=None)) == 0
    assert f"Press Enter to keep {folder.resolve()}" in prompts[0]
    assert entry(desktop)["env"] == {"MEMORY_SOURCE": "claude-desktop", "MNEMOLITH_REPO": str(folder.resolve())}


def test_claude_desktop_refuses_a_folder_whose_name_another_project_has(desktop, folder, db, home):
    other = home / "code" / "notes"
    other.mkdir(parents=True)
    db.values[server.REPO_KEY + "notes"] = str(other)
    done, message = connect.connect_claude_desktop(str(folder))
    assert not done and "same name" in message
    assert not desktop.exists()


def test_a_server_started_like_claude_desktop_links_relative_to_the_chosen_folder(folder, db, home, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_REPO", str(folder))
    monkeypatch.chdir(home)
    assert server.repo_root() == folder
    assert server.project_name() == "notes"
    assert server.link_files([str(folder / "report.pdf")]).startswith("report.pdf@")
