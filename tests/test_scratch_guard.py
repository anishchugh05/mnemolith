"""A scratch/test run must never reach the real engine (port 7380) or the real home (~/.mnemolith).
Nothing here connects to anything or starts anything: the guard runs first, and the engine calls are mocked."""
import os
import sys
import types
from pathlib import Path

import pytest

from mnemolith import config, engine, javart, mender, server, team


@pytest.fixture
def real_home():
    try:
        return engine.real_user_home()
    except engine.EngineError:
        pytest.skip("the OS home lookup is unavailable here")


def point_at(monkeypatch, home):
    """HOME and every path made from it, so a broken guard could never touch the real pid file, settings and so on."""
    monkeypatch.setattr(config, "HOME", home)
    for name, leaf in (("DATA_DIR", "data"), ("LOG_FILE", "engine.log"), ("PID_FILE", "engine.pid"),
                       ("STAMP_FILE", "engine.version"), ("MODELS_DIR", "models"), ("SETTINGS_FILE", "settings.json")):
        monkeypatch.setattr(config, name, home / leaf)
    monkeypatch.setattr(mender, "SETTINGS_FILE", home / "settings.json")
    monkeypatch.setattr(javart, "JAVA_DIR", home / "java")


@pytest.fixture
def normal(monkeypatch, tmp_path):
    """A scratch-safe baseline: no triggers, a tmp home, a non-default port."""
    monkeypatch.delenv("MNEMOLITH_SCRATCH", raising=False)
    monkeypatch.setattr(config, "FAKE_EMBEDDER", False)
    point_at(monkeypatch, tmp_path / "home")
    monkeypatch.setattr(config, "PORT", 17381)


