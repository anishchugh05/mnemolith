"""The leaked-engine check in conftest.py: it never takes "couldn't list the processes" for "no engine left", and it
gives an engine a fixture has just stopped a moment to exit before calling it leaked."""
import json
import subprocess
import sys
from pathlib import Path, PureWindowsPath

import pytest

import conftest

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the leak check uses `ps`, which Windows lacks")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs real Windows (PowerShell, taskkill)")


def ps_that(result):
    def run(cmd, **kwargs):
        assert cmd[0] == "ps"
        if isinstance(result, BaseException):
            raise result
        return subprocess.CompletedProcess(cmd, result[0], result[1], result[2])
    return run


@posix_only
@pytest.mark.parametrize("result, said", [
    (FileNotFoundError("no ps here"), "couldn't be run"),
    (subprocess.TimeoutExpired(["ps"], 10), "couldn't be run"),
    ((1, "", "ps: permission denied"), r"failed \(exit 1\)"),
])
def test_when_ps_cant_list_the_processes_the_check_fails_instead_of_passing(tmp_path, monkeypatch, result, said):
    monkeypatch.setattr(subprocess, "run", ps_that(result))
    with pytest.raises(conftest.CouldntCheck, match=said):
        conftest._engines_under(tmp_path)
    with pytest.raises(conftest.CouldntCheck):
        conftest._leak_report(tmp_path, grace=0)


@posix_only
def test_only_engines_under_this_runs_folder_count(tmp_path, monkeypatch):
    jar = "java -jar /x/mnemolith-engine.jar --port 1 --bind 127.0.0.1"
    listing = "\n".join([f"11 {jar} --dir {tmp_path}/a/data --appendonly yes",
                         f"12 {jar} --dir {tmp_path}2/a/data --appendonly yes",  # a neighbour: pytest-12 vs pytest-123
                         f"13 {jar} --dir /srv/elsewhere/.mnemolith/data --appendonly yes",  # e.g. yours
                         f"14 python -c sleep --dir {tmp_path}/b/data",  # not an engine
                         f"15 /usr/bin/java -jar /x/other.jar --dir {tmp_path}/c/data",  # not our jar
                         f"16 /opt/jdk/bin/java -Xmx1g -jar /y/mnemolith-engine.jar --dir {tmp_path}/d/data"])
    monkeypatch.setattr(subprocess, "run", ps_that((0, listing, "")))
    monkeypatch.setattr(conftest, "_proc_argv", lambda pid: None)  # not this machine's /proc: `ps`'s one string
    assert conftest._engines_under(tmp_path) == [(11, f"{tmp_path}/a/data"), (16, f"{tmp_path}/d/data")]


WRAPPER = "import time\n# java -jar /x/mnemolith-engine.jar --port 1 --dir {base}/data --appendonly yes\ntime.sleep(120)"


@posix_only
def test_a_process_that_only_mentions_an_engine_and_this_runs_folder_is_never_matched_or_signalled(tmp_path):
    """Codex's case: a Python wrapper whose inline script names mnemolith-engine.jar and --dir <basetemp>/data, and one
    with those as its own arguments. Neither is java running the jar, so neither is an engine."""
    import time
    wrappers = [subprocess.Popen([sys.executable, "-c", WRAPPER.format(base=tmp_path)]),
                subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "-jar",
                                  "/x/mnemolith-engine.jar", "--dir", str(tmp_path / "data")])]
    try:
        time.sleep(0.5)  # both on the process list
        listed = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,command="], capture_output=True, text=True,
                                encoding="utf-8").stdout
        assert all(str(w.pid) in listed for w in wrappers)
        assert all(f"--dir {tmp_path}/data" in listed and "mnemolith-engine.jar" in listed for w in wrappers)
        assert conftest._engines_under(tmp_path) == []
        assert conftest._leak_report(tmp_path, grace=0) == []
        assert all(w.poll() is None for w in wrappers), "a wrapper was signalled"
    finally:
        for w in wrappers:
            w.kill()
            w.wait()


@posix_only
def test_an_engine_that_wont_stop_is_named_and_not_called_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(conftest, "_engines_under", lambda base: [(11, f"{tmp_path}/a"), (12, f"{tmp_path}/b")])
    monkeypatch.setattr(conftest, "_stop", lambda pid: pid == 11)
    lines = conftest._leak_report(tmp_path, grace=0)
    assert "Still running after SIGKILL: 12. Stop them by hand." in lines
    assert "They are stopped now." not in lines


