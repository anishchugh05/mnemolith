"""Registering Mnemolith with AI coding tools, so they start its MCP server on their own."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple

from . import gitutil

NAME = "mnemolith"
OLD_NAMES = ("aether-cache", "memstore")  # what the server was called before; replaced on connect
TOOLS = ["claude-code", "claude-desktop", "cursor", "codex"]
DESKTOP_PROJECT = "claude-desktop"  # Claude Desktop isn't opened in a project folder, so its memories share one


def settings_env() -> dict:
    """Non-default settings from this shell (a custom port or data folder) that the tools must use too."""
    return {k: os.environ[k] for k in ("MNEMOLITH_PORT", "MNEMOLITH_HOME") if os.environ.get(k)}


def server_command() -> List[str]:
    """How a tool launches the server: this exact Python, so it works even when the tool's PATH
    doesn't include the folder the `mnemolith` command was installed into."""
    return [sys.executable, "-m", "mnemolith", "serve"]


def cursor_config() -> Path:
    return Path.home() / ".cursor" / "mcp.json"


def claude_desktop_config() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "Claude" / "claude_desktop_config.json"


def codex_config() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"


def detected() -> List[str]:
    """The supported tools that look installed on this machine."""
    found = []
    if shutil.which("claude"):
        found.append("claude-code")
    if claude_desktop_config().parent.is_dir():
        found.append("claude-desktop")
    if (Path.home() / ".cursor").is_dir():
        found.append("cursor")
    if shutil.which("codex") or codex_config().parent.is_dir():
        found.append("codex")
    return found


# ---------- instruction files ----------

INSTR_START = "<!-- mnemolith:instructions:start -->"
INSTR_END = "<!-- mnemolith:instructions:end -->"
OLD_INSTR = [("<!-- aether-cache:instructions:start -->", "<!-- aether-cache:instructions:end -->")]


def _drop_old_sections(text: str) -> str:
    """Removes the instruction section written under the project's earlier name, if there is one."""
    for start, end in OLD_INSTR:
        if start in text and end in text:
            before, after = text[:text.index(start)], text[text.index(end) + len(end):]
            text = before.rstrip() + ("\n\n" + after.lstrip("\n") if before.strip() and after.strip() else after.lstrip("\n"))
    return text


def add_instructions(path: Path) -> str:
    """Adds (or refreshes) a short, clearly marked section telling the AI to use Mnemolith for project
    memory. Without it, tools tend to reach for their built-in memory instead. Nothing else is touched."""
    from . import config
    from .server import instructions
    block = f"{INSTR_START}\n## Project memory\n{instructions(config.mender_enabled())}\n{INSTR_END}"
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    current = _drop_old_sections(old)
    if INSTR_START in current and INSTR_END in current:
        new = current[:current.index(INSTR_START)] + block + current[current.index(INSTR_END) + len(INSTR_END):]
    else:
        new = (current.rstrip() + "\n\n" if current.strip() else "") + block + "\n"
    if new != old:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".mnemolith-tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, path)
    return f"told it to use Mnemolith for project memory in {path}"


