"""Getting ready for Claude Desktop: no git process in a folder that isn't a git repo or when git isn't usable
(gitutil), and messages in plain words when there may be no terminal (hints).

Macs without Apple's developer tools show an install dialog when /usr/bin/git runs, so the tests fail on any git
process where none may run. Mac and Windows are simulated (sys.platform, shutil.which), so these run anywhere.
They need no engine, no Java and no network: the engine is an in-memory stand-in and config.HOME is a tmp folder.
"""
import ast
import inspect
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import redis

from mnemolith import config, engine, gitutil, hints, mender, server, team, ui

ROOT = Path(__file__).resolve().parent.parent


# ---------- an engine stand-in ----------

class Engine:
    """The engine's memory commands and plain GET/SET, in memory: enough for remember, recall, the stale check,
    Mender and the dashboard's lists."""

    def __init__(self):
        self.mems, self.values = {}, {}
        self.replaces_supported = True

    def __call__(self, *args):
        cmd = args[0]
        if cmd == "MEM.ADD":
            project, text = args[1], args[2]
            opts = dict(zip(args[3:args.index("VECTOR"):2], args[4:args.index("VECTOR"):2]))
            if opts.get("REPLACES") and not self.replaces_supported:
                raise redis.ResponseError("unknown MEM.ADD option 'REPLACES'")
            mid = f"m{len(self.mems) + 1}"
            self.mems[mid] = {"id": mid, "project": project, "text": text, "status": "active", "source": "test",
                              "session": "s", "files": opts.get("FILES", ""), "created_at": "1", "history": []}
            return [mid, "created", ""]
        if cmd == "MEM.LIST":
            want = args[args.index("STATUS") + 1] if "STATUS" in args else "active"
            return [(m["id"], m["status"], m["files"], m["text"]) for m in self.mems.values()
                    if m["project"] == args[1] and want in ("any", m["status"])]
        if cmd in ("MEM.GET", "MEM.WHY"):
            m = self.mems.get(args[1])
            if m is None:
                return None
            fields = [x for k, v in m.items() if k != "history" for x in (k, v)]
            return fields + (["history", m["history"]] if cmd == "MEM.WHY" else [])
        if cmd == "MEM.STATUS":
            m = self.mems[args[1]]
            m["history"].append(["2", f"{m['status']} -> {args[2]}", args[4] if len(args) > 4 else ""])
            m["status"] = args[2]
            return "OK"
        if cmd == "MEM.FILES":
            self.mems[args[1]]["files"] = args[2]
            return "OK"
        if cmd in ("MEM.SEARCH", "MEM.CONFLICTS"):
            return []
        raise AssertionError(args)

    # the redis client's side, for server.db()
    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value
        return True

    def keys(self, _pattern="*"):
        return list(self.values)

    def execute_command(self, *args):
        return self(*args)

    def pipeline(self, transaction=False):
        return Pipe(self)


class Pipe:
    def __init__(self, engine):
        self.engine, self.queued = engine, []

    def get(self, key):
        self.queued.append(lambda: self.engine.get(key))

    def execute_command(self, *args):
        self.queued.append(lambda: self.engine(*args))

    def execute(self):
        return [q() for q in self.queued]


# ---------- watching for git ----------

def _is_git(argv) -> bool:
    if isinstance(argv, (str, bytes)):
        argv = str(argv).split()
    argv = list(argv or [])
    return bool(argv) and Path(str(argv[0])).name.lower() in ("git", "git.exe", "xcode-select")


@pytest.fixture
def no_git(monkeypatch):
    """Fails the test on any git (or xcode-select) process, through subprocess.run or Popen."""
    real_run, real_popen = subprocess.run, subprocess.Popen

    def run(argv, *a, **k):
        assert not _is_git(argv), f"git ran: {argv}"
        return real_run(argv, *a, **k)

    class Popen(real_popen):
        def __init__(self, argv, *a, **k):
            assert not _is_git(argv), f"git ran: {argv}"
            super().__init__(argv, *a, **k)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", Popen)


@pytest.fixture
def git_calls(monkeypatch):
    """Records every git process (and lets it run)."""
    calls = []
    real_run = subprocess.run

    def run(argv, *a, **k):
        if _is_git(argv):
            calls.append(list(argv))
        return real_run(argv, *a, **k)
    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.fixture(autouse=True)
def fresh_git_answer(monkeypatch):
    monkeypatch.setattr(gitutil, "_usable", None)  # usable() is worked out once per process


def mac_without_developer_tools(monkeypatch, tmp_path):
    """A Mac whose git is Apple's /usr/bin/git shim, with no Xcode, no Command Line Tools and no xcode-select
    choice: running git would show the install dialog."""
    monkeypatch.setattr(gitutil.sys, "platform", "darwin")
    monkeypatch.setattr(gitutil.shutil, "which", lambda name, *a, **k: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr(gitutil, "_real_path", lambda p: p)
    monkeypatch.setattr(gitutil, "APPLE_LINK", tmp_path / "no-such-link")
    monkeypatch.setattr(gitutil, "APPLE_DEFAULTS", [tmp_path / "no-xcode", tmp_path / "no-clt"])
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)


# ---------- the helper ----------

def test_dot_git_is_found_as_a_folder_or_a_file_and_not_in_a_plain_folder(tmp_path, no_git):
    plain = tmp_path / "plain" / "sub"
    plain.mkdir(parents=True)
    assert gitutil.dot_git(plain) is None
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    assert gitutil.dot_git(repo / "src") == repo
    worktree = tmp_path / "worktree"
    (worktree / "deep").mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: /somewhere/else/.git/worktrees/w\n", encoding="utf-8")  # worktrees and submodules
    assert gitutil.dot_git(worktree / "deep") == worktree


