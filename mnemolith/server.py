"""
The MCP server: the tools AI coding tools (Claude Code, Cursor, Codex, ...) call to use Mnemolith.

It turns text into embeddings, links memories to git file versions, and stores and searches them in the
Java engine over the Redis protocol. The engine is started automatically if it isn't running.
Settings are environment variables; see config.py.
"""
import hashlib
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import redis

from . import __version__, config, engine, gitutil, hints, legacy, lineends

try:
    from mcp.server.mcpserver import MCPServer  # mcp 2.x
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer  # mcp 1.x

SESSION = uuid.uuid4().hex[:8]  # each AI tool session starts its own copy of this server

# Shown to the AI by every MCP client, and also written into the tools' own instruction files by
# `mnemolith connect`, because AI tools otherwise default to their built-in memory.
INSTRUCTIONS = (
    "Mnemolith is this project's shared memory, kept across sessions and across AI tools, and checked against the "
    "files it's linked to, so it doesn't go stale silently. For project knowledge, use its tools instead of any "
    "built-in memory, notes file, or memory directory:\n"
    "- Call recall at the start of every task, and when the user asks what you remember or know about this "
    "project, before answering from your own memory.\n"
    "- When the user asks you to remember, save, or note something, or you learn something durable that a future "
    "session would need (a convention, a setup gotcha, a decision and its reason), call remember. Pass files= with "
    "the files the fact depends on, so it's marked outdated automatically when they change. Don't save what recall "
    "already showed you.\n"
    "- If a memory turns out to be wrong, call mark_outdated. If a new fact makes an old one untrue, save it with "
    "remember(..., replaces=\"<old id>\") in one call."
)
MENDER_INSTRUCTIONS = (
    "\n- Mender is on: memories whose files changed get a drafted fix that the user approves in the dashboard. "
    "When recall says memories went stale, finish the user's task first; then call list_stale, check the files, "
    "and call propose_fix for each one without a draft, instead of remember/replace_memory. Nothing changes "
    "until the user approves.")


TEAM_INSTRUCTIONS = (
    "\n- This repo has a team memory: memories shared by everyone who works on it, kept as files in the repo. "
    "recall shows them first, with ids like team:name. When the user asks you to share something with the team, "
    "or wants their teammates' AI tools to know it, call share_with_team (with files= it depends on) instead of "
    "remember or a notes file.")


def instructions(mender_on: bool, team_on: bool = False) -> str:
    return INSTRUCTIONS + (TEAM_INSTRUCTIONS if team_on else "") + (MENDER_INSTRUCTIONS if mender_on else "")


def _team_at_startup() -> bool:
    """Whether the repo this session started in has a team memory this person uses. Worked out before the
    rest of this module exists, because it decides the instructions the server is created with."""
    try:
        start = Path(config.repo_override()).expanduser() if config.repo_override() else Path.cwd()
        if not start.is_dir():
            start = Path.cwd()
        root = gitutil.repo_top(start) or start  # no git process in a plain folder (gitutil)
        if gitutil.blocked(root):
            return False  # a git repo, but git can't be used here: team memory is off (team.exists, team.joined)
        return str(root.resolve()) in config.team_repos() and (root / ".mnemolith" / "team").is_dir()
    except Exception:
        return False


MENDER_ON = config.mender_enabled()  # read once per session: tools appear or not when the AI tool starts
TEAM_ON = _team_at_startup()  # likewise: share_with_team is only offered where there's a team to share with

try:
    mcp = MCPServer("mnemolith", instructions=instructions(MENDER_ON, TEAM_ON), version=__version__)
except Exception:  # mcp 1.x has no version argument; set it on the underlying server instead
    mcp = MCPServer("mnemolith", instructions=instructions(MENDER_ON, TEAM_ON))
    try:
        mcp._mcp_server.version = __version__
    except AttributeError:
        pass

def quiet_libraries() -> None:
    """Hides the download libraries' request logs, warnings and progress bars, which otherwise flood the
    terminal (and spill out after setup says it's done). Our own messages say what's happening."""
    import logging
    import warnings
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    warnings.filterwarnings("ignore", message="Cannot enable progress bars")  # fastembed asks; we said no
    # Windows without Developer Mode can't make symlinks; the model cache still works, it just warns loudly
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    warnings.filterwarnings("ignore", message=".*symlinks.*")
    os.environ.setdefault("HF_HUB_VERBOSITY", "error")
    for name in ("httpx", "httpcore", "huggingface_hub", "filelock", "urllib3"):
        logging.getLogger(name).setLevel(logging.ERROR)
    try:
        from loguru import logger  # fastembed logs its retries through loguru
        logger.disable("fastembed")
    except ImportError:
        pass


quiet_libraries()

_db = None
_embedder = None
_embedder_lock = threading.Lock()


class EngineDown(Exception):
    pass


# ---------- engine and embeddings ----------

def db() -> redis.Redis:
    global _db
    if _db is None:
        _db = engine.client()
        try:
            legacy.migrate_keys(_db)  # one-time rename of what Aether Cache stored, if the engine is up
        except Exception:
            pass
    return _db


def run(*args):
    """Sends one command to the engine. If the engine isn't running, starts it and tries once more."""
    try:
        return db().execute_command(*args)
    except (redis.ConnectionError, redis.TimeoutError):
        try:
            engine.ensure_running()
        except engine.EngineError as e:
            raise EngineDown(f"its engine isn't running and couldn't be started. {e}")
        return db().execute_command(*args)


def store_down(error: Exception) -> str:
    return hints.store_down(error)


def fake_embed(text: str, dim: int = 384) -> List[float]:
    """Testing only: hashes each word into a slot, so texts sharing words come out similar."""
    v = [0.0] * dim
    for word in text.lower().split():
        h = int(hashlib.md5(word.strip(".,!?\"'").encode()).hexdigest(), 16)
        v[h % dim] += 1.0 if (h >> 64) % 2 else -1.0
    return v


def embedder():
    """The embedding model, loaded (and downloaded, the first time) on first use."""
    global _embedder
    with _embedder_lock:
        if _embedder is None:
            from fastembed import TextEmbedding  # imported lazily so the server starts instantly
            engine.check_scratch_home(config.MODELS_DIR)  # a scratch run never fills the real model folder
            config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
            # a fixed cache folder: fastembed's default is a temp folder, which the OS may wipe on reboot
            _embedder = TextEmbedding(config.MODEL, cache_dir=str(config.MODELS_DIR))
    return _embedder


def embed(text: str) -> List[str]:
    """Text -> embedding, formatted as strings ready to send."""
    if config.FAKE_EMBEDDER:
        vec = fake_embed(text)
    else:
        try:
            vec = next(iter(embedder().embed([text]))).tolist()
        except Exception as e:
            raise EngineDown(f"the embedding model couldn't be loaded ({e}). The first run downloads it from "
                             f"Hugging Face (huggingface.co, about 90 MB), so check that your network allows it.")
    return [f"{x:.6f}" for x in vec]


def embed_many(texts: List[str]) -> List[List[str]]:
    """Like embed, for many texts at once (the model is much faster in batches)."""
    if config.FAKE_EMBEDDER:
        vecs = [fake_embed(t) for t in texts]
    else:
        try:
            vecs = [v.tolist() for v in embedder().embed(texts)]
        except Exception as e:
            raise EngineDown(f"the embedding model couldn't be loaded ({e}). The first run downloads it from "
                             f"Hugging Face (huggingface.co, about 90 MB), so check that your network allows it.")
    return [[f"{x:.6f}" for x in v] for v in vecs]


# How long a tool waits for start-up (warm_up: the engine and the model, which the first start downloads) before it
# answers "still starting". Well under Claude Desktop's tool-call timeout (60 s by default, read from Claude
# Desktop's code, 2026-12-09), so the AI gets that answer instead of an error it may read as "no memories".
START_WAIT = 20.0
_started = threading.Event()  # set once warm_up's work is done, whether or not it worked
_warming = False  # warm_up ran in this process (serve() runs it); without it there's nothing to wait for
_start_problem = ""  # why warm_up's last try failed, as store_down words it; "" while it runs or once it worked
_retry_lock = threading.Lock()  # so only one start-up retry runs at a time


def warm_up() -> None:
    """Starts the engine and loads the model in the background, so the AI's first call is fast. What went wrong, if
    anything, is kept in _start_problem for _starting to report (and retry), so no tool redoes it inline."""
    global _warming, _start_problem
    _warming = True
    _start_problem = ""
    _started.clear()

    def work():
        global _start_problem
        problem = ""
        try:
            try:
                engine.ensure_running()
            except Exception as e:
                problem = f"its engine isn't running and couldn't be started. {e}"
            try:
                if not config.FAKE_EMBEDDER:
                    embedder()
            except Exception as e:
                problem = problem or (f"the embedding model couldn't be loaded ({e}). The first run downloads it "
                                      f"from Hugging Face (huggingface.co, about 90 MB), so check that your network "
                                      f"allows it.")
        finally:
            _start_problem = problem
            _started.set()
    threading.Thread(target=work, daemon=True).start()


def _starting(saving: bool = False) -> str:
    """"" once start-up is done; else waits for it up to START_WAIT and, if it's still going, the "still starting"
    answer. A process that never ran warm_up (tests calling the tools directly, `mnemolith` commands) counts as
    started: nothing is loading in the background there, and a tool loads what it needs itself.
    If start-up failed (the engine or Java couldn't start, the model couldn't be downloaded), the tool doesn't redo
    that inline, which could take longer than the AI tool waits: it answers with what went wrong, and start-up is
    tried again in the background (one try at a time), so a later call can work."""
    if not _warming:
        return ""
    if not _started.wait(START_WAIT):
        return hints.still_starting(saving)
    problem = _start_problem
    if not problem:
        return ""
    with _retry_lock:
        if _started.is_set() and _start_problem:  # not already being retried by another call
            warm_up()
    return store_down(EngineDown(problem))


def when(ms: str) -> str:
    return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M")


# ---------- the project and its files ----------

def workdir() -> Path:
    override = config.repo_override()
    if override and Path(override).expanduser().is_dir():
        return Path(override).expanduser()
    return Path.cwd()


def _folder_problem(saving: bool = False) -> str:
    """"" unless MNEMOLITH_REPO names a folder (not an unfilled ${...} placeholder) that isn't there or can't be
    read; then what to tell the user. workdir() and repo_root() still fall back to the current folder for other
    callers (the dashboard and CLI run in it on purpose), so recall and remember check this first: in Claude
    Desktop the current folder isn't the person's, and its project would look like "no memories" (on a Mac the
    first start may not have permission to the folder yet). Reading the folder's first entry is what macOS's
    folder permission refuses, where only checking that it exists may not be."""
    value = config.repo_override()
    if not value:
        return ""
    folder = Path(value).expanduser()
    try:
        with os.scandir(folder) as entries:
            next(entries, None)
        return ""
    except OSError:
        pass
    return hints.folder_unreadable(value, shown_folder(folder), saving)


def _old_desktop_entry(saving: bool = False) -> str:
    """"" unless this server is Claude Desktop's entry from claude_desktop_config.json (MNEMOLITH_SOURCE
    claude-desktop without MNEMOLITH_EXTENSION, which the extension's manifest sets) while the Mnemolith
    extension is installed and not turned off. Then Claude sees two memory stores and this one isn't the folder's,
    so recall and remember answer with a notice instead (an empty answer from here read as "no memories").
    Unknown (Desktop's extension list unreadable) counts as not installed here: the tools keep working."""
    if config.SOURCE != "claude-desktop" or config.from_extension():
        return ""
    from . import connect
    ext = connect.claude_desktop_extension()
    if not ext or ext["installed"] is not True or ext["enabled"] is False:
        return ""
    shown = shown_folder(Path(ext["folder"]).expanduser()) if ext["folder"] else "the folder chosen for it"
    return hints.old_desktop_connection(shown, saving)


_OLD_ENTRY_CHECKED = False  # the extension's server looks for the old entry once per session


def _old_entry_note() -> str:
    """For the extension's own server (MNEMOLITH_EXTENSION=1): once per session, whether claude_desktop_config.json
    still has the old Mnemolith entry, which would give Claude a second memory store. The line to add to recall,
    or "". Never raises; a check that failed isn't counted, so the next recall tries again."""
    global _OLD_ENTRY_CHECKED
    if _OLD_ENTRY_CHECKED or not config.from_extension():
        return ""
    try:
        from . import connect
        there = connect.claude_desktop_connected()
    except Exception:
        return ""
    _OLD_ENTRY_CHECKED = True
    return hints.old_connection_also() if there else ""


_FOLDER_TOLD = False  # the extension's server names its folder on the first recall of a session


def _folder_note() -> str:
    """For the extension's own server (MNEMOLITH_EXTENSION=1): on the first recall of a session, the line naming
    the folder it keeps memories for, else "". That is repo_root(), the folder where_from names: the extension's
    folder setting (MNEMOLITH_REPO), or the top of the git repository that folder is in, and then the line says
    so. Elsewhere the folder is the one the tool was opened in. A folder that's gone or can't be read never gets
    here: recall answers with _folder_problem instead, and this is said on a later recall."""
    global _FOLDER_TOLD
    value = config.repo_override()
    if _FOLDER_TOLD or not config.from_extension() or not value:
        return ""
    _FOLDER_TOLD = True
    root, chosen = repo_root(), Path(value).expanduser()
    if root.resolve() == chosen.resolve():
        return hints.extension_folder(shown_folder(root))
    return hints.extension_folder(shown_folder(root), shown_folder(chosen))


def git_top_of(folder: Path) -> Optional[Path]:
    """The top folder of the git repo `folder` is in, or None (not in a repo, no usable git, or too slow). Runs no
    git in a folder with no .git above it (gitutil)."""
    return gitutil.repo_top(folder)


def git_toplevel() -> Optional[Path]:
    return git_top_of(workdir())


REPO_KEY = "mnemolith:repo:"  # mnemolith:repo:<project> -> the repo's folder, so the dashboard can check its files
_registered = set()


def project_name() -> str:
    """The project memories belong to: MNEMOLITH_PROJECT, else the git repo's folder name, else the project
    folder's (see repo_root)."""
    name = config.project_override() or repo_root().name
    _remember_repo_location(name)
    return name


def _remember_repo_location(project: str, folder: Optional[Path] = None) -> None:
    """Records where this project's repo lives (once per session), so `mnemolith ui`, which runs
    from anywhere, can still check its memories' files. Best effort: never gets in the AI's way.
    A git repo is recorded whenever it's used; a plain folder only when given (remember does, when a memory
    with linked files is saved there), so opening an AI tool in your home folder doesn't add it. Only a project
    with no recorded folder is recorded here. A recorded folder is never replaced, whether it's there, can't be
    opened or is gone: a second repo with the same name, or MNEMOLITH_PROJECT, would have its own files checked
    instead. Only `mnemolith add` and the dashboard's Add project point a project at a new folder (repos.add)."""
    top = folder or git_toplevel()
    if top is None or (project, str(top)) in _registered:
        return
    _registered.add((project, str(top)))
    try:
        if db().get(REPO_KEY + project):
            return  # never take over a project's folder, even a gone one: `mnemolith add` and Add project move it
        db().set(REPO_KEY + project, str(top))
    except Exception:
        _registered.discard((project, str(top)))


AUTO_KEY = "mnemolith:auto:"  # mnemolith:auto:<project> -> "1" while its location was only recorded on a save


def _remember_folder_location(project: str, folder: Path) -> None:
    """Records a plain folder's location for the dashboard, marked as recorded automatically (AUTO_KEY), so it
    never becomes the project of the folders below it (see _added_folder). Nothing is written if the name already
    has a folder, this one or another (there, unreadable or gone): only `mnemolith add` and Add project move a
    project. Best effort."""
    if (project, str(folder)) in _registered:
        return
    try:
        if db().get(REPO_KEY + project):
            _registered.add((project, str(folder)))
            return
        db().set(AUTO_KEY + project, "1")  # the marker first: if the next write fails, the folder can't look added
        db().set(REPO_KEY + project, str(folder))
        _registered.add((project, str(folder)))
    except Exception:
        pass


_added_folders = {}  # this session's answers: working folder -> the added folder it's in, or None
LOOKUP_RETRY_SECONDS = 5.0  # after the engine couldn't be asked, how long to wait before asking again
_lookup_failed_at = None  # when it last couldn't be asked (time.monotonic), or None
_clock = time.monotonic  # what LOOKUP_RETRY_SECONDS is measured with (tests replace it)


