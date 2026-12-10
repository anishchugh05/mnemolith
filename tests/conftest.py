"""Tests marked `engine` start real engines and take several seconds, so `python -m pytest tests` skips them.
Run them with `python -m pytest tests -m engine` (the release checklist does)."""
import os
import sys
from pathlib import Path

import pytest

# Every pytest run is a scratch run (engine.scratch_run): anything a test, or a subprocess it starts, does that reaches
# the real home or the real engine port (7380) is refused. Set before mnemolith is imported, so it holds at import time.
os.environ["MNEMOLITH_SCRATCH"] = "1"

from mnemolith import config as _config  # noqa: E402

_IMPORT_HOME = _config.HOME  # the real home, before any test changes it


_BASETEMP = pytest.StashKey()  # this run's basetemp, recorded by the record_basetemp fixture
_OLD_SIGTERM = pytest.StashKey()


def _sigterm(signum, frame):
    raise KeyboardInterrupt("SIGTERM")


def pytest_configure(config):
    config.addinivalue_line("markers", "engine: starts real engines (slow); run with -m engine")
    # SIGTERM (`kill <pytest pid>`, a CI timeout) would end pytest at once, skipping every fixture's finalizer and the
    # leak check below, so engines tests started would keep running. As KeyboardInterrupt, pytest stops the way it
    # does on Ctrl-C: the fixtures are torn down and pytest_sessionfinish runs.
    import signal
    import threading
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        config.stash[_OLD_SIGTERM] = signal.signal(signal.SIGTERM, _sigterm)


def pytest_unconfigure(config):
    import signal
    if _OLD_SIGTERM in config.stash:
        old = config.stash[_OLD_SIGTERM]  # None when the old handler wasn't set from Python
        signal.signal(signal.SIGTERM, signal.SIG_DFL if old is None else old)


@pytest.fixture(scope="session", autouse=True)
def record_basetemp(request, tmp_path_factory):
    """Records this run's basetemp for the leak check: every tmp folder, and so every test engine's --dir, is under it."""
    request.config.stash[_BASETEMP] = tmp_path_factory.getbasetemp()


class CouldntCheck(Exception):
    """The running processes couldn't be listed, so it's unknown whether an engine was left running."""