def test_run_in_a_plain_folder_raises_no_git_without_running_anything(tmp_path, no_git):
    with pytest.raises(gitutil.NoGit) as e:
        gitutil.run(tmp_path, "status")
    assert isinstance(e.value, OSError)  # callers already treat OSError as "no git"
    assert gitutil.repo_top(tmp_path) is None


def test_a_mac_with_only_apples_git_shim_and_no_developer_tools_has_no_usable_git(tmp_path, monkeypatch, no_git):
    mac_without_developer_tools(monkeypatch, tmp_path)
    assert gitutil.usable() is False
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(gitutil.NoGit):
        gitutil.run(tmp_path / "repo", "status")


@pytest.mark.parametrize("where", ["command line tools", "xcode", "developer dir", "xcode-select choice"])
def test_a_mac_with_developer_tools_installed_uses_apples_git(tmp_path, monkeypatch, where):
    mac_without_developer_tools(monkeypatch, tmp_path)
    folder = {"command line tools": tmp_path / "no-clt", "xcode": tmp_path / "no-xcode",
              "developer dir": tmp_path / "Beta.app" / "Contents" / "Developer",
              "xcode-select choice": tmp_path / "chosen"}[where]
    (folder / "usr" / "bin").mkdir(parents=True)
    (folder / "usr" / "bin" / "git").write_text("", encoding="utf-8")
    if where == "developer dir":
        monkeypatch.setenv("DEVELOPER_DIR", str(tmp_path / "Beta.app"))
    if where == "xcode-select choice":
        link = tmp_path / "xcode_select_link"
        try:
            link.symlink_to(folder, target_is_directory=True)
        except OSError:
            pytest.skip("this system can't make symlinks")
        monkeypatch.setattr(gitutil, "APPLE_LINK", link)
    assert gitutil.usable() is True


def test_an_xcode_select_choice_without_git_wins_over_installed_command_line_tools(tmp_path, monkeypatch):
    mac_without_developer_tools(monkeypatch, tmp_path)
    clt = tmp_path / "no-clt"
    (clt / "usr" / "bin").mkdir(parents=True)
    (clt / "usr" / "bin" / "git").write_text("", encoding="utf-8")
    chosen = tmp_path / "chosen-without-git"
    chosen.mkdir()
    link = tmp_path / "xcode_select_link"
    try:
        link.symlink_to(chosen, target_is_directory=True)
    except OSError:
        pytest.skip("this system can't make symlinks")
    monkeypatch.setattr(gitutil, "APPLE_LINK", link)
    assert gitutil.usable() is False  # the shim would use the chosen folder, which has no git


def test_a_mac_with_homebrew_git_uses_it_without_looking_for_developer_tools(tmp_path, monkeypatch):
    mac_without_developer_tools(monkeypatch, tmp_path)
    monkeypatch.setattr(gitutil.shutil, "which", lambda name, *a, **k: "/opt/homebrew/bin/git")
    assert gitutil.usable() is True


@pytest.mark.parametrize("platform, found, expected", [
    ("win32", r"C:\Program Files\Git\cmd\git.exe", True),
    ("win32", None, False),
    ("linux", "/usr/bin/git", True),  # /usr/bin/git is only Apple's shim on a Mac
    ("linux", None, False),
])
def test_on_windows_and_linux_git_is_usable_when_it_is_found(monkeypatch, platform, found, expected):
    monkeypatch.setattr(gitutil.sys, "platform", platform)
    monkeypatch.setattr(gitutil.shutil, "which", lambda name, *a, **k: found)
    assert gitutil.usable() is expected


def test_whether_git_is_usable_is_worked_out_once(monkeypatch):
    asked = []
    monkeypatch.setattr(gitutil.sys, "platform", "linux")
    monkeypatch.setattr(gitutil.shutil, "which", lambda name, *a, **k: asked.append(name) or "/usr/bin/git")
    assert gitutil.usable() and gitutil.usable()
    assert asked == ["git"]


# ---------- a plain folder, and a repo whose git can't be used: no git process at all ----------

