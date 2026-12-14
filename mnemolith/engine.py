"""Finding Java, and starting, stopping and checking the Java engine in the background."""
import hashlib
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import warnings
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Optional, Tuple

import redis

from . import __version__, config, hints

JAR = Path(__file__).resolve().parent / "engine" / "mnemolith-engine.jar"
MIN_JAVA = 11


class EngineError(Exception):
    """Something the user has to fix before the engine can run; the message says what."""


# ---------- Java ----------

def java_install_hint() -> str:
    system = platform.system()
    if system == "Darwin":
        how = "brew install openjdk@21   (or download it from https://adoptium.net)"
    elif system == "Windows":
        how = "winget install EclipseAdoptium.Temurin.21.JRE   (or download it from https://adoptium.net)"
    else:
        how = "sudo apt install openjdk-21-jre-headless   (or your distro's equivalent, or https://adoptium.net)"
    return hints.java_missing(MIN_JAVA, how)


def _java_version(java: str) -> Optional[int]:
    try:
        out = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=15, encoding="utf-8",
                             errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r'version "(\d+)(?:\.(\d+))?', out.stderr + out.stdout)
    if out.returncode != 0 or not match:
        return None
    major = int(match.group(1))
    if major == 1 and match.group(2):  # old-style "1.8.0" means Java 8
        major = int(match.group(2))
    return major


# macOS ships /usr/bin/java whether or not Java is installed. With no JDK it can't run anything, and it likely shows
# Apple's "install Java" dialog, like the /usr/bin/git stub does (gitutil). So on a Mac it is never run: the JDKs it
# would pick from are found by looking for their files instead, which starts no process.
MAC_JAVA_STUB = "/usr/bin/java"
MAC_JDK_FOLDERS = (Path("/Library/Java/JavaVirtualMachines"), Path.home() / "Library" / "Java" / "JavaVirtualMachines")


def _mac_stub(java: str) -> bool:
    """Whether this java is Apple's /usr/bin/java stub, as given or where its links lead."""
    return MAC_JAVA_STUB in (java, os.path.realpath(java))


def mac_jdks() -> list:
    """The java programs of the JDKs installed in macOS's standard places, newest-named first. A file check only."""
    found = []
    for folder in MAC_JDK_FOLDERS:
        try:
            homes = sorted(folder.glob("*/Contents/Home/bin/java"), reverse=True)
        except OSError:
            continue
        found += [str(java) for java in homes if java.is_file()]
    return found


def find_java() -> Tuple[str, int]:
    """(path to a working java, its major version). Raises EngineError if there's no usable Java.
    Prefers the computer's own Java; falls back to the private copy `setup` downloads when there isn't one.
    Runs `java -version` rather than trusting the PATH. JAVA_HOME's java comes first, as it is. On a Mac the
    /usr/bin/java stub (see MAC_JAVA_STUB) is never run, even when JAVA_HOME or PATH lead to it: the installed JDKs'
    own java programs are used instead, or the private copy."""
    from .javart import private_java
    candidates = []
    if not os.environ.get("MNEMOLITH_IGNORE_SYSTEM_JAVA"):  # testing only: act as if this computer had no Java
        if os.environ.get("JAVA_HOME"):
            home_java = str(Path(os.environ["JAVA_HOME"]) / "bin" / ("java.exe" if os.name == "nt" else "java"))
            if not (sys.platform == "darwin" and _mac_stub(home_java)):  # e.g. JAVA_HOME=/usr on a Mac
                candidates.append(home_java)
        on_path = shutil.which("java")
        if sys.platform == "darwin":
            if on_path and not _mac_stub(on_path):
                candidates.append(on_path)
            candidates += mac_jdks()  # instead of the stub, which may ask to install Java when there's none
        elif on_path:
            candidates.append(on_path)
    private = private_java()
    if private:
        candidates.append(str(private))
    too_old = None
    for java in candidates:
        major = _java_version(java)
        if major is None:
            continue
        if major >= MIN_JAVA:
            return java, major
        too_old = major
    if too_old:
        raise EngineError(f"Found Java {too_old}, which is too old.\n" + java_install_hint())
    raise EngineError("Java isn't installed.\n" + java_install_hint())


