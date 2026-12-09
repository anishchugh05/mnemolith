"""Registering Mnemolith with AI coding tools, so they start its MCP server on their own."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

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


def connect_claude_code() -> Tuple[bool, str]:
    if not shutil.which("claude"):
        return False, "Claude Code isn't installed (no `claude` command found)."
    notes = []
    # replace any earlier registration, including those from the project's earlier names
    for old in (NAME, *OLD_NAMES):
        if _claude("mcp", "get", old).returncode == 0:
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


def disconnect_claude_code() -> Tuple[bool, str]:
    notes = []
    if shutil.which("claude"):
        removed = [scope for name in (NAME, *OLD_NAMES) for scope in ("user", "local")
                   if _claude("mcp", "remove", name, "--scope", scope).returncode == 0]
        if removed:
            notes.append("removed the MCP server")
        if _claude("mcp", "get", NAME).returncode == 0:
            return False, "Claude Code: couldn't remove it. Run `claude mcp remove mnemolith` yourself."
    if remove_instructions(claude_instructions_file()):
        notes.append(f"removed our section from {claude_instructions_file()}")
    return True, "Claude Code: disconnected" + (f" ({'; '.join(notes)})." if notes else " (it wasn't connected).")


def claude_code_connected() -> bool:
    return bool(shutil.which("claude")) and _claude("mcp", "get", NAME).returncode == 0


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
