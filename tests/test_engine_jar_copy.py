from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemolith import config, engine


@pytest.fixture
def packaged_jar(tmp_path, monkeypatch, scratch_home):
    jar = tmp_path / "package" / "engine" / "mnemolith-engine.jar"
    jar.parent.mkdir(parents=True)
    jar.write_bytes(b"test engine jar")
    monkeypatch.setattr(engine, "JAR", jar)
    monkeypatch.setattr(engine, "_fingerprint", None)
    return jar


def test_copies_the_packaged_jar(packaged_jar):
    copy = engine._jar_to_run()

    assert copy == config.HOME / "engine" / engine.jar_fingerprint() / "mnemolith-engine.jar"
    assert copy.read_bytes() == packaged_jar.read_bytes()


def test_reuses_a_copy_of_the_right_size(packaged_jar, monkeypatch):
    copy = engine._jar_to_run()

    def unexpected_replace(*args):
        pytest.fail("the existing jar copy was rewritten")

    monkeypatch.setattr(engine.os, "replace", unexpected_replace)
    assert engine._jar_to_run() == copy


def test_replaces_a_copy_of_the_wrong_size(packaged_jar):
    copy = engine._jar_to_run()
    copy.write_bytes(b"short")

    assert engine._jar_to_run() == copy
    assert copy.read_bytes() == packaged_jar.read_bytes()


def test_replaces_a_same_size_copy_with_wrong_bytes(packaged_jar):
    copy = engine._jar_to_run()
    copy.write_bytes(bytes(packaged_jar.stat().st_size))

    assert engine._jar_to_run() == copy
    assert copy.read_bytes() == packaged_jar.read_bytes()


def test_removes_leftover_temp_when_writing_a_copy(packaged_jar):
    folder = config.HOME / "engine" / engine.jar_fingerprint()
    folder.mkdir(parents=True)
    leftover = folder / "interrupted.tmp"
    leftover.write_bytes(b"partial jar")
    other = folder / "keep.txt"
    other.write_text("keep", encoding="utf-8")
    subfolder = folder / "keep.tmp"
    subfolder.mkdir()

    copy = engine._jar_to_run()

    assert copy.read_bytes() == packaged_jar.read_bytes()
    assert not leftover.exists()
    assert other.is_file()
    assert subfolder.is_dir()


def test_falls_back_when_the_copy_cannot_be_put_in_place(packaged_jar, monkeypatch):
    def denied(*args):
        raise PermissionError("cannot replace jar")

    monkeypatch.setattr(engine.os, "replace", denied)
    assert engine._jar_to_run() == packaged_jar
    assert list((config.HOME / "engine" / engine.jar_fingerprint()).iterdir()) == []


def test_start_runs_the_copy_and_removes_old_copies(packaged_jar, monkeypatch):
    root = config.HOME / "engine"
    locked = root / ("a" * 16) / packaged_jar.name
    old = root / ("b" * 16) / packaged_jar.name
    for jar in (locked, old):
        jar.parent.mkdir(parents=True)
        jar.write_bytes(b"old jar")
    (old.parent / "interrupted.tmp").write_bytes(b"partial jar")
    unlink = Path.unlink

    def unlink_jar(path, *args, **kwargs):
        if path == locked:
            raise PermissionError("jar is still open")
        return unlink(path, *args, **kwargs)

    commands = []

    def popen(command, **kwargs):
        commands.append(command)
        assert old.is_file()
        return SimpleNamespace(pid=123, poll=lambda: None)

    monkeypatch.setattr(Path, "unlink", unlink_jar)
    monkeypatch.setattr(engine, "probe", lambda: "ours" if commands else None)
    monkeypatch.setattr(engine, "find_java", lambda: ("java", 11))
    monkeypatch.setattr(engine.subprocess, "Popen", popen)
    monkeypatch.setattr(config, "HOST", "127.0.0.1")

    assert engine.start().startswith("Engine started")
    command, = commands
    ran = Path(command[command.index("-jar") + 1])
    assert ran == root / engine.jar_fingerprint() / "mnemolith-engine.jar"
    assert not ran.is_relative_to(packaged_jar.parent.parent)
    assert ran.read_bytes() == packaged_jar.read_bytes()
    assert locked.is_file()
    assert not old.parent.exists()


def test_start_runs_the_packaged_jar_when_copy_fails(packaged_jar, monkeypatch):
    commands = []

    def denied(*args):
        raise PermissionError("cannot replace jar")

    def popen(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(pid=123, poll=lambda: None)

    monkeypatch.setattr(engine.os, "replace", denied)
    monkeypatch.setattr(engine, "probe", lambda: "ours" if commands else None)
    monkeypatch.setattr(engine, "find_java", lambda: ("java", 11))
    monkeypatch.setattr(engine.subprocess, "Popen", popen)
    monkeypatch.setattr(config, "HOST", "127.0.0.1")

    assert engine.start().startswith("Engine started")
    command, = commands
    assert Path(command[command.index("-jar") + 1]) == packaged_jar