def is_private(java: str) -> bool:
    from .javart import JAVA_DIR
    try:
        return Path(java).resolve().is_relative_to(JAVA_DIR.resolve())
    except (OSError, ValueError):
        return False


# ---------- scratch-run guard ----------

# A scratch or test run must never reach the real engine or the real store. A scratch script once dropped
# MNEMOLITH_PORT and wrote test memories into the real engine on 7380. So when the run is a scratch/test run, every
# path that talks to or starts the engine refuses (EngineError) on the default port or the account's real home.
# A scratch/test run is MNEMOLITH_SCRATCH=1 (testing only), or the fake embedder (MNEMOLITH_EMBEDDER=fake: fake
# vectors in a real store are always wrong, and it catches a dropped variable). Normal runs are unaffected.
DEFAULT_PORT = 7380


def scratch_run() -> Optional[str]:
    """Why this run counts as a scratch/test run, or None for a normal run. Read live from the environment."""
    if config._env("MNEMOLITH_SCRATCH").strip().lower() in ("1", "on", "true", "yes"):  # as the other flags
        return "MNEMOLITH_SCRATCH is set"
    if config.FAKE_EMBEDDER:
        return "MNEMOLITH_EMBEDDER=fake"
    return None


def real_user_home() -> Path:
    """The account's home folder from the OS, not $HOME (scratch runs fake that). POSIX: the password database.
    Windows: the profile folder from the shell (SHGetKnownFolderPath). Fails closed: if the OS can't say, it raises
    EngineError rather than trust USERPROFILE or $HOME, which a scratch run can fake. Only scratch runs call it."""
    failed = EngineError("Refusing to run in a scratch/test run: the account's real home folder couldn't be found "
                         "from the OS, so it can't be checked that this run stays out of it.")
    if os.name == "nt":
        try:
            import ctypes
            guid = ctypes.c_ubyte * 16
            # FOLDERID_Profile (the user's profile folder), as the bytes of its GUID struct
            folder = guid(*bytes.fromhex("8f856c5e220e6047" "9afeea3317b67173"))
            out = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(folder), 0, None, ctypes.byref(out)) == 0:
                path = out.value
                ctypes.windll.ole32.CoTaskMemFree(out)
                if path:
                    return Path(path)
        except Exception:
            pass
        raise failed
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, OSError, AttributeError):
        raise failed


def _inside(path: Path, folder: Path) -> bool:
    """Whether path is folder or under it. Raises EngineError if that can't be worked out (fails closed)."""
    try:
        return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(folder))
    except (OSError, ValueError):
        raise EngineError(f"Refusing to run in a scratch/test run: couldn't work out whether {path} is in the "
                          f"real home {folder}.")


REAL_HOME_NAMES = (".mnemolith", ".aether-cache", ".memstore")  # the real store, and the old homes migrate_home may touch


def _real_homes() -> list:
    real = real_user_home()
    return [real / name for name in REAL_HOME_NAMES]


def _real_home_hit(path, homes) -> Optional[Path]:
    for folder in homes:
        if _inside(path, folder):
            return folder
    return None


def check_scratch_home(path, homes=None) -> None:
    """For writes that don't go through the engine (settings, backups, the model and Java downloads, caches): in a
    scratch/test run, raises EngineError if this path is in the real home, or if that can't be told. Does nothing in
    a normal run, which doesn't even look the real home up."""
    why = scratch_run()
    if not why:
        return
    hit = _real_home_hit(path, homes if homes is not None else _real_homes())
    if hit:
        raise EngineError(f"Refusing to write to {path} in a scratch/test run ({why}): it is in the real home {hit}. "
                          f"Set MNEMOLITH_HOME to a scratch folder.")


def check_scratch() -> None:
    """Raises EngineError when a scratch/test run is about to reach the real engine port or the real home. Checks
    the home and every path made from it, since a run can change one and not the others."""
    why = scratch_run()
    if not why:
        return
    if config.PORT == DEFAULT_PORT:
        raise EngineError(f"Refusing to use port {DEFAULT_PORT}, the real engine's port, in a scratch/test run "
                          f"({why}). Set MNEMOLITH_PORT to another port, and MNEMOLITH_HOME to a scratch folder.")
    from . import javart
    homes = _real_homes()  # looked up once for all the paths
    for path in (config.HOME, config.DATA_DIR, config.LOG_FILE, config.PID_FILE, config.STAMP_FILE,
                 config.MODELS_DIR, config.SETTINGS_FILE, javart.JAVA_DIR):
        check_scratch_home(path, homes)