def remove_instructions(path: Path) -> bool:
    """Takes our section back out of an instruction file, leaving the rest exactly as it was.
    Deletes the file only if our section was all that was in it. Returns whether anything changed."""
    try:
        old = path.read_text(encoding="utf-8")
    except OSError:
        return False
    new = _drop_old_sections(old)
    if INSTR_START in new and INSTR_END in new:
        before, after = new[:new.index(INSTR_START)], new[new.index(INSTR_END) + len(INSTR_END):]
        new = before.rstrip() + ("\n\n" + after.lstrip("\n") if before.strip() and after.strip() else after.lstrip("\n"))
    if new == old:
        return False
    if not new.strip():
        path.unlink()
        return True
    if not new.endswith("\n"):
        new += "\n"
    tmp = path.with_name(path.name + ".mnemolith-tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, path)
    return True


def claude_instructions_file() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "CLAUDE.md"


# ---------- Claude Code ----------

def _claude(*args: str) -> subprocess.CompletedProcess:
    # stdin closed: from the one-line installer, stdin is the terminal reopened (`</dev/tty`), and Claude Code's
    # runtime crashes on that ("EINVAL: invalid argument, kqueue") before doing anything.
    return subprocess.run([shutil.which("claude") or "claude", *args], capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")


class ClaudeCodeEntry(NamedTuple):
    """Whether Claude Code has Mnemolith, read from its config files (claude_code_entry). state: "connected",
    "not connected" or "unknown" (a file that exists couldn't be read or has a shape we don't know). where: the
    place it was found. name: the entry's name (NAME, or one of OLD_NAMES). detail: for "unknown", why.
    unreadable: for "unknown", True when a file couldn't be read, parsed or understood; False when the files were
    read fine but the answer is still open (see unknown_note)."""
    state: str
    where: str = ""
    name: str = ""
    detail: str = ""
    unreadable: bool = False


class _Unreadable(Exception):
    """A config file that exists but can't be read, parsed or understood."""


class _Undecided(_Unreadable):
    """The files were read fine, but they don't settle it (a managed-mcp.json without Mnemolith, a project that
    lists Mnemolith in disabledMcpServers)."""


class _NoProjects(_Unreadable):
    """The "projects" part of .claude.json (or this folder's entry in it) can't be understood, so the folder's
    disabledMcpServers and trust can't be read."""


def _is_windows() -> bool:
    return os.name == "nt"  # one place, so a test can fake Windows without making pathlib build Windows paths


def _claude_config_dir() -> Path:
    """Claude Code's configuration directory: CLAUDE_CONFIG_DIR, else ~/.claude (docs: code.claude.com/docs/en/
    env-vars, claude-directory)."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def claude_json_path() -> Path:
    """Claude Code's own file with the user-scope and local-scope servers. CLAUDE_CONFIG_DIR moves it into that
    folder (tested with claude 2.1.337, 2026-12-09); otherwise it sits in the home folder, not in ~/.claude."""
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(override) if override else Path.home()) / ".claude.json"


def claude_managed_dir() -> Path:
    """Where an organization's managed settings live (docs: code.claude.com/docs/en/managed-mcp)."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    if sys.platform == "win32":
        return Path("C:/Program Files/ClaudeCode")
    return Path("/etc/claude-code")


def _plugins_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CODE_PLUGIN_CACHE_DIR") or _claude_config_dir() / "plugins")


def _load_json(path: Path) -> Optional[dict]:
    """The file's JSON object; None if there's no such file; _Unreadable if it exists but isn't a JSON object."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, NotADirectoryError) as e:
        # Missing, unless the path runs through a file (a config folder that is a file): POSIX says
        # NotADirectoryError for that, Windows says FileNotFoundError, so look at the nearest parent that exists.
        for parent in path.parents:
            if parent.exists():
                if not parent.is_dir():
                    raise _Unreadable(f"couldn't read {path} ({parent} isn't a folder)")
                break
        else:
            if isinstance(e, NotADirectoryError):
                raise _Unreadable(f"couldn't read {path} (NotADirectoryError)")
        return None
    except (OSError, ValueError) as e:  # ValueError: not UTF-8
        raise _Unreadable(f"couldn't read {path} ({type(e).__name__})")
    try:
        data = json.loads(text)
    except ValueError:
        raise _Unreadable(f"{path} isn't valid JSON")
    if not isinstance(data, dict):
        raise _Unreadable(f"{path} isn't a JSON object")
    return data


def _member(data: dict, key: str, kind: type, where) -> object:
    """data[key] if it's a `kind` (dict or list), an empty one if the key is missing, _Unreadable if it's
    something else (null included)."""
    if key not in data:
        return kind()
    value = data[key]
    if not isinstance(value, kind):
        raise _Unreadable(f"\"{key}\" in {where} isn't a {'list' if kind is list else 'JSON object'}")
    return value


def _path_key(text) -> str:
    """A folder path as Claude Code might key it, made comparable: on Windows case and the separator don't matter."""
    text = str(text)
    if _is_windows():
        text = text.replace("\\", "/").lower()
    return text.rstrip("/\\") or text


def _folder_dirs(folder) -> List[str]:
    """The folders Claude Code might know this one as: the folder, its real path (a symlink is resolved in Claude
    Code's keys, tested 2026-12-09), and the git repo's top folder with its real path. The top is the nearest
    parent with a `.git` entry (gitutil.dot_git looks at the file system only; no git runs)."""
    base = Path(folder).absolute() if folder else Path.cwd()
    found: List[str] = []
    for path in (base, gitutil.dot_git(base)):
        if path is None:
            continue
        for candidate in (str(path), os.path.realpath(path)):
            if _path_key(candidate) not in [_path_key(f) for f in found]:
                found.append(candidate)
    return found


def _named(servers, older: list, where: str) -> str:
    """NAME if `servers` has it. An entry under one of OLD_NAMES doesn't count as connected: it's noted in `older`
    (the first one found, with where), so callers can say "an older entry, run `mnemolith connect`"."""
    if NAME in servers:
        return NAME
    old = next((n for n in OLD_NAMES if n in servers), "")
    if old and not older:
        older.append((old, where))
    return ""


def _managed_settings_files() -> List[Path]:
    """The managed settings files, the highest precedence first: the drop-ins in managed-settings.d/*.json (merged
    alphabetically after the main file, so the last one wins), then managed-settings.json. Paths per
    code.claude.com/docs/en/managed-settings (read 2026-12-09): /Library/Application Support/ClaudeCode on macOS,
    /etc/claude-code on Linux and WSL, C:\\Program Files\\ClaudeCode on Windows."""
    base = claude_managed_dir()
    try:
        drop_ins = sorted(p for p in (base / "managed-settings.d").glob("*.json") if p.is_file())
    except OSError as e:
        raise _Unreadable(f"couldn't read {base / 'managed-settings.d'} ({type(e).__name__})")
    return [*reversed(drop_ins), base / "managed-settings.json"]


def _precedence_files(dirs: List[str], managed: bool = False) -> List[Path]:
    """Claude Code's settings files, the highest precedence first: managed, then the project's
    settings.local.json, the project's settings.json, and the user's settings.json. Source:
    code.claude.com/docs/en/settings, "Settings precedence" (read 2026-12-09): "managed settings, command line,
    project local, shared project, user"; the command line can't be read from files."""
    files = _managed_settings_files() if managed else []
    files += [Path(d) / ".claude" / "settings.local.json" for d in dirs]
    files += [Path(d) / ".claude" / "settings.json" for d in dirs]
    files.append(_claude_config_dir() / "settings.json")
    return files


def _claude_code_entry(folder) -> ClaudeCodeEntry:
    dirs = _folder_dirs(folder)
    unknown: List[str] = []
    older: list = []  # [(old name, where)]
    try:
        found = _managed(older)  # first: a managed-mcp.json takes exclusive control, so it settles the answer
    except _Undecided as e:
        return ClaudeCodeEntry("unknown", detail=str(e))
    except _Unreadable as e:
        return ClaudeCodeEntry("unknown", detail=str(e), unreadable=True)
    if found:
        return found
    path = claude_json_path()
    try:
        claude_json = _load_json(path)
    except _Unreadable as e:
        claude_json = None
        unknown.append(str(e))
    entries: dict = {}  # this folder's project entries in .claude.json
    result, projects_bad = None, ""
    for step in (lambda: _user_and_local(claude_json, path, dirs, entries, older),
                 lambda: _project_file(dirs, entries, older),
                 lambda: _plugin(dirs)):
        try:
            result = step()
        except _NoProjects as e:
            projects_bad = str(e)
            unknown.append(projects_bad)
            continue
        except _Unreadable as e:
            unknown.append(str(e))
            continue
        if result:
            break
    if result:
        if projects_bad:  # can't read this folder's disabledMcpServers, so a found entry isn't proof
            return ClaudeCodeEntry("unknown", result.where, NAME, f"{projects_bad}, so whether Mnemolith is turned "
                                   "off for this project can't be checked", unreadable=True)
        try:
            for entry in entries.values():
                if NAME in _member(entry, "disabledMcpServers", list, path):
                    return ClaudeCodeEntry("unknown", result.where, NAME, "Mnemolith may be turned off for this "
                                           f"project (it's in \"disabledMcpServers\" in {path}); found in {result.where}")
        except _Unreadable as e:
            return ClaudeCodeEntry("unknown", result.where, NAME, str(e), unreadable=True)
        return result
    name, where = older[0] if older else ("", "")
    return ClaudeCodeEntry("unknown" if unknown else "not connected", where, name, "; ".join(unknown),
                           unreadable=bool(unknown))


def _matched_entries(data, path, dirs, entries: dict) -> None:
    """Fills `entries` with this folder's project entries in .claude.json (the keys that are one of `dirs`)."""
    keys = [_path_key(d) for d in dirs]
    try:
        projects = _member(data, "projects", dict, path)
    except _Unreadable as e:
        raise _NoProjects(str(e))
    for key, entry in projects.items():
        if _path_key(key) in keys:
            if not isinstance(entry, dict):
                raise _NoProjects(f"a project entry in {path} isn't a JSON object")
            entries[key] = entry


def _user_and_local(data, path, dirs, entries: dict, older: list) -> Optional[ClaudeCodeEntry]:
    """User scope (top-level mcpServers) and local scope (projects[<folder>].mcpServers) in .claude.json. The user
    scope is settled first, but a garbled "projects" (_NoProjects) still makes the answer unknown: the folder's
    disabledMcpServers can't be read. Fills `entries`, for the approvals of a project .mcp.json."""
    if data is None:
        return None
    if _named(_member(data, "mcpServers", dict, path), older, "user"):
        _matched_entries(data, path, dirs, entries)
        return ClaudeCodeEntry("connected", "user", NAME)
    _matched_entries(data, path, dirs, entries)
    for entry in entries.values():
        if _named(_member(entry, "mcpServers", dict, path), older, "local"):
            return ClaudeCodeEntry("connected", "local", NAME)
    return None


def _flag(source: dict, key: str, label) -> Optional[bool]:
    value = source.get(key)
    if value is not None and not isinstance(value, bool):
        raise _Unreadable(f"\"{key}\" in {label} isn't true or false")
    return value


def _approved(name: str, dirs, entries: dict) -> bool:
    """Whether a project .mcp.json server is approved. Sources (code.claude.com/docs/en/settings-reference and
    /mcp, read 2026-12-09): a name in disabledMcpjsonServers in ANY honoured source rejects it; the
    enabledMcpjsonServers lists of the honoured sources combine; enableAllProjectMcpServers: in a trusted folder
    the highest-precedence source that sets it decides, in an untrusted one a true in any honoured source is
    enough. Honoured: managed settings (and drop-ins), the user's settings.json, the untracked
    .claude/settings.local.json, and, only when the folder is trusted (hasTrustDialogAccepted in the project's
    entry), the shared .claude/settings.json (skipped, not rejected, when untrusted). Not checkable without git:
    whether settings.local.json is tracked (git then applies trust to it); it's treated as honoured. The project's
    entry in .claude.json (its enabled/disabledMcpjsonServers, written by the approval prompt) has no source for
    its rank: it's one more honoured source in these rules, last in precedence."""
    trusted = any(e.get("hasTrustDialogAccepted") is True for e in entries.values())
    files = _managed_settings_files() + [Path(d) / ".claude" / "settings.local.json" for d in dirs]
    if trusted:
        files += [Path(d) / ".claude" / "settings.json" for d in dirs]
    files.append(_claude_config_dir() / "settings.json")
    sources = []
    for f in files:
        settings = _load_json(f)
        if settings is not None:
            sources.append((settings, f))
    sources += [(e, "the project entry in .claude.json") for e in entries.values()]
    enabled, flags = False, []
    for source, label in sources:
        if name in _member(source, "disabledMcpjsonServers", list, label):
            return False
        enabled = enabled or name in _member(source, "enabledMcpjsonServers", list, label)
        flag = _flag(source, "enableAllProjectMcpServers", label)
        if flag is not None:
            flags.append(flag)
    if enabled:
        return True
    if not flags:
        return False
    return flags[0] if trusted else any(flags)


def _project_file(dirs, entries: dict, older: list) -> Optional[ClaudeCodeEntry]:
    """A .mcp.json in the project, counted only when it's approved (_approved)."""
    for d in dirs:
        mcp = Path(d) / ".mcp.json"
        data = _load_json(mcp)
        if data is None:
            continue
        servers = _member(data, "mcpServers", dict, mcp)
        name = NAME if NAME in servers else next((n for n in OLD_NAMES if n in servers), "")
        if name and _approved(name, dirs, entries):
            if _named(servers, older, "project .mcp.json"):
                return ClaudeCodeEntry("connected", "project .mcp.json", NAME)
    return None


def _managed(older: list) -> Optional[ClaudeCodeEntry]:
    """managed-mcp.json takes exclusive control of MCP servers when it exists (docs: code.claude.com/docs/en/
    managed-mcp), so one that doesn't list Mnemolith may keep every other entry from loading: unknown, not
    connected and not "not connected". Missing: None."""
    path = claude_managed_dir() / "managed-mcp.json"
    data = _load_json(path)
    if data is None:
        return None
    if _named(_member(data, "mcpServers", dict, path), older, "managed"):
        return ClaudeCodeEntry("connected", "managed", NAME)
    raise _Undecided(f"{path} exists and doesn't list Mnemolith; a managed MCP file takes exclusive control, so "
                     "other entries may not load")


def _applies_here(record, keys: List[str], plugin_id: str) -> bool:
    """An install record of a plugin counts here when it's a user-scope install, or a project/local one for this
    project (its projectPath is one of the folders in `keys`)."""
    if not isinstance(record, dict):
        raise _Unreadable(f"an install record of {plugin_id} in installed_plugins.json isn't a JSON object")
    if record.get("scope") not in ("project", "local"):
        return True
    where = record.get("projectPath")
    if not isinstance(where, str):
        raise _Unreadable(f"the {record['scope']}-scope install of {plugin_id} has no projectPath")
    return _path_key(where) in keys


def _manifest(record) -> Optional[dict]:
    install = record.get("installPath")
    return _load_json(Path(install) / ".claude-plugin" / "plugin.json") if isinstance(install, str) else None


def _plugin_is_ours(plugin_id: str, records: list) -> bool:
    """The plugin is Mnemolith's: its id is mnemolith@<marketplace>, or an installed copy declares an
    mcpServers entry named mnemolith in its plugin.json. Another plugin's unreadable manifest is skipped."""
    if plugin_id.split("@")[0].lower() == NAME:
        return True
    for record in records:
        try:
            manifest = _manifest(record)
        except _Unreadable:
            continue
        servers = manifest.get("mcpServers") if manifest else None
        if isinstance(servers, dict) and NAME in servers:
            return True
    return False


def _plugin_default(records: list, plugin_id: str) -> bool:
    """The plugin's own defaultEnabled, from its installed plugin.json (docs: code.claude.com/docs/en/
    plugins-reference: "Defaults to true" when absent). An unreadable manifest, or a value that isn't true or
    false, is _Unreadable."""
    for record in records:
        manifest = _manifest(record)
        value = _flag(manifest, "defaultEnabled", f"the plugin.json of {plugin_id}") if manifest else None
        if value is not None:
            return value
    return True


def _plugin_enabled(plugin_id: str, dirs, records: list) -> bool:
    """enabledPlugins[id] from the highest-precedence settings file that mentions the id (managed, local, project,
    user); an id nobody mentions follows the plugin's defaultEnabled. A file we can't read, met before one that
    mentions the id, leaves it open (_Unreadable)."""
    for f in _precedence_files(dirs, managed=True):
        settings = _load_json(f)
        if settings is not None:
            plugins = _member(settings, "enabledPlugins", dict, f)
            if plugin_id in plugins:
                value = plugins[plugin_id]
                if not isinstance(value, bool):
                    raise _Unreadable(f"enabledPlugins[{plugin_id}] in {f} isn't true or false")
                return value
    return _plugin_default(records, plugin_id)


def _plugin(dirs) -> Optional[ClaudeCodeEntry]:
    """Mnemolith's Claude Code plugin brings its own server. It counts when an install applies here (_applies_here)
    and the plugin isn't turned off (_plugin_enabled)."""
    path = _plugins_dir() / "installed_plugins.json"
    data = _load_json(path)
    if data is None:
        return None
    keys = [_path_key(d) for d in dirs]
    for plugin_id, records in _member(data, "plugins", dict, path).items():
        plugin_id = str(plugin_id)
        mine = plugin_id.split("@")[0].lower() == NAME
        if not isinstance(records, list):
            if mine:
                raise _Unreadable(f"the install records of {plugin_id} in {path} aren't a list")
            continue
        here = []
        for record in records:
            try:
                if _applies_here(record, keys, plugin_id):
                    here.append(record)
            except _Unreadable:
                if mine:  # another plugin's unreadable record isn't our business
                    raise
        if here and _plugin_is_ours(plugin_id, here) and _plugin_enabled(plugin_id, dirs, here):
            return ClaudeCodeEntry("connected", f"plugin {plugin_id}", NAME)
    return None


def claude_code_entry(folder=None) -> ClaudeCodeEntry:
    """Whether Claude Code has Mnemolith for `folder` (default: the current folder), read from Claude Code's own
    files and never by running `claude` (`claude mcp get` starts the configured server, so it can start or restart
    the engine). Looks for NAME at: user and local scope in .claude.json (the folder's entry is matched by its
    real path and by its git repo's top, case- and separator-blind on Windows), a project .mcp.json that's approved,
    the managed-mcp.json, and an installed Mnemolith plugin that isn't turned off. An entry under one of
    OLD_NAMES is not "connected": the result is "not connected" with name and where set to the older entry.
    A file that exists but can't be read, parsed or understood gives "unknown", unless another place already shows
    it connected. A missing file is just "not there". Never raises, and never writes. These files are Claude
    Code's (.claude.json is internal and undocumented beyond the scope docs), so every shape is checked.
    A managed-mcp.json that doesn't list Mnemolith gives "unknown" (it takes exclusive control, so other entries
    may not load), and so does a project entry whose "disabledMcpServers" holds Mnemolith."""
    try:
        return _claude_code_entry(folder)
    except Exception as e:
        return ClaudeCodeEntry("unknown", detail=f"couldn't check Claude Code's settings ({type(e).__name__})")


def claude_code_connected() -> bool:
    return claude_code_entry().state == "connected"


def tool_state(tool: str) -> str:
    """"connected", "not connected" or "unknown" (only Claude Code can say that: its config couldn't be read)."""
    if tool == "claude-code":
        return claude_code_entry().state
    return "connected" if CHECKS[tool]() else "not connected"


def unknown_note(entry: ClaudeCodeEntry) -> str:
    """What to say when the state is "unknown": that a file couldn't be read only if one really couldn't, else
    that the files don't settle it."""
    if entry.unreadable:
        return f"Couldn't read Claude Code's settings ({entry.detail})"
    return f"Couldn't tell whether Claude Code uses Mnemolith ({entry.detail})"


def claude_code_seen(entry: ClaudeCodeEntry) -> bool:
    """Whether Claude Code looks installed from its own files (not just a `claude` command on PATH, which a
    dashboard started by Claude Desktop may not have): an entry was found, or its .claude.json or config
    folder exists."""
    try:
        return (entry.state != "not connected" or bool(entry.name) or claude_json_path().exists()
                or _claude_config_dir().is_dir())
    except OSError:
        return entry.state != "not connected"


def older_entry_note(entry: ClaudeCodeEntry) -> str:
    """"" or what to say when Claude Code has Mnemolith only under an older name."""
    if entry.state == "connected" or entry.name not in OLD_NAMES:
        return ""
    have = f"Claude Code has an older entry under the name `{entry.name}` ({entry.where})."
    if entry.where == "project .mcp.json":  # `mnemolith connect` only replaces user and local entries
        return f"{have} Remove it from this project's .mcp.json."
    if entry.where == "managed":
        return f"{have} Your organization's managed-mcp.json sets it: ask your administrator."
    return f"{have} Run `mnemolith connect claude-code` to replace it."


def connect_claude_code() -> Tuple[bool, str]:
    if not shutil.which("claude"):
        return False, ("Couldn't find the `claude` command from here (the dashboard may have been started without "
                       "it on PATH). Open a terminal and run: `mnemolith connect claude-code`")
    notes = []
    # replace any earlier registration, including those from the project's earlier names. Only `claude mcp add` and
    # `remove` run: they never start servers (tested), unlike `get`, which is why the check reads the files instead.
    before = claude_code_entry()
    if before.state != "not connected" or before.name:
        for old in (NAME, *OLD_NAMES):
            for scope in ("user", "local"):
                if _claude("mcp", "remove", old, "--scope", scope).returncode == 0 and old != NAME:
                    notes.append(f"replaced the old `{old}` entry")
    cmd = server_command()
    env_flags = [x for k, v in settings_env().items() for x in ("-e", f"{k}={v}")]
    out = _claude("mcp", "add", NAME, "--scope", "user", "-e", "MEMORY_SOURCE=claude-code", *env_flags, "--", *cmd)
    if out.returncode != 0:
        return False, f"`claude mcp add` failed: {(out.stderr or out.stdout).strip()}"
    notes.append(add_instructions(claude_instructions_file()))
    return True, "Claude Code: connected for all projects (" + "; ".join(notes) + ")."


def _still_there(entry: ClaudeCodeEntry, on_path: bool) -> str:
    """Why Disconnect couldn't finish: what remains, by where it comes from, and what to do about it. "" if
    nothing does."""
    if entry.state == "unknown":
        return f"couldn't check that nothing is left ({entry.detail})"
    if not entry.name:
        return ""
    name, where = entry.name, entry.where
    if where.startswith("plugin"):
        return (f"it's still there through the Claude Code plugin ({where.split(' ', 1)[1]}): turn the plugin off or "
                "uninstall it in Claude Code (the /plugin menu)")
    if where == "managed":
        return f"your organization's managed-mcp.json adds it: ask your administrator"
    if where == "project .mcp.json":
        return f"this project's .mcp.json lists it as `{name}`: remove it from that file"
    scope = "user" if where == "user" else "local"
    return (f"the `{name}` entry is still in {where} scope: run `claude mcp remove {name} --scope {scope}` yourself"
            + ("" if on_path else " (there's no `claude` command on PATH, so Mnemolith couldn't)"))


def disconnect_claude_code() -> Tuple[bool, str]:
    notes = []
    on_path = bool(shutil.which("claude"))
    if on_path:
        removed = [scope for name in (NAME, *OLD_NAMES) for scope in ("user", "local")
                   if _claude("mcp", "remove", name, "--scope", scope).returncode == 0]
        if removed:
            notes.append("removed the MCP server")
    if remove_instructions(claude_instructions_file()):
        notes.append(f"removed our section from {claude_instructions_file()}")
    left = _still_there(claude_code_entry(), on_path)  # from the files, whether or not `claude` is on PATH
    if left:
        return False, "Claude Code: not fully disconnected" + (f" ({'; '.join(notes)})" if notes else "") + f": {left}."
    return True, "Claude Code: disconnected" + (f" ({'; '.join(notes)})." if notes else " (it wasn't connected).")


# ---------- Cursor ----------

def _server_entry(source: str, workspace_var: str = "") -> dict:
    cmd = server_command()
    env = {"MEMORY_SOURCE": source, **settings_env()}
    if workspace_var:
        env["MNEMOLITH_REPO"] = workspace_var  # tells the server which project folder is open
    return {"command": cmd[0], "args": cmd[1:], "env": env}


def _read_json(path: Path):
    """(data, error): the config as a dict, {} if the file is missing or empty."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}, None
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError as e:
        return None, str(e)
    return (data, None) if isinstance(data, dict) else (None, "the file isn't a JSON object")


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".mnemolith-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _connect_json(path: Path, entry: dict, label: str, done_message: str) -> Tuple[bool, str]:
    data, error = _read_json(path)
    if data is None:
        return False, (f"Couldn't read {path} ({error}). Fix it, or add this under \"mcpServers\" yourself:\n"
                       + json.dumps({NAME: entry}, indent=2))
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        return False, f"{label}: \"mcpServers\" in {path} isn't an object. Fix it, then try again."
    for old in OLD_NAMES:
        servers.pop(old, None)  # replaced by the entry below
    servers[NAME] = entry
    _write_json(path, data)
    return True, done_message


def _disconnect_json(path: Path, label: str, restart: str) -> Tuple[bool, str]:
    if not path.exists():
        return True, f"{label}: disconnected (it wasn't connected)."
    data, error = _read_json(path)
    if data is None:
        return False, f"{label}: couldn't read {path} ({error}). Remove the \"{NAME}\" entry yourself."
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or not any(n in servers for n in (NAME, *OLD_NAMES)):
        return True, f"{label}: disconnected (it wasn't connected)."
    for n in (NAME, *OLD_NAMES):
        servers.pop(n, None)
    _write_json(path, data)
    return True, f"{label}: disconnected ({path}). {restart}"


def _json_connected(path: Path) -> bool:
    data, _ = _read_json(path)
    return bool(data) and isinstance(data.get("mcpServers"), dict) and NAME in data["mcpServers"]


def connect_cursor() -> Tuple[bool, str]:
    path = cursor_config()
    return _connect_json(path, _server_entry("cursor", "${workspaceFolder}"), "Cursor",
                         f"Cursor: connected for all projects ({path}). Restart Cursor to pick it up.")


def disconnect_cursor() -> Tuple[bool, str]:
    return _disconnect_json(cursor_config(), "Cursor", "Restart Cursor to pick it up.")


def cursor_connected() -> bool:
    return _json_connected(cursor_config())


# ---------- Claude Desktop ----------

def _desktop_entry(folder: str = "") -> dict:
    """Claude Desktop isn't opened in a folder, so its entry names one: the project folder chosen at setup
    (the project is named after it, like any other), or by default the home folder, project "claude-desktop"."""
    if folder:
        return _server_entry("claude-desktop", folder)
    entry = _server_entry("claude-desktop", str(Path.home()))
    entry["env"]["MNEMOLITH_PROJECT"] = DESKTOP_PROJECT
    return entry


def _desktop_env() -> dict:
    """The env of Claude Desktop's current Mnemolith entry, or {} if it has none."""
    data, _ = _read_json(claude_desktop_config())
    try:
        env = data["mcpServers"][NAME].get("env") or {}
        return env if isinstance(env, dict) else {}
    except (KeyError, TypeError, AttributeError):
        return {}


EXTENSION_SUFFIX = ".mnemolith"  # Desktop's id for our extension: "local.mcpb.<author>.mnemolith" when installed
# from a .mcpb file (a directory listing would use another prefix, so only the end is matched)


def claude_desktop_extension() -> Optional[dict]:
    """Whether Claude Desktop has the Mnemolith extension installed, read from Desktop's own files next to
    claude_desktop_config.json (its "userData" folder): extensions-installations.json lists installed extensions
    under "extensions" by id, and "Claude Extensions Settings/<id>.json" holds "isEnabled" and "userConfig"
    (our "folder"). These files are Desktop's, undocumented, read on macOS (Claude Desktop, 2026-12-09); the
    Windows location (%APPDATA%\\Claude, from claude_desktop_config) is unverified.

    None: no sign of the extension (no list, or it doesn't hold ours). Otherwise {"installed", "enabled",
    "folder", "id"}: installed True when listed; enabled True/False from "isEnabled" (False with no settings file:
    Desktop doesn't start an extension that was never set up), None when the settings file can't be read.
    When the list itself can't be read (unreadable, not JSON, an odd shape), installed is None: unknown. Callers
    treat unknown as "maybe installed" where a second connection is at stake (connect refuses, the dashboard
    offers no Connect) and as "not installed" where answering matters more (the old entry's tools still work).
    Never raises."""
    try:
        user_data = claude_desktop_config().parent
        listing = user_data / "extensions-installations.json"
        try:
            text = listing.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError):
            return {"installed": None, "enabled": None, "folder": "", "id": ""}
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("extensions", {}), dict):
            return {"installed": None, "enabled": None, "folder": "", "id": ""}
        ours = sorted(k for k in data.get("extensions", {}) if isinstance(k, str) and k.endswith(EXTENSION_SUFFIX))
        if not ours:
            return None
        # Every installation of ours counts (say, one from a .mcpb file and one from a directory): an enabled one
        # wins, then one whose state can't be read, and only when all are turned off is the extension "off".
        rank = {True: 0, None: 1, False: 2}
        return min((_installation(user_data, ext_id) for ext_id in ours), key=lambda f: rank[f["enabled"]])
    except Exception:
        return {"installed": None, "enabled": None, "folder": "", "id": ""}


