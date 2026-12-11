"""Tests marked `engine` start real engines and take several seconds, so `python -m pytest tests` skips them.
Run them with `python -m pytest tests -m engine` (the release checklist does)."""
import os
import re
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


class CouldntIdentify(CouldntCheck):
    """A process was listed, but where its --dir ends can't be told (macOS `ps`, a space in the folder)."""


def _is_windows() -> bool:
    return sys.platform == "win32"


def _proc_argv(pid: int):
    """The process's arguments exactly, from /proc/<pid>/cmdline (Linux), or None where there is no such file (macOS:
    `ps` gives one string, and an argument with a space in it can't be told from two)."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        if raw:
            return raw.rstrip(b"\0").decode("utf-8", "replace").split("\0")
    except OSError:
        pass
    return None


def _split_windows(cmd: str) -> list:
    """A Windows command line split into arguments by CommandLineToArgvW's rules, in plain Python so it runs (and is
    tested) on any OS: the program is up to the closing quote if it starts with one, else up to the first space or
    tab, with no escapes. After it, spaces and tabs separate arguments unless inside quotes; 2n backslashes before a
    quote make n backslashes and the quote opens or closes quoting; 2n+1 make n backslashes and a literal quote;
    backslashes not before a quote are literal; inside quotes, a doubled quote is one literal quote."""
    s, n, i = cmd, len(cmd), 0
    argv = []
    while i < n and s[i] in " \t":
        i += 1
    if i < n:
        if s[i] == '"':
            j = s.find('"', i + 1)
            j = n if j < 0 else j
            argv.append(s[i + 1:j])
            i = j + 1
        else:
            j = i
            while j < n and s[j] not in " \t":
                j += 1
            argv.append(s[i:j])
            i = j
    while True:
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            return argv
        arg, quoted = [], False
        while i < n:
            c = s[i]
            if c == "\\":
                k = i
                while k < n and s[k] == "\\":
                    k += 1
                count = k - i
                if k < n and s[k] == '"':
                    arg.append("\\" * (count // 2))
                    if count % 2:
                        arg.append('"')
                        k += 1
                else:
                    arg.append("\\" * count)
                i = k
            elif c == '"':
                if quoted and s[i + 1:i + 2] == '"':
                    arg.append('"')
                    i += 2
                else:
                    quoted = not quoted
                    i += 1
            elif c in " \t" and not quoted:
                break
            else:
                arg.append(c)
                i += 1
        argv.append("".join(arg))


def _last_name(path: str) -> str:
    """The file name of a path written with / or \\ (a Windows command line seen from any OS)."""
    return re.split(r"[\\/]", path)[-1]


def _engine_dir(argv: list):
    """The --dir of a Mnemolith engine's arguments: the program is java, run with `-jar <...>/mnemolith-engine.jar`,
    and `--dir <folder>` is one of its arguments. None for any other process, whatever its command line mentions."""
    if not argv or _last_name(argv[0]).lower() not in ("java", "java.exe"):
        return None
    try:
        jar = argv[argv.index("-jar") + 1]
        folder = argv[argv.index("--dir", argv.index("-jar")) + 1]
    except (ValueError, IndexError):
        return None
    return Path(folder) if _last_name(jar) == "mnemolith-engine.jar" else None


def _under(folder, base) -> bool:
    return base in Path(folder).resolve().parents


def _ps_engine_dir(pid: int, command: str, base):
    """The --dir of an engine seen only as `ps`'s one-string command (macOS), where the arguments can't be split
    exactly. Same rule as _engine_dir, read from the string: the program (up to the first ` -`) is java, the text
    after the first ` -jar ` up to `mnemolith-engine.jar` is the jar's path, and the --dir value runs to the next
    ` --` or the end. None for any other process. A --dir value with a space in it can't be told from a folder
    followed by another word, so then: if no reading of it (the whole value, or any cut at a space) is under `base`,
    it's not this run's, and None; otherwise CouldntCheck, which fails the run. Someone's own engine in
    ~/.mnemolith, or another pytest run's, never reaches that."""
    head, sep, rest = command.partition(" -jar ")
    if not sep or _last_name(head.split(" -", 1)[0].strip()).lower() not in ("java", "java.exe"):
        return None
    jar = "mnemolith-engine.jar"
    at = rest.find(jar)
    if at < 0 or " -" in rest[:at] or (rest[:at] and rest[:at][-1] not in "/\\"):
        return None
    after = rest[at + len(jar):]
    if after and after[0] != " ":
        return None
    _, found, value = (after + " ").partition(" --dir ")
    if not found:
        return None
    value = value.split(" --", 1)[0].strip()
    if not value:
        return None
    if " " not in value:
        return Path(value)
    cuts = [value] + [value[:i] for i, c in enumerate(value) if c == " " and value[:i]]
    if any(_under(c, base) for c in cuts):
        raise CouldntIdentify(f"pid {pid} runs mnemolith-engine.jar with --dir {value!r}, which has a space in it, and "
                           f"`ps` doesn't say where an argument ends, so it can't be told whether that folder is "
                           f"inside {base}")
    return None


_PS_SCRIPT = ("$ErrorActionPreference = 'Stop'; [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
              "$p = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and "
              "$_.CommandLine.Contains('mnemolith-engine.jar') } | Select-Object ProcessId, CommandLine); "
              "if ($p.Count -gt 0) { ConvertTo-Json -InputObject $p -Compress }")