def _argv(pid: int, command: str) -> list:
    """The process's arguments: exact from /proc/<pid>/cmdline where there is one (Linux), else `ps`'s command split
    at white space (macOS), which can't tell an argument with a space in it from two. That only ever makes an engine
    fail to match (a basetemp with a space in it), never makes another process match."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        if raw:
            return raw.rstrip(b"\0").decode("utf-8", "replace").split("\0")
    except OSError:
        pass
    return command.split()


def _engine_dir(argv: list):
    """The --dir of a Mnemolith engine's arguments: the program is java, run with `-jar <...>/mnemolith-engine.jar`,
    and `--dir <folder>` is one of its arguments. None for any other process, whatever its command line mentions."""
    if not argv or Path(argv[0]).name.lower() not in ("java", "java.exe"):
        return None
    try:
        jar = argv[argv.index("-jar") + 1]
        folder = argv[argv.index("--dir", argv.index("-jar")) + 1]
    except (ValueError, IndexError):
        return None
    return Path(folder) if Path(jar).name == "mnemolith-engine.jar" else None


def _engines_under(base) -> list:
    """(pid, its --dir) of every Mnemolith engine process (java -jar .../mnemolith-engine.jar) whose --dir is inside
    the folder `base`, compared as resolved paths. Nothing else ever matches: not your own engine (its --dir is in
    ~/.mnemolith), not another pytest run's (its own basetemp), not a process that only mentions them.
    Raises CouldntCheck when `ps` can't be run, times out or fails: that's never taken for "none"."""
    import subprocess
    base = Path(base).resolve()
    try:
        ps = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,command="], capture_output=True, text=True, timeout=10,
                            encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError) as e:
        raise CouldntCheck(f"`ps` couldn't be run ({e})")
    if ps.returncode != 0:
        raise CouldntCheck(f"`ps` failed (exit {ps.returncode}): {ps.stderr.strip()[:200]}")
    found = []
    for line in ps.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        if not pid.isdigit() or "mnemolith-engine.jar" not in command:
            continue
        folder = _engine_dir(_argv(int(pid), command))
        if folder is not None and base in folder.resolve().parents:
            found.append((int(pid), str(folder)))
    return found


def _stop(pid: int) -> bool:
    """Stops one leaked engine by its PID: SIGTERM, then SIGKILL after 10 seconds. True once it's gone; False if it is
    still running 5 seconds after SIGKILL."""
    import signal
    import time

    def alive():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        try:  # an engine a test started is pytest's child: once it exits it's a zombie until reaped, not running
            done, _ = os.waitpid(pid, os.WNOHANG)
            return done == 0
        except ChildProcessError:
            return True  # not our child, and still there
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        deadline = time.time() + wait
        while time.time() < deadline:
            if not alive():
                return True
            time.sleep(0.1)
    return False


def _leak_report(base, grace: float = 5.0) -> list:
    """Lines to report for engines under `base` still running after `grace` seconds (one a fixture has just stopped
    may take a moment to exit); [] when there are none. The leaked ones are stopped by PID, and any that won't stop
    are named. CouldntCheck goes on."""
    import time
    deadline = time.time() + grace
    leaked = _engines_under(base)
    while leaked and time.time() < deadline:
        time.sleep(0.2)
        leaked = _engines_under(base)
    if not leaked:
        return []
    lines = [f"LEAKED ENGINES: {len(leaked)} engine(s) started by this run were still running after it ended:"]
    survivors = []
    for pid, folder in leaked:
        lines.append(f"  pid {pid}: --dir {folder}")
        if not _stop(pid):
            survivors.append(pid)
    if survivors:
        lines.append(f"Still running after SIGKILL: {', '.join(map(str, survivors))}. Stop them by hand.")
    else:
        lines.append("They are stopped now.")
    lines.append("Find the test that started them and make it stop its engine.")
    return lines


@pytest.hookimpl(trylast=True)  # after pytest's own sessionfinish, which tears the fixtures down after an interrupt
def pytest_sessionfinish(session, exitstatus):
    """Fails the run if an engine a test started is still running once every test and fixture is done, and stops it:
    each test that starts one must stop it, passed, failed or interrupted. Only engines whose data folder (--dir) is
    under this run's basetemp count; nothing else is ever signalled. A check that can't be done fails the run too."""
    base = session.config.stash.get(_BASETEMP, None)
    if base is None:
        return  # no test ran, so none started an engine
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if sys.platform == "win32":
        if reporter:
            reporter.write_line("Leaked-engine check skipped: it reads command lines with `ps`, which Windows lacks.")
        return
    try:
        lines = _leak_report(base)
    except CouldntCheck as e:
        lines = [f"LEAKED-ENGINE CHECK FAILED: {e}. It's unknown whether a test left an engine running; check with "
                 f"`ps -A -ww -o pid=,command= | grep mnemolith-engine.jar` for --dir under {base}."]
    if not lines:
        return
    if reporter:
        reporter.write("\n")  # the progress line has no newline yet
        reporter.write_sep("=", "leaked engines", red=True)
        for line in lines:
            reporter.write_line(line)
    else:
        print("\n".join(lines), file=sys.stderr)
    if session.exitstatus in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_collection_modifyitems(config, items):
    if "engine" in (config.option.markexpr or ""):  # the person chose whether to run them (-m engine / "not engine")
        return
    skip = pytest.mark.skip(reason="starts real engines; run with -m engine")
    for item in items:
        if "engine" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def no_real_claude_desktop(tmp_path_factory, monkeypatch):
    """Claude Desktop's files are never the real ones: Mnemolith reads its extension list (connect.
    claude_desktop_extension) next to claude_desktop_config.json, from the server's recall and remember too, and the
    real one on a developer's Mac may list the Mnemolith extension. Tests that need Desktop's files patch
    claude_desktop_config again, to their own tmp folder."""
    from mnemolith import connect
    folder = tmp_path_factory.getbasetemp() / "no-claude-desktop" / "Claude"
    monkeypatch.setattr(connect, "claude_desktop_config", lambda: folder / "claude_desktop_config.json")


@pytest.fixture(autouse=True)
def no_real_claude_code(tmp_path, monkeypatch):
    """Claude Code's files are never the real ones: connect.claude_code_entry reads them (CLAUDE_CONFIG_DIR moves
    .claude.json, settings and plugins; the managed folder is a system path), and the real ones on a developer's
    machine list Mnemolith. Tests that need them write their own under CLAUDE_CONFIG_DIR."""
    from mnemolith import connect
    base = tmp_path / "no-claude-code"  # per test: one test's CLAUDE.md is never another's
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(base / "config"))
    monkeypatch.delenv("CLAUDE_CODE_PLUGIN_CACHE_DIR", raising=False)
    monkeypatch.setattr(connect, "claude_managed_dir", lambda: base / "managed")


class _NoEngine:
    """server.db() in a test that gives none of its own: no project has a recorded folder (a GET of
    mnemolith:repo:<project> answers "none"), and anything else fails as a stopped engine does. Since the
    false-deleted fix a failed folder lookup is an error, never "no folder", so tests that stand in only for
    server.run need this answer to check files in the folder they pass, as before."""

    def get(self, key):
        from mnemolith import server
        if key.startswith(server.REPO_KEY):
            return None
        raise _down()

    def __getattr__(self, name):
        raise _down()


def _down():
    import redis
    return redis.ConnectionError("no engine in this test")


@pytest.fixture(autouse=True)
def no_engine_by_default(monkeypatch):
    """server._db is _NoEngine unless a test sets server.db or server._db itself (those win: they run later)."""
    from mnemolith import server
    monkeypatch.setattr(server, "_db", _NoEngine())


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def session_port() -> int:
    """One free port for this pytest run, never the real engine's (7380). A fixed port here let two runs at once
    reach each other's engines and hang."""
    from mnemolith import engine
    port = _free_port()
    while port == engine.DEFAULT_PORT:
        port = _free_port()
    return port


