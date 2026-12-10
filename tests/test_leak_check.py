"""The leaked-engine check in conftest.py: it never takes "couldn't list the processes" for "no engine left", and it
gives an engine a fixture has just stopped a moment to exit before calling it leaked."""
import subprocess
import sys

import pytest

import conftest

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the leak check uses `ps`, which Windows lacks")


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
    monkeypatch.setattr(conftest, "_argv", lambda pid, command: command.split())  # not this machine's /proc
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


@posix_only
def test_an_engine_that_exits_within_the_grace_period_is_not_a_leak(tmp_path, monkeypatch):
    answers = [[(11, f"java -jar mnemolith-engine.jar --dir {tmp_path}/data --x")], []]
    monkeypatch.setattr(conftest, "_engines_under", lambda base: answers.pop(0) if len(answers) > 1 else answers[0])
    monkeypatch.setattr(conftest, "_stop", lambda pid: pytest.fail("a stopping engine was treated as leaked"))
    assert conftest._leak_report(tmp_path, grace=5) == []