# ---------- talking to the engine ----------

def client(timeout: Optional[float] = None, retries: Optional[int] = None) -> redis.Redis:
    # protocol=2 and no lib_name/lib_version: the engine speaks RESP2 and doesn't implement
    # HELLO or CLIENT SETINFO, which newer redis-py clients send by default
    check_scratch()
    extra = {}
    if retries is not None:
        from redis.backoff import NoBackoff
        from redis.retry import Retry
        extra["retry"] = Retry(NoBackoff(), retries)
    with warnings.catch_warnings():  # newer redis-py warns that lib_name is deprecated; harmless here
        warnings.simplefilter("ignore")
        return redis.Redis(host=config.HOST, port=config.PORT, protocol=2, decode_responses=True,
                           lib_name=None, lib_version=None,
                           socket_connect_timeout=timeout, socket_timeout=timeout, **extra)


def _port_open(timeout: float = 0.5) -> bool:
    """Quick check that something is listening. On Windows, connecting to a closed local port isn't refused
    straight away: it waits about 2 seconds, so a short timeout here keeps "is the engine running?" fast."""
    import socket
    try:
        with socket.create_connection((config.HOST, config.PORT), timeout=timeout):
            return True
    except OSError:
        return False


def probe() -> Optional[str]:
    """"ours" if our engine answers on the port, "other" if some other program does, None if nothing does."""
    check_scratch()  # before the quick socket check too
    if not _port_open():
        return None
    # no retries: newer redis-py retries failed connections several times, which on Windows
    # made each check take 10+ seconds when the engine wasn't running
    c = client(timeout=2, retries=0)
    try:
        c.ping()
    except (redis.ConnectionError, redis.TimeoutError, OSError):
        return None
    except redis.ResponseError:
        return "other"
    try:
        c.execute_command("MEM.LIST", "__mnemolith_probe__")  # only Mnemolith knows this command
        return "ours"
    except redis.ResponseError:
        return "other"
    except (redis.ConnectionError, redis.TimeoutError, OSError):
        return None
    finally:
        c.close()


def port_taken_message() -> str:
    return hints.port_taken(config.PORT)


# ---------- starting and stopping ----------

@contextmanager
def _start_lock():
    """Several AI sessions can start at once and all try to launch the engine; only one may."""
    config.HOME.mkdir(parents=True, exist_ok=True)
    with open(config.HOME / "start.lock", "a+", encoding="utf-8") as f:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)


def _migrate_old_data() -> Optional[str]:
    """Earlier versions (called memstore) kept data in ~/.memstore. Copy it over once, leaving the original."""
    old = Path.home() / ".memstore"
    if old.is_dir() and not config.DATA_DIR.exists() and not os.environ.get("MNEMOLITH_HOME"):
        shutil.copytree(old, config.DATA_DIR)
        return f"Copied your existing memories from {old} to {config.DATA_DIR}."
    return None


