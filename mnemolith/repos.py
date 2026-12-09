"""
Finding and adding the project folders whose memories Mnemolith manages: git repos, or any plain folder.
Discovery only looks for git repos; any folder can be added by its path or with the folder picker.

Adding a repo just records where it lives (mnemolith:repo:<project> -> folder), which lets the dashboard check
its memories' files from anywhere. Nothing is read from the repo beyond git metadata; nothing leaves the machine.
"""
import os
import platform
import re
import subprocess
import time
from pathlib import Path
from typing import List, Optional

from . import gitutil, server

# Where people usually keep code. Only these are searched, a few levels deep, and only when asked.
SEARCH_ROOTS = ["Desktop", "Documents", "Projects", "projects", "Developer", "dev", "code", "Code", "src",
                "repos", "git", "GitHub", "workspace", "work", "Sites"]
SKIP = {"node_modules", "Library", "Applications", "venv", ".venv", "env", "__pycache__", "build", "dist", "target",
        "vendor", "Pods", "DerivedData", ".Trash", "Pictures", "Music", "Movies", "Downloads"}
MAX_DEPTH = 4
MAX_RESULTS = 300
TIME_BUDGET = 3.0  # seconds; a huge Documents folder shouldn't make the dashboard hang


class RepoError(Exception):
    pass


def git_top(path: Path) -> Optional[Path]:
    """The repo's top folder if path is inside a git repo, else None."""
    return gitutil.repo_top(path)


def github_remote(path: Path) -> Optional[str]:
    """"owner/repo" if the repo's origin is on GitHub (read from local git config, no network), else None."""
    try:
        out = gitutil.run(path, "config", "--get", "remote.origin.url", capture_output=True, text=True, timeout=5,
                          encoding="utf-8")
    except (OSError, subprocess.SubprocessError):
        return None
    return github_slug(out.stdout.strip())


# The host must be github.com itself: https://[user@]github.com/o/n, ssh://git@github.com[:port]/o/n or
# git@github.com:o/n. Not evil.com/github.com/o/n, not evilgithub.com/o/n.
_GITHUB = re.compile(r"^(?:https?://(?:[^@/\s]+@)?github\.com(?::\d+)?/|ssh://git@github\.com(?::\d+)?/|git@github\.com:)"
                     r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", re.IGNORECASE)


def github_slug(url: str) -> Optional[str]:
    """"owner/name" for a remote URL on github.com, else None."""
    m = _GITHUB.match(url)
    if not m or any(part.strip(".") == "" for part in m.groups()):  # no "." or ".." as an owner or a name
        return None
    return f"{m.group(1)}/{m.group(2)}"


def discover() -> List[dict]:
    """Git repos in the usual code folders under your home folder, newest first."""
    home = Path.home()
    roots = [home / r for r in SEARCH_ROOTS if (home / r).is_dir()]
    found, seen = [], set()
    deadline = time.monotonic() + TIME_BUDGET

    def walk(folder: Path, depth: int) -> None:
        if depth > MAX_DEPTH or len(found) >= MAX_RESULTS or time.monotonic() > deadline:
            return
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return  # no permission (e.g. macOS-protected folders); skip quietly
        if any(e.name == ".git" for e in entries):
            real = folder.resolve()
            if real not in seen:
                seen.add(real)
                try:
                    modified = (folder / ".git").stat().st_mtime
                except OSError:
                    modified = 0
                found.append({"path": str(folder), "modified": modified})
            return  # don't look for repos inside a repo
        for e in entries:
            if e.is_dir(follow_symlinks=False) and not e.name.startswith(".") and e.name not in SKIP:
                walk(Path(e.path), depth + 1)

    for root in roots:
        walk(root, 1)
    found.sort(key=lambda r: -r["modified"])
    for r in found:
        r["name"] = Path(r["path"]).name
        r["github"] = github_remote(Path(r["path"]))
    return found


def add(path: str) -> dict:
    """Adds a project by folder (for a git repo, any folder inside it works). Returns {name, path, github}."""
    folder = Path(path).expanduser()
    if not folder.is_dir():
        raise RepoError(f"There's no folder at {path}.")
    # A git repo is added by its top folder (so memories match from any subfolder). A plain folder works too:
    # file fingerprints don't need git, and the AI tools treat a non-git folder as a project named after it.
    top = git_top(folder) or folder.resolve()
    name = top.name
    existing = server.db().get(server.REPO_KEY + name)
    if existing and Path(existing).resolve() != top.resolve() and Path(existing).is_dir():
        raise RepoError(f"Another folder with the same name, {name}, is already added ({existing}). "
                        f"Projects are named after their folder, so rename one of them to keep both.")
    server.db().set(server.REPO_KEY + name, str(top))
    server.db().set(HIDDEN_KEY + name, "")  # adding a removed project back shows it again
    server.db().set(server.AUTO_KEY + name, "")  # added on purpose: its subfolders now belong to it
    return {"name": name, "path": str(top), "github": github_remote(top)}


HIDDEN_KEY = "mnemolith:removed:"  # mnemolith:removed:<project> -> when it was removed from the dashboard (ms)


def remove(name: str) -> None:
    """Forgets where a repo lives and hides the project from the dashboard. Memories are never deleted."""
    import time
    server.db().set(server.REPO_KEY + name, "")  # the engine has no DEL; an empty value means "not set"
    server.db().set(HIDDEN_KEY + name, str(int(time.time() * 1000)))


def pick_folder() -> Optional[str]:
    """Opens this computer's own folder picker and returns the chosen path, or None if cancelled.
    Raises RepoError if there's no picker available (then the user can type a path instead)."""
    system = platform.system()
    if system == "Darwin":
        # "tell me to activate" brings the picker to the front without asking to control another app
        script = ('tell me to activate\n'
                  'POSIX path of (choose folder with prompt "Choose a project folder to add to Mnemolith")')
        cmd = ["osascript", "-e", script]
    elif system == "Windows":
        # PowerShell writes in the console's code page unless told otherwise; the path is read back as UTF-8. With no
        # console (started windowless) setting it can fail: the try keeps the picker working, and a name that then
        # doesn't read as UTF-8 is refused below rather than guessed.
        ps = ("try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}; "
              "Add-Type -AssemblyName System.Windows.Forms; $d = New-Object System.Windows.Forms.FolderBrowserDialog; "
              "$d.Description = 'Choose a project folder to add to Mnemolith'; "
              "if ($d.ShowDialog() -eq 'OK') { $d.SelectedPath }")
        cmd = ["powershell", "-NoProfile", "-Command", ps]
    else:
        cmd = ["zenity", "--file-selection", "--directory", "--title=Choose a project folder to add to Mnemolith"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise RepoError("This computer can't open a folder chooser here. Paste the folder's location instead.")
    except subprocess.TimeoutExpired:
        return None
    if out.returncode != 0:  # cancelled
        return None
    chosen = out.stdout.strip().lstrip("﻿").strip()  # a byte-order mark some shells put first
    if "�" in chosen:  # it didn't read as UTF-8: a guessed path must never be added (or written to)
        raise RepoError("The folder's name couldn't be read from the folder chooser. Paste the folder's location "
                        "instead.")
    return (chosen.rstrip("/\\") or chosen) or None