def refuses_everywhere(monkeypatch, match):
    spawned = []

    def never(*a, **k):
        raise AssertionError("the guard let a start through")
    monkeypatch.setattr(engine, "_start_lock", never)  # it would create the home folder
    monkeypatch.setattr(engine.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(engine, "_port_open", lambda *a, **k: spawned.append("connect") or False)
    for call in (engine.client, engine.start, engine.ensure_running, engine.stop, engine.probe):
        with pytest.raises(engine.EngineError, match=match):
            call()
    assert spawned == []


def test_default_port_refused(normal, monkeypatch, tmp_path):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setattr(config, "PORT", 7380)
    refuses_everywhere(monkeypatch, "port 7380")
    assert not (tmp_path / "home").exists()  # nothing created


def test_real_home_refused_with_scratch_port(normal, monkeypatch, real_home):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setattr(config, "HOME", real_home / ".mnemolith")
    refuses_everywhere(monkeypatch, "real home")


def test_inside_real_home_and_legacy_homes_refused(normal, monkeypatch, real_home):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    for name in (".mnemolith/data", ".aether-cache", ".memstore"):
        monkeypatch.setattr(config, "HOME", real_home / name)
        with pytest.raises(engine.EngineError, match="real home"):
            engine.check_scratch()


def test_fake_embedder_alone_triggers(normal, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "PORT", 7380)
    with pytest.raises(engine.EngineError, match="EMBEDDER=fake"):
        engine.client()


def test_scratch_env_alone_triggers(normal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setattr(config, "PORT", 7380)
    with pytest.raises(engine.EngineError, match="MNEMOLITH_SCRATCH"):
        engine.client()


def test_scratch_env_must_be_exactly_one(normal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "0")
    monkeypatch.setattr(config, "PORT", 7380)
    engine.check_scratch()


def test_real_home_ignores_faked_home_vars(monkeypatch, tmp_path, real_home):
    users = pytest.importorskip("pwd")  # POSIX only: Windows has no pwd
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert engine.real_user_home() == Path(users.getpwuid(os.getuid()).pw_dir) == real_home
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setattr(config, "PORT", 17381)
    monkeypatch.setattr(config, "HOME", real_home / ".mnemolith")  # as config computes it from the real account
    with pytest.raises(engine.EngineError, match="real home"):
        engine.check_scratch()


def test_scratch_home_and_port_allowed(normal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    engine.check_scratch()
    assert engine.client().connection_pool.connection_kwargs["port"] == 17381  # built, never connected


def test_normal_run_not_refused(normal, monkeypatch, real_home):
    monkeypatch.setattr(config, "PORT", 7380)
    monkeypatch.setattr(config, "HOME", real_home / ".mnemolith")
    assert engine.scratch_run() is None
    engine.check_scratch()
    assert engine.client().connection_pool.connection_kwargs["port"] == 7380  # built, never connected


def test_normal_run_start_not_refused_by_guard(normal, monkeypatch, real_home):
    """start() gets past the guard in a normal run at 7380; stopped at the first probe by a mock, nothing connects."""
    monkeypatch.setattr(config, "PORT", 7380)
    monkeypatch.setattr(config, "HOME", real_home / ".mnemolith")
    from mnemolith import legacy
    monkeypatch.setattr(legacy, "migrate_home", lambda: None)
    monkeypatch.setattr(engine, "probe", lambda: "other")
    with pytest.raises(engine.EngineError, match="already used by another program"):
        engine.start()


def test_migrate_home_guarded(normal, monkeypatch, tmp_path):
    from mnemolith import legacy
    old = tmp_path / "old"
    old.mkdir()
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setattr(config, "CUSTOM_HOME", False)
    monkeypatch.setattr(config, "HOME", tmp_path / "new-home")
    monkeypatch.setattr(legacy, "OLD_HOME", old)
    monkeypatch.setattr(config, "PORT", 7380)
    with pytest.raises(engine.EngineError, match="port 7380"):
        legacy.migrate_home()
    assert old.exists() and not (tmp_path / "new-home").exists()


@pytest.mark.parametrize("name", ["DATA_DIR", "LOG_FILE", "PID_FILE", "STAMP_FILE", "MODELS_DIR", "SETTINGS_FILE"])
def test_every_derived_path_checked(normal, monkeypatch, real_home, name):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setattr(config, name, real_home / ".mnemolith" / "x")
    with pytest.raises(engine.EngineError, match="real home"):
        engine.check_scratch()


def test_java_dir_checked(normal, monkeypatch, real_home):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setattr(javart, "JAVA_DIR", real_home / ".mnemolith" / "java")
    with pytest.raises(engine.EngineError, match="real home"):
        engine.check_scratch()


@pytest.mark.parametrize("value,triggers", [("1", True), ("on", True), ("TRUE", True), ("yes", True),
                                            ("0", False), ("off", False), ("false", False), ("no", False), ("", False)])
def test_scratch_flag_parsed_like_other_flags(normal, monkeypatch, value, triggers):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", value)
    assert bool(engine.scratch_run()) is triggers


def test_message_has_no_nested_brackets(normal, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "PORT", 7380)
    with pytest.raises(engine.EngineError) as e:
        engine.client()
    text = str(e.value)
    assert "(MNEMOLITH_EMBEDDER=fake)" in text and "((" not in text and "))" not in text


# ---- writes that don't go through the engine ----

@pytest.fixture
def in_real_home(normal, monkeypatch, real_home):
    """A scratch run whose paths are (wrongly) in the real home. Every write below must be refused before it happens,
    and the writers are mocked, so a missed refusal still writes nothing."""
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    home = real_home / ".mnemolith"
    monkeypatch.setattr(config, "HOME", home)
    monkeypatch.setattr(config, "SETTINGS_FILE", home / "settings.json")
    monkeypatch.setattr(config, "MODELS_DIR", home / "models")
    monkeypatch.setattr(mender, "SETTINGS_FILE", home / "settings.json")
    monkeypatch.setattr(javart, "JAVA_DIR", home / "java")
    monkeypatch.setattr(os, "replace", lambda *a, **k: pytest.fail("wrote"))
    monkeypatch.setattr(Path, "mkdir", lambda *a, **k: pytest.fail("created a folder"))
    monkeypatch.setattr(Path, "write_text", lambda *a, **k: pytest.fail("wrote"))
    monkeypatch.setattr(Path, "unlink", lambda *a, **k: pytest.fail("deleted"))
    return home


def test_team_settings_write_refused(in_real_home):
    with pytest.raises(engine.EngineError, match="real home"):
        team._save_settings({"a": 1})


def test_mender_settings_write_refused(in_real_home):
    with pytest.raises(engine.EngineError, match="real home"):
        mender.set_enabled(True)


def test_cursor_backup_write_refused(in_real_home, tmp_path, monkeypatch):
    monkeypatch.setattr(team.CursorServer, "__init__", lambda self, *a, **k: None)
    cursor = team.CursorServer(tmp_path)
    cursor.path = tmp_path / "mcp.json"
    with pytest.raises(engine.EngineError, match="real home"):
        cursor.__enter__()
    assert not (tmp_path / "mcp.json").exists()


def test_model_folder_refused(in_real_home, monkeypatch):
    monkeypatch.setattr(server, "_embedder", None)
    monkeypatch.setitem(sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=object))
    with pytest.raises(engine.EngineError, match="real home"):
        server.embedder()


def test_java_download_refused(in_real_home):
    with pytest.raises(engine.EngineError, match="real home"):
        javart.download()


def test_writes_allowed_when_not_in_real_home(normal, monkeypatch, tmp_path, real_home):
    monkeypatch.delenv("MNEMOLITH_SCRATCH", raising=False)
    engine.check_scratch_home(real_home / ".mnemolith" / "settings.json")  # a normal run is never refused
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    engine.check_scratch_home(tmp_path / "settings.json")  # a scratch run with a scratch path neither
    team._save_settings({"a": 1})
    assert (tmp_path / "home" / "settings.json").is_file()


# ---- fail closed ----

@pytest.mark.skipif(os.name == "nt", reason="POSIX user database (pwd/os.getuid) doesn't exist on Windows")
def test_pwd_lookup_failing_refuses_in_scratch_run(normal, monkeypatch):
    if engine.os.name == "nt":  # a simulated Windows: no POSIX user database
        pytest.skip("Windows")
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setenv("HOME", str(config.HOME))  # a faked home must not be trusted
    monkeypatch.setattr(engine.os, "getuid", lambda: -1)  # no such user: pwd raises KeyError
    for call in (engine.check_scratch, engine.client, lambda: engine.check_scratch_home(config.HOME / "x")):
        with pytest.raises(engine.EngineError, match="real home folder couldn't be found"):
            call()


class _OsAsWindows(types.ModuleType):
    """engine.os as on Windows: name is nt and there is no getuid, whatever the real OS is."""
    def __init__(self):
        super().__init__("os")
        self.name = "nt"

    def __getattr__(self, attr):
        if attr in ("getuid", "geteuid"):
            raise AttributeError(attr)
        return getattr(os, attr)


def windows_lookup(monkeypatch, result, path=None):
    """Take the Windows branch of real_user_home on any OS with a stubbed ctypes: the real windll is never used."""
    class Ref:
        def __init__(self, obj):
            self.obj = obj

    class Wide:
        value = None

    class Bytes16:
        def __mul__(self, n):
            return lambda *a: a

    def known_folder(folder, flags, token, out):
        out.obj.value = path
        return result

    stub = types.SimpleNamespace(
        c_ubyte=Bytes16(), c_wchar_p=Wide, byref=Ref,
        windll=types.SimpleNamespace(shell32=types.SimpleNamespace(SHGetKnownFolderPath=known_folder),
                                     ole32=types.SimpleNamespace(CoTaskMemFree=lambda p: None)))
    monkeypatch.setattr(engine, "os", _OsAsWindows())
    monkeypatch.setitem(sys.modules, "ctypes", stub)


def test_windows_lookup_failing_refuses(normal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    monkeypatch.setenv("USERPROFILE", str(config.HOME))  # a faked profile must not be trusted
    windows_lookup(monkeypatch, result=-2147024809)  # a failing HRESULT
    with pytest.raises(engine.EngineError, match="real home folder couldn't be found"):
        engine.real_user_home()
    with pytest.raises(engine.EngineError, match="real home folder couldn't be found"):
        engine.check_scratch()


def test_windows_lookup_success_gives_the_home(normal, monkeypatch, tmp_path):
    profile = tmp_path / "profile"
    windows_lookup(monkeypatch, result=0, path=str(profile))
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    assert engine.real_user_home() == profile
    engine.check_scratch()  # the scratch home (tmp/home) is outside the profile's .mnemolith
    point_at(monkeypatch, profile / ".mnemolith")
    with pytest.raises(engine.EngineError, match="real home"):
        engine.check_scratch()


def test_containment_error_refuses(normal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")

    def broken(path):
        raise OSError("boom")
    monkeypatch.setattr(engine.os.path, "realpath", broken)
    with pytest.raises(engine.EngineError, match="couldn't work out"):
        engine.check_scratch()
    with pytest.raises(engine.EngineError, match="couldn't work out"):
        engine.check_scratch_home(config.HOME)


def test_normal_run_never_looks_up_the_home(normal, monkeypatch):
    def fail(*a, **k):
        raise AssertionError("looked up")
    monkeypatch.setattr(engine, "real_user_home", fail)
    monkeypatch.setattr(engine, "_inside", fail)
    monkeypatch.setattr(config, "PORT", 7380)
    engine.check_scratch()
    engine.check_scratch_home(config.HOME)
    assert engine.client().connection_pool.connection_kwargs["port"] == 7380


def test_home_looked_up_once_per_check(normal, monkeypatch):
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    calls = []
    real = engine.real_user_home
    monkeypatch.setattr(engine, "real_user_home", lambda: calls.append(1) or real())
    engine.check_scratch()
    assert calls == [1]


def test_team_vector_cache_write_refused(in_real_home, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(team, "_vectors", {})
    monkeypatch.setattr(server, "embed_many", lambda texts: [[0.1, 0.2] for _ in texts])
    with pytest.raises(engine.EngineError, match="real home"):
        team._embeddings(["a text no cache has seen"])


# ---- Cursor's config recovery, which cli.main runs before every command except serve ----

def make_backup(home, cursor_config):
    import json
    backup = home / team.CURSOR_BACKUP
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text(json.dumps({"path": str(cursor_config), "pid": 2 ** 22 + 1, "content": None}), encoding="utf-8")
    cursor_config.write_text("changed", encoding="utf-8")
    return backup


def test_restore_cursor_config_refused_in_scratch_run(in_real_home, monkeypatch, tmp_path, capsys):
    from mnemolith import cli
    touched = []
    for owner, name in ((Path, "read_text"), (Path, "write_bytes"), (Path, "unlink"), (Path, "exists")):
        monkeypatch.setattr(owner, name, lambda *a, _n=name, **k: touched.append(_n) or pytest.fail(_n))
    with pytest.raises(engine.EngineError, match="real home"):
        team.restore_cursor_config()
    ran = []
    monkeypatch.setattr(cli, "cmd_status", lambda args: ran.append(1) or 0)
    with pytest.raises(SystemExit):
        cli.main(["status"])  # main swallows the refusal and runs the command; nothing was read, rewritten or deleted
    assert ran == [1] and touched == []


def test_restore_cursor_config_still_restores_in_normal_run(normal, monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "_alive", lambda pid: False)  # the saved run has ended, on any OS
    monkeypatch.delenv("MNEMOLITH_SCRATCH", raising=False)
    cursor = tmp_path / "cursor-mcp.json"
    backup = make_backup(config.HOME, cursor)
    assert team.restore_cursor_config()
    assert not cursor.exists() and not backup.exists()  # the config did not exist before the run: put back as absent


def test_restore_cursor_config_in_scratch_run_with_scratch_paths(normal, monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "_alive", lambda pid: False)  # the saved run has ended, on any OS
    monkeypatch.setenv("MNEMOLITH_SCRATCH", "1")
    cursor = tmp_path / "cursor-mcp.json"
    backup = make_backup(config.HOME, cursor)
    assert team.restore_cursor_config()
    assert not backup.exists()


# ---------- the shared scratch_home fixture (tests/conftest.py), used by the real-engine tests ----------

def test_scratch_home_moves_every_path_check_scratch_looks_at(scratch_home, monkeypatch):
    home, port = scratch_home
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    paths = (config.HOME, config.DATA_DIR, config.LOG_FILE, config.PID_FILE, config.STAMP_FILE, config.MODELS_DIR,
             config.SETTINGS_FILE, javart.JAVA_DIR, mender.SETTINGS_FILE)
    assert all(p == home or home in p.parents for p in paths), paths
    assert config.PORT == port != engine.DEFAULT_PORT and config.CUSTOM_HOME
    assert os.environ["MNEMOLITH_HOME"] == str(home) and os.environ["MNEMOLITH_PORT"] == str(port)
    assert engine.scratch_run()
    engine.check_scratch()  # refuses if any path above were still in the real home


def test_scratch_home_audit_fails_for_a_home_path_left_pointing_at_the_real_home(scratch_home, scratch_audit, monkeypatch,
                                                                                real_home):
    scratch_audit()  # passes as the fixture left things
    monkeypatch.setattr(team, "NEW_HOME_PATH", real_home / ".mnemolith" / "something-new.json", raising=False)
    with pytest.raises(AssertionError, match="still in a real home.*NEW_HOME_PATH"):
        scratch_audit()


def test_session_port_is_free_and_never_the_real_one(session_port, monkeypatch, tmp_path):
    """conftest gives every test one port for the whole pytest run, picked free, so two runs at once never share an
    engine (a fixed 17380 did, and hung); it is never 7380, and the guard lets it through."""
    assert session_port != engine.DEFAULT_PORT
    assert config.PORT == session_port
    assert os.environ["MNEMOLITH_PORT"] == str(session_port)
    point_at(monkeypatch, tmp_path / "home")
    engine.check_scratch()  # a scratch run on this port and a tmp home is let through