def test_a_couldnt_identify_during_the_grace_period_is_retried_but_still_raised_at_the_end(tmp_path, monkeypatch):
    answers = [conftest.CouldntIdentify("pid 1 ..."), []]

    def listing(base):
        a = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(a, BaseException):
            raise a
        return a
    monkeypatch.setattr(conftest, "_engines_under", listing)
    assert conftest._leak_report(tmp_path, grace=5) == []  # it cleared within the grace
    monkeypatch.setattr(conftest, "_engines_under", lambda base: (_ for _ in ()).throw(conftest.CouldntIdentify("x")))
    with pytest.raises(conftest.CouldntIdentify):
        conftest._leak_report(tmp_path, grace=0.5)


@posix_only
def test_an_engine_that_exits_within_the_grace_period_is_not_a_leak(tmp_path, monkeypatch):
    answers = [[(11, f"java -jar mnemolith-engine.jar --dir {tmp_path}/data --x")], []]
    monkeypatch.setattr(conftest, "_engines_under", lambda base: answers.pop(0) if len(answers) > 1 else answers[0])
    monkeypatch.setattr(conftest, "_stop", lambda pid: pytest.fail("a stopping engine was treated as leaked"))
    assert conftest._leak_report(tmp_path, grace=5) == []


# ---- macOS: `ps` gives one string, so an argument with a space in it can't be split exactly ----

def _ps_listing(monkeypatch, listing):
    monkeypatch.setattr(subprocess, "run", ps_that((0, listing, "")))
    monkeypatch.setattr(conftest, "_proc_argv", lambda pid: None)  # no /proc: the macOS case


JAR = "/opt/jdk/bin/java -jar /x/mnemolith-engine.jar --port 1 --bind 127.0.0.1"


@posix_only
def test_an_engine_whose_dir_has_a_space_under_this_runs_folder_fails_the_check_as_couldnt_identify(tmp_path, monkeypatch):
    _ps_listing(monkeypatch, f"21 {JAR} --dir {tmp_path}/a b/data --appendonly yes")
    with pytest.raises(conftest.CouldntCheck, match=r"pid 21 .*space"):
        conftest._engines_under(tmp_path)
    with pytest.raises(conftest.CouldntCheck):
        conftest._leak_report(tmp_path, grace=0)


@posix_only
def test_an_engine_whose_dir_has_a_space_elsewhere_is_not_this_runs_and_does_not_fail_it(tmp_path, monkeypatch):
    other = tmp_path.parent / (tmp_path.name + "-other")  # a neighbour, e.g. another pytest run
    _ps_listing(monkeypatch, "\n".join([
        f"22 {JAR} --dir /srv/elsewhere/My Files/.mnemolith/data --appendonly yes",  # someone's own engine
        f"23 {JAR} --dir {other}/a b/data --appendonly yes",
        f"24 {JAR} --dir {tmp_path}/ok/data --appendonly yes"]))  # no space: exact
    assert conftest._engines_under(tmp_path) == [(24, f"{tmp_path}/ok/data")]


@posix_only
def test_a_java_path_or_jar_path_with_a_space_is_read_from_the_whole_string(tmp_path, monkeypatch):
    _ps_listing(monkeypatch, "\n".join([
        f"25 /Library/Java/JVM 21/bin/java -Xmx1g -jar /x/mnemolith-engine.jar --dir {tmp_path}/a/data --x y",
        f"26 java -jar /my jars/mnemolith-engine.jar --dir {tmp_path}/b/data",
        f"27 /usr/bin/python3 -c x -jar /x/mnemolith-engine.jar --dir {tmp_path}/c d/data",  # not java
        f"28 java -jar /x/other.jar --dir {tmp_path}/e f/data mnemolith-engine.jar"]))  # not our jar
    assert conftest._engines_under(tmp_path) == [(25, f"{tmp_path}/a/data"), (26, f"{tmp_path}/b/data")]


# ---- Windows: command lines split by CommandLineToArgvW's rules, and PowerShell's process list ----

@pytest.mark.parametrize("cmd, argv", [
    (r'java -jar x.jar --dir C:\a\b', ["java", "-jar", "x.jar", "--dir", r"C:\a\b"]),
    (r'"C:\Program Files\Java\bin\java.exe" -jar "C:\my jars\a.jar"',
     [r"C:\Program Files\Java\bin\java.exe", "-jar", r"C:\my jars\a.jar"]),
    (r'java --dir "C:\a b\data" --x', ["java", "--dir", r"C:\a b\data", "--x"]),
    (r'java --dir "C:\a b\\"', ["java", "--dir", "C:\\a b\\"]),  # 2 backslashes + quote: one backslash, quote closes
    (r'java a\\"b c" d', ["java", r"a\b c", "d"]),  # the same inside an argument
    (r'java a\\\"b c', ["java", r'a\"b', "c"]),  # 3 backslashes + quote: one backslash, a literal quote
    (r'java a\b\ c', ["java", "a\\b\\", "c"]),  # backslashes not before a quote are literal
    ('java "a ""b"" c" d', ["java", 'a "b" c', "d"]),  # a doubled quote inside quotes is one quote
    ('java  \t x   ""  y ', ["java", "x", "", "y"]),
    ('  "java" x', ["java", "x"]),
    ('"unterminated program', ["unterminated program"]),
    ('', []),
])
def test_windows_command_lines_split_by_the_documented_rules(cmd, argv):
    assert conftest._split_windows(cmd) == argv


