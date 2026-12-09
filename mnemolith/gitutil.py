"""
The one way Mnemolith runs git. Every git call goes through run(), which never starts a git process for a folder
with no `.git` above it, or when git isn't usable on this computer. Those folders work as plain folders.

Why: on a Mac without Apple's developer tools, /usr/bin/git is a stub, and running it shows a dialog asking to
install them. Someone using Mnemolith from Claude Desktop in a folder of documents must never see that.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional


class NoGit(FileNotFoundError):
    """Raised by run() instead of running git: not in a git repo, or git isn't usable. It's an OSError, the same
    as when git isn't installed, so callers that already handle a missing git handle this too."""


# On a Mac, /usr/bin/git is Apple's shim: it runs the git inside the active developer directory, chosen by
# DEVELOPER_DIR, else by `xcode-select --switch` (this link), else Xcode or the Command Line Tools if installed
# (man xcode-select: ENVIRONMENT, FILES). With none of them, running it shows the install dialog.
APPLE_SHIM = "/usr/bin/git"
APPLE_LINK = Path("/var/db/xcode_select_link")
APPLE_DEFAULTS = [Path("/Applications/Xcode.app/Contents/Developer"), Path("/Library/Developer/CommandLineTools")]

_usable = None  # worked out once per process (tests reset it)


def dot_git(folder) -> Optional[Path]:
    """The nearest folder at or above `folder` that has a `.git` entry (a folder, or a file in worktrees and
    submodules), else None. Looks only at the file system; runs nothing."""
    try:
        here = Path(folder).absolute()
    except OSError:
        return None
    chains = [here]
    try:
        real = here.resolve()  # git works from the real folder; a symlinked one may have a different parent chain
        if real != here:
            chains.append(real)
    except (OSError, RuntimeError):
        pass
    for start in chains:
        for p in (start, *start.parents):
            try:
                if (p / ".git").exists():
                    return p
            except OSError:
                continue
    return None


def _real_path(path: str) -> str:
    return Path(os.path.realpath(path)).as_posix()


def _apple_developer_dirs() -> List[Path]:
    """Where the Mac's git shim would look for the real git, in its order."""
    chosen = os.environ.get("DEVELOPER_DIR")
    if chosen:  # an Xcode app or its Developer folder (man xcode-select: ENVIRONMENT)
        return [Path(chosen), Path(chosen) / "Contents" / "Developer"]
    try:
        if APPLE_LINK.exists():
            return [APPLE_LINK.resolve()]
    except OSError:
        pass
    return list(APPLE_DEFAULTS)


def _apple_tools_installed() -> bool:
    """Whether the Mac's git shim has a real git to run: a file check only. `xcode-select -p` isn't used, because
    its man page doesn't say it never asks to install the tools."""
    for folder in _apple_developer_dirs():
        try:
            if (folder / "usr" / "bin" / "git").is_file():
                return True
        except OSError:
            continue
    return False


def _check() -> bool:
    found = shutil.which("git")
    if not found:
        return False
    if sys.platform == "darwin" and _real_path(found) == APPLE_SHIM:
        return _apple_tools_installed()
    return True  # Homebrew's or another real git on a Mac; git on Windows and Linux as found


def usable() -> bool:
    """Whether git can be run here without anything popping up. Worked out once per process, without running
    anything."""
    global _usable
    if _usable is None:
        _usable = _check()
    return _usable


def blocked(folder) -> bool:
    """Whether `folder` is in a git repo but git can't be used on this computer, so it works as a plain folder:
    git-only features (team memory, Mender's old versions) are off. Runs nothing."""
    return dot_git(folder) is not None and not usable()


def run(cwd, *args: str, **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run(["git", *args], cwd=cwd, **kwargs), only when cwd is inside a git repo and git is usable;
    otherwise raises NoGit (an OSError) without running anything."""
    if dot_git(cwd) is None:
        raise NoGit(f"{cwd} isn't in a git repo")
    if not usable():
        raise NoGit("git isn't usable on this computer")
    return subprocess.run(["git", *args], cwd=cwd, **kwargs)


def repo_top(folder) -> Optional[Path]:
    """The top folder of the git repo `folder` is in, or None: not in a repo, no usable git, or git failed."""
    try:
        out = run(folder, "rev-parse", "--show-toplevel", capture_output=True, text=True, timeout=5, encoding="utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):  # a path that isn't UTF-8: never guessed
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
