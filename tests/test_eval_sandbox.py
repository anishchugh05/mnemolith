"""The evaluation never touches your real Mnemolith: each run gets its own scratch home and port (eval/sandbox.py),
cleaned up however the run ends.

The first tests need no engine: a sleeping Python process whose command line names the scratch home's data folder
stands in for a run's engine. The last ones are the proof, with real engines: a stand-in for your own store is
running while the eval does a dry run (no Claude), and afterwards it is byte-for-byte unchanged and nothing of the
run is left. Run with `python -m pytest tests`.
"""
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
EVAL = REPO / "eval"

spec = importlib.util.spec_from_file_location("eval_sandbox", EVAL / "sandbox.py")
sandbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sandbox)


posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="eval/sandbox.py finds and stops engines with `ps` and os.waitpid(WNOHANG), which Windows doesn't have")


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


def wait_for(condition, timeout=30.0, step=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(step)
    return False


def fake_engine(home: Path, mention_home: bool = True) -> subprocess.Popen:
    """A process that looks like the run's engine to teardown: its command line names home/data, and engine.pid
    holds its PID, as the real engine's start() writes it."""
    args = ["--dir", str(home / "data")] if mention_home else ["--dir", "/somewhere/else"]
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", *args])
    (home / "engine.pid").write_text(str(p.pid), encoding="utf-8")
    return p


@pytest.fixture
def caller(tmp_path, monkeypatch):
    """Whoever starts the eval, with their own Mnemolith home and port (never the real ones, in tests)."""
    home = tmp_path / "callers-mnemolith"
    home.mkdir()
    monkeypatch.setenv("MNEMOLITH_HOME", str(home))
    monkeypatch.setenv("MNEMOLITH_PORT", str(sandbox.free_port()))
    return home


@pytest.fixture
def root(tmp_path):
    return tmp_path / "runs" / ".sandboxes"


def open_box(root, name="batch-task-mnemolith-1"):
    return sandbox.Sandbox(name, root=root, cache=root.parent / ".cache")


# ---------- where a run's Mnemolith lives ----------

def test_a_run_gets_its_own_home_and_port_never_the_callers(caller, root):
    need_symlinks(caller)
    with open_box(root) as box:
        env = box.env(MNEMOLITH_PROJECT="eval-x")
        assert env["MNEMOLITH_HOME"] == str(box.home) and box.home.is_dir()
        assert int(env["MNEMOLITH_PORT"]) == box.port
        assert box.port not in (int(os.environ["MNEMOLITH_PORT"]), 7380)
        assert env["MNEMOLITH_PROJECT"] == "eval-x"
        # the big downloads are shared through the eval's cache, not ~/.mnemolith
        assert (box.home / "models").resolve() == (root.parent / ".cache" / "models").resolve()
    assert not box.home.exists()


def test_settings_that_point_at_a_real_project_are_not_passed_on(caller, root, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_REPO", "/some/real/project")
    monkeypatch.setenv("MEMORY_REPO", "/some/real/project")
    with open_box(root) as box:
        env = box.env()
    assert "MNEMOLITH_REPO" not in env and "MEMORY_REPO" not in env


@pytest.mark.parametrize("where", ["is the caller's home", "is inside it", "contains it"])
def test_a_scratch_home_that_overlaps_the_callers_home_is_refused(caller, tmp_path, where):
    root, name = {"is the caller's home": (caller.parent, caller.name),
                  "is inside it": (caller, "run"),
                  "contains it": (caller.parent.parent, caller.parent.name)}[where]
    with pytest.raises(sandbox.SandboxError, match="overlaps your Mnemolith home"):
        with sandbox.Sandbox(name, root=root, cache=tmp_path / "cache"):
            pytest.fail("the sandbox shouldn't open")
    assert caller.is_dir() and list(caller.iterdir()) == []  # and nothing was written there


# ---------- clean-up, however the run ends ----------

@posix_only
@pytest.mark.parametrize("error", [ValueError, KeyboardInterrupt])
def test_clean_up_runs_when_the_run_fails_or_is_interrupted(caller, root, error):
    with pytest.raises(error):
        with open_box(root) as box:
            engine = fake_engine(box.home)
            raise error("the run went wrong")
    assert engine.wait(timeout=10) is not None  # stopped
    assert not box.home.exists()


@posix_only
def test_clean_up_runs_on_sigterm(caller, root, tmp_path):
    ready = tmp_path / "ready"
    script = f"""
import importlib.util, subprocess, sys, time
from pathlib import Path
spec = importlib.util.spec_from_file_location("s", {str(EVAL / "sandbox.py")!r})
s = importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
s.install_signal_handlers()
with s.Sandbox("run", root=Path({str(root)!r}), cache=Path({str(tmp_path / "cache")!r})) as box:
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "--dir", str(box.home / "data")],
                         start_new_session=True)
    (box.home / "engine.pid").write_text(str(p.pid))
    Path({str(ready)!r}).write_text(str(p.pid))
    time.sleep(120)
"""
    run = subprocess.Popen([sys.executable, "-c", script])
    assert wait_for(ready.exists), "the run never got going"
    engine_pid = int(ready.read_text(encoding="utf-8"))
    run.send_signal(signal.SIGTERM)
    assert run.wait(timeout=30) == 128 + signal.SIGTERM
    assert not (root / "run").exists()
    assert wait_for(lambda: not sandbox.alive(engine_pid), timeout=5)


GRANDCHILD = """
import subprocess, sys, time
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])  # as `uv run` starts seed.py
open(sys.argv[1], "w").write(str(g.pid))
time.sleep(120)
"""


@posix_only
def test_a_childs_own_children_are_stopped_when_it_runs_out_of_time(tmp_path):
    ready = tmp_path / "grandchild"
    with pytest.raises(subprocess.TimeoutExpired):
        sandbox.run_child([sys.executable, "-c", GRANDCHILD, str(ready)], timeout=5)
    assert ready.exists() and ready.read_text(encoding="utf-8"), "the grandchild never started: this proves nothing"
    assert wait_for(lambda: not sandbox.alive(int(ready.read_text(encoding="utf-8"))), timeout=10)


@posix_only
@pytest.mark.parametrize("sig", ["SIGINT", "SIGTERM"])
def test_a_childs_own_children_are_stopped_when_the_run_is_interrupted(tmp_path, sig):
    """What leaked an engine: only run.py got the signal, subprocess.run killed `uv run`, and the seed.py under it
    lived on and started the run's engine again after the sandbox had stopped it."""
    ready = tmp_path / "grandchild"
    script = f"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("s", {str(EVAL / "sandbox.py")!r})
s = importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
s.install_signal_handlers()
s.run_child([sys.executable, "-c", {GRANDCHILD!r}, {str(ready)!r}])
"""
    run = subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.DEVNULL)
    try:
        assert wait_for(lambda: ready.exists() and ready.read_text(encoding="utf-8")), "the grandchild never started"
        grandchild = int(ready.read_text(encoding="utf-8"))
        run.send_signal(getattr(signal, sig))  # to run.py alone, as `kill <pid>` does, not to its process group
        assert run.wait(timeout=30) != 0
        assert wait_for(lambda: not sandbox.alive(grandchild), timeout=10), "the child's own child is still running"
    finally:
        run.kill()
        run.wait()


@posix_only
@pytest.mark.parametrize("left, problem", [("Z", False), ("S", True)])
def test_a_group_that_cant_be_signalled_is_gone_only_if_just_zombies_are_left(monkeypatch, left, problem):
    """macOS answers EPERM to killpg when only zombies are left in the group: that counts as gone. EPERM with a live
    process left in it is a clean-up problem, never "gone"."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    try:
        def denied(pgid, sig):
            assert pgid == child.pid  # only ever the child's own group
            raise PermissionError(1, "Operation not permitted")
        monkeypatch.setattr(sandbox.os, "killpg", denied)
        monkeypatch.setattr(sandbox, "group_members", lambda pgid: [(child.pid, left)])
        problems = sandbox.stop_group(child)
        assert bool(problems) == problem, problems
        if problem:
            assert "still running" in problems[0]
        assert child.poll() is not None  # the child itself is stopped either way
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@posix_only
@pytest.mark.parametrize("ps, cause", [(FileNotFoundError(2, "No such file or directory: 'ps'"), "No such file"),
                                       ((1, "ps: illegal option"), "exit 1: ps: illegal option")])
def test_when_the_process_list_fails_the_problem_says_why_and_it_isnt_called_gone(monkeypatch, ps, cause):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if cmd[0] != "ps":
            return real_run(cmd, **kwargs)
        if isinstance(ps, BaseException):
            raise ps
        return subprocess.CompletedProcess(cmd, ps[0], "", ps[1])
    try:
        monkeypatch.setattr(sandbox.os, "killpg", lambda pgid, sig: (_ for _ in ()).throw(PermissionError(1, "EPERM")))
        monkeypatch.setattr(sandbox.subprocess, "run", run)
        problems = sandbox.stop_group(child)
        assert len(problems) == 1 and "still running" in problems[0] and cause in problems[0], problems
        assert child.poll() is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@posix_only
def test_group_members_lists_a_live_child_and_nothing_once_it_has_gone():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    try:
        members = sandbox.group_members(child.pid)
        assert members and members[0][0] == child.pid and not members[0][1].startswith("Z")
    finally:
        child.kill()
        child.wait()
    assert sandbox.group_members(child.pid) == []


@posix_only
def test_a_pid_that_isnt_the_runs_engine_is_never_killed(caller, root):
    box = open_box(root).__enter__()
    other = fake_engine(box.home, mention_home=False)  # e.g. the PID was reused by some other program
    try:
        box.__exit__(None, None, None)  # a warning, not an error: the batch goes on
        assert any("isn't this run's engine" in p for p in box.problems), box.problems
        assert other.poll() is None, "another program was killed"
        assert box.home.exists()  # kept as evidence, for sweep() to try again
    finally:
        other.kill()
        other.wait()
    assert sandbox.sweep(root) and not box.home.exists()


@posix_only
def test_an_engine_that_never_wrote_its_pid_file_is_still_stopped(caller, root):
    with open_box(root) as box:
        engine = fake_engine(box.home)
        (box.home / "engine.pid").unlink()  # killed between starting the engine and writing engine.pid
    assert engine.wait(timeout=10) is not None
    assert not box.home.exists() and box.problems == []


@posix_only
def test_a_similar_folder_name_is_not_mistaken_for_the_runs_engine(caller, root):
    box = open_box(root, "run").__enter__()
    neighbour = root / "run2"
    neighbour.mkdir()
    other = fake_engine(neighbour)  # --dir .../run2/data contains .../run/data as text, but isn't it
    try:
        box.__exit__(None, None, None)
        assert other.poll() is None, "another run's engine was killed"
        assert not box.home.exists()
    finally:
        other.kill()
        other.wait()


@posix_only
def test_java_is_linked_only_once_the_cache_has_it_and_a_download_is_kept(caller, root):
    cache = root.parent / ".cache"
    (cache / "java").mkdir(parents=True)  # an empty leftover folder isn't a Java to share
    with open_box(root, "empty-cache") as box:
        assert not (box.home / "java").exists()
    (cache / "java").rmdir()
    with open_box(root, "first") as box:
        assert not (box.home / "java").exists()  # nothing to share yet; Mnemolith downloads into the scratch home
        (box.home / "java" / "jdk" / "bin").mkdir(parents=True)  # as javart.download() leaves it
        (box.home / "java" / "jdk" / "bin" / "java").write_text("", encoding="utf-8")
    assert (cache / "java" / "jdk" / "bin" / "java").is_file()  # handed to the cache
    with open_box(root, "second") as box:
        assert (box.home / "java").is_symlink() and (box.home / "java").resolve() == (cache / "java").resolve()
    assert (cache / "java" / "jdk" / "bin" / "java").is_file()  # deleting the run's home left the cache alone


@posix_only
def test_sweep_cleans_up_after_a_killed_run_and_leaves_a_running_one_alone(caller, root):
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    killed = open_box(root, "killed-run").__enter__()
    (killed.home / sandbox.OWNER).write_text(json.dumps({"pid": gone.pid, "port": killed.port}), encoding="utf-8")
    engine = fake_engine(killed.home)

    live_owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    running = open_box(root, "running-run").__enter__()
    (running.home / sandbox.OWNER).write_text(json.dumps({"pid": live_owner.pid, "port": running.port}), encoding="utf-8")
    try:
        report = sandbox.sweep(root)
        assert report == ["killed-run: cleaned up (its run was killed)"]
        assert engine.wait(timeout=10) is not None and not killed.home.exists()
        assert running.home.exists()
    finally:
        live_owner.kill()
        live_owner.wait()
        shutil.rmtree(running.home, ignore_errors=True)


# ---------- the proof: real engines, a dry run, and a stand-in for your own store ----------

def have_engine():
    try:
        from mnemolith import engine
        engine.find_java()
        return engine.JAR.exists()
    except Exception:
        return False


needs_engine = pytest.mark.skipif(not have_engine() or not shutil.which("uv") or not shutil.which("make"),
                                  reason="needs Java, the engine jar, uv and make")


def snapshot(home: Path) -> dict:
    """Every file under the home, with its size and SHA-256."""
    return {str(p.relative_to(home)): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(home.rglob("*")) if p.is_file()}


@pytest.fixture
def your_store(tmp_path):
    """A stand-in for your own Mnemolith: its own home, its engine running on its own port, one memory saved.
    Yields (env pointing at it, home, port). Stopped afterwards."""
    home, port = tmp_path / "your-mnemolith", sandbox.free_port()
    env = dict(os.environ, MNEMOLITH_HOME=str(home), MNEMOLITH_PORT=str(port), MNEMOLITH_EMBEDDER="fake",
               MNEMOLITH_PROJECT="your-project", MNEMOLITH_SOURCE="test")
    env.pop("MNEMOLITH_REPO", None)
    own = dict(env, PYTHONPATH=str(REPO), PYTHONIOENCODING="utf-8")  # this repo's mnemolith, for the stand-in's own commands only
    try:  # stopped even when starting it or saving the memory fails, times out or is interrupted
        out = subprocess.run([sys.executable, "-c", "from mnemolith import engine, server; engine.ensure_running(); "
                              "print(server.remember('Your own memory, which no eval run may change.'))"],
                             cwd=tmp_path, env=own, capture_output=True, text=True, timeout=120, encoding="utf-8")
        assert out.returncode == 0 and "Saved" in out.stdout, out.stdout + out.stderr
        yield env, home, port
    finally:
        stop = subprocess.run([sys.executable, "-m", "mnemolith", "stop"], env=own, capture_output=True, text=True,
                              timeout=60, encoding="utf-8", errors="replace")
        # a failed stop fails the teardown with what it said; the session's leak check is the fallback after that
        assert stop.returncode == 0, f"`mnemolith stop` failed (exit {stop.returncode}): {stop.stdout}{stop.stderr}"


@pytest.fixture
def dry_run(tmp_path):
    """Starts run.py --dry-run of one task, testing this repo's code. No Claude. A run still going when the test ends
    (it failed or was interrupted) gets SIGTERM, which run.py's sandbox turns into a clean-up of its engine and home;
    the leak check in conftest.py catches anything left after that."""
    runs = []

    def start(env, suite="v2", arms="mnemolith", task="price-speed"):
        env = dict(env, EVAL_RUNS_DIR=str(tmp_path / "runs"), EVAL_SANDBOX_LOG=str(tmp_path / "sandbox-log.jsonl"),
                   PYTHONIOENCODING="utf-8")
        runs.append(subprocess.Popen([sys.executable, "run.py", "--dry-run", "--local", "--suite", suite,
                                      "--arms", arms, "--tasks", task],
                                     cwd=EVAL, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     encoding="utf-8"))
        return runs[-1]
    yield start
    for run in runs:
        if run.poll() is None:
            run.terminate()
            try:
                run.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                run.kill()
                run.communicate()


def your_memories(port):
    """What your stand-in project holds, asked of its engine (MEM.LIST only reads)."""
    import redis
    return redis.Redis(host="127.0.0.1", port=port, protocol=2, decode_responses=True).execute_command(
        "MEM.LIST", "your-project")


def check_nothing_left(tmp_path, home, port, before, memories_before):
    assert snapshot(home) == before, "your store's files changed"
    assert your_memories(port) == memories_before, "your project's memories changed"
    left = tmp_path / "runs" / ".sandboxes"
    assert not left.exists() or list(left.iterdir()) == [], f"left behind: {list(left.iterdir())}"
    for line in (tmp_path / "sandbox-log.jsonl").read_text(encoding="utf-8").splitlines():
        run = json.loads(line)
        assert run["port"] != port and not Path(run["home"]).exists()
        assert not sandbox.port_open(run["port"]), "the run's engine is still running"


@posix_only
@pytest.mark.engine
@needs_engine
@pytest.mark.parametrize("suite, arms, task", [
    ("v2", "mnemolith", "price-speed"),
    # round 3: two teammates' personal memories and team memory, whose settings live in the home (team.py)
    ("v3", "mnemolith,team", "payments-ours"),
])
def test_a_dry_run_never_touches_your_store_even_while_your_engine_runs(your_store, dry_run, tmp_path, suite, arms, task):
    env, home, port = your_store
    before, memories_before = snapshot(home), your_memories(port)
    assert len(memories_before) == 1
    time.sleep(1)
    assert snapshot(home) == before, "your store changes by itself, so this test can't tell anything"

    run = dry_run(env, suite, arms, task)
    out, err = run.communicate(timeout=600)
    assert run.returncode == 0, out + err

    runs = [json.loads(line) for line in (tmp_path / "sandbox-log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(runs) == len(arms.split(",")) and all(r["ended_by"] is None for r in runs)
    if arms == "mnemolith,team":
        runs = [r for r in runs if "mnemolith" in Path(r["home"]).name]  # team memory is files, not the engine
    assert runs[0]["saved_bytes"] > 0, "the run saved nothing in its sandbox, so this proves nothing"
    check_nothing_left(tmp_path, home, port, before, memories_before)


@posix_only
@pytest.mark.engine
@needs_engine
def test_a_dry_run_interrupted_partway_cleans_up_and_never_touches_your_store(your_store, dry_run, tmp_path):
    env, home, port = your_store
    before, memories_before = snapshot(home), your_memories(port)
    run = dry_run(env)
    sandboxes = tmp_path / "runs" / ".sandboxes"

    def engine_started():
        return any((h / "engine.pid").exists() for h in sandboxes.glob("*")) if sandboxes.exists() else False
    assert wait_for(engine_started, timeout=300), "the run's engine never started"
    pid = int(next(sandboxes.glob("*/engine.pid")).read_text(encoding="utf-8"))
    run.send_signal(signal.SIGINT)
    out, err = run.communicate(timeout=120)
    assert run.returncode != 0 and "Stopped." in err, out + err
    assert wait_for(lambda: not sandbox.alive(pid), timeout=10), "the run's engine is still running"
    runs = [json.loads(line) for line in (tmp_path / "sandbox-log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert runs and runs[0]["ended_by"] == "KeyboardInterrupt"
    check_nothing_left(tmp_path, home, port, before, memories_before)