def _added_folder(start: Path, must_answer: bool = False) -> Optional[Path]:
    """The nearest folder at or above `start` that was added to Mnemolith on purpose (`mnemolith add`, the
    dashboard, or Claude Desktop's --folder): its mnemolith:repo:<name> is that folder and it isn't marked as
    recorded automatically (AUTO_KEY). Else None. One engine lookup per parent folder, once per session. If the
    engine can't be asked, None, nothing is kept, and it isn't asked again for LOOKUP_RETRY_SECONDS, so a hung
    engine costs at most one 0.5 s timeout every 5 s.
    must_answer (before a save, see root_for_save): ask now whatever the retry wait, through the engine
    connection saves use (which starts the engine if needed), and raise EngineDown if it still can't be asked."""
    global _lookup_failed_at
    if start in _added_folders:
        return _added_folders[start]
    if not must_answer and _lookup_failed_at is not None and _clock() - _lookup_failed_at < LOOKUP_RETRY_SECONDS:
        return None
    found = None
    try:
        if must_answer:
            def get(key):  # as run() does: the save's connection, starting the engine once if it isn't running
                try:
                    return db().get(key)
                except (redis.ConnectionError, redis.TimeoutError):
                    try:
                        engine.ensure_running()
                    except engine.EngineError as e:
                        raise EngineDown(f"its engine isn't running and couldn't be started. {e}")
                    return db().get(key)
        else:
            get = engine.client(timeout=0.5, retries=0).get  # a slow or stopped engine must not slow down the AI
        for folder in (start, *start.parents):
            if not folder.name:
                break  # the filesystem root has no name to look up
            value = get(REPO_KEY + folder.name)
            if value and Path(value).resolve() == folder.resolve() and not get(AUTO_KEY + folder.name):
                found = folder
                break
    except Exception as e:
        _lookup_failed_at = _clock()
        if must_answer:
            raise e if isinstance(e, EngineDown) else EngineDown(
                f"its engine couldn't be asked which project this folder belongs to ({e}).")
        return None
    _lookup_failed_at = None
    _added_folders[start] = found
    return found


def repo_root() -> Path:
    """File paths in memories are relative to this: the git repo's top folder; else the folder MNEMOLITH_REPO
    names; else the nearest folder at or above the current one that was added to Mnemolith (so a project opened
    in a subfolder is the same project, with the same links); else the current folder."""
    top = git_toplevel()
    if top is not None:
        return top
    override = config.repo_override()
    if override and Path(override).expanduser().is_dir():
        return workdir()
    here = Path.cwd()
    return _added_folder(here) or here


def root_for_save() -> Optional[str]:
    """Call before anything that saves a memory's project or links. In a plain folder, makes sure the added-folder
    lookup has really been answered (asking again now even if it failed moments ago), so a save never lands in
    the current folder's project just because the engine couldn't be asked earlier. Returns None when the save
    can go ahead (repo_root and project_name then use the answer), else the usual "engine down" message."""
    if git_toplevel() is not None:
        return None
    override = config.repo_override()
    if override and Path(override).expanduser().is_dir():
        return None
    try:
        _added_folder(Path.cwd(), must_answer=True)
    except EngineDown as e:
        return store_down(e)
    return None


def relative(path: str, root: Optional[Path] = None) -> str:
    """Makes a path repo-relative, so memories still match if the repo is opened from a subfolder."""
    p = Path(path.strip())
    if p.is_absolute():
        try:
            return p.resolve().relative_to((root or repo_root()).resolve()).as_posix()
        except ValueError:
            return str(p)
    return p.as_posix()


def _within(where: Path, folder: Path) -> Optional[str]:
    """`where` (an absolute, normalized path) relative to `folder` as a posix path ("." for the folder itself), or
    None when it isn't in it. Both spellings of `folder` count: as given and resolved (/var is /private/var on a
    Mac)."""
    bases = [Path(os.path.normpath(folder))]
    try:
        bases.append(folder.resolve())
    except OSError:
        pass
    for base in bases:
        try:
            return where.relative_to(base).as_posix()
        except ValueError:
            continue
    return None


def outside_link(link: str, root: Path) -> bool:
    """Whether a saved personal link points outside the project's folder `root`, judged from the link alone, without
    looking at the disk: an absolute path that isn't in `root`, or a relative one whose ".." leaves it ("../x.py",
    "a/../../x.py#name"). Such a link is never read (content_hashes): links_root refuses to save one, so it was
    saved before that was checked."""
    p = Path(link.strip())
    if not p.anchor and ".." not in p.parts:  # anchor: also "/x" or "C:x" on Windows, which aren't is_absolute
        return False
    return _within(Path(os.path.normpath(Path(root) / p)), Path(root)) is None


def from_session(path: str, root: Path, also: Optional[Path] = None) -> Optional[str]:
    """A link as given in this session, made relative to the project's folder `root` (repo_root), as it's saved.
    A plain relative link ("a.py", "src/a.py", "a.py#name") is a path from `root`, as before, whatever subfolder the
    session is in. A link with ".." is resolved from the session's own folder (workdir: where the AI tool runs,
    maybe a subfolder of `root`), so "../README.md" from a src/ session is "README.md". An absolute path is made
    relative as `relative` does. None when it lands outside `root`, and outside `also` (the project's recorded
    folder, when this session is in another one): links_root refuses it."""
    p = Path(path.strip())
    if p.anchor:  # absolute; also "/x" or "C:x" on Windows, which aren't is_absolute
        target = p.resolve()
    elif ".." in p.parts:
        target = workdir() / p
    else:
        return p.as_posix()
    target = Path(os.path.normpath(target))
    for folder in (root, also):
        if folder is not None:
            rel = _within(target, Path(folder))
            if rel is not None:
                return rel
    return None


class OutOfTime(Exception):
    """Raised by blob_hash or team.fingerprint when their `stop` says a search's time is up."""


HASH_CHUNK = 1 << 20  # files are hashed 1 MB at a time, so a big document never sits in memory whole
HASH_ATTEMPTS = 3  # a file that changes while it's read is read again from the start, this many reads in all


class FileChanging(OSError):
    """Raised by blob_hash when a file kept changing while it was read, HASH_ATTEMPTS times in a row, or by
    blob_hash or team.fingerprint when a moved-file search's ReadLimit had no room for a read. Nothing is known
    about its contents: a search skips it (an OSError), and content_hashes reports CHANGING if asked."""


class ReadLimit:
    """The `stop` a moved-file search gives blob_hash or team.fingerprint for one file. Called between chunks, it
    says whether the search's time is up. Its `spend(size)` is asked with each read's size, from the fstat of the
    file as opened, before anything is read: a read it refuses raises FileChanging. (It rides on `stop` so the
    two-argument _blob_hash_now(path, stop) keeps its shape.)"""

    def __init__(self, stop, spend):
        self.stop, self.spend = stop, spend

    def __call__(self) -> bool:
        return self.stop()


# On Windows, git usually stores a text file with LF while the working copy has CRLF (core.autocrlf, Git for
# Windows' default, or .gitattributes), so the hash of the raw bytes isn't the blob git has, and Mender can't find
# the saved version. There blob_hash hashes what git would store (lineends). On Mac and Linux it stays the hash of
# the raw bytes, exactly as before, so no hash saved there ever changes.
AS_GIT_STORES = os.name == "nt"
BLOB = re.compile(r"[0-9a-f]{40}")


def blob_hash(path: Path, stop=None) -> str:
    """The same hash `git hash-object` gives for a file's contents, computed directly, so it works without git.
    On Mac and Linux, and in a plain folder, that's the hash of the raw bytes (raw_blob_hash); on Windows in a git
    repo, of the bytes git would store, with CRLF read as LF where git would convert them (lineends.rule).
    `stop`, if given, is asked between chunks; when it says so, OutOfTime is raised (a moved-file search's
    deadline). A file that changes while it's read is read again, at most HASH_ATTEMPTS reads in all, and then
    raises FileChanging. If `stop` is a ReadLimit, every read is checked against its byte budget first."""
    if not AS_GIT_STORES:
        return raw_blob_hash(path, stop)
    how = lineends.rule(path)
    if how in (lineends.RAW, lineends.UNKNOWN):  # UNKNOWN: git's settings couldn't be read; see _same_raw_bytes
        return raw_blob_hash(path, stop)
    return stat_cached("blob-" + how, path, lambda: _blob_hash_settled(path, stop, how))


def lf_blob_hash(path: Path, stop=None) -> str:
    """The blob git stores for this file if it converts its line endings (as for the `text` attribute): every CRLF
    read as LF. Windows only; see _same_raw_bytes."""
    return stat_cached("blob-" + lineends.TEXT, path, lambda: _blob_hash_settled(path, stop, lineends.TEXT))


def raw_blob_hash(path: Path, stop=None) -> str:
    """`git hash-object --no-filters`: the hash of the file's bytes as they are. What blob_hash always gives on Mac
    and Linux, and what it gave on Windows before it hashed what git stores (see _same_raw_bytes)."""
    return stat_cached("blob", path, lambda: _blob_hash_settled(path, stop))


def _blob_hash_settled(path: Path, stop=None, how: str = "") -> str:
    # Each read is a chunked, stop-checked _blob_hash_now. Never a whole-file read: a file being written could be
    # any size by then, and reading it whole would skip both the search's deadline and its byte budget.
    for _ in range(HASH_ATTEMPTS):
        digest = _git_blob_now(path, stop, how) if how else _blob_hash_now(path, stop)
        if digest:
            return digest
    raise FileChanging(f"{path} kept changing while it was hashed")


def _git_blob_now(path: Path, stop, how: str) -> str:
    """_blob_hash_now for a file git may convert (lineends.TEXT or AUTO): one read gathers git's text counts and
    the raw hash; if git would convert the file, a second read hashes it with every CRLF as LF. "" if the file
    changed during either read. A ReadLimit `stop` is charged the size for each read."""
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if isinstance(stop, ReadLimit) and not stop.spend(size):
            raise FileChanging(f"{path} changed size, and the search has no room to read it at its new size")
        h, stats, read = hashlib.sha1(b"blob %d\0" % size), lineends.Stats(), 0
        while read < size:
            chunk = f.read(min(HASH_CHUNK, size - read))
            if not chunk:
                break
            read += len(chunk)
            h.update(chunk)
            stats.add(chunk)
            if stop is not None and stop():
                raise OutOfTime()
        if read != size or f.read(1):
            return ""
        if not stats.converts(how):
            return h.hexdigest()
        if isinstance(stop, ReadLimit) and not stop.spend(size):
            raise FileChanging(f"{path} can't be read again: the search has no room left")
        f.seek(0)
        h, held, read, crlf = hashlib.sha1(b"blob %d\0" % (size - stats.crlf)), b"", 0, 0
        while read < size:
            chunk = f.read(min(HASH_CHUNK, size - read))
            if not chunk:
                break
            read += len(chunk)
            chunk = held + chunk
            held = b"\r" if chunk.endswith(b"\r") else b""  # a CR at the end may be the start of a CRLF
            chunk = chunk[:-1] if held else chunk
            crlf += chunk.count(b"\r\n")
            h.update(chunk.replace(b"\r\n", b"\n"))
            if stop is not None and stop():
                raise OutOfTime()
        h.update(held)
        if read != size or crlf != stats.crlf or f.read(1):
            return ""
    return h.hexdigest()


def _blob_hash_now(path: Path, stop=None) -> str:
    """One read of the file, at most the size fstat gave when it was opened: its blob hash, or "" if the size
    changed during the read (it came up short, or there was more after it). A ReadLimit `stop` is asked for that
    size before anything is read; FileChanging is raised if it says no."""
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if isinstance(stop, ReadLimit) and not stop.spend(size):
            raise FileChanging(f"{path} changed size, and the search has no room to read it at its new size")
        h = hashlib.sha1(b"blob %d\0" % size)
        read = 0
        while read < size:
            chunk = f.read(min(HASH_CHUNK, size - read))
            if not chunk:
                break
            read += len(chunk)
            h.update(chunk)
            if stop is not None and stop():
                raise OutOfTime()
        if read != size or f.read(1):
            return ""
    return h.hexdigest()


# Big files (documents) are hashed on every recall, which adds up (a 50 MB file takes ~20 ms as a blob hash and
# ~100 ms as a team fingerprint), so their hashes are kept for the session, keyed on what stat says about them.
# Like git's index, a file changed in the last few seconds isn't trusted to stat alone: it's hashed again.
# The key needs a time that changes with every write, even one that keeps the size and puts the mtime back: ctime
# on Linux and macOS. On Windows os.stat's st_ctime is the creation time (Python 3.12 deprecated it there, but it
# still is), so there the key uses NTFS's ChangeTime, read from the file (ntfs_change_time). Where that can't be
# read (FAT, some network shares, an error), the file isn't cached and every hash is fresh.
CACHE_MIN_SIZE = 1_000_000
CACHE_SETTLE_SECONDS = 3.0
MAX_HASHES_CACHED = 1024
_hashes = {}
_hashes_lock = threading.Lock()
NO_CTIME = os.name == "nt"  # st_ctime isn't a change time here: ntfs_change_time is used instead


def stat_cached(kind: str, path: Path, compute, min_size: int = CACHE_MIN_SIZE) -> str:
    """compute(), reused while the file's (size, mtime, change time, inode) stay the same. Files under `min_size`
    or just changed are always hashed afresh, and so is a file on Windows whose change time can't be read. Any
    write changes the change time, so a result never differs from compute()'s."""
    must_be_here(path)  # a cloud file not on this computer: never opened, not even for its change time
    try:
        st = path.stat()
    except OSError:
        return compute()  # raises the same error compute would
    if st.st_size < min_size:
        return compute()
    if NO_CTIME:
        changed_ns = ntfs_change_time(path)
        if changed_ns is None:
            return compute()
        changed = changed_ns / 1e9
    else:
        changed, changed_ns = st.st_ctime, st.st_ctime_ns
    if time.time() - max(st.st_mtime, changed) < CACHE_SETTLE_SECONDS:
        return compute()
    key = (kind, str(path.resolve()))
    stamp = (st.st_size, st.st_mtime_ns, changed_ns, st.st_ino)
    with _hashes_lock:
        hit = _hashes.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    value = compute()
    with _hashes_lock:
        _hashes.pop(key, None)
        while len(_hashes) >= MAX_HASHES_CACHED:
            _hashes.pop(next(iter(_hashes)))  # the oldest
        _hashes[key] = (stamp, value)
    return value


_FILETIME_EPOCH = 116444736000000000  # 1970-01-01 in FILETIME's 100 ns units since 1601
_win32 = None


def ntfs_change_time(path: Path) -> Optional[int]:
    """Windows only: the file's ChangeTime (FILE_BASIC_INFO, from GetFileInformationByHandleEx), in ns since 1970,
    or None if it can't be read or the file system keeps none (0). The file is opened for its attributes only,
    sharing read, write and delete, so a program writing it isn't blocked."""
    global _win32
    try:
        import ctypes
        from ctypes import wintypes
        if _win32 is None:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class BasicInfo(ctypes.Structure):
                _fields_ = [("CreationTime", ctypes.c_int64), ("LastAccessTime", ctypes.c_int64),
                            ("LastWriteTime", ctypes.c_int64), ("ChangeTime", ctypes.c_int64),
                            ("FileAttributes", wintypes.DWORD)]
            k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            k32.CreateFileW.restype = wintypes.HANDLE
            k32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                         wintypes.DWORD]
            k32.GetFileInformationByHandleEx.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            _win32 = (k32, BasicInfo)
        k32, BasicInfo = _win32
        # FILE_READ_ATTRIBUTES; FILE_SHARE_READ | WRITE | DELETE; OPEN_EXISTING; FILE_FLAG_BACKUP_SEMANTICS
        handle = k32.CreateFileW(str(path), 0x80, 0x7, None, 3, 0x02000000, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            return None
        try:
            info = BasicInfo()
            got = k32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info))  # FileBasicInfo
            if not got:
                return None
        finally:
            k32.CloseHandle(handle)
    except (OSError, AttributeError, ValueError, TypeError):
        return None
    return (info.ChangeTime - _FILETIME_EPOCH) * 100 if info.ChangeTime > 0 else None


# Cloud files on Windows (OneDrive and other sync engines): a file whose data isn't on this computer is never
# opened for data, since reading it downloads it. Its saved hash is kept and it counts as unchanged (NOT_DOWNLOADED).
# Microsoft, File Attribute Constants, https://learn.microsoft.com/en-us/windows/win32/fileio/file-attribute-constants:
# - FILE_ATTRIBUTE_OFFLINE 0x1000: "The data of a file is not available immediately."
# - FILE_ATTRIBUTE_RECALL_ON_OPEN 0x40000: "This attribute only appears in directory enumeration classes ... the
#   item is virtual. Opening the item will be more expensive than normal, e.g. it will cause at least some of it
#   to be fetched from a remote store."
# - FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS 0x400000: "the file or directory is not fully present locally ... Reading
#   the file ... will cause at least some of the file/directory content to be fetched from a remote store."
# They're read from the folder's listing (FindFirstFileW), which is where RECALL_ON_OPEN appears and which never
# opens the file. If Windows doesn't answer for a file that's there, whether it's downloaded is unknown, and it
# isn't read either (UNSURE: fails closed). Mac and Linux: CLOUD_FILES is off, nothing here runs.
CLOUD_FILES = os.name == "nt"
NOT_HERE = 0x1000 | 0x40000 | 0x400000
NOT_DOWNLOADED = "not downloaded"  # content_hashes and team._now: a cloud file not on this computer, never read
ONLINE, UNSURE = "online", "unsure"  # cloud_state: kept online only; or couldn't tell (the lookup failed)
_find = None


class NotDownloaded(OSError):
    """Raised instead of opening a cloud file that isn't on this computer (must_be_here). An OSError, so a search
    for a moved file skips it like any file it can't read."""