def _windows_processes() -> list:
    """(pid, command line) of every Windows process whose command line mentions mnemolith-engine.jar, from PowerShell
    (Get-CimInstance Win32_Process, as JSON). Raises CouldntCheck when PowerShell can't be run, times out, fails, or
    its answer isn't the JSON expected: that's never taken for "none"."""
    import json
    import subprocess
    run = None
    for exe in ("powershell", "pwsh"):  # Windows PowerShell, else PowerShell 7
        try:
            run = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", _PS_SCRIPT], capture_output=True,
                                 stdin=subprocess.DEVNULL, timeout=60)
            break
        except FileNotFoundError:
            continue
        except (OSError, subprocess.SubprocessError) as e:
            raise CouldntCheck(f"PowerShell couldn't be run ({e})")
    if run is None:
        raise CouldntCheck("PowerShell couldn't be run (neither `powershell` nor `pwsh` was found)")
    out = run.stdout.decode("utf-8-sig", "replace") if isinstance(run.stdout, bytes) else (run.stdout or "")
    if run.returncode != 0:
        err = run.stderr.decode("utf-8", "replace") if isinstance(run.stderr, bytes) else (run.stderr or "")
        raise CouldntCheck(f"PowerShell failed (exit {run.returncode}): {err.strip()[:200]}")
    if not out.strip():
        return []  # PowerShell ran and printed nothing: no process mentions the jar
    try:
        data = json.loads(out)
        data = [data] if isinstance(data, dict) else data  # one process comes as an object, several as a list
        return [(int(item["ProcessId"]), item["CommandLine"]) for item in data if item["CommandLine"]]
    except (ValueError, TypeError, KeyError) as e:
        raise CouldntCheck(f"PowerShell's process list couldn't be read ({type(e).__name__}: {e}): {out[:200]!r}")


def _engines_under(base) -> list:
    """(pid, its --dir) of every Mnemolith engine process (java -jar .../mnemolith-engine.jar) whose --dir is inside
    the folder `base`, compared as resolved paths. Nothing else ever matches: not your own engine (its --dir is in
    ~/.mnemolith), not another pytest run's (its own basetemp), not a process that only mentions them.
    Raises CouldntCheck when the process list can't be had (`ps`, or PowerShell on Windows) or, on macOS, when an
    engine's arguments can't be split exactly and its --dir might be inside `base`: never taken for "none"."""
    import subprocess
    base = Path(base).resolve()
    if _is_windows():
        found = []
        for pid, command in _windows_processes():
            folder = _engine_dir(_split_windows(command))
            if folder is not None and _under(folder, base):
                found.append((pid, str(folder)))
        return found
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
        argv = _proc_argv(int(pid))
        folder = _engine_dir(argv) if argv is not None else _ps_engine_dir(int(pid), command, base)
        if folder is not None and _under(folder, base):
            found.append((int(pid), str(folder)))
    return found


def _stop_windows(pid: int) -> bool:
    """Stops one leaked engine by its PID with `taskkill /PID <pid> /F` (TerminateProcess; no /T, so nothing but that
    process). Liveness is a fresh PowerShell listing, never os.kill: on Windows signal 0 is CTRL_C_EVENT and 1 is
    CTRL_BREAK_EVENT (console events), so os.kill(pid, 0) sends a Ctrl+C event instead of probing; any signal other
    than those calls TerminateProcess."""
    import subprocess
    import time

    def alive():
        try:
            return any(p == pid for p, _ in _windows_processes())
        except CouldntCheck:
            return True  # can't tell, so don't claim it's gone
    try:
        subprocess.run(["taskkill", "/PID", str(int(pid)), "/F"], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass  # whether it worked is the liveness check's to say
    deadline = time.time() + 10
    while time.time() < deadline:
        if not alive():
            return True
        time.sleep(0.2)
    return False


def _stop(pid: int) -> bool:
    """Stops one leaked engine by its PID: SIGTERM, then SIGKILL after 10 seconds (on Windows: `taskkill /F`). True
    once it's gone; False if it is still running 5 seconds after SIGKILL (10 on Windows)."""
    if _is_windows():
        return _stop_windows(pid)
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
    while True:
        try:
            leaked, unclear = _engines_under(base), None
        except CouldntIdentify as e:  # an engine that is still exiting may be what it can't identify: retry in the grace
            leaked, unclear = [], e
        if (not leaked and unclear is None) or time.time() >= deadline:
            break
        time.sleep(0.2)
    if unclear is not None:
        raise unclear
    if not leaked:
        return []
    lines = [f"LEAKED ENGINES: {len(leaked)} engine(s) started by this run were still running after it ended:"]
    survivors = []
    for pid, folder in leaked:
        lines.append(f"  pid {pid}: --dir {folder}")
        if not _stop(pid):
            survivors.append(pid)
    if survivors:
        # on Windows "gone" is only ever claimed after a listing without the PID, so a failed listing lands here too
        still = "Still running, or couldn't be checked, after taskkill /F" if _is_windows() else "Still running after SIGKILL"
        lines.append(f"{still}: {', '.join(map(str, survivors))}. Stop them by hand.")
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
    try:
        lines = _leak_report(base)
    except CouldntCheck as e:
        how = ("`Get-CimInstance Win32_Process | Where-Object CommandLine -like '*mnemolith-engine.jar*'` in PowerShell"
               if _is_windows() else "`ps -A -ww -o pid=,command= | grep mnemolith-engine.jar`")
        lines = [f"LEAKED-ENGINE CHECK FAILED: {e}. It's unknown whether a test left an engine running; check with "
                 f"{how} for --dir under {base}."]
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