@pytest.fixture
def standin(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    monkeypatch.setattr(team, "_vectors", None)
    for var in ("MNEMOLITH_REPO", "MEMORY_REPO", "MNEMOLITH_PROJECT", "MEMORY_PROJECT", "MNEMOLITH_PORT",
                "MNEMOLITH_HOME", "GIT_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MNEMOLITH_MENDER", "on")
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(server, "_added_folders", {})
    monkeypatch.setattr(server, "_registered", set())
    monkeypatch.setattr(ui, "_githubs", {})
    e = Engine()
    monkeypatch.setattr(server, "run", e)
    monkeypatch.setattr(server, "db", lambda: e)
    monkeypatch.setattr(engine, "client", lambda *a, **k: e)
    return e


def make_folder(base: Path, with_dot_git: bool) -> Path:
    root = base / "notes"
    (root / "docs").mkdir(parents=True)
    (root / "readme.md").write_text("# Notes\n\n## Deploy\n\nThe deploy key lives in the vault.\n", encoding="utf-8")
    (root / "docs" / "plan.txt").write_text("Ship in March.\n", encoding="utf-8")
    (root / "budget.txt").write_text("Q1: 10\n", encoding="utf-8")
    if with_dot_git:
        (root / ".git").mkdir()
    return root


def use_the_folder_end_to_end(root: Path, e: Engine, monkeypatch):
    """What an AI tool and the dashboard do in a folder: startup, save with links, recall, the stale check,
    Mender's list, and the dashboard's project and memory lists."""
    monkeypatch.chdir(root)
    monkeypatch.setenv("MNEMOLITH_REPO", str(root))
    assert server._team_at_startup() is False  # what runs when the server is imported
    assert server.git_toplevel() is None and server.repo_root() == root
    said = server.remember("Deploys follow the readme's Deploy section and plan.txt.",
                           files=["readme.md#Deploy", "docs/plan.txt", "docs"])
    assert "m1" in said, said
    server.remember("The budget is in budget.txt.", files=["budget.txt"])
    assert server.recall("how do we deploy")  # runs the stale check and Mender first
    (root / "docs" / "plan.txt").write_text("Ship in April.\n", encoding="utf-8")  # stale
    (root / "budget.txt").rename(root / "docs" / "budget-moved.txt")  # moved: found by its contents
    server.check_stale()
    server.recall("deploy")
    assert e.mems["m1"]["status"] == "stale"
    assert "m1" in server.list_stale()
    server.list_conflicts()
    projects = ui.api_projects({}, {})["projects"]
    assert [p["name"] for p in projects] == ["notes"] and projects[0]["github"] is None
    listed = ui.api_memories({"project": "notes"}, {})["memories"]
    assert {m["id"] for m in listed} == {"m1", "m2"}
    assert ui.api_team({"project": "notes"}, {}) == {"available": False}


def test_a_plain_folder_works_end_to_end_without_running_git(tmp_path, standin, monkeypatch, no_git):
    use_the_folder_end_to_end(make_folder(tmp_path, with_dot_git=False), standin, monkeypatch)


def test_a_repo_whose_git_would_show_the_mac_install_dialog_works_as_a_plain_folder(tmp_path, standin,
                                                                                     monkeypatch, no_git):
    mac_without_developer_tools(monkeypatch, tmp_path)
    root = make_folder(tmp_path, with_dot_git=True)
    assert gitutil.dot_git(root) == root and not gitutil.usable()
    use_the_folder_end_to_end(root, standin, monkeypatch)


@pytest.mark.parametrize("mode", ["claude desktop", "terminal"])
def test_a_joined_team_memory_is_off_when_git_cant_be_used_and_says_so_once(tmp_path, standin, monkeypatch, no_git,
                                                                            mode):
    """A repo this person already joined, with team memories in .mnemolith/team, on a Mac whose git would show the
    install dialog: team memory is off everywhere the server reaches it, as in a plain folder, no git runs, and the
    AI is told once why."""
    monkeypatch.setattr(config, "SOURCE", "claude-desktop" if mode == "claude desktop" else "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    mac_without_developer_tools(monkeypatch, tmp_path)
    root = make_folder(tmp_path, with_dot_git=True)
    memories = team.folder(root) / "memories"
    memories.mkdir(parents=True)
    (memories / "deploy.md").write_text("---\nmnemolith: 1\nstatus: active\n---\nDeploys go out on Fridays.\n", encoding="utf-8")
    config.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.SETTINGS_FILE.write_text(json.dumps({"team": [str(root.resolve())]}), encoding="utf-8")
    assert str(root.resolve()) in config.team_repos()  # joined, and the team folder is there
    monkeypatch.chdir(root)
    monkeypatch.setenv("MNEMOLITH_REPO", str(root))
    monkeypatch.setattr(server, "_GIT_NOTED", False)
    monkeypatch.setattr(server, "_NUDGED", False)

    assert server._team_at_startup() is False  # share_with_team isn't offered, the instructions don't mention it
    assert not team.exists(root) and not team.joined(root) and team.needs_git(root)
    assert team.search(root, [0.1] * 384) == []
    first, second = server.recall("deploys"), server.recall("deploys")
    assert "Deploys go out on Fridays" not in first
    assert first.count(hints.team_needs_git()) == 1 and hints.team_needs_git() not in second  # once per session
    assert server.share_with_team(fact="Deploys go out on Fridays.") == hints.team_needs_git()
    for reply in (server.mark_outdated("team:deploy", "wrong"), server.confirm_memory("team:deploy"),
                  server.explain_memory("team:deploy"), server.propose_fix("team:deploy", "Deploys go out Thursdays.")):
        assert reply == hints.team_needs_git()
    assert ui.api_team({"project": "notes"}, {}) == {"available": False}  # the dashboard agrees
    if mode == "claude desktop":
        assert says_no_command(first) and "git" in hints.team_needs_git()


@pytest.mark.parametrize("mode", ["claude desktop", "terminal"])
def test_when_team_memory_cant_be_checked_it_counts_as_off(tmp_path, standin, monkeypatch, mode):
    """Fail closed: if working out whether team memory needs git raises, team-only tools refuse with a reason and
    recall says so once, instead of carrying on as if team memory were fine."""
    monkeypatch.setattr(config, "SOURCE", "claude-desktop" if mode == "claude desktop" else "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    root = make_folder(tmp_path, with_dot_git=False)
    monkeypatch.chdir(root)
    monkeypatch.setenv("MNEMOLITH_REPO", str(root))
    monkeypatch.setattr(server, "_GIT_NOTED", False)

    def broken(root):
        raise OSError("settings unreadable")
    monkeypatch.setattr(team, "needs_git", broken)
    assert server._team_off() == hints.team_unchecked()
    for reply in (server.share_with_team(fact="Deploys go out on Fridays."), server.mark_outdated("team:deploy", "x"),
                  server.confirm_memory("team:deploy"), server.explain_memory("team:deploy"),
                  server.propose_fix("team:deploy", "Deploys go out on Thursdays.")):
        assert reply == hints.team_unchecked()
    first, second = server.recall("deploys"), server.recall("deploys")
    assert first.count(hints.team_unchecked()) == 1 and hints.team_unchecked() not in second
    if mode == "claude desktop":
        assert says_no_command(first)


def test_importing_the_server_in_a_plain_folder_runs_no_git(tmp_path):
    root = make_folder(tmp_path, with_dot_git=False)
    script = ("import subprocess, os\n"
              "real_run, real_popen = subprocess.run, subprocess.Popen\n"
              "def is_git(a):\n"
              "    a = a.split() if isinstance(a, str) else list(a)\n"
              "    return bool(a) and os.path.basename(str(a[0])).lower() in ('git', 'git.exe', 'xcode-select')\n"
              "def run(a, *x, **k):\n"
              "    assert not is_git(a), a\n"
              "    return real_run(a, *x, **k)\n"
              "class Popen(real_popen):\n"
              "    def __init__(self, a, *x, **k):\n"
              "        assert not is_git(a), a\n"
              "        super().__init__(a, *x, **k)\n"
              "subprocess.run, subprocess.Popen = run, Popen\n"
              "from mnemolith import server\n"
              "print('team', server.TEAM_ON, 'root', server.repo_root())\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MNEMOLITH_", "MEMORY_", "AETHER_", "GIT_"))}
    env.update(MNEMOLITH_HOME=str(tmp_path / "home"), MNEMOLITH_REPO=str(root), MNEMOLITH_EMBEDDER="fake",
               PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")  # the child writes what it is read as
    out = subprocess.run([sys.executable, "-c", script], cwd=root, env=env, capture_output=True, text=True,
                         timeout=120, encoding="utf-8")
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip() == f"team False root {root}"


# ---------- a real repo with usable git still uses git ----------

@pytest.mark.skipif(shutil.which("git") is None, reason="needs git installed")
def test_a_real_git_repo_still_uses_git_for_team_memory_and_mender(tmp_path, git_calls):
    if not gitutil.usable():  # before any git runs: on a Mac with only Apple's shim, running it shows the dialog
        pytest.skip("git isn't usable here (a Mac's git shim without developer tools)")
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    run = lambda *a: subprocess.check_call(["git", *a], cwd=root, stdout=subprocess.DEVNULL)  # noqa: E731
    run("init", "-q")
    run("config", "user.name", "Pat Example")
    run("config", "user.email", "pat@example.com")
    (root / "src" / "app.py").write_text("RATE = 1\n", encoding="utf-8")
    run("add", ".")
    run("commit", "-qm", "first")
    blob = server.blob_hash(root / "src" / "app.py")
    git_calls.clear()
    assert server.git_top_of(root / "src").resolve() == root.resolve()
    assert team._git_list(root) == ["src/app.py"]  # team memory's file list
    assert team.author(root) == "Pat Example"
    assert mender.old_version(root, blob) == "RATE = 1\n"  # Mender's "old version" view
    (root / "src" / "app.py").rename(root / "src" / "rates.py")
    assert mender.find_move(root, "src/app.py", blob) == "src/rates.py"
    used = {c[1] for c in git_calls}
    assert {"rev-parse", "ls-files", "config", "cat-file"} <= used, used


# ---------- plain words ----------

# Every hint, with sample arguments. The terminal wording of each is pinned below, exactly as it was before
# hints.py existed.
SAMPLES = {
    "store_down": (RuntimeError("boom"),),
    "java_missing": (11, "brew install openjdk@21   (or download it from https://adoptium.net)"),
    "java_checksum": (),
    "java_download_failed": ("timed out",),
    "port_taken": (7380,),
    "old_engine": (),
    "old_engine_dashboard": (),
    "engine_stopped": (),
    "dashboard_token": (),
    "fixes_waiting": (2,),
    "draft_saved": ("m7", ""),
    "team_draft_saved": ("team:deploy", ""),
    "team_invite": (3,),
    "team_on_hold": (1,),
    "team_change": ("team:deploy", "deploy"),
    "team_not_in_use": (),
    "team_ai_not_allowed": ("m7",),
    "team_already_has": ("team:deploy", "Deploys go out on Fridays.", "deploy"),
    "team_none_yet": (),
    "team_edit_that": ("deploy", "Deploys go out on Fridays."),
    "team_too_long": ("deploy", 2500, 2000),
    "team_conflict": ("deploy",),
    # added with the open_dashboard tool and the version rule (tests/test_desktop_tools.py); new, not "as before"
    "engine_flip": ("0.5.0",),  # a stable version; the pre-release wording is tested in test_desktop_tools.py
    "newer_engine": ("0.6.0", "0.5.0"),
    "dashboard_opened": ("http://127.0.0.1:7381/#token=t",),
    "dashboard_not_opened": ("http://127.0.0.1:7381/#token=t",),
    "dashboard_failed": (RuntimeError("boom"),),
    "team_confirmed": ("team:deploy", ".mnemolith/team/memories/deploy.md"),
    "team_shared": ("team:deploy", ".mnemolith/team/memories/deploy.md", ""),
    "team_secret_override": (),
    "team_fix_becomes": (),
    "team_needs_git": (),
    "team_unchecked": (),
    # added for the Claude Desktop b2 fixes (tests/test_desktop_b2.py): answers that must not read as "no memories"
    "still_starting": (),
    "folder_unreadable": ("/work/notes", "the folder “notes” in your home folder"),
    "old_desktop_connection": ("the folder “notes” in your home folder",),
    "no_memories_yet": ("shop",),
    "none_match": ("shop", 5),
    "old_connection_also": (),
    "no_current_memories": ("shop", 2),
    # added for the b4 Windows fixes (tests/test_b4_windows.py): the extension names its folder once a session
    # (the repository case: the chosen folder is inside a git repository; the other case is in test_b4_windows.py)
    "extension_folder": ("the folder “code” in your home folder", "the folder “code/notes” in your home folder"),
    # added for the false-deleted fix (tests/test_false_deleted.py): a project's recorded folder that's gone
    "project_folder_unchecked": ("beta-test", "/work/beta-test", "the folder “beta-test” in your home folder", True, 4),
    "project_folder_not_confirmed": ("m7", "beta-test", "/work/beta-test", "the folder “beta-test” in your home folder",
                                     True),
    "project_folder_not_saved": ("beta-test", "/work/beta-test", "the folder “beta-test” in your home folder", True),
    "project_folder_unknown": ("beta-test",),
    # added for the couldn't-check notice (tests/test_couldnt_check.py): linked files that couldn't be read
    "files_unchecked": (2, "permission"),
    "team_files_unchecked": (),
}

C = config.CONTACT_URL
TERMINAL = {
    "store_down": f"Mnemolith hit a problem: boom\nRun `mnemolith doctor` in a terminal for help, or tell us at {C}",
    "java_missing": "Run `mnemolith setup` and it downloads a private copy of Java for you, or install Java 11+ "
                    "yourself:\n    brew install openjdk@21   (or download it from https://adoptium.net)",
    "java_checksum": "The Java download didn't match its published checksum, so it wasn't used. Run `mnemolith setup` "
                     "to try again; if it keeps happening, install Java 11+ yourself from https://adoptium.net.\n"
                     f"Still stuck? Tell us: {C}",
    "java_download_failed": "Couldn't download Java from adoptium.net (timed out).\nIf your network blocks "
                            "adoptium.net or github.com (common on work or school networks), try another\nnetwork and "
                            "run `mnemolith setup` again, or install Java 11+ yourself from https://adoptium.net.\n"
                            f"Still stuck? Tell us: {C}",
    "port_taken": "Port 7380 is already used by another program (maybe a real Redis). Pick a different port for "
                  "Mnemolith: set MNEMOLITH_PORT (e.g. export MNEMOLITH_PORT=7390), then run `mnemolith setup` again "
                  "so your AI tools use it too.",
    "old_engine": "Not saved: the running Mnemolith engine is older than this Mnemolith and can't save a replacement "
                  "yet; nothing was stored or retired. Tell the user to restart it: run `mnemolith start` in a "
                  "terminal (it restarts an engine left running by an older version, keeping every memory), then try "
                  "again.",
    "old_engine_dashboard": "Not saved: the running Mnemolith engine is older than this dashboard and can't save a "
                            "new wording yet. Run `mnemolith start` in a terminal, then try again.",
    "engine_stopped": "The engine stopped responding. Run `mnemolith start`.",
    "dashboard_token": "Missing or wrong token. Reopen the dashboard with `mnemolith ui`.",
    "fixes_waiting": "Mender has 2 drafted fixes for stale memories waiting for the user's approval. Tell the user "
                     "they can review them with `mnemolith ui`.",
    "draft_saved": "Draft saved for m7. Nothing changes until the user approves it in the dashboard (`mnemolith ui`), "
                   "so tell them it's waiting.",
    "team_draft_saved": "Draft saved for team:deploy. Nothing changes until the user approves it in the dashboard "
                        "(`mnemolith ui`), and then it's a change to the memory's file for them to commit, so tell "
                        "them it's waiting.",
    "team_invite": "This repo has a team memory: 3 memories the team shares for AI tools, which you can't see yet. "
                   "Tell the user once, briefly, at a natural point: running `mnemolith team init` in the repo lets "
                   "their AI tools use it (it only changes their own setup). Don't run it for them, and don't mention "
                   "it again this session.",
    "team_on_hold": "1 team memory is left out because two people changed it and git couldn't merge the changes. "
                    "Tell the user: `mnemolith team` shows both versions and which file to fix.",
    "team_change": "team:deploy is a team memory, shared with everyone on this repo, so it isn't retired from here. "
                   "Tell the user what looks wrong. They can reword it with `mnemolith team edit deploy \"...\"` or "
                   "retire it with `mnemolith team retire deploy`, then review and commit the change.",
    "team_not_in_use": "This repo has no team memory in use here. The user can start or join one with "
                       "`mnemolith team init`.",
    "team_ai_not_allowed": "The user hasn't allowed AI tools to share memories with the team in this repo yet. Ask "
                           "them to run `mnemolith team ai on` once (or turn it on in `mnemolith ui`), or to share it "
                           "themselves with `mnemolith promote m7`. Don't run those commands for them.",
    "team_already_has": "Not shared: the team memory already has this: [team:deploy] Deploys go out on Fridays. If "
                        "yours adds something, tell the user; they can reword it with `mnemolith team edit deploy`.",
    "team_none_yet": "This repo has no team memory yet. Start one with `mnemolith team init`.",
    "team_edit_that": "Not shared: the team already has this as deploy: \"Deploys go out on Fridays.\" If yours says "
                      "something more, edit that one: `mnemolith team edit deploy \"...\"`.",
    "team_too_long": "deploy is 2,500 characters, too long for one personal memory (the limit is 2,000). Nothing "
                     "changed. Shorten it first with `mnemolith team edit deploy \"...\"`, then take it back.",
    "team_conflict": "deploy is in conflict: two people changed it. Settle that first with `mnemolith team keep "
                     "deploy mine` (or `theirs`), or by editing the file.",
    "engine_flip": "Another, older copy of Mnemolith on this computer keeps restarting the engine with its own "
                   "version, so the two take turns restarting it. Every copy of Mnemolith on this computer should be "
                   "the same version: update that copy to stop this. The installer at "
                   "https://mnemolith.dev/install.html upgrades a copy it installed, or run `uv tool upgrade "
                   "mnemolith` (or your pipx or pip upgrade) for a copy installed another way.",
    "newer_engine": "It was started by Mnemolith 0.6.0, newer than this install (0.5.0), so it was left running: "
                    "this version doesn't restart the engine to go back to an older one. Update this install to "
                    "0.6.0 or later to match it.",
    "dashboard_opened": "Opened the Mnemolith dashboard in the default browser: http://127.0.0.1:7381/#token=t\nIt "
                        "runs inside this AI tool's Mnemolith server, so it stops when the AI tool closes; "
                        "`mnemolith ui` runs one that stays open on its own.",
    "dashboard_not_opened": "The Mnemolith dashboard is running, but the browser couldn't be opened from here. Open "
                            "this in your browser: http://127.0.0.1:7381/#token=t\nIt runs inside this AI tool's "
                            "Mnemolith server, so it stops when the AI tool closes; `mnemolith ui` runs one that "
                            "stays open on its own.",
    "dashboard_failed": "The Mnemolith dashboard couldn't be started: boom\nMemories still work. You can also run "
                        f"`mnemolith ui` in a terminal, or tell us at {C}",
    "team_confirmed": "Confirmed team:deploy: .mnemolith/team/memories/deploy.md now records the current versions of "
                      "its files. Tell the user it's a change in the repo for them to commit.",
    "team_shared": "Shared as team:deploy: .mnemolith/team/memories/deploy.md (mnemolith.md was updated too). They're "
                   "changes in the repo for the user to review and commit; don't commit them yourself.",
    "team_secret_override": " If the user is sure it isn't a secret, they can share it themselves from the terminal or "
                            "the dashboard.",
    "team_fix_becomes": "An approved fix becomes a change to the memory's file that the user commits.",
    "team_needs_git": "This repo's team memory is off on this computer: team memory is shared through git, and git "
                      "can't be used here. Personal memories work as usual. Tell the user once, briefly. Installing "
                      "git (on a Mac, Apple's command line developer tools) turns it back on the next time the AI "
                      "tool starts.",
    "team_unchecked": "Mnemolith couldn't check whether this repo's team memory can be used on this computer, so "
                      "team memory is off for now. Personal memories work as usual. Tell the user once, briefly. "
                      f"Mnemolith checks again on the next request; if it keeps happening, tell us at {C}",
    "still_starting": "Mnemolith is still starting (starting its engine and loading the search model; the first "
                      "start downloads the model, about 90 MB), so nothing was looked up yet. That doesn't mean there "
                      "are no memories. Try again in a moment.",
    "folder_unreadable": "Mnemolith can't open the folder MNEMOLITH_REPO names (/work/notes): it isn't there or "
                         "can't be read. Nothing was looked up. That doesn't mean there are no memories. Fix "
                         "MNEMOLITH_REPO in this tool's MCP settings, or give this tool access to the folder.",
    "old_desktop_connection": "This is an older, separate Mnemolith connection in Claude Desktop, not the one that "
                              "holds this folder's memories. Nothing was looked up here. That doesn't mean there are "
                              "no memories. Claude Desktop now uses the Mnemolith extension for the folder “notes” in "
                              "your home folder: use the extension's tools (from “Mnemolith: memory for your project "
                              "folder”) instead of this connection's. Tell the user, once, how to remove this older "
                              "connection: in `mnemolith ui`, Settings → AI tools → Claude Desktop → Remove the "
                              "older connection (or remove the \"mnemolith\" entry from claude_desktop_config.json), "
                              "then quit and reopen Claude Desktop.",
    "old_connection_also": "Claude Desktop also has an older, separate Mnemolith connection (the \"mnemolith\" entry "
                           "in claude_desktop_config.json), so Claude may see two memory stores. Remove it in "
                           "`mnemolith ui`: Settings → AI tools → Claude Desktop → Remove the older connection.",
    "extension_folder": "Tell the user once, in passing, that Mnemolith keeps memories for the folder “code” in "
                        "your home folder, the repository that the folder “code/notes” in your home folder is in; "
                        "the folder “code/notes” in your home folder is “Your work folder” in the Mnemolith "
                        "extension's settings in Claude Desktop (MNEMOLITH_REPO) and can be changed there.",
    "no_memories_yet": "No current memories match this: project shop has no memories yet.",
    "none_match": "None of this project's 5 memories match this.",
    "no_current_memories": "No current memories match this: project shop has no current memories, only 2 older "
                           "memories that were retired, replaced or marked possibly outdated.",
    "project_folder_unchecked": "Couldn't find beta-test's folder (/work/beta-test): 4 memories linked to files "
                                "weren't checked and none was marked. If it moved, run `mnemolith add` in the "
                                "folder's new place (it keeps the name beta-test), or use Add project in "
                                "`mnemolith ui`.",
    "project_folder_not_confirmed": "Not confirmed: couldn't find beta-test's folder (/work/beta-test), so m7 can't be "
                                    "re-linked to its files. Nothing changed. If it moved, run `mnemolith add` in the "
                                    "folder's new place (it keeps the name beta-test), or use Add project in "
                                    "`mnemolith ui`.",
    "project_folder_not_saved": "Not saved: couldn't find beta-test's folder (/work/beta-test), where its files are "
                                "checked, so they can't be linked. Nothing changed. If it moved, run `mnemolith add` "
                                "in the folder's new place (it keeps the name beta-test), or use Add project in "
                                "`mnemolith ui`.",
    "project_folder_unknown": "Not saved: Mnemolith doesn't know where beta-test's folder is, so that memory's files "
                              "can't be checked from here. Nothing changed. Run `mnemolith add` in that folder, or "
                              "use Add project in `mnemolith ui`.",
    "files_unchecked": "Couldn't check 2 linked files (no permission to read them). They didn't change any memory: "
                       "those linked to them stay as they were (unless another of their files changed), and may be "
                       "out of date until they can be checked again. Give this "
                       "tool (or your terminal app) "
                       "permission to read them: on a Mac, it may need access in System Settings → Privacy & "
                       "Security → Files and Folders. Or check their file permissions.",
    "team_files_unchecked": "Couldn't check the team memories (.mnemolith/ in the repo) against their files. They stay as "
                      "they were, and may be out of date. Run check_stale again later.",
}


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    monkeypatch.delenv("AETHER_NO_TERMINAL", raising=False)


@pytest.fixture(params=["claude desktop", "no terminal setting"])
def desktop(request, monkeypatch):
    if request.param == "claude desktop":
        monkeypatch.setattr(config, "SOURCE", "claude-desktop")
        monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    else:
        monkeypatch.setattr(config, "SOURCE", "cursor")
        monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    return request.param


def hint_functions():
    return {name: fn for name, fn in vars(hints).items()
            if inspect.isfunction(fn) and fn.__module__ == hints.__name__ and not name.startswith("_")
            and name not in ("plain", "desktop", "app", "open_dashboard")}


# Words that send someone to a terminal or to git commands. Plain words must not use them: inside Claude Desktop
# there may be no terminal, and "commit" or "git add" are git commands. Plain team wording says a change "reaches the
# team once it's saved in git" instead.
NO_TERMINAL_WORDS = ("terminal", "`mnemolith ", "mnemolith doctor", "git add", "commit")


def says_no_command(text: str) -> bool:
    low = text.lower()
    return not any(word in low for word in NO_TERMINAL_WORDS)


def test_every_hint_has_a_sample_and_a_pinned_terminal_wording():
    assert set(hint_functions()) == set(SAMPLES) == set(TERMINAL)


def test_terminal_wording_is_exactly_as_before(terminal):
    assert not hints.plain()
    for name, fn in hint_functions().items():
        assert fn(*SAMPLES[name]) == TERMINAL[name], name
    assert hints.open_dashboard() == "`mnemolith ui`"


def test_no_hint_names_a_command_when_there_may_be_no_terminal(desktop):
    assert hints.plain()
    for name, fn in hint_functions().items():
        text = fn(*SAMPLES[name])
        assert says_no_command(text), (name, text)
        assert text != TERMINAL[name]
    assert says_no_command(hints.open_dashboard())


def test_the_no_terminal_setting_is_read_like_the_others(monkeypatch):
    monkeypatch.setattr(config, "SOURCE", "claude-code")
    for value, on in (("1", True), ("yes", True), ("0", False), ("", False)):
        monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", value)
        assert hints.plain() is on, value
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL")
    monkeypatch.setenv("AETHER_NO_TERMINAL", "1")  # config._env's older name, like every setting
    assert hints.plain()


def test_plain_words_link_only_pages_that_exist(desktop):
    import re
    for name, fn in hint_functions().items():
        for page in re.findall(r"https://mnemolith\.dev/([\w.-]+)", fn(*SAMPLES[name])):
            assert (ROOT / "docs" / page).is_file(), (name, page)
    assert "id=\"start\"" in (ROOT / "docs" / "team.html").read_text(encoding="utf-8")  # TEAM_PAGE's anchor


def test_messages_the_tools_return_name_no_command_in_claude_desktop(desktop, standin, tmp_path, monkeypatch):
    # through the code that returns them, not just hints.py
    assert says_no_command(server.store_down(server.EngineDown("its engine isn't running")))
    monkeypatch.setattr(engine.platform, "system", lambda: "Windows")
    assert says_no_command(engine.java_install_hint())
    assert says_no_command(engine.port_taken_message())
    assert says_no_command(server.mark_outdated("team:deploy", "wrong"))
    root = make_folder(tmp_path, with_dot_git=False)
    monkeypatch.chdir(root)
    monkeypatch.setenv("MNEMOLITH_REPO", str(root))
    assert says_no_command(server.share_with_team(fact="Deploys go out on Fridays."))
    server.remember("Deploys go out on Fridays.")
    standin.replaces_supported = False
    reply = server.remember("Deploys go out on Thursdays.", replaces="m1")
    assert reply.startswith("Not saved: the running Mnemolith engine is older") and says_no_command(reply)
    with pytest.raises(ui.ApiError) as e:
        ui.api_memory_edit({}, {"id": "m1", "text": "Deploys go out on Thursdays."})
    assert says_no_command(str(e.value))
    with pytest.raises(team.TeamError) as e:
        team.add(root, "Deploys go out on Fridays.", [])
    assert says_no_command(str(e.value))


# Literal strings outside docstrings read the same in every mode, so in these modules none may use NO_TERMINAL_WORDS
# (terminal wording goes through hints), except where nothing reaches a Claude Desktop user, each with its reason.
NO_TERMINAL_EXCEPTIONS = {
    "engine.py": {"stop": "`mnemolith stop` / `mnemolith uninstall` only"},
    "team.py": {
        "README": "text of .mnemolith/team/README.md, written into the repo for developers",
        "INDEX_NOTE": "HTML comment at the top of mnemolith.md (file content)",
        "pr_description": "pull request body written by the `mnemolith team` command and CI",
        "pr_comment": "pull request comment written by the CI action",
        "WORKFLOW_TEXT": "GitHub Actions workflow written into the repo",
        "STARTER_PROMPT": "prompt for the AI run that `mnemolith team init` starts from the command line",
    },
    "mender.py": {
        "approve_team": "dashboard reply after approving a team memory fix; team memory needs git, like ui.py's "
                        "api_team_keep",
    },
}


def literal_strings(module: str):
    """(owner, text) for every string literal outside a docstring; owner is the enclosing function, class or
    top-level name."""
    tree = ast.parse((ROOT / "mnemolith" / module).read_text(encoding="utf-8"))
    docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                  if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                  and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    found = []

    def visit(node, owner):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            owner = node.name
        elif isinstance(node, ast.Assign) and owner is None:
            owner = getattr(node.targets[0], "id", None)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            found.append((owner, node.value))
        for child in ast.iter_child_nodes(node):
            visit(child, owner)
    visit(tree, None)
    return found


# ---------- the dashboard page ----------

PAGE_SOURCE = ROOT / "mnemolith" / "ui" / "index.html"
# How the page names a command; every one of these may only appear in its TERMINAL_WORDS table.
PAGE_COMMAND_WORDS = ("mnemolith ui", "mnemolith uninstall", "mnemolith team draft", "`mnemolith ", "in a terminal",
                      "your terminal")


def page_table(source: str, name: str) -> dict:
    import re
    body = source.split(f"const {name} = {{", 1)[1].split("\n};", 1)[0]
    return dict(re.findall(r'^\s*(\w+): "((?:[^"\\]|\\.)*)",?$', body, re.M))


def test_the_page_says_commands_only_from_its_terminal_table():
    source = PAGE_SOURCE.read_text(encoding="utf-8")
    terminal, plain = page_table(source, "TERMINAL_WORDS"), page_table(source, "PLAIN_WORDS")
    assert terminal and plain and set(plain) <= set(terminal)
    # Anish's wording (2026-12-08)
    assert plain["uninstall"] == ("To uninstall, remove Mnemolith from Claude Desktop’s extension settings. "
                                  "Removing it doesn’t delete your memories.")
    for key, text in plain.items():
        assert says_no_command(text), (key, text)
    outside = source.replace(source.split("const TERMINAL_WORDS = {", 1)[1].split("\n};", 1)[0], "")
    for word in PAGE_COMMAND_WORDS:
        assert word not in outside, word
    # every terminal sentence the page uses has a plain one, or sits on a PLAIN-only-false branch with no plain text
    import re
    used = set(re.findall(r"TERMINAL_WORDS\.(\w+)", outside))
    assert used <= set(terminal)
    commands_only = {"uninstallCommand", "draftCommand", "nothingSharedEnd", "noKeyCommand", "noKeyEnd"}
    assert used - commands_only <= set(plain), used - commands_only - set(plain)


@pytest.mark.parametrize("plain, embedded, expected", [(False, False, ""), (True, False, "plain"),
                                                       (False, True, "embedded"), (True, True, "plain embedded")])
def test_the_page_is_served_with_its_mode(monkeypatch, plain, embedded, expected):
    monkeypatch.setattr(config, "SOURCE", "claude-desktop" if plain else "claude-code")
    monkeypatch.delenv("MNEMOLITH_NO_TERMINAL", raising=False)
    page = ui.page(embedded).decode("utf-8")
    assert f'<meta name="mnemolith-mode" content="{expected}">' in page
    assert page.count('<meta name="mnemolith-mode"') == 1


@pytest.mark.parametrize("module", ["server.py", "engine.py", "javart.py", "mender.py", "team.py"])
def test_no_literal_the_tools_can_return_sends_anyone_to_a_terminal(module):
    allowed = NO_TERMINAL_EXCEPTIONS.get(module, {})
    wrong = [(owner, text[:80]) for owner, text in literal_strings(module)
             if not says_no_command(text) and owner not in allowed]
    assert wrong == [], wrong


def test_a_maybe_secret_refused_by_share_with_team_points_only_at_the_dashboard(desktop, tmp_path, monkeypatch):
    root = make_folder(tmp_path, with_dot_git=False)
    monkeypatch.chdir(root)
    monkeypatch.setenv("MNEMOLITH_REPO", str(root))
    monkeypatch.setattr(server, "root_for_save", lambda: "")
    monkeypatch.setattr(server, "repo_root", lambda: root)
    monkeypatch.setattr(team, "joined", lambda root: True)
    monkeypatch.setattr(team, "starter_limit", lambda: None)
    monkeypatch.setattr(team, "ai_allowed", lambda root: True)
    monkeypatch.setattr(team, "similar", lambda root, text: None)

    def maybe_secret(*a, **k):
        raise team.SecretFound([{"what": "a long random-looking string", "shown": "abcd…", "hard": False}])
    monkeypatch.setattr(team, "add", maybe_secret)
    reply = server.share_with_team(fact="The staging key is abcdefghijklmnop.")
    assert reply.endswith(" If the user is sure it isn't a secret, they can share it themselves from the dashboard.")
    assert says_no_command(reply)


def test_only_docstrings_comments_and_command_line_code_name_commands():
    """The grep in the plan, as a test: in the server-side modules, a "`mnemolith ..." string outside a docstring is
    only in code the command line alone reaches, or in text written into files for developers."""
    allowed = {
        "engine.py": {"stop"},  # `mnemolith stop` / `mnemolith uninstall` only
        "team.py": {"README", "INDEX_NOTE", "pr_description", "WORKFLOW_TEXT"},  # file and pull request text
    }
    for name in ("server.py", "engine.py", "javart.py", "mender.py", "team.py"):
        tree = ast.parse((ROOT / "mnemolith" / name).read_text(encoding="utf-8"))
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                      and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        found = set()

        def visit(node, owner):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                owner = node.name
            elif isinstance(node, ast.Assign) and owner is None:
                owner = getattr(node.targets[0], "id", None)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "`mnemolith " in node.value \
                    and id(node) not in docstrings:
                found.add(owner)
            for child in ast.iter_child_nodes(node):
                visit(child, owner)
        visit(tree, None)
        assert found <= allowed.get(name, set()), (name, found)