def ps_json(result):
    """A subprocess.run standing in for PowerShell: result is (exit code, stdout, stderr) or an exception."""
    def run(cmd, **kwargs):
        assert cmd[0] in ("powershell", "pwsh")
        if isinstance(result, BaseException):
            raise result
        return subprocess.CompletedProcess(cmd, result[0], result[1].encode("utf-8"), result[2].encode("utf-8"))
    return run


def as_windows(monkeypatch, result):
    monkeypatch.setattr(conftest, "_is_windows", lambda: True)
    monkeypatch.setattr(subprocess, "run", ps_json(result))


def procs(*items):
    return json.dumps([{"ProcessId": pid, "CommandLine": cmd} for pid, cmd in items])


WJAR = r'"C:\Program Files\Java\bin\java.exe" -jar "C:\app\mnemolith-engine.jar" --port 1'


def test_windows_engines_under_this_runs_folder_match_and_nothing_else_does(tmp_path, monkeypatch):
    a, d = tmp_path / "a" / "data", tmp_path / "d" / "data"  # str(Path) is what's returned: backslashes on Windows
    neighbour = Path(str(tmp_path) + "2") / "a" / "data"
    listing = procs((31, f'{WJAR} --dir "{a}" --appendonly yes'),
                    (32, f'{WJAR} --dir "{neighbour}"'),  # a neighbour
                    (33, WJAR + r' --dir "C:\Profiles\someone\.mnemolith\data"'),  # someone's own engine
                    (34, f'python.exe -c sleep --dir "{tmp_path / "b" / "data"}" mnemolith-engine.jar'),  # only mentions it
                    (35, rf'java.exe -jar C:\x\other.jar --dir {tmp_path / "c" / "data"} mnemolith-engine.jar'),
                    (36, rf'java.exe -jar C:\x\mnemolith-engine.jar --dir {d}'))
    as_windows(monkeypatch, (0, listing, ""))
    assert conftest._engines_under(tmp_path) == [(31, str(a)), (36, str(d))]


def test_windows_paths_come_back_in_backslash_form_and_compare_without_case(monkeypatch):
    """On real Windows str(Path) has backslashes whatever slashes the command line had. Stand in for it on any OS with
    a PureWindowsPath whose resolve() is the identity, and check the forward-slash and the wrong-case folders match."""
    class WindowsPath(PureWindowsPath):
        def resolve(self, strict=False):
            return self
    monkeypatch.setattr(conftest, "Path", WindowsPath)
    base = r"C:\Work\ci\Temp\pytest-0\t0"
    listing = procs((1, rf'{WJAR} --dir "C:/Work/ci/Temp/pytest-0/t0/a/data"'),
                    (2, rf'{WJAR} --dir "c:\work\CI\temp\pytest-0\t0\b b\data"'),
                    (3, rf'{WJAR} --dir "C:\Work\ci\Temp\pytest-0\t02\a\data"'))  # a neighbour
    as_windows(monkeypatch, (0, listing, ""))
    assert conftest._engines_under(base) == [(1, r"C:\Work\ci\Temp\pytest-0\t0\a\data"),
                                             (2, r"c:\work\CI\temp\pytest-0\t0\b b\data")]


def test_windows_dir_with_a_space_matches_when_quoted(tmp_path, monkeypatch):
    folder = tmp_path / "with space" / "data"
    as_windows(monkeypatch, (0, procs((41, f'{WJAR} --dir "{folder}" --x y')), ""))
    assert conftest._engines_under(tmp_path) == [(41, str(folder))]


def test_windows_a_single_process_comes_as_one_object_not_a_list(tmp_path, monkeypatch):
    one = json.dumps({"ProcessId": 51, "CommandLine": f'{WJAR} --dir "{tmp_path / "a"}"'})
    as_windows(monkeypatch, (0, one, ""))
    assert conftest._engines_under(tmp_path) == [(51, str(tmp_path / "a"))]


def test_windows_nothing_printed_is_no_engine_and_a_null_command_line_is_skipped(tmp_path, monkeypatch):
    as_windows(monkeypatch, (0, "", ""))
    assert conftest._engines_under(tmp_path) == []
    as_windows(monkeypatch, (0, procs((61, None), (62, f'{WJAR} --dir "{tmp_path / "a"}"')), ""))
    assert conftest._engines_under(tmp_path) == [(62, str(tmp_path / "a"))]