def file_attributes(path: Path) -> Optional[int]:
    """Windows: the file's attributes as its folder lists them (FindFirstFileW on the path: the folder is read, the
    file isn't opened). None if they can't be read."""
    global _find
    try:
        import ctypes
        from ctypes import wintypes
        if _find is None:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class FindData(ctypes.Structure):  # WIN32_FIND_DATAW
                _fields_ = [("dwFileAttributes", wintypes.DWORD), ("ftCreationTime", wintypes.FILETIME),
                            ("ftLastAccessTime", wintypes.FILETIME), ("ftLastWriteTime", wintypes.FILETIME),
                            ("nFileSizeHigh", wintypes.DWORD), ("nFileSizeLow", wintypes.DWORD),
                            ("dwReserved0", wintypes.DWORD), ("dwReserved1", wintypes.DWORD),
                            ("cFileName", wintypes.WCHAR * 260), ("cAlternateFileName", wintypes.WCHAR * 14)]
            k32.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
            k32.FindFirstFileW.restype = wintypes.HANDLE
            k32.FindClose.argtypes = [wintypes.HANDLE]
            k32.FindClose.restype = wintypes.BOOL
            _find = (k32, FindData)
        k32, FindData = _find
        data = FindData()
        handle = k32.FindFirstFileW(str(path), ctypes.byref(data))
        if handle is None or handle == ctypes.c_void_p(-1).value:
            return None
        k32.FindClose(handle)
        return int(data.dwFileAttributes)
    except (OSError, AttributeError, ValueError, TypeError):
        return None


def cloud_state(path: Path) -> str:
    """"" for a file that may be read; ONLINE for a cloud file whose data isn't on this computer (see NOT_HERE);
    UNSURE when Windows didn't give its attributes though it's there, so it's treated as not downloaded. A path
    that isn't there is "", and the caller finds it missing as usual. Always "" on Mac and Linux."""
    if not CLOUD_FILES:
        return ""
    found = file_attributes(Path(path))
    if found is None:
        return UNSURE if os.path.lexists(path) else ""
    return ONLINE if found & NOT_HERE else ""


def not_downloaded(path: Path) -> bool:
    """Whether `path` mustn't be read: a cloud file whose data isn't on this computer, or one Windows couldn't say
    (cloud_state). Windows only."""
    return bool(cloud_state(path)) if CLOUD_FILES else False


def must_be_here(path: Path) -> None:
    """Called before a project file is opened for data: raises NotDownloaded for a cloud file that isn't on this
    computer (or may not be: cloud_state). Nothing on Mac and Linux."""
    if CLOUD_FILES and not_downloaded(path):
        raise NotDownloaded(f"{path} isn't downloaded on this computer")


def not_here_sentence(items) -> str:
    """Why links to files that can't be read now aren't saved: items are (name shown, cloud_state). Ends with
    "Nothing changed."."""
    online = [name for name, state in items if state != UNSURE]
    unsure = [name for name, state in items if state == UNSURE]
    said = []
    if online:
        one = len(online) == 1
        said.append(f"{' and '.join(online)} {'isn' if one else 'aren'}'t downloaded on this computer (kept online "
                    f"only, in OneDrive or another cloud folder), and Mnemolith doesn't download files to read them. "
                    f"Open {'it' if one else 'them'} once, or choose \"Always keep on this device\", then try again.")
    if unsure:
        said.append(f"Windows couldn't say whether {' and '.join(unsure)} {'is' if len(unsure) == 1 else 'are'} "
                    f"downloaded on this computer, and Mnemolith never reads a file that may be kept online only. "
                    f"Try again in a moment.")
    return " ".join(said + ["Nothing changed."])


CHANGING = "changing"  # content_hashes(changing=True): a file that kept changing while it was hashed (FileChanging)
# content_hashes and team._now: a linked file that may well be there but couldn't be read (a permission error, such
# as EACCES or macOS privacy protection's EPERM, a folder on its path that can't be listed, any other read error).
# Never "missing": its saved hash is kept, it's never called deleted, and no link is saved with it.
UNREADABLE = "couldn't read"


def certainly_gone(target: Path, root: Path) -> bool:
    """Whether `target` is certainly not there: the system says there's no such file (FileNotFoundError, or
    NotADirectoryError: a folder on its path is a file), and the nearest folder above it that exists, inside `root`,
    can be listed. A permission error (EACCES, or EPERM from macOS's privacy protection), a folder that can't be
    listed, `root` itself not being there, or any other error: not certain, so False."""
    try:
        target.stat()
        return False
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return False
    folder = target.parent
    while True:
        try:
            with os.scandir(folder) as entries:
                next(entries, None)
            return True
        except (FileNotFoundError, NotADirectoryError):
            if folder == root or folder == folder.parent or root not in folder.parents:
                return False  # the project's own folder isn't there: nothing in it can be called gone
            folder = folder.parent
        except OSError:
            return False


def absent(target: Path, root: Path) -> str:
    """For a linked path that couldn't be hashed as a file: "missing" when it's certainly gone (certainly_gone), or
    there but not a file (a folder: a file link finds nothing). Anything else is UNREADABLE: a permission error says
    nothing about whether the file is there."""
    if certainly_gone(target, root):
        return "missing"
    try:
        target.stat()
        return "missing"  # there, but a folder (or another thing that isn't a file)
    except OSError:
        return UNREADABLE


class FileBusy(ValueError):
    """Raised by link_files when a linked file kept changing while it was hashed: nothing may be saved with a hash
    that isn't the file's. The message says so and asks to try again."""


class NotDownloadedFile(FileBusy):
    """Raised by link_files for a cloud file that isn't on this computer: it can't be hashed without downloading
    it, so nothing is saved. A FileBusy, so every caller that shows FileBusy's message shows this one."""


class NotInProjectFolder(FileBusy):
    """Raised by links_root when a save's links can't be hashed in the project's own folder (project_root): that
    folder is gone or can't be opened, or a linked file isn't there. A FileBusy, so every caller that shows
    FileBusy's message shows this one, and nothing is saved."""


class OutsideProjectFolder(NotInProjectFolder):
    """Raised by links_root and link_files when a link points outside the project's folder (an absolute path, or
    one whose ".." leaves it): only files inside it are linked, so nothing is saved."""


def outside_sentence(links: List[str], project: Optional[str], folder: Path, session: bool = True) -> str:
    """Why links that point outside the project's folder aren't saved. Names each link as it was given; ends with
    "Nothing changed.". `session`: the links were resolved from this session's folder (links_root)."""
    one = len(links) == 1
    dots = session and any(".." in Path(p.strip()).parts for p in links)
    whose = f"{project}'s" if project else "the project's"
    return (f"Not saved: {' and '.join(p.strip() for p in links)} {'is' if one else 'are'} outside {whose} folder "
            f"({shown_folder(folder)}), and Mnemolith only links files inside it"
            + (f" (a link with \"..\" is read from this session's folder, {shown_folder(workdir())})" if dots else "")
            + ". Link files inside the folder, as paths from its top folder. Nothing changed.")


class UnreadableFile(FileBusy):
    """Raised by link_files for a file that may be there but couldn't be read (UNREADABLE): nothing may be saved
    with a hash that isn't the file's. A FileBusy, so every caller that shows FileBusy's message shows this one."""


def unreadable_sentence(names) -> str:
    """Why links to files that couldn't be read aren't saved. Ends with "Nothing changed."."""
    one = len(names) == 1
    return (f"Not saved: {' and '.join(names)} couldn't be read just now (no permission to open "
            f"{'it' if one else 'them'} or {'its' if one else 'their'} folder, or another read error), so "
            f"Mnemolith can't tell what {'it says' if one else 'they say'}. On a Mac, the app may need permission "
            f"to open the folder: System Settings → Privacy & Security → Files and Folders. Nothing changed.")


def file_hash(path: Path, stop=None, like: Optional[str] = None) -> str:
    """A whole file's hash for a personal link: its git blob hash, or for a .docx or .xlsx the hash of what it says
    (dochash, "c1-" + 40 hex), so saving it again unchanged keeps the hash. `like` is the saved hash this one will be
    compared with: if that's a byte hash (no marker: saved before content hashes, or for a document that couldn't
    be read), this is the blob hash too. A document that can't be read as one gets its blob hash. `stop` as for
    blob_hash."""
    from . import dochash
    if dochash.wanted(path, like):
        found = dochash.digest(path, stop)
        if found:
            return dochash.MARK + found
    return blob_hash(path, stop)


def content_hashes(paths: List[str], root: Optional[Path] = None, changing: bool = False,
                   like: Optional[dict] = None, why: Optional[dict] = None) -> dict:
    """link -> hash of what it points at now, "missing" or UNREADABLE. A whole file gets file_hash (its git blob
    hash, or a document's content hash); a part of a file ("a.py#product", see team.split_link) gets the same hash
    of that part that team memories use (12 hex, or for a Word section, Excel sheet or PDF page "c1-" + 12 hex).
    `like` (link -> saved hash) makes each hash the kind its saved one is (file_hash, team.as_before), for callers
    that compare with it.
    "missing" only when the file is certainly gone (absent), or for a part the file doesn't have. A file that
    can't be read (a permission error, a folder that can't be listed) is UNREADABLE. A file that kept changing
    while it was read (FileChanging) is UNREADABLE too, unless the caller asks for `changing`: then it's CHANGING.
    Only callers that handle it ask (check_staleness, link_files, confirm, Mender's rules). A cloud file that isn't
    on this computer is NOT_DOWNLOADED, and is never read (Windows only, see CLOUD_FILES).
    `why`, when given, gets link -> PERMISSION or OTHER_ERROR (read_problem) for each UNREADABLE link.
    A link that points outside `root` (outside_link: saved before those were refused) is never looked at: it's
    UNREADABLE, with OTHER_ERROR."""
    from . import team  # team imports this module
    root = root or repo_root()
    result = {}
    outside = {p for p in paths if outside_link(p, root)}
    for p in outside:
        result[p] = UNREADABLE
        if why is not None:
            why[p] = OTHER_ERROR
    paths = [p for p in paths if p not in outside]
    pages = _pdf_pages(paths, root, like or {})  # one read of each PDF for all its page links
    for p in paths:
        path, name = team.split_link(root, p)
        try:
            if not (root / path).is_file():
                result[p] = absent(root / path, root)
            elif not_downloaded(root / path):
                result[p] = NOT_DOWNLOADED
            elif p in pages:
                if isinstance(pages[p], Exception):
                    raise pages[p]
                result[p] = pages[p]
            else:
                saved = (like or {}).get(p)
                target = root / path  # a document's part raises FileChanging as its whole file does
                result[p] = team._part_print(target, path, name, saved) if name else file_hash(target, like=saved)
        except NotDownloaded:
            result[p] = NOT_DOWNLOADED  # it went online only while it was looked at
        except OSError as e:
            if changing and isinstance(e, FileChanging):
                result[p] = CHANGING
            elif isinstance(e, (FileNotFoundError, NotADirectoryError)):  # gone while it was looked at
                result[p] = absent(root / path, root)
            else:
                result[p] = UNREADABLE  # a permission error, or any other: whether it's there is unknown
                if why is not None:
                    why[p] = PERMISSION if isinstance(e, PermissionError) else OTHER_ERROR
        if why is not None and result[p] == UNREADABLE and p not in why:
            why[p] = read_problem(root / path)
    return result


PERMISSION, OTHER_ERROR = "permission", "other"  # why a linked file couldn't be read (read_problem)


def read_problem(target: Path) -> str:
    """Why a linked file or folder that couldn't be read (UNREADABLE) couldn't be, asked again: PERMISSION for a
    permission error (EACCES, or EPERM from macOS's privacy protection) on it or a folder on its way, OTHER_ERROR for
    any other error, or when it could be read this time (then what went wrong isn't known)."""
    try:
        target.stat()
        if target.is_dir():
            with os.scandir(target) as entries:
                next(entries, None)
        else:
            with open(target, "rb") as f:
                f.read(1)
    except PermissionError:
        return PERMISSION
    except OSError:
        return OTHER_ERROR
    return OTHER_ERROR


def _pdf_pages(paths: List[str], root: Path, like: dict) -> dict:
    """link -> its part hash (or the OSError reading it raised) for the page links of each PDF linked by more than
    one page, each PDF read once for all of them (pdfpart.page_states). Links saved the old way (team.as_before)
    are left to content_hashes."""
    from . import dochash, pdfpart, team
    by_file = {}
    for p in paths:
        path, name = team.split_link(root, p)
        if name and Path(path).suffix.lower() == ".pdf" and not team.as_before(path, like.get(p)):
            by_file.setdefault(path, []).append((p, name))
    out = {}
    for path, links in by_file.items():
        try:
            if len(links) < 2 or not (root / path).is_file() or not_downloaded(root / path):
                continue  # content_hashes looks at each link on its own
        except OSError:
            continue  # (before Python 3.14 is_file raises a permission error)
        try:
            states = pdfpart.page_states(root / path, [name for _, name in links])
            out.update({p: states[name] if dochash.marked(states[name]) else "missing" for p, name in links})
        except OSError as e:
            out.update({p: e for p, _ in links})
    return out


def link_problem(paths: List[str], root: Optional[Path] = None, proven: bool = False) -> str:
    """Why these links can't be saved, or "" if they can. A part's name can't hold "#" (a link is split at its
    last "#", see hash_in_part), "," or "@" (the list of links is split on them). Only a text file, or a Word
    section, Excel sheet or PDF page that's there, can be linked by part (see part_of_document). Personal links (remember, Mender) and team links (team.add) both check here.
    `proven`: the links were saved before (team.promote), so a "#" counts only where a real file proves it."""
    from . import team
    root = root or repo_root()
    for p in paths:
        problem = hash_in_part(p, root, proven)
        if problem:
            return problem
        path, name = team.split_link(root, relative(p, root)) if p.strip() else ("", "")
        if name and ("," in name or "@" in name):
            return (f"\"{p.strip()}\" names a part of {path} with a \",\" or \"@\" in it, which a link can't hold. "
                    f"Link the whole file ({path}) or a part whose name has neither.")
        problem = part_of_document(p, root)
        if problem:
            return problem
    return ""


def hash_in_part(link: str, root: Path, proven: bool = False) -> str:
    """Why `link` can't be saved if the name of the part it links to holds a "#", else "". team.split_link splits
    at the last "#", so "README.md#Using C# today" would link part "today" of a file "README.md#Using C" that
    doesn't exist. The file is the longest real file before a "#"; a real file whose name holds "#" (linked whole,
    or by part as in "a#b.md#Intro") is fine. With no real file before any "#", a new link is refused when the
    last part of its path holds two or more "#" ("nope.md#C#", "nope.md#C# x"); "d#x/gone.md#Intro" and "nope.md#"
    are fine. `proven`, for links saved before (team.promote, the dashboard's retire): only a real file proves it,
    so a stored link with nothing on disk ("a#b.md#Intro" after a#b.md was deleted) is kept, as before."""
    shown, link = link.strip(), relative(link, root) if link.strip() else ""
    if "#" not in link or (root / link).exists():
        return ""
    cuts = [i for i, c in enumerate(link) if c == "#"]
    file = next((link[:i] for i in reversed(cuts) if (root / link[:i]).is_file()), "")
    if file:
        bad = "#" in link[len(file) + 1:]
    else:  # a "#" with a "/" after it is in a folder's name, not the part's
        bad = not proven and link.rsplit("/", 1)[-1].count("#") >= 2
    if not bad:
        return ""
    whole = f"the whole file ({file})" if file else "the whole file"
    return (f"\"{shown}\" names a part with a \"#\" in it, which a link can't hold. Link {whole} or a part whose "
            f"name has no \"#\".")


def left_out(links: List[str]) -> str:
    """What to tell the user about stored links hash_in_part(proven=True) refuses, left out of a memory saved from
    one saved before "#" was refused (team.promote, the dashboard's retire with a replacement)."""
    return (f"Left out {' and '.join(f'the link {p}' for p in links)}: a part's name can't hold \"#\" (a link is "
            f"split at its last \"#\"), so {'it' if len(links) == 1 else 'they'} never pointed at anything.")


def part_of_document(link: str, root: Path) -> str:
    """Why `link` can't be saved if it names a part (path#symbol) of a file that isn't text (team.is_binary: a
    document, picture or archive, or anything with a NUL byte), else "". A Word (.docx) section, an Excel (.xlsx)
    sheet and a PDF page can be linked when the file has that part and it has text (see document_part_problem);
    a part of any other such file can't, since parts are found in text. A real file whose name holds "#" is still
    linked whole."""
    from . import dochash, team
    if not link.strip():
        return ""
    path, name = team.split_link(root, relative(link, root))
    if not name:
        return ""
    state = cloud_state(root / path)
    if state:  # not sniffed or read (Windows): the same refusal link_files gives
        return "Not saved: " + not_here_sentence([(path, state)])
    try:
        if not team.is_binary(root / path):
            return ""
    except NotDownloaded:  # it went online only just now
        return "Not saved: " + not_here_sentence([(path, ONLINE)])
    if dochash.has_parts(path):
        return document_part_problem(root / path, path, name)
    return (f"\"{link.strip()}\" names a part of {path}, which isn't a text file: link the whole file ({path}). "
            f"Only text files, Word (.docx) sections, Excel (.xlsx) sheets and PDF pages can be linked by part.")