def _installation(user_data: Path, ext_id: str) -> dict:
    """One installed extension's state, from "Claude Extensions Settings/<id>.json" (see claude_desktop_extension)."""
    found = {"installed": True, "enabled": None, "folder": "", "id": ext_id}
    settings = user_data / "Claude Extensions Settings" / f"{ext_id}.json"
    try:
        values = json.loads(settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        found["enabled"] = False
        return found
    except (OSError, ValueError):
        return found
    if isinstance(values, dict):
        if isinstance(values.get("isEnabled"), bool):
            found["enabled"] = values["isEnabled"]
        user_config = values.get("userConfig")
        if isinstance(user_config, dict) and isinstance(user_config.get("folder"), str):
            found["folder"] = user_config["folder"]
    return found


def desktop_extension_refusal(ext: Optional[dict] = None) -> str:
    """Why Mnemolith won't add its own Claude Desktop entry: the extension is installed (or can't be ruled out),
    and two entries make Claude see two memory stores. "" when there's no sign of the extension."""
    ext = claude_desktop_extension() if ext is None else ext
    if not ext:
        return ""
    two = "A second connection would make Claude see two separate memory stores."
    if ext["installed"] is None:
        return (f"Claude Desktop: not connected here. Mnemolith couldn't read Claude Desktop's list of extensions "
                f"({claude_desktop_config().parent / 'extensions-installations.json'}) to check whether the "
                f"Mnemolith extension is installed. {two} Check Claude Desktop's settings, under Extensions.")
    if ext["enabled"] is False:
        return ("Claude Desktop: not connected here, because the Mnemolith extension is installed in Claude Desktop "
                f"(turned off). {two} Turn the extension on in Claude Desktop's settings, under Extensions, or "
                "remove it there first if you want this kind of connection instead.")
    where = f" for the folder {ext['folder']}" if ext["folder"] else ""
    return (f"Claude Desktop: not connected here, because Claude Desktop already uses the Mnemolith extension{where}. "
            f"{two} To use a different folder, change it in the extension's settings in Claude Desktop.")


def connect_claude_desktop(folder: str = "") -> Tuple[bool, str]:
    """Connects Claude Desktop. With `folder`, its memories belong to that folder's project: the folder is added
    to Mnemolith like `mnemolith add` (which refuses a different folder with the same name) and becomes the root
    its links are relative to. Without one, a reconnect keeps the folder and project the entry already has; only
    a new entry gets the default (the home folder, project "claude-desktop").
    Refused while the Mnemolith extension is installed in Claude Desktop (desktop_extension_refusal): that covers
    the dashboard, `mnemolith connect claude-desktop` and setup."""
    refusal = desktop_extension_refusal()
    if refusal:
        return False, refusal
    path = claude_desktop_config()
    if not folder:
        old = _desktop_env()
        if old.get("MNEMOLITH_REPO") and not old.get("MNEMOLITH_PROJECT"):
            kept = old["MNEMOLITH_REPO"]
            return _connect_json(path, _desktop_entry(kept), "Claude Desktop",
                                 f"Claude Desktop: connected ({path}). Quit and reopen Claude Desktop to pick it up. "
                                 f"Its memories go in the project \"{Path(kept).name}\", and can be tied to any "
                                 f"file in {kept}.")
        entry = _desktop_entry()
        if old.get("MNEMOLITH_REPO"):
            entry["env"]["MNEMOLITH_REPO"] = old["MNEMOLITH_REPO"]
        if old.get("MNEMOLITH_PROJECT"):
            entry["env"]["MNEMOLITH_PROJECT"] = old["MNEMOLITH_PROJECT"]
        project, where = entry["env"]["MNEMOLITH_PROJECT"], entry["env"]["MNEMOLITH_REPO"]
        where = "your home folder" if where == str(Path.home()) else where
        return _connect_json(path, entry, "Claude Desktop",
                             f"Claude Desktop: connected ({path}). Quit and reopen Claude Desktop to pick it up. "
                             f"Its memories go in the project \"{project}\", and can be tied to any file in "
                             f"{where}.")
    from . import engine, repos
    try:
        engine.ensure_running()
        added = repos.add(folder)
    except repos.RepoError as e:
        return False, f"Claude Desktop: not connected. {e}"
    except Exception as e:
        return False, f"Claude Desktop: not connected. Couldn't add {folder} to Mnemolith ({e})."
    return _connect_json(path, _desktop_entry(added["path"]), "Claude Desktop",
                         f"Claude Desktop: connected ({path}). Quit and reopen Claude Desktop to pick it up. "
                         f"Its memories go in the project \"{added['name']}\", and can be tied to any file in "
                         f"{added['path']}.")


def claude_desktop_folder() -> str:
    """The folder Claude Desktop's memories belong to (its MNEMOLITH_REPO), or "" if it isn't connected."""
    data, _ = _read_json(claude_desktop_config())
    try:
        return str(data["mcpServers"][NAME]["env"].get("MNEMOLITH_REPO", ""))
    except (KeyError, TypeError, AttributeError):
        return ""


def disconnect_claude_desktop() -> Tuple[bool, str]:
    return _disconnect_json(claude_desktop_config(), "Claude Desktop", "Quit and reopen Claude Desktop to pick it up.")


def claude_desktop_connected() -> bool:
    return _json_connected(claude_desktop_config())


# ---------- Codex ----------

def _codex_block() -> str:
    cmd = server_command()
    q = json.dumps  # TOML basic strings use the same escaping as JSON strings
    return (f"[mcp_servers.{NAME}]\n"
            f"command = {q(cmd[0])}\n"
            f"args = [{', '.join(q(a) for a in cmd[1:])}]\n"
            "env = { " + ", ".join(f"{k} = {q(v)}" for k, v in {"MEMORY_SOURCE": "codex", **settings_env()}.items())
            + " }\n")


def _is_our_header(line: str, names=(NAME, *OLD_NAMES)) -> bool:
    s = line.strip().replace('"', "").replace("'", "")
    return any(s == f"[mcp_servers.{n}]" or s.startswith(f"[mcp_servers.{n}.") for n in names)


def connect_codex() -> Tuple[bool, str]:
    path = codex_config()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    body = _without_our_section(text)  # drop our old section (if any): from its header to the next table header
    new = (body + "\n\n" if body else "") + _codex_block()
    if path.exists():
        shutil.copyfile(path, path.with_name("config.toml.bak"))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("config.toml.mnemolith-tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, path)
    note = add_instructions(path.with_name("AGENTS.md"))  # Codex's instructions for every project
    return True, f"Codex: connected ({path}; {note})."


def _without_our_section(text: str) -> str:
    kept, skipping = [], False
    for line in text.splitlines():
        if line.strip().startswith("["):
            skipping = _is_our_header(line)
        if not skipping:
            kept.append(line)
    return "\n".join(kept).rstrip()


def disconnect_codex() -> Tuple[bool, str]:
    path = codex_config()
    notes = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    if any(_is_our_header(l) for l in text.splitlines()):
        shutil.copyfile(path, path.with_name("config.toml.bak"))
        body = _without_our_section(text)
        tmp = path.with_name("config.toml.mnemolith-tmp")
        tmp.write_text(body + "\n" if body else "", encoding="utf-8")
        os.replace(tmp, path)
        notes.append(f"removed the MCP server from {path}")
    if remove_instructions(path.with_name("AGENTS.md")):
        notes.append(f"removed our section from {path.with_name('AGENTS.md')}")
    return True, "Codex: disconnected" + (f" ({'; '.join(notes)})." if notes else " (it wasn't connected).")


def codex_connected() -> bool:
    try:
        return any(_is_our_header(l, (NAME,)) for l in codex_config().read_text(encoding="utf-8").splitlines())
    except OSError:
        return False


# ---------- any other MCP tool ----------

def generic_instructions() -> str:
    entry = _server_entry("your-tool-name")
    return ("For any other MCP-capable tool, add this server to its MCP config (most use this JSON shape):\n\n"
            + json.dumps({"mcpServers": {NAME: entry}}, indent=2)
            + "\n\nOr, as a single command: " + " ".join(f'"{c}"' if " " in c else c for c in server_command())
            + "\nRun the tool from your project folder, or set MNEMOLITH_REPO to the project's path.")


CONNECTORS = {"claude-code": connect_claude_code, "claude-desktop": connect_claude_desktop,
              "cursor": connect_cursor, "codex": connect_codex}
DISCONNECTORS = {"claude-code": disconnect_claude_code, "claude-desktop": disconnect_claude_desktop,
                 "cursor": disconnect_cursor, "codex": disconnect_codex}
LABELS = {"claude-code": "Claude Code", "claude-desktop": "Claude Desktop", "cursor": "Cursor", "codex": "Codex"}
CHECKS = {"claude-code": claude_code_connected, "claude-desktop": claude_desktop_connected,
          "cursor": cursor_connected, "codex": codex_connected}


def refresh_instructions() -> List[str]:
    """Rewrites our instruction section for the tools that have one (after Mender is turned on or off)."""
    done = []
    for path in (claude_instructions_file(), codex_config().with_name("AGENTS.md")):
        try:
            if path.exists() and INSTR_START in path.read_text(encoding="utf-8"):
                add_instructions(path)
                done.append(str(path))
        except OSError:
            pass
    return done