@pytest.fixture(autouse=True)
def never_the_real_port(monkeypatch, session_port):
    """No test uses the real engine's port (7380), here or in a subprocess it starts. engine.check_scratch refuses it
    for any run with the fake embedder, which most tests set; tests that start real engines choose their own port."""
    from mnemolith import config
    monkeypatch.setattr(config, "PORT", session_port)
    monkeypatch.setenv("MNEMOLITH_PORT", str(session_port))


def _home_paths(modules, home):
    """(module, name, path) for every module-level pathlib.Path in modules that is home or under it."""
    from pathlib import Path
    found = []
    for module in modules:
        for name, value in list(vars(module).items()):
            if isinstance(value, Path) and (value == home or home in value.parents):
                found.append((module, name, value))
    return found


def _audit():
    """Asserts that no module-level Path in the modules that touch the home is still in a real home (the import-time
    one, or the account's from the OS). the scratch_home fixture runs it last, and
    hands it out as the scratch_audit fixture so tests/test_scratch_guard.py can run it on a planted path."""
    from mnemolith import config, engine, javart, mender, server, team
    real = [_IMPORT_HOME]
    try:
        real += engine._real_homes()
    except engine.EngineError:
        pass  # the OS can't say; check_scratch refuses then too
    left = [f"{m.__name__}.{n} = {p}" for folder in real
            for m, n, p in _home_paths((config, mender, javart, engine, team, server), folder)]
    assert not left, f"still in a real home after the scratch home was set: {left}"


@pytest.fixture
def scratch_audit():
    return _audit


@pytest.fixture
def scratch_home(tmp_path, monkeypatch):
    """For tests that start a real engine or reach engine.client: a scratch Mnemolith home and a free port, with
    every path made from the real home moved into it. Returns (home, port).

    It finds the paths itself rather than listing them: every Path in config, and every copy of one that another
    module took at import time (mender.SETTINGS_FILE, javart.JAVA_DIR), that is the home or under it is rebased onto
    the scratch home. Then the audit checks that no module-level Path in the modules that touch the home is
    still in a real home, so a path added later that this misses fails here, not on a developer's real folder."""
    import sys
    from mnemolith import config
    home = tmp_path / "home"
    port = _free_port()
    monkeypatch.setenv("MNEMOLITH_HOME", str(home))
    monkeypatch.setenv("MNEMOLITH_PORT", str(port))
    monkeypatch.setattr(config, "CUSTOM_HOME", True)
    monkeypatch.setattr(config, "PORT", port)
    loaded = [m for name, m in list(sys.modules.items()) if name.startswith("mnemolith") and m is not None]
    for module, name, path in _home_paths(loaded, _IMPORT_HOME):
        monkeypatch.setattr(module, name, home / path.relative_to(_IMPORT_HOME))
    _audit()
    return home, port