def test_windows_output_with_a_byte_order_mark_is_read(tmp_path, monkeypatch):
    as_windows(monkeypatch, (0, "\ufeff" + procs((71, f'{WJAR} --dir "{tmp_path / "a"}"')), ""))
    assert conftest._engines_under(tmp_path) == [(71, str(tmp_path / "a"))]


@pytest.mark.parametrize("result, said", [
    (FileNotFoundError("no powershell"), "neither `powershell` nor `pwsh`"),
    (subprocess.TimeoutExpired(["powershell"], 60), "couldn't be run"),
    (PermissionError("denied"), "couldn't be run"),
    ((1, "", "Get-CimInstance : Access denied"), r"failed \(exit 1\)"),
    ((0, "not json at all", ""), "couldn't be read"),
    ((0, '[{"ProcessId": "x", "CommandLine": "java"}]', ""), "couldn't be read"),
    ((0, '[{"Id": 1}]', ""), "couldn't be read"),
    ((0, '"a string"', ""), "couldn't be read"),
])
def test_windows_when_powershell_cant_list_the_processes_the_check_fails_instead_of_passing(tmp_path, monkeypatch, result, said):
    as_windows(monkeypatch, result)
    with pytest.raises(conftest.CouldntCheck, match=said):
        conftest._engines_under(tmp_path)
    with pytest.raises(conftest.CouldntCheck):
        conftest._leak_report(tmp_path, grace=0)


def test_windows_falls_back_to_pwsh_when_powershell_is_missing(tmp_path, monkeypatch):
    tried = []

    def run(cmd, **kwargs):
        tried.append(cmd[0])
        if cmd[0] == "powershell":
            raise FileNotFoundError()
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    monkeypatch.setattr(conftest, "_is_windows", lambda: True)
    monkeypatch.setattr(subprocess, "run", run)
    assert conftest._engines_under(tmp_path) == []
    assert tried == ["powershell", "pwsh"]


def test_windows_stop_ends_only_the_matched_pid_with_taskkill_and_checks_by_listing(monkeypatch):
    import os
    monkeypatch.setattr(conftest, "_is_windows", lambda: True)
    monkeypatch.setattr(os, "kill", lambda *a: pytest.fail("os.kill signals on Windows (0 is CTRL_C_EVENT, 1 CTRL_BREAK_EVENT, any other signal TerminateProcess); it must not be used"))
    calls, listings = [], [[(81, "java"), (99, "other java")], [(99, "other java")]]
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, b"", b""))
    monkeypatch.setattr(conftest, "_windows_processes", lambda: listings.pop(0))
    assert conftest._stop(81) is True
    assert calls == [["taskkill", "/PID", "81", "/F"]]  # not /T, and not 99


def test_windows_an_engine_that_stays_listed_is_not_called_stopped(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(conftest, "_is_windows", lambda: True)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, b"", b""))
    monkeypatch.setattr(conftest, "_windows_processes", lambda: [(82, "java")])
    clock = iter(range(0, 1000, 6))
    monkeypatch.setattr(time, "time", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    assert conftest._stop(82) is False
    monkeypatch.setattr(conftest, "_engines_under", lambda base: [(82, str(tmp_path / "a"))])
    monkeypatch.setattr(conftest, "_stop", lambda pid: False)
    lines = conftest._leak_report(tmp_path, grace=0)
    assert "Still running, or couldn't be checked, after taskkill /F: 82. Stop them by hand." in lines


def test_windows_a_leaked_engine_is_reported_and_stopped_by_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(conftest, "_engines_under", lambda base: [(83, str(tmp_path / "a"))])
    stopped = []
    monkeypatch.setattr(conftest, "_stop", lambda pid: stopped.append(pid) or True)
    lines = conftest._leak_report(tmp_path, grace=0)
    assert stopped == [83] and "They are stopped now." in lines


@windows_only
def test_on_windows_powershell_lists_a_process_and_taskkill_stops_it(tmp_path):
    """Needs real Windows. A Python stand-in (not java) whose arguments mention the jar and a --dir with a space is
    listed by the real PowerShell, its command line splits back into the arguments it was started with, and the real
    stop ends it. Only this process's PID is ever stopped."""
    import time
    folder = tmp_path / "with space"
    # the base interpreter, not a venv launcher: a launcher's real Python child would outlive a taskkill without /T
    python = getattr(sys, "_base_executable", sys.executable)
    args = [python, "-c", "import time; time.sleep(60)", "mnemolith-engine.jar", "--dir", str(folder)]
    proc = subprocess.Popen(args)
    try:
        deadline = time.time() + 20
        listed = {}
        while proc.pid not in listed and time.time() < deadline:
            listed = dict(conftest._windows_processes())
            time.sleep(0.5)
        assert conftest._split_windows(listed[proc.pid]) == args
        assert conftest._stop(proc.pid) is True
        assert proc.wait(timeout=10) is not None
    finally:
        proc.kill()