def document_part_problem(target: Path, path: str, name: str) -> str:
    """Why part `name` of a .docx, .xlsx or .pdf can't be linked, or "" if it can (dochash.part_state)."""
    from . import dochash, pdfpart
    suffix = Path(path).suffix.lower()
    whole = f"link the whole file ({path})"
    if not target.is_file():
        return f"There's no file {path}, so it has no part \"{name}\"."
    try:
        state = dochash.part_state(target, name)
    except pdfpart.Busy:
        return (f"{path} couldn't be read just now (it took too long, or the computer is busy); try again in a "
                f"moment.")
    except FileChanging:
        return f"{path} is being written right now; try again in a moment."
    except OSError:
        state = dochash.UNREADABLE
    if dochash.marked(state):
        return ""
    if state == dochash.UNREADABLE:
        what = {".docx": "a Word document", ".xlsx": "an Excel workbook", ".pdf": "a PDF"}[suffix]
        return (f"{path} can't be read as {what} (it may be damaged, protected or too big), so its parts can't be "
                f"found: {whole}.")
    if suffix == ".docx":
        return (f"{path} has no heading \"{name}\". Link a heading as it's written in the document (case doesn't "
                f"matter), or {whole}.")
    if suffix == ".xlsx":
        return f"{path} has no sheet \"{name}\". Link a sheet by its name (case doesn't matter), or {whole}."
    n = pdfpart.page_number(name)
    if n is None:
        return f"\"{name}\" isn't a page: link a page of {path} as {path}#page-3 (pages count from 1), or {whole}."
    if state == dochash.PAST_END:
        count = pdfpart.page_count(target, name)
        return f"{path} has {count} page{'' if count == 1 else 's'}, so it has no page {n}: {whole} or a page in it."
    if state == dochash.PAGE_ERROR:
        return f"page {n} of {path} can't be read (its text couldn't be extracted): {whole}."
    return f"page {n} of {path} has no text (a scanned page?): {whole}."


def links_root(paths: List[str], project: Optional[str] = None) -> tuple:
    """For a save in this session with links: (the folder they're hashed in, the links relative to it). That's the
    folder check_staleness will check them in (project_root): the project's recorded folder when it has one, else
    this session's (repo_root). Paths are made relative to the session's folder first (from_session), so the same
    link points at the same file in the recorded folder. Raises OutsideProjectFolder when a link lands outside the
    project's folder (an absolute path, or one whose ".." leaves it). Raises NotInProjectFolder when the recorded
    folder is gone or can't be opened (whatever this folder is called: only `mnemolith add` or Add project move a
    project), or when the session isn't in it and a linked file isn't there: a link is never hashed in a folder it
    won't be checked in.
    `project`: the project whose folder it is (propose_fix passes the memory's own), else this session's. Another
    project with no recorded folder raises NotInProjectFolder: this session's folder is never used for it."""
    from . import team
    session = repo_root()
    own = project_name()
    project = project or own
    recorded = recorded_folder(project)
    if not recorded and project != own:
        raise NotInProjectFolder(hints.project_folder_unknown(project))
    given = [p for p in paths if p.strip()]
    rel = [from_session(p, session, Path(recorded) if recorded else None) for p in given]
    outside = [p for p, r in zip(given, rel) if r is None]
    if outside:  # never hashed, never saved: a link outside the project's folder isn't the project's
        raise OutsideProjectFolder(outside_sentence(outside, project, Path(recorded) if recorded else session))
    if not recorded:
        return session, rel
    folder, problem = project_root(project)
    if problem:
        raise NotInProjectFolder(hints.project_folder_not_saved(project, str(folder), shown_folder(folder),
                                                                problem == "gone"))
    try:
        if folder.resolve() == session.resolve():
            return folder, rel
    except OSError:
        pass
    gone = [p for p in rel if certainly_gone(folder / team.split_link(folder, p)[0], folder)]
    if gone:
        one = len(gone) == 1
        where = (f"another folder with the same name ({shown_folder(session)})" if session.name == project else
                 f"another folder ({shown_folder(session)})")
        raise NotInProjectFolder(
            f"Not saved: {' and '.join(gone)} {'is' if one else 'are'}n't in {project}'s folder "
            f"({shown_folder(folder)}), where Mnemolith checks this project's files. This session is in {where}, "
            f"and a file there would be called deleted at the next check. Link files that are in {project}'s "
            f"folder, or save this from there. Nothing changed.")
    return folder, rel


def link_files(paths: List[str], root: Optional[Path] = None) -> str:
    """["a.py", "b.yml#timeout"] -> "a.py@<hash>,b.yml#timeout@<hash>": the files (or parts of files) plus a
    snapshot of their contents. Without `root`, in the folder they'll be checked in (links_root). A link outside
    the folder (outside_link) raises OutsideProjectFolder, and is never read."""
    if root is None:
        root, rel = links_root(paths)
    else:
        rel = [relative(p, root) for p in paths if p.strip()]
        outside = [p for p in rel if outside_link(p, root)]
        if outside:
            raise OutsideProjectFolder(outside_sentence(outside, None, root, session=False))
    hashes = content_hashes(rel, root, changing=True)
    busy = [p for p in rel if hashes[p] == CHANGING]
    if busy:  # never save "missing" (or a guess) for a file that's there: the memory would be flagged for nothing
        raise FileBusy(f"Not saved: {' and '.join(busy)} {'is' if len(busy) == 1 else 'are'} being written right "
                       f"now; try again in a moment. Nothing changed.")
    online = [p for p in rel if hashes[p] == NOT_DOWNLOADED]
    if online:
        from . import team
        raise NotDownloadedFile("Not saved: " + not_here_sentence(
            [(p, cloud_state(root / team.split_link(root, p)[0])) for p in online]))
    unread = [p for p in rel if hashes[p] == UNREADABLE]
    if unread:  # never saved as "missing" (it may be there) or with a guess
        raise UnreadableFile(unreadable_sentence(unread))
    if AS_GIT_STORES:
        hashes = {p: _as_git_has_it(root, p, h) for p, h in hashes.items()}
    return ",".join(f"{p}@{hashes[p]}" for p in rel)


def _as_git_has_it(root: Path, link: str, now: str) -> str:
    """Windows only, when a link is saved: a whole file's hash as git really has it. Git keeps CRLF in a file whose
    indexed version already has CRLF (convert.c, has_crlf_in_index), which blob_hash can't see without git: so
    when the file would be converted but git has its raw blob, the raw hash is saved. One `git cat-file` per such
    file, only when saving."""
    if not BLOB.fullmatch(now or "") or not (root / link).is_file():  # a part's hash, a document's, or "missing"
        return now
    try:
        raw = raw_blob_hash(root / link)
    except OSError:
        return now
    return raw if raw != now and git_has_blob(root / link, raw) else now


def _split(entry: str) -> tuple:
    """"a.py#product@<hash>" -> ("a.py#product", "<hash>"); an entry without a hash -> (entry, "")."""
    link, _, saved = entry.rpartition("@") if "@" in entry else (entry, "", "")
    return link, saved


def moved_to(link: str, saved: str, root: Path) -> Optional[str]:
    """Where a linked file went, if it was renamed or moved (team.moved_to, which personal links share). "Same
    contents" compares the kind of hash that was saved: a git blob, or a document's content hash (file_hash), so a
    document that was moved and saved again unchanged is still found."""
    from . import team

    def same(p, stop=None):
        now = file_hash(p, stop, like=saved)
        return saved if now != saved and _same_raw_bytes(p, saved, now, stop) in (True, KEEP) else now
    return team.moved_to(root, link, saved, same=same)


def what_happened(link: str, saved: str, now: str, root: Path) -> str:
    """"a.py changed", "`product` in a.py changed", "a.py moved to b.py", "`product` is no longer in a.py",
    "a.py was deleted"."""
    from . import team
    if now != "missing":
        return f"{team.describe(link, root)} changed"
    path, name = team.split_link(root, link)
    new = moved_to(link, saved, root)
    if new:
        return f"{path} moved to {team.split_link(root, new)[0]}"
    if name and (root / path).is_file():
        return f"{team.part_words(path, name)} is no longer in {path}"
    return f"{path} was deleted"


def shown_link(link: str, root: Optional[Path] = None) -> str:
    """How a link reads to a person: "a.py", or "`product` in a.py" for a part of a file."""
    if "#" not in link:
        return link
    from . import team
    return team.describe(link, root or repo_root())


not_checked = {}  # memory id -> its links to files that aren't downloaded, from the last check_staleness
couldnt_tell = set()  # (memory id, link) among those whose state Windows couldn't give (cloud_state UNSURE)


def not_downloaded_note(links_by_memory: dict, unsure=frozenset(), root: Optional[Path] = None) -> List[str]:
    """How a check explains the files it didn't read: one line per memory and reason. In plain mode a link to a
    part reads as plain words (team.plain_link)."""
    out = []
    if links_by_memory and hints.plain():
        from . import team
        root = root or repo_root()
        named = {link: team.plain_link(link, root) for links in links_by_memory.values() for link in links}
    else:
        named = {}
    for mid, links in links_by_memory.items():
        online = [named.get(link, link) for link in links if (mid, link) not in unsure]
        maybe = [named.get(link, link) for link in links if (mid, link) in unsure]
        if online:
            out.append(f"[{mid}] wasn't checked against {', '.join(online)}: not downloaded on this computer (kept "
                       f"online only), so it counts as unchanged until it's downloaded.")
        if maybe:
            out.append(f"[{mid}] wasn't checked against {', '.join(maybe)}: Windows couldn't say whether it's "
                       f"downloaded, so it wasn't read and counts as unchanged until it can be checked.")
    return out


checked_root = [None]  # the folder the last check_staleness looked in
couldnt_read = {}  # memory id -> its links to files that couldn't be read (UNREADABLE), from the last check_staleness
couldnt_read_why = {}  # link -> PERMISSION or OTHER_ERROR, for each link in couldnt_read (read_problem)
folder_unchecked = {}  # the last check_staleness, when the project's recorded folder is gone or can't be opened:
                       # {"project", "folder", "gone": True if it isn't there, "memories": the ids not checked}


def recorded_folder(project: str) -> str:
    """The folder recorded for `project` (REPO_KEY: `mnemolith add`, the dashboard, or a session that saved linked
    memories there), or "" when there's none (no key, or an empty one). Raises EngineDown when the engine couldn't be
    asked: a failed lookup never reads as "no folder", which would check the caller's own folder instead."""
    try:
        return db().get(REPO_KEY + project) or ""
    except Exception as e:
        raise EngineDown(f"its engine couldn't be asked where {project}'s folder is ({e}).")


def folder_state(folder) -> str:
    """"" when `folder` can be listed, "gone" when it isn't there (FileNotFoundError, or NotADirectoryError: it or
    a folder above it is a file), "unreadable" for any other error (a permission error: it may well be there)."""
    try:
        with os.scandir(folder) as entries:  # what macOS's folder permission refuses (see _folder_problem)
            next(entries, None)
        return ""
    except (FileNotFoundError, NotADirectoryError):
        return "gone"
    except OSError:
        return "unreadable"


def folder_gone(folder) -> bool:
    """Whether a recorded folder is certainly gone (folder_state), even when a folder above it is gone too: then
    a save from the folder's new place may record it again. A folder that can't be opened isn't gone."""
    return folder_state(folder) == "gone"


def project_root(project: str, root: Optional[Path] = None) -> tuple:
    """(the folder a project's linked files are checked in, problem). The project's recorded folder whenever it has
    one, whatever folder the caller is in: a session in another folder with the same name, or with
    MNEMOLITH_PROJECT set, must never compare the links with files that were never there. problem is "" when the
    folder can be listed, "gone" when it isn't there, "unreadable" when it can't be opened: then nothing may be
    checked. With no folder recorded: `root`, or repo_root(), as before."""
    recorded = recorded_folder(project)
    if not recorded:
        return root or repo_root(), ""
    folder = Path(recorded)
    return folder, folder_state(folder)


def _last_check() -> dict:
    """The last check_staleness's snapshot (see check_staleness's `report`), from the module's copies: for callers
    that didn't ask for their own. A request that runs alongside others should use its own report instead."""
    return {"root": checked_root[0], "read": dict(couldnt_read), "why": dict(couldnt_read_why),
            "folder": dict(folder_unchecked), "team": {}}


def add_team_unread(snap: dict) -> dict:
    """Adds to a check_staleness snapshot the team memories (team.py) whose linked files couldn't be read:
    snap["team"] = {team id: [links]}, their reasons in snap["why"]. They're never "unchanged" either. From the same
    look at their files, the current team memories whose linked files changed since they were confirmed (possibly
    outdated; they're never marked in the engine): snap["team_changed"] = {team id: {"text": its one line,
    "changed": what changed, as team.changed words it, "links": its links, no hashes}}. Nothing when the project's folder couldn't be looked at, or
    this person doesn't use the repo's team memory."""
    from . import team
    root = snap.get("root")
    if root is None or snap.get("folder"):
        return snap
    try:
        if not team.joined(root):
            return snap
        with team.search_pass():
            for mem in team.current(root):
                links = []
                what = team.changed(mem, root, unread=links)
                if what:
                    snap.setdefault("team_changed", {})[mem.id] = {"text": mem.one_line, "changed": what,
                                                                   "links": [link for link, _saved in mem.files]}
                if links:
                    snap.setdefault("team", {})[mem.id] = links
                    for link in links:
                        snap.setdefault("why", {}).setdefault(link, read_problem(root / team.split_link(root, link)[0]))
    except Exception as e:  # the team memories couldn't be looked at: said so (couldnt_check), never "all matches"
        snap["team_failed"] = True
        import sys
        import traceback
        print(f"Mnemolith couldn't check the team memories' linked files: {type(e).__name__}: {e}", file=sys.stderr,
              flush=True)  # stderr: stdout carries the MCP protocol
        traceback.print_exc(file=sys.stderr)
    return snap


def couldnt_check(snap: Optional[dict] = None) -> Optional[dict]:
    """What a check_staleness couldn't read (its snapshot `snap`, or the last one), when its folder could be listed:
    None when every linked file was read; else {"files": how many files (a file linked by two parts counts once),
    "links", "reason": PERMISSION or OTHER_ERROR when all share it, else "mixed", "memories": their ids, team
    memories' too (add_team_unread), "team_failed": True when the team memories couldn't be checked at all}. The
    links that couldn't be read changed nothing: their memories stay as they were unless another file changed."""
    snap = snap if snap is not None else _last_check()
    by_memory = {**snap.get("read", {}), **snap.get("team", {})}
    failed = bool(snap.get("team_failed"))
    if not by_memory:
        return {"files": 0, "links": [], "reason": OTHER_ERROR, "memories": [], "team_failed": True} if failed else None
    from . import team
    root = snap.get("root") or repo_root()
    links = sorted({link for links in by_memory.values() for link in links})
    reasons = {snap.get("why", {}).get(link, OTHER_ERROR) for link in links}
    files = {(link.rpartition("#")[0] or link) if outside_link(link, root) else team.split_link(root, link)[0]
             for link in links}  # an outside link isn't looked at, not even by split_link
    return {"files": len(files), "links": links,
            "reason": reasons.pop() if len(reasons) == 1 else "mixed", "memories": list(by_memory),
            "team_failed": failed}


def couldnt_check_note(root: Optional[Path] = None, snap: Optional[dict] = None) -> List[str]:
    """How a check_staleness (its snapshot `snap`, or the last one) explains what it couldn't check: the project's
    folder, if it couldn't be found or opened; or how many files couldn't be read and why, what to do
    (hints.files_unchecked), and one line per memory naming them. In plain mode a link to a part reads as plain
    words (team.plain_link). A link outside the project's folder (outside_link) is named as saved, and said to be
    outside it."""
    snap = snap if snap is not None else _last_check()
    if snap.get("folder"):
        f = snap["folder"]
        return [hints.project_folder_unchecked(f["project"], f["folder"], shown_folder(Path(f["folder"])),
                                               f["gone"], len(f["memories"]))]
    what = couldnt_check(snap)
    if not what:
        return []
    root = root or snap.get("root") or repo_root()
    outside = {link for link in what["links"] if outside_link(link, root)}
    if hints.plain():
        from . import team
        named = {link: team.plain_link(link, root) for link in what["links"] if link not in outside}
    else:
        named = {}
    out = [hints.files_unchecked(what["files"], what["reason"])] if what["files"] else []
    if what.get("team_failed"):
        out.append(hints.team_files_unchecked())
    for mid, links in {**snap.get("read", {}), **snap.get("team", {})}.items():
        line = f"[{mid}] wasn't checked against {', '.join(named.get(link, link) for link in links)}."
        far = [link for link in links if link in outside]
        if far:
            one = len(far) == 1
            line += (f" {' and '.join(far)} {'is' if one else 'are'} outside the project's folder "
                     f"({shown_folder(root)}), so Mnemolith never reads {'it' if one else 'them'}: save the memory "
                     f"again with files inside the folder.")
        out.append(line)
    return out