def _read_pid() -> Optional[int]:
    try:
        return int(config.PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _log_tail(lines: int = 15) -> str:
    try:
        return "\n".join(config.LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


_fingerprint = None


def _file_fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def jar_fingerprint() -> str:
    """Identifies this version of the engine file, so a running engine from an older version can be spotted."""
    global _fingerprint
    if _fingerprint is None:
        _fingerprint = _file_fingerprint(JAR) if JAR.is_file() else ""
    return _fingerprint


def _remove_jar_temps(folder: Path) -> None:
    with suppress(OSError):
        for temp in folder.glob("*.tmp"):
            with suppress(OSError):
                temp.unlink(missing_ok=True)


def _jar_to_run() -> Path:
    """Copy the jar into the engine home so Java can run outside the installation folder."""
    try:
        fingerprint = jar_fingerprint()
        if not fingerprint:
            return JAR
        copy = config.HOME / "engine" / fingerprint / JAR.name
        with suppress(OSError):
            if _file_fingerprint(copy) == fingerprint:
                return copy
        copy.parent.mkdir(parents=True, exist_ok=True)
        _remove_jar_temps(copy.parent)
        with JAR.open("rb") as source:
            temp = tempfile.NamedTemporaryFile(dir=copy.parent, suffix=".tmp", delete=False)
            try:
                with temp:
                    shutil.copyfileobj(source, temp)
                os.replace(temp.name, copy)
            finally:
                with suppress(OSError):
                    os.unlink(temp.name)
        return copy
    except OSError:
        return JAR


def _remove_old_jar_copies(fingerprint: str) -> None:
    with suppress(OSError):
        for folder in (config.HOME / "engine").iterdir():
            if folder.name == fingerprint or not re.fullmatch(r"[0-9a-f]{16}", folder.name) or folder.is_symlink():
                continue
            _remove_jar_temps(folder)
            with suppress(OSError):  # Windows may still have a jar open.
                (folder / JAR.name).unlink(missing_ok=True)
                folder.rmdir()


# The version rule, for when two installs of different versions share one engine (say a command-line install and
# the Claude Desktop extension): the newer one wins, and nobody restarts the engine automatically to go older.
# The stamp file says which version and engine file the running engine was started from: "<version> <fingerprint>".
# Versions up to 0.4.5 wrote only the fingerprint; such a stamp counts as older than any stamp with a version.

# A version as PEP 440 writes it: [N!]N(.N)*[{a|b|rc}N][.postN][.devN][+local], with the spellings PEP 440 accepts
# for the same thing (alpha, beta, c, pre, preview, rev, r, "-N" for a post release).
_VERSION = re.compile(r"""
    v?
    (?:(?P<epoch>\d+)!)?
    (?P<release>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre>a|alpha|b|beta|c|rc|pre|preview)[-_.]?(?P<pre_n>\d*))?
    (?:-(?P<post_implicit>\d+)|[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_n>\d*))?
    (?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>\d*))?
    (?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?
""", re.VERBOSE)
_PRE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}
_LAST = sys.maxsize  # sorts after any real number


def version_key(version: Optional[str]) -> tuple:
    """Sorts versions the way PEP 440 (and pip) does, without the packaging library:
    0.5.0.dev1 < 0.5.0a1 < 0.5.0a2 < 0.5.0b1 < 0.5.0rc1.dev1 < 0.5.0rc1 < 0.5 == 0.5.0 < 0.5.0.post1 < 0.10.
    A local part (+abc) is ignored. No version, or one that can't be read, sorts before every real one."""
    match = _VERSION.fullmatch((version or "").strip().lower())
    if not match:
        return (0,)
    release = [int(n) for n in match.group("release").split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()  # 0.5 and 0.5.0 are the same version
    post_n = match.group("post_implicit") or match.group("post_n")
    has_post = match.group("post_implicit") is not None or match.group("post") is not None
    has_dev = match.group("dev") is not None
    if match.group("pre"):
        pre = (_PRE_RANK[match.group("pre")], int(match.group("pre_n") or 0))
    elif has_dev and not has_post:
        pre = (-1, 0)  # 0.5.0.dev1 comes before 0.5.0a1
    else:
        pre = (_LAST, 0)  # a final release (or its post releases) comes after its pre-releases
    post = int(post_n or 0) if has_post else -1
    dev = int(match.group("dev_n") or 0) if has_dev else _LAST
    return (1, int(match.group("epoch") or 0), tuple(release), pre, post, dev)


def read_stamp() -> Tuple[Optional[str], str]:
    """(version, fingerprint) of the engine we started last. (None, fingerprint) for a stamp written before stamps
    had a version, (None, "") when there's no stamp. Never raises."""
    try:
        parts = config.STAMP_FILE.read_text(encoding="utf-8", errors="replace").split()
    except OSError:
        return None, ""
    if not parts:
        return None, ""
    if len(parts) == 1:
        return None, parts[0]
    return parts[0], parts[-1]


def stamp() -> str:
    return f"{__version__} {jar_fingerprint()}"


def needs_upgrade(explicit: bool = False) -> bool:
    """True if the engine we started earlier should be restarted on this install's engine file.
    Automatically (explicit=False: an AI tool's session or the dashboard) only when this install is a newer version
    than the one that started it, e.g. after `uv tool upgrade mnemolith`. explicit=True (`mnemolith start` or
    `setup`) also when it's the same version with a different engine file (a development build). Never to go to an
    older version: an engine from a newer install stays. Engines we didn't start are left alone."""
    if running_pid() is None:
        return False
    version, fingerprint = read_stamp()
    if fingerprint == jar_fingerprint():
        return False
    ours, theirs = version_key(__version__), version_key(version)
    return ours > theirs or (explicit and ours == theirs)


def newer_engine() -> Optional[str]:
    """The version of the running engine we started, when it's newer than this install; otherwise None."""
    if running_pid() is None:
        return None
    version, fingerprint = read_stamp()
    if fingerprint != jar_fingerprint() and version_key(version) > version_key(__version__):
        return version
    return None


# Seeing an older install restart the engine again soon after this version replaced its engine means the two keep
# taking turns: 0.4.5 and earlier restart any engine whose stamp differs from their own, whichever is newer.
FLIP_WINDOW = 30 * 60  # seconds
FLIP_SHOWN_FOR = 24 * 60 * 60  # how long after the last turn the AI keeps being told (once per session)


def _upgrade_file() -> Path:
    return config.HOME / "engine.upgraded"  # "<time> <stamp>" of the last time a newer install replaced the engine


def _flip_file() -> Path:
    return config.HOME / "engine.flip"  # the time an older install was last seen restarting the engine again


def _note_upgrade(now: Optional[float] = None) -> bool:
    """Records that this install just replaced an engine from an older one. True if this same version and engine
    file had already replaced one within FLIP_WINDOW, i.e. an older install restarted the engine since."""
    now = time.time() if now is None else now
    flipped = False
    try:
        when, *was = _upgrade_file().read_text(encoding="utf-8").split()
        flipped = 0 <= now - float(when) < FLIP_WINDOW and " ".join(was) == stamp()
    except (OSError, ValueError):
        pass
    try:
        _upgrade_file().write_text(f"{now} {stamp()}", encoding="utf-8")
        if flipped:
            _flip_file().write_text(str(now), encoding="utf-8")
    except OSError:
        pass
    return flipped


def flipping(now: Optional[float] = None) -> bool:
    """Whether an older install was seen taking the engine back recently (see _note_upgrade). Never raises."""
    now = time.time() if now is None else now
    try:
        return 0 <= now - float(_flip_file().read_text(encoding="utf-8").strip()) < FLIP_SHOWN_FOR
    except (OSError, ValueError):
        return False


def _already_running() -> str:
    newer = newer_engine()
    return f"Engine already running on {config.HOST}:{config.PORT}." + (
        " " + hints.newer_engine(newer, __version__) if newer else "")


def start(wait: float = 60, explicit: bool = False) -> str:
    """Starts the engine in the background (if it isn't already running) and waits until it answers.
    If the running engine is from an older install, restarts it on the new one (no data is lost:
    every acknowledged write is already on disk). explicit: the person asked for it (`mnemolith start` or `setup`),
    which also restarts an engine of the same version from another engine file (see needs_upgrade)."""
    check_scratch()  # before anything is spawned or written
    from . import legacy
    moved = legacy.migrate_home()  # first start after the rename from Aether Cache
    if moved:
        print(moved, file=sys.stderr, flush=True)
    state = probe()
    if state == "ours" and not needs_upgrade(explicit):
        return _already_running()
    if state == "other":
        raise EngineError(port_taken_message())
    if config.HOST not in ("127.0.0.1", "localhost", "::1"):
        raise EngineError(f"The engine at {config.HOST}:{config.PORT} isn't reachable, and it's on another "
                          f"machine, so it can't be started from here.")
    if not JAR.is_file():
        raise EngineError(f"The engine file is missing ({JAR}). Reinstall Mnemolith.")

    upgraded = from_older = False
    with _start_lock():
        state = probe()  # another session may have started it while we waited for the lock
        if state == "ours":
            if not needs_upgrade(explicit):
                return _already_running()
            from_older = version_key(__version__) > version_key(read_stamp()[0])
            stop()
            upgraded = True
        if state == "other":
            raise EngineError(port_taken_message())
        java = _java_or_download()
        note = _migrate_old_data()
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        command = [java, "-Xmx1g", "-jar", str(_jar_to_run()),
                   "--port", str(config.PORT), "--bind", "127.0.0.1",
                   "--dir", str(config.DATA_DIR), "--appendonly", "yes",
                   # every memory write reaches the disk before it's acknowledged; memory writes are rare,
                   # so the cost doesn't matter, and nothing is ever lost
                   "--appendfsync", "always"]
        detach = {}
        if os.name == "nt":
            detach["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                       | subprocess.CREATE_NO_WINDOW)
        else:
            detach["start_new_session"] = True  # keeps running after the terminal or AI session closes
        with open(config.LOG_FILE, "ab") as log:
            log.write(f"\n--- starting engine {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
            log.flush()
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                       cwd=str(config.HOME), **detach)
        config.PID_FILE.write_text(str(process.pid), encoding="utf-8")

        deadline = time.time() + wait
        while time.time() < deadline:
            if process.poll() is not None:
                raise EngineError(f"The engine stopped right after starting. Last lines of {config.LOG_FILE}:\n"
                                  + _log_tail())
            state = probe()
            if state == "ours":
                config.STAMP_FILE.write_text(stamp(), encoding="utf-8")
                _remove_old_jar_copies(jar_fingerprint())
                started = (f"Engine {'updated and restarted' if upgraded else 'started'} on {config.HOST}:{config.PORT} "
                           f"(data in {config.DATA_DIR}).")
                if from_older and _note_upgrade():
                    started += "\n" + hints.engine_flip()
                return f"{note}\n{started}" if note else started
            if state == "other":
                process.terminate()
                raise EngineError(port_taken_message())
            time.sleep(0.2)
        raise EngineError(f"The engine didn't answer within {int(wait)} seconds. See {config.LOG_FILE}.")


def _java_or_download() -> str:
    """Java for starting the engine. If there isn't any, downloads Mnemolith's private copy, so the engine
    also starts for people whose AI tool runs the server without `mnemolith setup` having run first.
    Called while holding the start lock, so several sessions starting at once download it only once."""
    try:
        return find_java()[0]
    except EngineError as missing:
        if os.environ.get("MNEMOLITH_NO_JAVA_DOWNLOAD"):
            raise
        from . import javart
        notice = (f"{str(missing).splitlines()[0]} Downloading a private copy of Java {javart.FEATURE_VERSION} "
                  f"for Mnemolith into {javart.JAVA_DIR} (about 50 MB, only the first time).")
        print(notice, file=sys.stderr, flush=True)  # stderr: stdout carries the MCP protocol
        try:
            with open(config.LOG_FILE, "a", encoding="utf-8", errors="replace") as log:
                log.write(f"\n{time.strftime('%Y-%m-%d %H:%M:%S')} {notice}\n")
        except OSError:
            pass
        try:
            javart.download(progress=lambda done, total: None)
        except javart.JavaDownloadError as e:
            raise EngineError(f"{str(missing).splitlines()[0]}\n{e}")
        return find_java()[0]


def ensure_running() -> None:
    """Starts the engine if it isn't running, or restarts it if it came from an older version (never to go older,
    and never only because the engine file differs: see needs_upgrade). Writes nothing to stdout, which carries the
    MCP protocol when the server calls this."""
    check_scratch()
    if probe() != "ours" or needs_upgrade():
        start()


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace")
        return str(pid) in out.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop() -> str:
    check_scratch()
    pid = _read_pid()
    if probe() != "ours":
        config.PID_FILE.unlink(missing_ok=True)
        return "Engine isn't running."
    if pid is None or not _alive(pid):
        return (f"An engine is answering on port {config.PORT}, but it wasn't started by `mnemolith start`, "
                f"so it wasn't stopped. Stop it the way you started it.")
    os.kill(pid, signal.SIGTERM)  # safe: with appendfsync always, every acknowledged write is on disk already
    for _ in range(50):
        if not _alive(pid):
            break
        time.sleep(0.1)
    else:
        if os.name != "nt":
            os.kill(pid, signal.SIGKILL)
    config.PID_FILE.unlink(missing_ok=True)
    return "Engine stopped."


def running_pid() -> Optional[int]:
    pid = _read_pid()
    return pid if pid is not None and _alive(pid) else None