def check_staleness(project: Optional[str] = None, root: Optional[Path] = None,
                    report: Optional[dict] = None) -> List[str]:
    """check_staleness_now, and what it couldn't check, kept as one snapshot: in `report` when given ({"root": the
    folder it looked in, "read": memory id -> links it couldn't read, "why": link -> PERMISSION or OTHER_ERROR,
    "folder": folder_unchecked's entry, "team": {}}), and in the module's couldnt_read, couldnt_read_why,
    folder_unchecked and checked_root. The dashboard runs in a thread of the same process, so a caller that reads
    the result after other work uses its own report, never the module's copies, which another request may change."""
    snap = {"root": None, "read": {}, "why": {}, "folder": {}, "team": {}}
    try:
        return _check_staleness(project, root, snap)
    finally:
        couldnt_read.clear()
        couldnt_read.update(snap["read"])
        couldnt_read_why.clear()
        couldnt_read_why.update(snap["why"])
        folder_unchecked.clear()
        folder_unchecked.update(snap["folder"])
        if snap["root"] is not None:
            checked_root[0] = snap["root"]
        if report is not None:
            report.update(snap)


def _check_staleness(project: Optional[str], root: Optional[Path], snap: dict) -> List[str]:
    """Marks active memories stale when a file (or part of a file) they depend on has changed since they were
    saved. Returns one line per memory that just went stale. Defaults to the current project. The files are always
    looked at in the project's own folder (project_root): its recorded folder when it has one, whatever `root` or
    the current folder is; if that folder is gone or can't be opened, nothing is marked (folder_unchecked says
    so). A file that couldn't be read is never called deleted: its saved hash is kept (couldnt_read)."""
    project = project or project_name()
    newly_stale = []
    not_checked.clear()
    couldnt_tell.clear()
    linked = []  # (id, text, [(link, saved hash)], the files as stored)
    for mid, _status, files, text in run("MEM.LIST", project):
        entries = [f.rsplit("@", 1) for f in files.split(",") if "@" in f]
        if entries:
            linked.append((mid, text, entries, files))
    if not linked:  # no personal links; the folder is still resolved, for the team memories (add_team_unread)
        folder, problem = project_root(project, root)
        if problem:  # nothing in it can be checked, the team memories' files included: said so, never "all clear"
            snap["folder"].update(project=project, folder=str(folder), gone=problem == "gone", memories=[])
        else:
            snap["root"] = folder
        return newly_stale
    root, problem = project_root(project, root)  # asked after MEM.LIST, so the engine is up
    snap["root"] = root
    if problem:  # the files can't be looked at: no link is compared, every saved hash is kept
        snap["folder"].update(project=project, folder=str(root), gone=problem == "gone",
                                memories=[mid for mid, _, _, _ in linked])
        return newly_stale
    why = {}
    current = content_hashes(sorted({link for _, _, entries, _ in linked for link, _ in entries}), root, changing=True,
                             why=why)
    by_bytes = {}  # link -> blob hash, for documents whose saved hash is a byte hash (see _same_bytes)
    old_parts = {}  # link -> its hash read the old way, for a document part saved before those were linked
    from . import team
    with team.search_pass():  # one time and size budget for every moved file this check looks for
        for mid, text, entries, files in linked:
            # A file being written as it was read (CHANGING) keeps its saved hash for this check: the next one
            # decides. Flagging it now could call a memory outdated over a half-written file.
            changed, upgrade, as_git = [], {}, set()
            for link, saved in entries:
                now = current.get(link)
                if outside_link(link, root):  # never looked at, not even to split it: couldn't check, said so
                    snap["read"].setdefault(mid, []).append(link)
                    snap["why"][link] = OTHER_ERROR
                    continue
                path, name = team.split_link(root, link)
                if name and now not in (saved, CHANGING, NOT_DOWNLOADED, UNREADABLE) and team.as_before(path, saved):
                    if link not in old_parts:
                        old_parts[link] = team._now(root, link, like=saved)
                    now = old_parts[link]
                if now == UNREADABLE:  # may be there, but couldn't be read: unchanged, saved hash kept, said so
                    snap["read"].setdefault(mid, []).append(link)
                    snap["why"][link] = why.get(link) or read_problem(root / path)
                    continue
                if now == NOT_DOWNLOADED:  # can't be read without downloading it: unchanged, saved hash kept
                    not_checked.setdefault(mid, []).append(link)
                    if cloud_state(root / path) == UNSURE:
                        couldnt_tell.add((mid, link))
                    continue
                if now in (saved, CHANGING):
                    continue
                same = _same_bytes(link, saved, now, root, by_bytes)
                if same is None and not name:
                    same = _same_raw_bytes(root / path, saved, now)
                    if same is True:
                        as_git.add(link)
                if same in (CHANGING, KEEP):
                    continue
                if same:
                    upgrade[link] = now
                    continue
                changed.append((link, saved, now))
            if changed:
                what = ", ".join(what_happened(link, saved, now, root) for link, saved, now in changed)
                run("MEM.STATUS", mid, "stale", "REASON", f"{what} {FILE_CHANGE}")  # stored as describe says it
                newly_stale.append(f"[{mid}] \"{_shown(text)}\" is now marked outdated: {team.shown_reason(what, root)}.")
            elif upgrade:
                _hash_by_content(mid, files, upgrade, as_git)
    return newly_stale


def _same_bytes(link: str, saved: str, now: str, root: Path, by_bytes: dict):
    """For a .docx or .xlsx whose saved hash is a byte hash (saved before content hashes) and whose content hash
    `now` could be computed: whether its bytes are still the saved ones (True or False), or CHANGING. Anything
    else: None, compared as before. `by_bytes` keeps the blob hashes of one check."""
    from . import dochash
    if not (now and dochash.marked(now) and saved and not dochash.marked(saved) and saved != "missing"):
        return None
    if link not in by_bytes:
        try:
            by_bytes[link] = blob_hash(root / link)
        except OSError:  # being written, or couldn't be read again just now: the next check decides
            by_bytes[link] = CHANGING
    return CHANGING if by_bytes[link] == CHANGING else by_bytes[link] == saved


KEEP = "keep"  # _same_raw_bytes: unchanged, and the saved hash stays as it is


def _same_raw_bytes(target: Path, saved: str, now: str, stop=None):
    """Windows only: for a whole file whose saved blob hash isn't its hash now (blob_hash), whether it's still the
    saved version. True: the saved hash is the hash of its raw bytes, as blob_hash gave on Windows before it hashed
    what git stores, so the link is upgraded to `now` (check_staleness). KEEP: unchanged, but the saved hash stays:
    it's the raw bytes' hash and git has that blob (git keeps CRLF in a file whose indexed version already has
    it, see git_has_blob), or git's settings couldn't be read just now (lineends.UNKNOWN) and the saved hash is one
    of the file's two forms. False: changed. CHANGING as elsewhere. Anywhere but Windows, or for any other kind of
    hash: None, compared as before."""
    if not (AS_GIT_STORES and BLOB.fullmatch(saved or "") and BLOB.fullmatch(now or "")):
        return None
    try:
        if raw_blob_hash(target, stop) == saved:
            return KEEP if git_has_blob(target, saved) is not False else True
        if lineends.rule(target) == lineends.UNKNOWN:  # `now` is the raw hash: the saved one may be the LF one
            return KEEP if lf_blob_hash(target, stop) == saved else False
        return False
    except OSError:  # couldn't be read again just now (FileChanging, or any read error): the next check decides
        return CHANGING


_blobs_seen = set()  # (repo top, blob) that git said it has: an object, once there, stays for the session
_blob_check_failed = {}  # repo top -> time.monotonic() of a `git cat-file` that failed


def git_has_blob(target: Path, blob: str) -> Optional[bool]:
    """Whether the git repo `target` is in has object `blob`: one `git cat-file -e` (remembered when it does). None
    when that can't be told: no repo, git not usable, or git failed (then not asked again for
    lineends.RETRY_SECONDS). Only for saving a link and the one-time upgrade, never for every recall."""
    top = gitutil.dot_git(Path(target).parent)
    if top is None or not gitutil.usable():
        return None
    key = str(top)
    if (key, blob) in _blobs_seen:
        return True
    failed = _blob_check_failed.get(key)
    if failed is not None and time.monotonic() - failed < lineends.RETRY_SECONDS:
        return None
    try:
        out = gitutil.run(top, "cat-file", "-e", blob, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        _blob_check_failed[key] = time.monotonic()
        return None
    if out.returncode == 0:
        _blobs_seen.add((key, blob))
        return True
    if out.returncode == 1:
        return False  # git answered: no such object
    _blob_check_failed[key] = time.monotonic()
    return None


def _hash_by_content(memory_id: str, files: str, upgrade: dict, as_git=()) -> None:
    """Re-saves the byte-hashed links in `upgrade` (link -> content hash) of a memory that isn't going stale, with
    their content hash, so saving those documents again unchanged no longer flags it. On Windows the links in
    `as_git` are re-saved the same way, with the blob git stores instead of the raw bytes' hash (_same_raw_bytes),
    and the reason says so. Every other link stays
    exactly as stored. Logged in the memory's history. If it fails, nothing changes: the next check tries again,
    and until then the link is still compared by bytes. The links are read again just before the write, and if
    another tool changed them during the check, the upgrade is skipped (MEM.FILES replaces them all); the next
    check decides. What's left is the moment between that read and the write."""
    try:
        got = run("MEM.GET", memory_id)
        if got is None or dict(zip(got[0::2], got[1::2])).get("files") != files:
            return
    except Exception:
        return
    entries = []
    for f in files.split(","):
        link, at, saved = f.rpartition("@")
        entries.append(f"{link}@{upgrade[link]}" if at and link in upgrade else f)
    said = []
    names = [n for n in upgrade if n not in as_git]
    if names:
        said.append(f"{names[0]} is now hashed by its content" if len(names) == 1 else
                    f"{', '.join(names[:-1])} and {names[-1]} are now hashed by their content")
    names = [n for n in upgrade if n in as_git]  # Windows: from its raw bytes to what git stores
    if names:
        said.append(f"{names[0]} is now hashed as git stores it" if len(names) == 1 else
                    f"{', '.join(names[:-1])} and {names[-1]} are now hashed as git stores them")
    what = "; ".join(said)
    try:
        run("MEM.FILES", memory_id, ",".join(entries), "REASON", f"{what}; unchanged")
    except Exception:
        pass


class LinkGone(ValueError):
    """Raised by confirm when a file (or part of a file) the memory depends on no longer exists."""


class FolderGone(LinkGone):
    """Raised by confirm when the memory's project folder (its recorded folder, project_root) is gone or can't be
    opened: its files can't be re-linked there, and no other folder is used instead. A LinkGone, so every caller
    that shows LinkGone's message shows this one."""


def confirm(memory_id: str, root: Optional[Path] = None) -> Optional[bool]:
    """Marks a memory still true and re-links it to the current versions of its files, following a file that
    was renamed or moved. Returns whether it has linked files, or None if there's no such memory. Raises
    LinkGone, changing nothing, if a linked file or part is gone and wasn't found elsewhere, and FileBusy if one is
    being written right now. The files are looked at in the memory's project folder (project_root), as
    check_staleness does, whatever `root` or the current folder is; if that folder is gone or can't be opened,
    FolderGone, changing nothing."""
    r = run("MEM.GET", memory_id)
    if r is None:
        return None
    d = dict(zip(r[0::2], r[1::2]))
    entries = [_split(f) for f in d["files"].split(",") if f]
    project = d.get("project") or project_name()
    root, problem = project_root(project, root)
    if problem and entries:
        raise FolderGone(hints.project_folder_not_confirmed(memory_id, project, str(root), shown_folder(root),
                                                            problem == "gone"))
    files = []
    from . import team
    with team.search_pass():
        for link, saved in entries:
            # A file being written (CHANGING) isn't gone, so it's never looked for elsewhere: link_files refuses it
            # below. Only a file that's really missing is followed to where it moved.
            if content_hashes([link], root, changing=True)[link] == "missing":
                link = moved_to(link, saved, root) or link
            files.append(link)
    files = list(dict.fromkeys(files))
    now = content_hashes(files, root, changing=True)  # a file being written isn't gone: link_files refuses it below
    gone = [team.shown_link(link, root) for link in files if now[link] == "missing"]
    if gone:
        raise LinkGone(f"{memory_id} depends on {', '.join(gone)}, which no longer exists. Nothing changed. If the "
                       f"fact is still true, save it again with the right files and replaces=\"{memory_id}\"; if "
                       f"not, retire it.")
    if files:
        run("MEM.FILES", memory_id, link_files(files, root), "REASON", "confirmed still true")
    run("MEM.STATUS", memory_id, "active", "REASON", "confirmed still true")
    return bool(files)


def status_reason(memory_id: str) -> str:
    """Why a memory has its current status, from the latest status change in its history."""
    r = run("MEM.WHY", memory_id) or []
    for _t, event, details in reversed(dict(zip(r[0::2], r[1::2])).get("history", [])):
        if "->" in event:
            return details
    return ""


FILE_CHANGE = "since this was saved"  # how check_staleness phrases a file-change reason
TEAM_MOVED = "moved to team memory"  # team.MOVED: why a personal memory was retired when it was shared

WAITING_LIMIT = 10  # how many waiting memories check_stale and recall name; the rest are counted
TEAM_CHANGED_LIMIT = 20  # how many changed team memories check_stale names; the rest are counted
LIST_STALE_TEAM = 10  # how many team memories list_stale names (mender.describe_team_stale's limit)


def outdated_waiting(project: str) -> List[tuple]:
    """This project's memories marked outdated because a file they depend on changed, by any check (this
    session's, the dashboard's, another tool's), and not confirmed, replaced or retired since: [(id, text, reason,
    when it was marked)]. check_staleness only looks at current memories and returns the ones it marked itself, so
    a memory another check marked first is found here, never taken for up to date."""
    out = []
    for mid, _status, _files, text in run("MEM.LIST", project, "STATUS", "stale"):
        r = run("MEM.WHY", mid) or []
        history = dict(zip(r[0::2], r[1::2])).get("history", [])
        last = next(((t, details) for t, event, details in reversed(history) if "->" in event), None)
        if last and last[1].endswith(FILE_CHANGE):  # not one someone retired on purpose
            out.append((mid, text, last[1], last[0]))
    return out


def _waiting_lines(waiting: List[tuple], root: Path) -> List[str]:
    """check_stale's line for each memory outdated_waiting found (at most WAITING_LIMIT, then a count), worded like
    the line for one that goes outdated now."""
    from . import team
    lines = [f"[{mid}] \"{_shown(text)}\" was marked outdated earlier: {team.shown_reason(reason, root)}."
             for mid, text, reason, _when in waiting[:WAITING_LIMIT]]
    if len(waiting) > WAITING_LIMIT:
        lines.append(f"(and {len(waiting) - WAITING_LIMIT} more)")
    return lines


def _team_changed_lines(snap: dict, alone: bool = False) -> List[str]:
    """check_stale's block for the current team memories whose linked files changed (add_team_unread's
    snap["team_changed"]): a header, one line per memory (at most TEAM_CHANGED_LIMIT, by team id, then a count),
    then what to do. `alone`: no personal memory is listed with them (Mender's sentence then says it all). Empty
    when there are none."""
    changed = snap.get("team_changed") or {}
    if not changed:
        return []
    from . import team
    plain = hints.plain()
    lines = [("Memories your team shares on this project" if plain else
              "Team memories (shared with everyone on this repo)") +
             " whose linked files changed since they were confirmed, so they're possibly outdated:"]
    ids = sorted(changed)
    for mid in ids[:TEAM_CHANGED_LIMIT]:
        found = changed[mid]
        # no root: a part's kind comes from its file's name only (section, sheet, page, else "part"), so no linked
        # file is read again after add_team_unread's one look
        what = [team.plain_reason(w, None) for w in found["changed"]] if plain else found["changed"]
        lines.append(f"[{mid}] \"{found['text']}\" is possibly outdated: {', '.join(what)} since it was confirmed.")
    if len(ids) > TEAM_CHANGED_LIMIT:  # the dashboard lists every team memory (list_stale names at most 10)
        lines.append(f"(and {len(ids) - TEAM_CHANGED_LIMIT} more: the user sees them all in the dashboard's Team "
                     f"memory section ({hints.open_dashboard()}))")
    some = len(ids) > LIST_STALE_TEAM  # list_stale can't show what changed in all of them
    if MENDER_ON and alone and some:
        lines.append(f"Mender drafts fixes for these: list_stale shows what changed in up to {LIST_STALE_TEAM} of "
                     "them; for the others read their linked files yourself, then propose_fix with the team: id of "
                     "any without a draft. " + hints.team_fix_becomes())
    elif MENDER_ON and alone:
        lines.append("Mender drafts fixes for these: call list_stale to see what changed in their files, then "
                     "propose_fix with the team: id of any without a draft. " + hints.team_fix_becomes())
    elif MENDER_ON and some:
        lines.append(f"Mender drafts fixes for these too: list_stale shows what changed in up to {LIST_STALE_TEAM} "
                     "of them; for the others read their linked files yourself, and propose_fix takes their team: "
                     "id. " + hints.team_fix_becomes())
    elif MENDER_ON:
        lines.append("Mender drafts fixes for these too: list_stale shows what changed in their files, and "
                     "propose_fix takes their team: id. " + hints.team_fix_becomes())
    else:  # the commands themselves live in hints (open_dashboard): a reply in Claude Desktop never names one
        lines.append("If one is still true, call confirm_memory with its team: id. If it's wrong, tell the user: they "
                     "can reword or retire it in the dashboard's Team memory section "
                     f"({hints.open_dashboard()}). Either way it's a change to the memory's file in the repo, "
                     f"{hints.IN_GIT}.")
    return lines


def _split_waiting(project: str, just: List[str]) -> List[tuple]:
    """outdated_waiting without the memories in `just` (check_staleness's lines: the caller names those itself)."""
    ids = {line.split("]", 1)[0].lstrip("[") for line in just}
    return [w for w in outdated_waiting(project) if w[0] not in ids]


def _waiting_notice(earlier: List[tuple]) -> str:
    """recall's short line about the memories marked outdated earlier and still waiting, on every recall while one
    waits (in Claude Desktop the server lives as long as the app, so "once" would leave every later chat silent):
    how many, their ids (at most WAITING_LIMIT, then a count) and what to do. check_stale and list_stale give each
    one's text and what changed."""
    ids = ", ".join(mid for mid, _t, _r, _w in earlier[:WAITING_LIMIT])
    if len(earlier) > WAITING_LIMIT:
        ids += f" and {len(earlier) - WAITING_LIMIT} more"
    one = len(earlier) == 1
    head = (f"{len(earlier)} {'memory' if one else 'memories'} of this project {'is' if one else 'are'} marked "
            f"outdated and waiting for a decision, because files {'it depends' if one else 'they depend'} on "
            f"changed: {ids}.")
    if MENDER_ON:
        return head + " Mender drafts fixes for the user to approve: call list_stale to see what changed, and " \
                      "propose_fix for any without a draft."
    return head + " check_stale shows what changed. If one is still true, call confirm_memory; if it's wrong, save " \
                  "the corrected fact with remember(..., replaces=\"<id>\")."


def add_memory(project: str, fact: str, linked_files: str = "", source: str = "",
               vector: Optional[List[str]] = None, replaces: str = "") -> tuple:
    """Saves a memory for a project. linked_files is "path@hash,..." as link_files returns.
    replaces: the id this memory replaces. The engine stores it (never merging it as a duplicate), records no conflict
    with that id and retires it as superseded, all in one command; it refuses with "REPLACES: ..." and stores nothing
    if the id doesn't exist, is in another project or is already superseded. Returns the engine's (id, outcome,
    related id). Used by the remember tool and the dashboard."""
    args = ["MEM.ADD", project, fact, "SOURCE", source or config.SOURCE, "SESSION", SESSION]
    if linked_files:
        args += ["FILES", linked_files]
    if replaces:
        args += ["REPLACES", replaces]
    return tuple(run(*args, "VECTOR", *(vector or embed(fact))))


# What remember says when the engine was started by an older Mnemolith and answers MEM.ADD ... REPLACES with
# "unknown option": hints.old_engine(). Restarting the engine on this version fixes it (engine.needs_upgrade).


def _replace_problem(old_id: str) -> str:
    """Why remember(replaces=old_id) can't go ahead, or "" if it can. Checked before anything is saved, so a save
    with replaces= either stores the fact and retires old_id, or does neither."""
    r = run("MEM.GET", old_id)
    if r is None:
        return (f"Not saved: replaces=\"{old_id}\" doesn't exist, so nothing was retired or stored. "
                f"Check the id with recall.")
    old = dict(zip(r[0::2], r[1::2]))
    if old.get("project") != project_name():
        return (f"Not saved: {old_id} belongs to another project ({old.get('project')}), so it can't be replaced "
                f"from here; nothing was stored.")
    if old.get("status") == "superseded":
        # Already replaced: the memory that replaced it is the current version, and retiring old_id again would leave
        # that one active next to the new fact. A stale memory (its files changed, or marked outdated) is replaced as
        # usual: that's how it gets fixed.
        reason = status_reason(old_id)
        newer = re.match(r"replaced by (m\d+)", reason)
        hint = (f"If your fact updates that one, pass replaces=\"{newer.group(1)}\"; otherwise save it without "
                f"replaces." if newer else "Save it without replaces, or with the id of the memory it updates.")
        return (f"Not saved: {old_id} is already retired ({reason or 'no reason recorded'}), so nothing was stored. "
                f"{hint}")
    return ""


BRIEF = 100  # how much of an older memory recall's brief history shows; explain_memory shows the rest
HISTORY_HEADER = ("Older memories, no longer current (brief history: don't rely on them; explain_memory <id> shows "
                  "the full history):")


def _brief(text: str, size: int = BRIEF) -> str:
    """A memory or reason on one line, cut at about `size` characters with "…"."""
    flat = " ".join(text.split())
    return flat if len(flat) <= size else flat[:size - 1].rstrip() + "…"


def _links_of(files: str) -> List[str]:
    """The links a memory's stored "path@hash,path#part@hash" names, without hashes, in order."""
    return [_split(f.strip())[0] for f in (files or "").split(",") if f.strip()]


def _say_links(links: List[str], root: Path) -> str:
    """Links as a history line says them: plain words in plain mode (the whole of x.pdf, page 1 in x.pdf), else the
    link syntax (x.pdf, x.pdf#page-1)."""
    if not links:
        return "no files"
    from . import team
    if hints.plain():
        return ", ".join(team.plain_link(l, root) if team.split_link(root, l)[1] else f"the whole of {l}"
                         for l in links)
    return ", ".join(links)


def _same_text_note(old_id: str, old_text: str, current: List[tuple], root: Path) -> str:
    """When a retired memory says exactly what a current one says (whitespace aside), what differs between them, so
    the pair doesn't look like a duplicate: how each is linked, or if the links match, that this is the older
    version. `current` is [(id, text)] the caller already has. The texts are compared first; the engine is asked
    (MEM.GET, for the links) only for a pair that matches. Best effort: "" on any problem."""
    try:
        flat = " ".join(old_text.split())
        match = next((cid for cid, text in current if cid != old_id and " ".join(text.split()) == flat), None)
        if match is None:
            return ""
        old = run("MEM.GET", old_id)
        if old is None:
            return ""
        old = dict(zip(old[0::2], old[1::2]))
        new = run("MEM.GET", match)
        if new is None:
            return ""
        new = dict(zip(new[0::2], new[1::2]))
        before, now = _links_of(old.get("files", "")), _links_of(new.get("files", ""))
        if before == now:
            return f"same text and links as the current [{match}]"
        return (f"linked to {_say_links(before, root)}; the current [{match}] is linked to "
                f"{_say_links(now, root)}")
    except Exception:
        return ""


def past_versions(project: str, vector: List[str], limit: int = 3, current: Optional[List[tuple]] = None) -> List[str]:
    """Retired, replaced, or possibly outdated memories close to a query, as brief history: the id, the start of
    the text and what happened, so the AI knows what changed instead of finding out the hard way. At most `limit`;
    explain_memory gives the whole memory and its history. `current` is [(id, text)] of current memories the caller
    already found: one with the same text as a retired one is named, with how the two differ (_same_text_note).
    Best effort: returns [] on any problem."""
    lines = []
    try:
        hits = []
        for status in ("stale", "superseded"):
            hits += [(float(sc), mid, text, status)
                     for mid, sc, text in run("MEM.SEARCH", project, limit, "STATUS", status, "VECTOR", *vector)]
        for score, mid, text, status in sorted(hits, reverse=True)[:limit]:
            if score < config.RELATED_SIMILARITY:
                continue
            reason = status_reason(mid)
            if reason.startswith(TEAM_MOVED):
                continue  # it was shared with the team, where recall already finds it
            if status == "superseded":
                newer = re.match(r"replaced by (m\d+)", reason)
                label = f"replaced by {newer.group(1)}" if newer else "replaced by a newer memory"
            elif reason.endswith(FILE_CHANGE):
                from . import team
                label = f"possibly outdated: {_brief(team.shown_reason(reason, repo_root()))}"
            else:
                label = f"retired: {_brief(reason)}" if reason else "retired"
            same = _same_text_note(mid, text, current, repo_root()) if current else ""
            lines.append(f"[{mid}] \"{_brief(text)}\" ({label}{'; ' + same if same else ''})")
    except Exception:
        return []
    return lines


# ---------- tools the AI can call ----------

def core_tool():
    """For recall and remember, which every task uses: Claude Code otherwise hides MCP tools until the AI looks
    them up, costing a turn before the first recall. This asks it to load them at the start of the session."""
    try:
        return mcp.tool(meta={"anthropic/alwaysLoad": True})
    except TypeError:  # older mcp 1.x releases have no meta
        return mcp.tool()


# The most one memory may hold, the same limit the dashboard and Mender use. A memory is shown in every recall and
# synced into AGENTS.md / CLAUDE.md, so one huge one would crowd out everything else; and the embedding model only
# reads the start of a long text, so most of it would never be found anyway.
MAX_FACT = 2000


def _shown(text: str, in_file: bool = False) -> str:
    """A memory as AI tools see it, or as AGENTS.md / CLAUDE.md list it: whole up to MAX_FACT characters, cut visibly
    beyond. New memories are never that long (remember refuses them); this covers ones saved before the limit, or
    straight into the engine. explain_memory, the dashboard and the terminal still show a memory whole."""
    flat = " ".join(text.split())
    if len(flat) <= MAX_FACT:
        return text
    where = "the full memory is in Mnemolith" if in_file else \
        f"this memory is {len(flat):,} characters; explain_memory shows all of it"
    return flat[:MAX_FACT].rstrip() + f"… (cut: {where})"


def _similarity(score) -> str:
    """The text ' (similarity 0.73)' for a terminal; nothing in plain words, where a number means nothing to
    the person and Claude would quote it."""
    if score is None or hints.plain():
        return ""
    return f" (similarity {float(score):.2f})"


def nearby(project: str, vector: List[str], mem_id: str, related: str = "") -> tuple:
    """The memories closest to one just saved as mem_id: (similarity of `related` or None, close, others). close are
    (id, similarity, text) at or above config.SAME_FACT_SIMILARITY (possible duplicates of the new copy), others
    those down to config.RELATED_SIMILARITY; neither holds mem_id or `related`. Used by remember and the dashboard's
    Add a note.
    Similarity can't tell "same fact" from "same topic" (the scores overlap, see config.SAME_FACT_SIMILARITY) or
    "contradicts" from "related", so the fact is always saved and the closest memories are shown for the person or
    the AI to judge."""
    hits = run("MEM.SEARCH", project, 4, "VECTOR", *vector)
    related_sim = next((float(sc) for mid, sc, _ in hits if mid == related), None) if related else None
    others = [(mid, float(sc), text) for mid, sc, text in hits
              if mid not in (mem_id, related) and float(sc) >= config.RELATED_SIMILARITY]
    close = [o for o in others if o[1] >= config.SAME_FACT_SIMILARITY]
    others = [o for o in others if o[1] < config.SAME_FACT_SIMILARITY]
    return related_sim, close, others


@core_tool()
def remember(fact: str, files: Optional[List[str]] = None, replaces: str = "", new: bool = False) -> str:
    """Save a durable fact to this project's shared memory, so future sessions, in any AI tool, know it.
    Use this, not your own built-in memory or a notes file, whenever the user asks you to remember, save or note
    something about their project, folder or files, and when you learn a durable convention, gotcha or decision.

    Good facts: conventions ("we use pnpm, not npm"), setup gotchas ("tests need DOCKER_HOST set"),
    decisions and their reasons. Not: temporary task details or anything the files already say.
    One fact per call, a sentence or two (at most 2,000 characters).
    files: repo-relative paths this fact depends on (e.g. ["docker-compose.yml"]), so the memory
    can be flagged when those files change. Any file type works as a whole file (PDF, docx, xlsx, ...). For one
    part of a big text file, use path#symbol (a function, class, setting or Markdown section, e.g.
    "api/v1.py#product"): then only a change to that part flags it. In a document: a Word section by its heading
    ("plan.docx#Pricing"), an Excel sheet by its name ("budget.xlsx#Q1"), or a PDF page ("paper.pdf#page-3").
    replaces: the id of a memory this fact makes untrue (e.g. "m42"), to save and retire it in one call.
    new: ignored; kept only for backward compatibility. Don't pass it: a fact is never refused for being similar
    to another.
    """
    size = len(" ".join(fact.split()))  # counted as the dashboard counts it: runs of spaces and line breaks as one
    if size > MAX_FACT:
        return (f"Not saved: that's {size:,} characters, too long for one memory (the limit is {MAX_FACT:,}). "
                f"Save the key facts separately, one remember call each, or save a short fact and pass files= with "
                f"the file that holds the details.")
    first = _old_desktop_entry(saving=True) or _folder_problem(saving=True) or _starting(saving=True)
    if first:
        return first
    down = root_for_save()  # never save into the wrong project because an earlier lookup failed
    if down:
        return down
    root = None
    if files and any(p.strip() for p in files):
        try:  # hashed in the folder they'll be checked in, never a same-named folder elsewhere
            root, files = links_root(files)
        except FileBusy as e:
            return str(e)
        except EngineDown as e:
            return store_down(e)
    problem = link_problem(files or [], root)
    if problem:
        return f"Not saved: {problem}"
    try:
        replaces = replaces.strip()
        if replaces:
            problem = _replace_problem(replaces)
            if problem:
                return problem
        vector = embed(fact)
        try:
            linked = link_files(files, root) if files else ""
        except FileBusy as e:
            return str(e)
        try:
            mem_id, outcome, related = add_memory(project_name(), fact, linked, vector=vector,
                                                  **({"replaces": replaces} if replaces else {}))
        except redis.ResponseError as e:
            if replaces and "unknown MEM.ADD option" in str(e) and "REPLACES" in str(e):
                return hints.old_engine()
            if replaces and str(e).startswith("REPLACES:"):  # changed since the check above, e.g. retired meanwhile
                return (f"Not saved: {replaces} changed while saving ({str(e)[len('REPLACES: '):]}), so nothing was "
                        f"stored or retired. Check it with recall and try again.")
            raise
        if linked and git_toplevel() is None:  # a plain folder is recorded once it has a memory with linked files
            _remember_folder_location(project_name(), root or repo_root())
        if outcome == "duplicate":
            return f"Already known as {mem_id}; noted that it came up again. Nothing new was stored."
        reply = f"Saved as {mem_id}."
        if replaces:  # the engine retired it in the same command (MEM.ADD ... REPLACES)
            return reply + f" {replaces} retired; {mem_id} replaces it."
        related_sim, close, others = nearby(project_name(), vector, mem_id, related)
        if outcome == "possible_conflict":
            # The engine matched `related` very closely and recorded a pending conflict, which only
            # resolve_conflict clears (mark_outdated would leave it in list_conflicts), so that's the call offered.
            old = dict(zip(*[iter(run("MEM.GET", related))] * 2))
            sim = _similarity(related_sim)
            reply += (f"\nPossible duplicate of [{related}]{sim}: {_shown(old.get('text') or '')}"
                      f"\nIf it says the same thing, or yours updates it, keep one copy: "
                      f"resolve_conflict(\"{mem_id}\", \"{related}\", replaces_old=True). If both are separate "
                      f"true facts: resolve_conflict(\"{mem_id}\", \"{related}\", replaces_old=False).")
        try:
            shared = _team_hits(vector, 2, config.SAME_FACT_SIMILARITY)
        except Exception:
            shared = []  # team memory never gets in the way of a save
        if close or shared:
            reply += "".join(f"\nPossible duplicate of [{mid}]{_similarity(sc)}: {_shown(text)}"
                             for mid, sc, text in close)
            reply += "".join(f"\nClose team memory: {line}" for line in shared)
            first = close[0][0] if close else shared[0][1:].split("]", 1)[0]  # team lines start "[team:name]"
            reply += (f"\nIf one of these says the same thing, drop the new copy: "
                      f"mark_outdated(\"{mem_id}\", \"duplicate of {first}\").")
        if others:
            reply += "\nRelated existing memories:\n" + "\n".join(
                f"[{mid}]{_similarity(sc)} {_shown(text)}" for mid, sc, text in others)
            reply += (f"\nIf {mem_id} makes any of these no longer true, call replace_memory(old_id, \"{mem_id}\"). "
                      f"Otherwise do nothing.")
        return reply
    except EngineDown as e:
        return store_down(e)


# Memories about how to run, build or test the project matter to almost every task, but a search for the task
# itself ("charge in other currencies") rarely finds them. In our evaluation, missing "run tests with `make
# test`" led the AI to run the tests the wrong way, hit the error, and re-save the fact: several wasted turns.
_SETUP = re.compile(r"`(make|npm|pnpm|yarn|bun|pytest|python3? -m|uv|cargo|go|mvn|gradle|docker|just)\b[^`]*`"
                    r"|\b(run|running) (the |all )?tests?\b|\btests? (need|needs|require|requires|must)\b", re.I)


def _setup_memories(project: str, already: set, limit: int = 2) -> List[str]:
    try:
        rows = run("MEM.LIST", project)
    except EngineDown:
        return []
    found = [f"[{mid}] {_shown(text)}" for mid, _status, _files, text in rows
             if mid not in already and _SETUP.search(text or "")][:limit]
    if len(found) < limit:
        try:
            from . import team
            root = repo_root()
            if team.joined(root):
                found += [team.line(m, root) for m in team.current(root)
                          if m.id not in already and _SETUP.search(m.text)][:limit - len(found)]
        except Exception:
            pass  # team memory never gets in the way of recall
    return found


# ---------- team memory: shared files in the repo (see team.py) ----------

TEAM_HEADER = "Team memories (shared by everyone on this repo; each line below is the whole memory):"


def _team_hits(vector: List[str], limit: int, floor: float, own: Optional[list] = None) -> List[str]:
    """The team's memories closest to a query, as lines for the AI. own is this person's hits [(id, text)]: a
    team memory very close to one of them says so, since they either repeat or contradict each other.
    Best effort: [] on any problem, and always [] unless this person joined the repo's team memory."""
    try:
        from . import team
        root = repo_root()
        hits = team.search(root, [float(x) for x in vector], limit, floor)
        close = team.overlaps(root, own or [], [m for _, m in hits])
        lines = []
        for score, m in hits:
            text = team.line(m, root, score)
            if m.id in close:
                text += (f" (very close to your own [{close[m.id][0]}]: if they say the same thing, retire yours "
                         f"with mark_outdated; if they disagree, tell the user instead of picking one)")
            lines.append(text)
        return lines
    except Exception:
        return []


_NUDGED = False  # the "this repo has a team memory" note goes out once per session, not on every recall


def _team_invite() -> List[str]:
    """A note for recall in a repo that has a team memory this person isn't using: without it, a teammate who
    clones the repo never finds out their team's AI tools know things theirs doesn't. Once per session, and
    never after they chose `mnemolith team remove`."""
    global _NUDGED
    if _NUDGED:
        return []
    try:
        from . import team
        root = repo_root()
        if not team.exists(root) or team.joined(root) or team.declined(root):
            return []
        n = len(team.current(root))
    except Exception:
        return []
    if not n:
        return []
    _NUDGED = True
    return [hints.team_invite(n)]


def _team_on_hold() -> List[str]:
    """A line for recall when team memories are being left out because git couldn't merge two people's changes
    to them: otherwise the AI just works without them and nobody knows why."""
    try:
        from . import team
        root = repo_root()
        if not team.joined(root):
            return []
        n = sum(1 for m in team.load(root) if team.conflicted(m))
    except Exception:
        return []
    if not n:
        return []
    return [hints.team_on_hold(n)]


def _team_id(memory_id: str) -> bool:
    return memory_id.strip().startswith("team:")


_GIT_NOTED = False  # recall says once per session that team memory is off without git


def _team_off() -> str:
    """Why a team-only action can't run here: this person uses the repo's team memory, but git can't be used on
    this computer (team.needs_git). "" otherwise. If that can't be worked out, team memory counts as off (fail
    closed), and the reason says so."""
    try:
        from . import team
        return hints.team_needs_git() if team.needs_git(repo_root()) else ""
    except Exception:
        return hints.team_unchecked()


def _team_needs_git() -> List[str]:
    """For recall, once per session: the team memory this person uses is off, because git can't be used here, or
    it couldn't be checked (_team_off)."""
    global _GIT_NOTED
    if _GIT_NOTED:
        return []
    off = _team_off()
    if not off:
        return []
    _GIT_NOTED = True
    return [off]


def _in_project(memory_id: str) -> bool:
    """Whether a personal memory exists and belongs to the project this session is in. Ids are numbered across all
    projects (m1, m2, ...), so the tools that act on a memory by id check this first: an AI working in one repo can't
    read or change another repo's memories. The dashboard manages every project on purpose and doesn't use these."""
    r = run("MEM.GET", memory_id)
    return r is not None and dict(zip(r[0::2], r[1::2])).get("project") == project_name()


def _not_here(memory_id: str) -> str:
    return f"No memory with id {memory_id} in this project."


@core_tool()
def recall(query: str, limit: int = 5) -> str:
    """Search this project's shared memory by meaning: the decisions, conventions, setup notes and other facts
    about the user's project, folder and files that earlier sessions or other AI tools saved.
    Call it first, before answering from your own built-in memory, whenever the user asks what you remember or
    know, or asks about their project, folder or files. Also call it at the start of every task, and whenever
    project-specific knowledge (setup, conventions, past decisions) might matter.
    The reply names the project and folder it read. Current memories come first. Older ones that were retired,
    replaced, or may be outdated follow as brief history, labeled, so you know what changed: never rely on those
    (explain_memory <id> shows a memory's full history)."""
    first = _old_desktop_entry() or _folder_problem() or _starting()
    if first:
        return first
    try:
        snap = {}  # this call's own snapshot of what couldn't be checked
        stale = check_staleness(report=snap)  # so we never hand back a memory whose files changed underneath it
        vector = embed(query)
        hits = run("MEM.SEARCH", project_name(), max(1, min(limit, 20)), "VECTOR", *vector)
    except EngineDown as e:
        return store_down(e)
    lines = [f"[{mid}]{_similarity(float(score))} {_shown(text)}" for mid, score, text in hits]
    shared = _team_hits(vector, max(1, min(limit, 20)), config.RELATED_SIMILARITY,
                        [(mid, text) for mid, _score, text in hits])
    if not lines and not shared:
        nothing = _nothing_found(project_name())
        if nothing is None:
            return hints.still_starting()
        lines = [nothing]
    on_hold = _team_needs_git() + _team_on_hold() + _team_invite()
    if shared:  # the team's first: they were reviewed, and they're what everyone else's AI is working from
        lines = [TEAM_HEADER] + shared + (["", "Your own memories (only you have these):"] + lines if lines else [])
    shown = {mid for mid, _, _ in hits} | {s.split("]", 1)[0].lstrip("[") for s in shared}
    if on_hold:
        lines += [""] + on_hold
    basics = _setup_memories(project_name(), shown)
    if basics:
        lines += ["", "How to build and test this project (comes with every recall):"] + basics
    try:  # marked outdated by an earlier check (the dashboard's, another session's): named on every recall
        earlier = _split_waiting(project_name(), stale)
        waiting_note = _waiting_notice(earlier) if earlier else ""
    except (EngineDown, redis.ConnectionError, redis.TimeoutError):
        # the engine couldn't be reached or didn't answer in time (run() raises EngineDown when it can't start it,
        # and its retry passes on redis-py's own errors): recall still answers, and says this wasn't looked up
        waiting_note = ("Couldn't look up which memories were marked outdated earlier and are waiting for a "
                        "decision: call check_stale.")
    except Exception as e:  # anything else is a bug: logged on stderr, and recall answers without the notice
        import sys
        import traceback
        print(f"Mnemolith couldn't list the memories already marked outdated: {type(e).__name__}: {e}",
              file=sys.stderr, flush=True)  # stderr: stdout carries the MCP protocol
        traceback.print_exc(file=sys.stderr)
        waiting_note = ""
    just_stale = {line.split("]", 1)[0] for line in stale}
    history = [h for h in past_versions(project_name(), vector, 3, [(mid, text) for mid, _s, text in hits])
               if h.split("]", 1)[0] not in just_stale]
    if history:
        lines += ["", HISTORY_HEADER] + history
    # Newly stale memories are work to do (a draft, a confirm), not history, so all of them are listed; each one
    # short, as in the brief history. list_stale (or explain_memory) shows them whole.
    brief_stale = [_brief_stale(line) for line in stale]
    if stale and MENDER_ON:
        _refresh_drafts()
        lines += ["", "These memories were just marked outdated because files they depend on changed. Mender drafts "
                      "fixes for the user to approve: call list_stale to see what changed, and propose_fix for any "
                      "without a draft:"] + brief_stale
    if MENDER_ON:
        waiting = _waiting_fixes()
        if waiting:
            lines += ["", hints.fixes_waiting(waiting)]
    if stale and not MENDER_ON:
        lines += ["", "These memories were just marked outdated because files they depend on changed. If one is "
                      "still true, call confirm_memory; if it's wrong, save the corrected fact with remember "
                      "(explain_memory <id> shows one whole):"] + brief_stale
    if waiting_note:
        lines += ["", waiting_note]
    unchecked = couldnt_check_note(snap=add_team_unread(snap))  # the folder, or some files (team ones too), couldn't
    if unchecked:
        lines += [""] + unchecked
    flip = _engine_flip_notice()
    if flip:
        lines += ["", flip]
    old_entry = _old_entry_note()
    if old_entry:
        lines += ["", old_entry]
    folder = _folder_note()
    if folder:
        lines += ["", folder]
    return "\n".join([where_from()] + lines)


def _nothing_found(project: str) -> Optional[str]:
    """What recall says when its search found nothing: "no memories yet" only once MEM.LIST confirms the project
    has no memories in any status; no current ones but older (retired, replaced, outdated) ones are counted as such;
    else how many current ones didn't match. None if that couldn't be checked (the caller then says "still
    starting", never something that reads as "no memories")."""
    try:
        count = len(run("MEM.LIST", project))  # current (active) memories: the engine's default
        if count:
            return hints.none_match(project, count)
        everything = len(run("MEM.LIST", project, "STATUS", "any"))
    except Exception:
        return None
    return hints.no_current_memories(project, everything) if everything else hints.no_memories_yet(project)


_STALE_LINE = re.compile(r"\[(m\d+)\] \"(.*)\" is now marked outdated: (.*)\.", re.S)


def _brief_stale(line: str) -> str:
    """A check_staleness line ('[m1] "<text>" is now marked outdated: <what>.') for recall: the text and what
    changed each cut at about BRIEF characters, like the brief history. Any other line is kept as it is."""
    m = _STALE_LINE.fullmatch(line)
    if not m:
        return line
    return f"[{m.group(1)}] \"{_brief(m.group(2))}\" is now marked outdated: {_brief(m.group(3))}."


def shown_folder(folder: Path) -> str:
    """A folder as a reply names it: "~/code/shop" (a terminal's way), or in plain mode the folder “code/shop” in
    your home folder."""
    try:
        inside = folder.resolve().relative_to(Path.home().resolve())
    except (OSError, ValueError, RuntimeError):
        inside = None
    if not hints.plain():
        return "~" if inside == Path(".") else f"~{os.sep}{inside}" if inside is not None else str(folder)
    if inside == Path("."):
        return "your home folder"
    return f"the folder “{inside}” in your home folder" if inside is not None else f"the folder “{folder}”"


def where_from() -> str:
    """recall's first line: the project it read and that project's folder, so the user knows which memories these
    are (a folder opened in Claude Desktop is its own project, m1707)."""
    name, folder = project_name(), repo_root()
    if hints.plain():
        return f"Project “{name}”, from {shown_folder(folder)}."
    return f"Project {name} (folder {shown_folder(folder)})"


_flip_told = False


def _engine_flip_notice() -> str:
    """Once per session, while an older install keeps restarting the engine (engine.flipping)."""
    global _flip_told
    if _flip_told or not engine.flipping():
        return ""
    _flip_told = True
    return "Tell the user, once: " + hints.engine_flip()


@mcp.tool()
def explain_memory(memory_id: str) -> str:
    """Show where a memory came from (which tool and session saved it, which files it's linked to)
    and everything that has happened to it since. Use it when a memory looks wrong or surprising."""
    starting = _starting()
    if starting:
        return starting
    if _team_id(memory_id):
        return _team_off() or _explain_team(memory_id)
    try:
        if not _in_project(memory_id):
            return _not_here(memory_id)
        r = run("MEM.WHY", memory_id)
    except EngineDown as e:
        return store_down(e)
    if r is None:
        return f"No memory with id {memory_id}."
    d = dict(zip(r[0::2], r[1::2]))
    try:
        root, problem = project_root(d["project"]) if d["files"] else (None, "")  # where the check reads its files
    except EngineDown as e:
        return store_down(e)
    if hints.plain():
        return _explain_plain(d, root, problem)
    lines = [f"{d['id']}: \"{d['text']}\"",
             f"status: {d['status']}, project: {d['project']}",
             f"saved by: {d['source']}" + (f" (session {d['session']})" if d["session"] else ""),
             f"linked files: {d['files'] or 'none'}"]
    lines += _folder_line(d, root, problem) or _not_downloaded_lines(d["files"], root)
    lines += ["history:"]
    lines += [f"  {when(t)}  {event}" + (f": {details}" if details else "") for t, event, details in d["history"]]
    return "\n".join(lines)


def _plain_links(files: str, root: Path) -> str:
    """"a.py@<hash>,plan.docx#Pricing@c1-…" (stored, or as the engine's history joins them) in plain words, no
    hashes: "a.py, section “Pricing” in plan.docx"."""
    from . import team
    links = [_split(f.strip())[0] for f in files.split(",") if f.strip()]
    return ", ".join(team.plain_link(link, root) for link in links)


def _plain_details(event: str, details: str, root: Path) -> str:
    """One history entry's details in plain words: links without hashes (the engine writes "linked to <links>" when
    a memory is created and "to <links> (reason)" when it's re-linked), no session ids, stale reasons as
    team.plain_reason says them."""
    from . import team
    details = re.sub(r" \(session [^)]*\)", "", details)
    if event == "created" and ", linked to " in details:
        by, _, files = details.partition(", linked to ")
        return f"{by}, linked to {_plain_links(files, root)}"
    if event == "created" and details.startswith("linked to "):
        return "linked to " + _plain_links(details[len("linked to "):], root)
    if event == "re-linked" and details.startswith("to "):
        files, why = details[3:], ""
        if files.endswith(")") and " (" in files:
            files, _, why = files[:-1].partition(" (")
        return f"to {_plain_links(files, root)}" + (f" ({team.plain_reason(why, root)})" if why else "")
    return team.plain_reason(details, root)


def _folder_line(d: dict, root: Optional[Path], problem: str) -> List[str]:
    """For explain_memory: why its files aren't checked, when its project folder is gone or can't be opened."""
    if not problem:
        return []
    return ["files not checked: " + hints.project_folder_unchecked(d["project"], str(root), shown_folder(root),
                                                                    problem == "gone", 1)]


def _explain_plain(d: dict, root: Optional[Path] = None, problem: str = "") -> str:
    """explain_memory in plain words (hints.plain): the same facts, with links as plain words and no hashes or
    session ids. `root`: the memory's project folder (project_root)."""
    root = root or repo_root()
    lines = [f"{d['id']}: \"{d['text']}\"",
             f"status: {d['status']}, project: {d['project']}",
             f"saved by: {d['source']}",
             f"linked files: {_plain_links(d['files'], root) or 'none'}"]
    lines += _folder_line(d, root, problem) or _not_downloaded_lines(d["files"], root)
    lines += ["history:"]
    lines += [f"  {when(t)}  {event}" + (f": {_plain_details(event, details, root)}" if details else "")
              for t, event, details in d["history"]]
    return "\n".join(lines)


def _not_downloaded_lines(files: str, root: Optional[Path] = None) -> List[str]:
    """For explain_memory: the linked files that aren't downloaded on this computer, which no check reads."""
    if not CLOUD_FILES or not files:
        return []
    from . import team
    try:
        root = root or repo_root()
        paths = dict.fromkeys(team.split_link(root, _split(f)[0])[0] for f in files.split(",") if f)
    except Exception:
        return []
    states = {path: cloud_state(root / path) for path in paths}
    return [f"not downloaded: {path} is kept online only on this computer, so it isn't checked; the memory counts "
            f"as unchanged until it's downloaded" if state == ONLINE else
            f"couldn't check whether it's downloaded: Windows didn't say for {path}, so it isn't read; the memory "
            f"counts as unchanged until it can be checked" for path, state in states.items() if state]


def _explain_team(memory_id: str) -> str:
    from . import team
    root = repo_root()
    mem = team.find(root, memory_id)
    if mem is None:
        return f"No team memory with id {memory_id}."
    what = team.changed(mem, root)
    if hints.plain():
        what = [team.plain_reason(w, root) for w in what]
        return "\n".join([
            f"{mem.id}: \"{mem.one_line}\"",
            f"a team memory, shared with everyone on this repo: {mem.path.relative_to(root).as_posix()}",
            f"status: {mem.status}" + (f", possibly outdated: {', '.join(what)} since it was confirmed" if what else ""),
            f"written by: {mem.meta.get('author') or 'unknown'}" + (f" on {mem.meta['created']}" if mem.meta.get("created") else ""),
            f"linked files: {', '.join(team.plain_link(p, root) for p, _ in mem.files) or 'none'}",
            *_not_downloaded_lines(",".join(p for p, _ in mem.files), root),
            "Its history is the history of that file in git."])
    return "\n".join([
        f"{mem.id}: \"{mem.one_line}\"",
        f"a team memory, shared with everyone on this repo: {mem.path.relative_to(root).as_posix()}",
        f"status: {mem.status}" + (f", possibly outdated: {', '.join(what)} since it was confirmed" if what else ""),
        f"written by: {mem.meta.get('author') or 'unknown'}" + (f" on {mem.meta['created']}" if mem.meta.get("created") else ""),
        f"linked files: {', '.join(p for p, _ in mem.files) or 'none'}",
        *_not_downloaded_lines(",".join(p for p, _ in mem.files), root),
        "Its history is the file's git history (git log on that file)."])


@mcp.tool()
def mark_outdated(memory_id: str, reason: str) -> str:
    """Mark a memory as no longer true, with a short reason. It stops counting as current but keeps its
    history. If you know what's true now, save that with remember(..., replaces=<this id>) instead, so
    the next session knows the new fact, not just that the old one is wrong."""
    if (starting := _starting(saving=True)):
        return starting
    if _team_id(memory_id):
        name = memory_id.strip().removeprefix("team:")
        return _team_off() or hints.team_change(memory_id, name)
    down = root_for_save()  # never save into the wrong project because an earlier lookup failed
    if down:
        return down
    try:
        if not _in_project(memory_id):
            return _not_here(memory_id)
        reply = run("MEM.STATUS", memory_id, "stale", "REASON", reason)
    except EngineDown as e:
        return store_down(e)
    except redis.ResponseError as e:
        return f"Couldn't update {memory_id}: {e}"
    return f"Marked {memory_id} as outdated." if reply == "OK" else str(reply)


@mcp.tool()
def replace_memory(old_id: str, new_id: str) -> str:
    """Retire an older memory because a newer one replaces it (e.g. "we use Postgres" replaced by
    "we migrated to MySQL"). The old memory stops showing up in recall but keeps its history."""
    if (starting := _starting(saving=True)):
        return starting
    down = root_for_save()  # never save into the wrong project because an earlier lookup failed
    if down:
        return down
    try:
        for memory_id in (old_id, new_id):
            if not _in_project(memory_id):
                return _not_here(memory_id)
        new = run("MEM.GET", new_id)
        if new is None:
            return f"No memory with id {new_id}."
        new_text = dict(zip(new[0::2], new[1::2]))["text"]
        run("MEM.STATUS", old_id, "superseded", "REASON", f"replaced by {new_id}: \"{_shown(new_text)}\"")
    except EngineDown as e:
        return store_down(e)
    except redis.ResponseError as e:
        return f"Couldn't replace: {e}"
    return f"{old_id} retired; {new_id} replaces it."


@mcp.tool()
def check_stale() -> str:
    """Check whether any memory's linked files have changed since it was saved, and mark those
    memories outdated. Also lists memories marked outdated earlier and still waiting for a decision.
    recall already does this automatically; call it directly after big changes."""
    first = _folder_problem() or _starting()
    if first:
        return first
    snap = {}  # this call's own snapshot of what couldn't be checked (check_staleness)
    try:
        stale = check_staleness(report=snap)
        # marked outdated by an earlier check (the dashboard's, another session's): never "up to date" while one waits
        earlier = _split_waiting(project_name(), stale)
    except EngineDown as e:
        return store_down(e)
    unchecked = couldnt_check_note(snap=add_team_unread(snap))
    if snap.get("folder"):  # nothing was looked at, so nothing can be said to be up to date
        return "\n".join(unchecked)
    if earlier:
        earlier = [("These were" if stale else "No memory went outdated in this check, but these were") +
                   " marked outdated earlier because files they depend on changed, and are still waiting for a "
                   "decision:"] + _waiting_lines(earlier, snap.get("root") or repo_root())
        if not MENDER_ON:
            earlier.append("If one is still true, call confirm_memory; if it's wrong, save the corrected fact with "
                           "remember(..., replaces=\"<id>\") (explain_memory <id> shows one whole).")
    note = not_downloaded_note(not_checked, couldnt_tell) + unchecked
    # team memories whose files changed: never "up to date" while one is listed
    shared = _team_changed_lines(snap, alone=not stale and not earlier)
    if not stale and not earlier and not shared:
        if unchecked:  # never "up to date": some files weren't looked at (the notice says so first)
            return "\n".join(unchecked + not_downloaded_note(not_checked, couldnt_tell))
        return "\n".join(["All memories linked to files are still up to date."] + note)
    if MENDER_ON:
        _refresh_drafts()
        if not stale and not earlier:  # only team memories: their own Mender sentence says it, once
            return "\n".join(shared + note)
        return "\n".join(stale + earlier + shared + note) + ("\nMender drafts fixes for these: call list_stale, then "
                                                            "propose_fix for any without a draft.")
    return "\n".join(stale + earlier + shared + note)


@mcp.tool()
def confirm_memory(memory_id: str) -> str:
    """Mark a memory as still true (e.g. after it was marked outdated because a linked file changed,
    but the fact itself didn't). Re-links it to the current version of its files."""
    if (starting := _starting(saving=True)):
        return starting
    down = root_for_save()  # never save into the wrong project because an earlier lookup failed
    if down:
        return down
    if _team_id(memory_id):
        from . import team
        if _team_off():
            return _team_off()
        try:
            mem = team.confirm(repo_root(), memory_id)
        except team.TeamError as e:
            return str(e)
        return hints.team_confirmed(mem.id, mem.path.relative_to(repo_root()).as_posix())
    try:
        if not _in_project(memory_id):
            return _not_here(memory_id)
        linked = confirm(memory_id)
    except EngineDown as e:
        return store_down(e)
    except (LinkGone, FileBusy) as e:
        return str(e)
    if linked is None:
        return f"No memory with id {memory_id}."
    return f"Confirmed {memory_id}; it's active again" + (" and linked to the current file versions." if linked else ".")


# ---------- syncing to AGENTS.md / CLAUDE.md ----------

SYNC_START = "<!-- mnemolith:start -->"
SYNC_END = "<!-- mnemolith:end -->"
OLD_MARKERS = [("<!-- aether-cache:start -->", "<!-- aether-cache:end -->"),  # the project's earlier names
               ("<!-- memstore:start -->", "<!-- memstore:end -->")]
SYNC_FILES = ["AGENTS.md", "CLAUDE.md"]


def _one_line(text: str) -> str:
    """A memory as one markdown bullet: line breaks folded into spaces, and anything that looks like an HTML
    comment neutralised, so a memory can never break out of its bullet or end the managed section early."""
    return " ".join(text.split()).replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def memory_block() -> str:
    rows = run("MEM.LIST", project_name())
    lines = [SYNC_START,
             "## Project memory (managed by Mnemolith)",
             "<!-- Generated by Mnemolith; edits inside this section are overwritten on the next sync. -->",
             ""]
    lines += [f"- {_one_line(_shown(text, in_file=True))} ({mid})" for mid, _status, _files, text in rows] \
        or ["_No memories yet._"]
    lines.append(SYNC_END)
    return "\n".join(lines)


NO_FILES_IN_DESKTOP = ("Mnemolith doesn't write notes files into your folder here, so nothing was written. "
                       "Your memories are kept by Mnemolith itself, and Claude looks them up when it needs them.")


def sync_files() -> str:
    """Writes the project's active memories into the managed section of AGENTS.md / CLAUDE.md.
    Only the section between the markers is touched; files that don't exist aren't created, unless
    neither exists, in which case AGENTS.md is. Never in Claude Desktop: nothing there writes notes files into the
    person's folder."""
    if hints.desktop():
        return NO_FILES_IN_DESKTOP
    root = repo_root()
    block = memory_block()
    targets = [root / name for name in SYNC_FILES if (root / name).exists()] or [root / "AGENTS.md"]
    report = []
    for path in targets:
        raw = path.read_bytes().decode("utf-8") if path.exists() else ""
        newline = "\r\n" if "\r\n" in raw else "\n"  # keep the file's own line endings, so git sees only our lines
        old = raw.replace("\r\n", "\n")
        new = None
        for start, end in ((SYNC_START, SYNC_END), *OLD_MARKERS):
            if start in old and end in old:
                new = old[:old.index(start)] + block + old[old.index(end) + len(end):]
                break
        if new is None:
            new = (old.rstrip() + "\n\n" if old.strip() else "") + block + "\n"
        if new == old:
            report.append(f"{path.name}: already up to date")
            continue
        tmp = path.with_name(path.name + ".mnemolith-tmp")
        with open(tmp, "w", encoding="utf-8", newline=newline) as f:
            f.write(new)
        os.replace(tmp, path)  # swap in the new version all at once, so a crash can't leave half a file
        report.append(f"{path.name}: {'updated' if old else 'created'}")
    return "\n".join(report)


def sync_to_files() -> str:
    """Write this project's current memories into the managed section of AGENTS.md / CLAUDE.md, so they're
    committed with the code: teammates and tools without Mnemolith see them, and changes show up in reviews.
    Call it when the user asks, or after a batch of new memories."""
    if hints.desktop():
        return NO_FILES_IN_DESKTOP
    down = root_for_save()  # never save into the wrong project because an earlier lookup failed
    if down:
        return down
    try:
        check_staleness()  # never write out a memory whose files have changed
        return sync_files()
    except EngineDown as e:
        return store_down(e)


if not hints.desktop():  # Claude Desktop never gets it: nothing there writes AGENTS.md / CLAUDE.md into the folder
    mcp.tool()(sync_to_files)


@mcp.tool()
def list_conflicts() -> str:
    """List pairs of very similar memories in this project (a possible duplicate or contradiction) that need a
    decision."""
    if (starting := _starting()):
        return starting
    try:
        rows = run("MEM.CONFLICTS", project_name())
    except EngineDown as e:
        return store_down(e)
    if not rows:
        return "No conflicts waiting for review."
    return "\n".join(f"{new_id} \"{_shown(new_text)}\" is a possible duplicate or contradiction of {old_id} "
                     f"\"{_shown(old_text)}\"{'' if hints.plain() else f' (similarity {sim})'}"
                     for new_id, new_text, old_id, old_text, sim in rows) + \
        ("\nFor each pair: if the new one says the same thing, or the old one is no longer true, "
         "resolve_conflict(new_id, old_id, replaces_old=True). If both are true, "
         "resolve_conflict(new_id, old_id, replaces_old=False).")


@mcp.tool()
def resolve_conflict(new_id: str, old_id: str, replaces_old: bool) -> str:
    """Settle a possible duplicate or contradiction. replaces_old=True: the new memory replaces the old one (the
    old one is retired), for a duplicate or an outdated fact. replaces_old=False: both are true, keep both. Ask the
    user if you're not sure."""
    if (starting := _starting(saving=True)):
        return starting
    down = root_for_save()  # never save into the wrong project because an earlier lookup failed
    if down:
        return down
    try:
        for memory_id in (new_id, old_id):
            if not _in_project(memory_id):
                return _not_here(memory_id)
        run("MEM.RESOLVE", new_id, old_id, "SUPERSEDE" if replaces_old else "KEEP")
    except EngineDown as e:
        return store_down(e)
    except redis.ResponseError as e:
        return f"Couldn't resolve: {e}"
    return f"{old_id} retired; {new_id} replaces it." if replaces_old else f"Kept both {new_id} and {old_id}."


# ---------- Mender: drafted fixes for stale memories (only offered to the AI when it's turned on) ----------

def _refresh_drafts() -> None:
    try:
        from . import mender
        project = project_name()
        root, problem = project_root(project)  # the folder check_staleness looked in, never the session's own
        mender.refresh(project, None if problem else root)
    except Exception:
        pass  # drafting is a convenience; it never gets in the way of recall


def _waiting_fixes() -> int:
    try:
        from . import mender
        return mender.waiting(project_name())
    except Exception:
        return 0


def list_stale() -> str:
    """List this project's memories that went stale because files they depend on changed, with what changed in
    those files, and whether a fix is already drafted. Then check the files and call propose_fix for each one
    without a draft. The user approves drafts in the dashboard; nothing changes until then."""
    first = _folder_problem() or _starting()
    if first:
        return first
    try:
        from . import mender
        snap = {}  # this call's own snapshot of what couldn't be checked (check_staleness)
        check_staleness(report=snap)
        root, problem = project_root(project_name())  # the folder check_staleness looked in
        reply = mender.describe_stale(project_name(), None if problem else root)
    except EngineDown as e:
        return store_down(e)
    unchecked = couldnt_check_note(snap=add_team_unread(snap))  # the folder, or some files, couldn't be looked at
    if unchecked and reply == mender.NOTHING_STALE:  # not "every memory's linked files still match"
        reply = "\n".join(unchecked + [mender.NOTHING_WAITING])
    elif snap.get("folder"):
        reply = "\n".join(unchecked + [reply])
    elif unchecked:
        reply = "\n".join([reply, ""] + unchecked)
    if not hints.plain():
        return reply
    from . import team
    # Plain words for the links in the lines Mender writes about a memory ("  Why stale: ...", "  <link>: changed;
    # ..."), which start with two spaces. A memory's own text ("[m1] ..."), a draft's text ("  A draft is already
    # waiting ...") and a diff's lines (four spaces) are the user's, the AI's and the files' words, kept as they are.
    return "\n".join(team.plain_reason(line, root)
                     if re.match(r"  \S", line) and not line.startswith("  A draft is already waiting") else line
                     for line in reply.split("\n"))


def propose_fix(memory_id: str, new_text: str = "", reason: str = "", still_true: bool = False,
                files: Optional[List[str]] = None) -> str:
    """Draft the fix for a stale memory, for the user to approve in the dashboard (nothing changes until they do).
    new_text: what's true now, as one short fact in the same style as the old memory.
    reason: what changed and what you checked in the repo; quote only text that's really in the files.
    still_true: True if the change doesn't affect the memory (then leave new_text empty).
    files: repo-relative files the new fact depends on, if different from the old memory's (e.g. after a move)."""
    if (starting := _starting(saving=True)):
        return starting
    down = root_for_save()  # never save into the wrong project because an earlier lookup failed
    if down:
        return down
    try:
        from . import mender
        if _team_id(memory_id):
            if _team_off():
                return _team_off()
            return mender.propose_team(project_name(), memory_id.strip(), new_text, reason, still_true, config.SOURCE,
                                       repo_root())
        got = run("MEM.GET", memory_id)
        if got is None:
            return f"No memory with id {memory_id}."
        project = dict(zip(got[0::2], got[1::2])).get("project") or project_name()
        try:  # checked and hashed in the memory's own project folder (the one check_staleness uses for it)
            root, rel = links_root(files or [], project)
        except FileBusy as e:
            return str(e)
        return mender.propose(memory_id, new_text, reason, still_true, config.SOURCE, rel if files else files, root)
    except EngineDown as e:
        return store_down(e)


def share_with_team(memory_id: str = "", fact: str = "", files: Optional[List[str]] = None) -> str:
    """Share a memory with everyone on this repo, as a file in .mnemolith/team/memories/ that the user reviews
    and commits. Only when the user asks you to share something with the team, or asks for starter team memories.
    Before calling, tell the user: it will be visible to everyone with access to this repo.

    memory_id: one of the user's own memories to share (e.g. "m42"); it moves to the team.
    fact: or a new fact to share directly, a sentence or two (at most 2,000 characters). Always pass files= with what it depends on: that's how everyone's AI
    tools learn when it may have gone out of date. Prefer one part of a file over the whole file when the fact
    is about a function, class, setting or section: "shop/api/v1.py#product", "README.md#Releasing" (text files
    only). A whole file of any type (PDF, docx, ...) or a folder works too. For starter memories, read the repo and
    share at most 30 of the most useful facts, one call each.
    What belongs: decisions and their reasons, conventions, who owns what, setup gotchas, promises to partners.
    Not personal preferences, and never passwords, keys or tokens (those are refused)."""
    down = root_for_save()  # never save into the wrong project because an earlier lookup failed
    if down:
        return down
    from . import team
    root = repo_root()
    if _team_off():
        return _team_off()
    if not team.joined(root):
        return hints.team_not_in_use()
    starter = team.starter_limit()  # set while `mnemolith team init` has the user's AI tool draft starter memories
    if starter is not None:
        if memory_id.strip():
            return "This run only drafts new starter memories: pass fact=, not memory_id."
        if len(team.load(root)) >= starter:
            return "That's enough starter memories for the team to review in one go. Stop here and report how many you shared."
    elif not team.ai_allowed(root):
        return hints.team_ai_not_allowed(memory_id)
    try:
        if memory_id.strip():
            mem = team.promote(root, project_name(), memory_id.strip())
        elif fact.strip():
            same = team.similar(root, fact)
            if same:
                return hints.team_already_has(same.id, same.one_line, same.name)
            # starter memories link a few files at most, or they flag on every unrelated edit
            mem = team.add(root, fact, files, max_files=team.STARTER_MAX_FILES if starter is not None else None)
        else:
            return "Pass memory_id (one of the user's memories) or fact (a new one)."
    except team.SecretFound as e:
        return str(e) + (hints.team_secret_override() if e.overridable else "")
    except team.TeamError as e:
        return str(e)
    except EngineDown as e:
        return store_down(e)
    return hints.team_shared(mem.id, mem.path.relative_to(root).as_posix(), mem.note,
                             index=(root / team.INDEX).exists())


@mcp.tool()
def open_dashboard() -> str:
    """Open the Mnemolith dashboard in the user's default browser, where they can see and fix their memories and
    approve Mender's drafted fixes. Call it when the user asks to see, review or manage their memories. Starts the
    dashboard on the first call (later calls reuse it) and returns its address, which carries the dashboard's access
    token and only works on this computer. Every call opens a new browser tab, so don't call it just to check on the
    dashboard. The dashboard stops when this AI tool closes."""
    try:
        from . import ui  # here, not at the top: ui imports this module
        url = ui.in_background()
    except Exception as e:  # the dashboard must never take the memory tools down with it
        try:
            engine_up = engine.probe() == "ours"
        except Exception:
            engine_up = False
        # with the engine down (Java or the engine couldn't start), memories don't work either: say that instead
        return hints.dashboard_failed(e) if engine_up else store_down(e)
    try:
        opened = ui.open_in_browser(url)
    except Exception:
        opened = False
    return hints.dashboard_opened(url) if opened else hints.dashboard_not_opened(url)


if TEAM_ON:
    mcp.tool()(share_with_team)

if MENDER_ON:
    mcp.tool()(list_stale)
    mcp.tool()(propose_fix)


def serve() -> None:
    warm_up()
    mcp.run()  # talks to the AI tool over stdin/stdout
