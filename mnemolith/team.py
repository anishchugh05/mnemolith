"""
Team memory: memories a whole team shares, kept as plain files in the repo.

  .mnemolith/team/README.md           what this folder is, for people who find it
  .mnemolith/team/memories/<name>.md  one memory per file

The files are the only copy. Nothing about team memories is stored in the engine, so they follow git: a branch,
a merge or a pull changes what the team knows, and every change is reviewed like code. Mnemolith only reads and
writes these files; it never commits.

A memory file is a short header, then the fact:

  ---
  mnemolith: 1
  status: active
  author: Sam Lee
  created: 2026-11-09
  files:
    - package.json@3f2a9c1b04de
  ---
  We use pnpm, not npm.

Each linked file carries a fingerprint of its contents from when the memory was last confirmed. When the file
no longer matches, the memory shows up as possibly outdated, for everyone, until someone confirms or fixes it.

Reading a repo's team memories is opt-in per person (`mnemolith team init`), because they are text written by
other people that goes straight to your AI tool.
"""
import hashlib
import json
import os
import re
import stat
import contextvars
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import config, gitutil, hints, server

FORMAT = 1  # the `mnemolith:` number in each file; raised if the format ever changes incompatibly
FOLDER = ".mnemolith/team"
PREFIX = "team:"  # how a team memory's id looks to the AI: team:<file name without .md>
MAX_TEXT = 2000  # the most one team memory may hold, the same limit as a personal memory (server.MAX_FACT)


def _too_long(text: str) -> Optional[str]:
    """Why a memory's wording is too long, or None. Counted the way the dashboard counts: runs of spaces as one."""
    size = len(" ".join(text.split()))
    if size <= MAX_TEXT:
        return None
    return (f"That's {size:,} characters, too long for one memory (the limit is {MAX_TEXT:,}). Split it into separate "
            f"facts, or keep it short and link the file that holds the details.")
MAX_CACHED = 3000
NAME = re.compile(r"^[\w][\w.-]*$")

README = """# Team memory

This folder is your team's shared memory for AI coding tools, managed by [Mnemolith](https://mnemolith.dev/).

Each file in `memories/` is one fact about this project that everyone's AI tool should know: a convention,
a setup step, a decision and the reason for it. They are plain text, so you can read, edit and review them
like any other file in the repo.

- **Everyone who can see this repo can see these files.** Never put passwords, keys or anything private here.
- To use them, install Mnemolith and run `mnemolith team init` in this repo. It only changes your own setup.
- To change a memory, edit its file. To retire one, set `status: retired` in its header.
- `mnemolith.md` at the top of the repo lists every memory in one line, for teammates and AI tools without
  Mnemolith. It's generated: `mnemolith team sync` rebuilds it after you edit a memory by hand.
- `files:` lists what a memory depends on: a file, a folder, or one part of a file (`shop/api.py#product`). When one changes, Mnemolith shows the memory as possibly
  outdated until someone runs `mnemolith team confirm <name>` or fixes it.
- Mnemolith never commits. Changes here are yours to commit and review.
"""


class TeamError(Exception):
    pass


@dataclass
class Memory:
    name: str
    path: Path
    text: str
    meta: Dict[str, str] = field(default_factory=dict)  # header lines other than files, in the file's order
    files: List[Tuple[str, str]] = field(default_factory=list)  # (repo-relative path, fingerprint or "")
    problem: str = ""  # why this file can't be used as it is (a hand edit broke it), in words for the user
    note: str = field(default="", compare=False)  # said once to the user (links promote left out); never written

    @property
    def id(self) -> str:
        return PREFIX + self.name

    @property
    def status(self) -> str:
        return (self.meta.get("status") or "active").strip().lower()

    @property
    def version(self) -> int:
        try:
            return int(self.meta.get("mnemolith", FORMAT))
        except ValueError:
            return FORMAT

    @property
    def readable(self) -> bool:
        return self.version <= FORMAT

    @property
    def one_line(self) -> str:
        """The memory on one line, as AI tools and the dashboard see it. A file written by hand past the limit is
        cut visibly, never silently."""
        flat = " ".join(self.text.split())
        return flat if len(flat) <= MAX_TEXT else flat[:MAX_TEXT].rstrip() + f"… (cut: the full text is in {self.name}.md)"


# ---------- the files ----------

def folder(root: Path) -> Path:
    return root / FOLDER


def exists(root: Path) -> bool:
    """Whether this repo has a team memory that can be used here: never when git can't be used on this computer
    (gitutil.blocked), because team memory is kept and shared through git."""
    return folder(root).is_dir() and not gitutil.blocked(root)


def needs_git(root: Path) -> bool:
    """This person uses the repo's team memory, but git can't be used on this computer, so it's off (see exists)."""
    return folder(root).is_dir() and _key(root) in config.team_repos() and gitutil.blocked(root)


def _unquote(value: str) -> str:
    value = value.strip()
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'" else value


FINGERPRINT = re.compile(r"^(?:c[0-9]+-)?[0-9a-f]{12}$")  # a document's content fingerprint has a marker (_file_print)


def _file_entry(item: str) -> Tuple[str, str]:
    """"shop/a.py@3f2a9c1b04de" -> ("shop/a.py", "3f2a9c1b04de"). Only a real fingerprint after the last @ counts,
    so a path with an @ of its own (packages/@acme/ui/button.js) stays whole."""
    item = _unquote(item)
    path, at, last = item.rpartition("@")
    if not at or not FINGERPRINT.match(last.strip()):
        path, last = item, ""
    return path.strip().removeprefix("./"), last.strip()


def parse(raw: str) -> Tuple[Dict[str, str], List[Tuple[str, str]], str]:
    """A memory file's text -> (header, linked files, the fact). Forgiving, because people edit these by hand:
    a file with no header at all is just a fact."""
    raw = raw.replace("\r\n", "\n").lstrip("﻿")
    if not raw.startswith("---\n"):
        return {}, [], raw.strip()
    end = raw.find("\n---", 3)
    if end == -1:
        return {}, [], raw.strip()
    meta: Dict[str, str] = {}
    files: List[Tuple[str, str]] = []
    in_files = False
    for line in raw[4:end].split("\n"):
        item = re.match(r"^\s*-\s+(.+)$", line)
        if in_files and item:
            files.append(_file_entry(item.group(1)))
            continue
        pair = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if not pair:
            continue
        key, value = pair.group(1).lower(), pair.group(2).strip()
        in_files = key == "files"
        if in_files:
            if value.startswith("["):  # files: [a.py, b.yml]
                files += [_file_entry(v) for v in value.strip("[]").split(",") if v.strip()]
        else:
            meta[key] = _unquote(value)
    body = raw[end + 4:]
    return meta, [f for f in files if f[0]], body.split("\n", 1)[1].strip() if "\n" in body else ""


STATUSES = ("active", "retired", "replaced")


def problem_in(raw: str, meta: Dict[str, str]) -> str:
    """What's wrong with a memory file that a hand edit broke, or "" if it's fine. A broken file is held back
    from AI tools and shown to the user, instead of being fed to the AI as if it were a fact."""
    raw = raw.replace("\r\n", "\n").lstrip("\ufeff")
    if raw.startswith("---\n") and raw.find("\n---", 3) == -1:
        return "its header is never closed: the second --- line is missing"
    status = (meta.get("status") or "active").strip().lower()
    if status not in STATUSES:
        return f"its status is '{status}', which isn't active or retired"
    return ""


def render(mem: Memory) -> str:
    lines = ["---"] + [f"{key}: {value}" for key, value in mem.meta.items()]
    if mem.files:
        lines += ["files:"] + [f"  - {path}@{fp}" if fp else f"  - {path}" for path, fp in mem.files]
    return "\n".join(lines + ["---", mem.text.strip(), ""])


def load(root: Path) -> List[Memory]:
    """Every memory file in the repo's team folder, by name. Unreadable files are skipped."""
    found = []
    for path in sorted((folder(root) / "memories").glob("*.md")):
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta, files, text = parse(raw)
        found.append(Memory(path.stem, path, text, meta, files, problem_in(raw, meta)))
    return found


def current(root: Path) -> List[Memory]:
    """The memories recall uses: active, written in a format this version understands, and not empty."""
    return [m for m in load(root) if m.status == "active" and m.readable and not m.problem and m.text.strip()
            and not conflicted(m)]


def find(root: Path, name: str) -> Optional[Memory]:
    name = name.strip().removeprefix(PREFIX).removesuffix(".md")
    if not NAME.match(name):  # also keeps a made-up id from reaching outside the folder
        return None
    return next((m for m in load(root) if m.name == name), None)


def _write(mem: Memory) -> None:
    raw = mem.path.read_bytes().decode("utf-8", errors="replace") if mem.path.exists() else ""
    newline = "\r\n" if "\r\n" in raw else "\n"  # keep the file's own line endings, so git sees only our change
    tmp = mem.path.with_name(mem.path.name + ".mnemolith-tmp")
    with open(tmp, "w", encoding="utf-8", newline=newline) as f:
        f.write(render(mem))
    os.replace(tmp, mem.path)


# ---------- staleness ----------

def fingerprint(path: Path, stop=None) -> str:
    """A short hash of a file's contents. Windows line endings are read as plain ones first, so the same commit
    gives every teammate the same fingerprint whatever their git line-ending setting. Read in chunks; `stop`, if
    given, is asked between chunks and raises server.OutOfTime when it says so (see server.blob_hash). If `stop` is
    a server.ReadLimit (a moved-file search), the read is checked against its byte budget first and goes no further
    than the size it was allowed; a file that changed size meanwhile raises server.FileChanging (it isn't retried)."""
    return server.stat_cached("fingerprint", path, lambda: _fingerprint_now(path, stop))


def _fingerprint_now(path: Path, stop=None) -> str:
    """fingerprint without the cache: sha1 of the bytes with every CRLF read as LF, the same as
    sha1(read_bytes().replace(b"\r\n", b"\n")), with a CR at the end of one chunk held back for the next."""
    h = hashlib.sha1()
    held = b""
    with open(path, "rb") as f:
        left = None  # bytes a moved-file search allows; None: read to the end
        if isinstance(stop, server.ReadLimit):
            left = os.fstat(f.fileno()).st_size
            if not stop.spend(left):
                raise server.FileChanging(f"{path} changed size, and the search has no room to read it at its new size")
        while True:
            chunk = f.read(server.HASH_CHUNK if left is None else min(server.HASH_CHUNK, left))
            if not chunk:
                break
            if left is not None:
                left -= len(chunk)
            chunk = held + chunk
            held = b"\r" if chunk.endswith(b"\r") else b""
            h.update((chunk[:-1] if held else chunk).replace(b"\r\n", b"\n"))
            if stop is not None and stop():
                raise server.OutOfTime()
        if left is not None and (left or f.read(1)):
            raise server.FileChanging(f"{path} changed size while it was read")
    h.update(held)
    return h.hexdigest()[:12]


# Files that aren't text: documents, pictures, archives. Linked as whole files only, and searched for (when moved)
# even when they're big. Anything else with a NUL byte in its first 8 KB counts too.
BINARY_SUFFIXES = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf", ".pages",
    ".numbers", ".epub", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic",
    ".ico", ".psd", ".ai", ".sketch", ".fig", ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".mp4", ".mov", ".avi",
    ".mkv", ".webm", ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".tar", ".jar", ".war", ".whl", ".dmg",
    ".iso", ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".pyc", ".o", ".a", ".wasm", ".sqlite", ".db",
    ".parquet", ".ttf", ".otf", ".woff", ".woff2"}
BINARY_SNIFF = 8192


def is_binary(path: Path) -> bool:
    """Whether a file isn't text: a known document/binary suffix, or a NUL byte in its first 8 KB."""
    if path.suffix.lower() in BINARY_SUFFIXES:
        return True
    try:
        server.must_be_here(path)  # not downloaded: raised, so no caller goes on to read it as text
        with open(path, "rb") as f:
            return b"\0" in f.read(BINARY_SNIFF)
    except server.NotDownloaded:
        raise
    except OSError:
        return False


# Listing a project's files. In a git repo that's what git tracks or would track (`git ls-files -co
# --exclude-standard`), so build output and ignored files don't count. In a plain folder (no git repo, or no git)
# it's a walk that skips hidden entries and the usual junk folders, never follows symlinks, junctions or other
# mount points, and stops at a file count and a time budget, so a huge folder (someone's home folder) can't make a
# search hang.
SEARCH_SECONDS = 2.0  # the most a plain-folder walk may take and, counted from when the file list is in hand, the
# most one staleness check may spend comparing contents (see SearchBudget); git's listing isn't counted
_clock = time.monotonic  # what the time budgets are measured with (tests replace it)
GIT_FAILED = "git failed"  # _git_list's answer when git is there but its listing failed or was too slow


def _git_list(root: Path, under: str = ""):
    """`git ls-files -co --exclude-standard [-- under]` as a list; None when this isn't a git repo or there's no
    git; GIT_FAILED when it is a repo but git failed or was too slow."""
    try:
        out = gitutil.run(root, "ls-files", "-co", "--exclude-standard", *(["--", under] if under else []),
                          capture_output=True, text=True, timeout=10, encoding="utf-8")
        if out.returncode == 0:
            return [f for f in out.stdout.splitlines() if f]
        if server.git_top_of(root) is not None:
            return GIT_FAILED
    except (subprocess.SubprocessError, UnicodeDecodeError):  # a name that isn't UTF-8 is never guessed at
        return GIT_FAILED
    except OSError:
        pass  # no git
    return None


def _listing(root: Path, under: str = "", limit: int = 0,
             deadline: Optional[float] = None) -> Tuple[List[str], bool, bool]:
    """(files, walked, complete): the repo-relative files under `under` (all of them if ""), whether they came
    from walking a plain folder, and whether the list is whole (git's list always is). A git list isn't capped
    or filtered here; a walk stops at `limit` files (0: no cap) or at the deadline. When git fails or is too slow
    in a git repo, the answer is ([], False, False): no files, as moved_to always had."""
    listed = _git_list(root, under)
    if listed == GIT_FAILED:
        return [], False, False
    if listed is not None:
        return listed, False, True
    return _walk(root, under, limit, _clock() + SEARCH_SECONDS if deadline is None else deadline)


# Windows reparse points. Only a link is skipped: a junction or mounted folder (IO_REPARSE_TAG_MOUNT_POINT,
# 0xA0000003), a symlink (IO_REPARSE_TAG_SYMLINK, 0xA000000C) or another name surrogate (a WSL symlink, ...). Cloud
# files (IO_REPARSE_TAG_CLOUD 0x9000001A and CLOUD_1..F 0x9000x01A: "Used by the Cloud Files filter, for files
# managed by a sync engine such as Microsoft OneDrive") and every other tag are real files and folders, walked as
# usual. Microsoft, Reparse Point Tags, https://learn.microsoft.com/en-us/windows/win32/fileio/reparse-point-tags:
# "N: Name surrogate bit. If this bit is set, the file or directory represents another named entity in the system";
# and for the values Microsoft's Open Specifications, [MS-FSCC] section 2.1.2.1 "Reparse Tags". Python's os.stat
# treats exactly these as links ("passing follow_symlinks=False will disable following all name-surrogate reparse
# points"). The tag comes with the folder's listing: DirEntry.stat(follow_symlinks=False)
# "only requires a system call if follow_symlinks is True" on Windows, and CPython fills st_reparse_tag from the
# listing's dwReserved0 (DirEntry_from_find_data).
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
NAME_SURROGATE = 0x20000000
WINDOWS_WALK = os.name == "nt"


def _reparse(entry: os.DirEntry) -> Tuple[int, int]:
    """(attributes, reparse tag) of an entry, from the folder's listing; (0, 0) where there are none."""
    st = entry.stat(follow_symlinks=False)
    return getattr(st, "st_file_attributes", 0) or 0, getattr(st, "st_reparse_tag", 0) or 0


def _not_a_real_folder(entry: os.DirEntry, device: Optional[int]) -> bool:
    """Whether the walk must not go into (or list) this entry: a symlink, a Windows junction, mounted folder or
    other link-type reparse point, or a folder on another device (a mount point). A cloud file or folder (OneDrive)
    is real: it's listed and walked."""
    if entry.is_symlink():
        return True
    junction = getattr(entry, "is_junction", None)  # Python 3.12+
    if junction is not None and junction():
        return True
    try:
        if WINDOWS_WALK:
            attributes, tag = _reparse(entry)
            return bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT) and bool(tag & NAME_SURROGATE)
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return True
    return device is not None and entry.is_dir(follow_symlinks=False) and st.st_dev != device


WALK_CHECK_EVERY = 256  # entries read between two looks at the clock, inside one folder


def _walk(root: Path, under: str, limit: int, deadline: float) -> Tuple[List[str], bool, bool]:
    from .repos import SKIP  # repos imports server, which imports this module lazily
    found: List[str] = []
    start = root / under if under else root
    try:
        device = None if WINDOWS_WALK else os.stat(start).st_dev
    except OSError:
        device = None
    stack = [start]
    while stack:
        folder = stack.pop()
        entries, stopped = [], False
        try:
            # read the entries with the deadline and the file limit checked as they come, so one huge folder
            # can't hold up the walk; what was read is then sorted, the same order as before for a folder read whole
            with os.scandir(folder) as reading:
                files_here = 0
                for e in reading:
                    entries.append(e)
                    if len(entries) % WALK_CHECK_EVERY == 0 and _clock() > deadline:
                        stopped = True
                        break
                    if limit and not e.name.startswith("."):
                        try:
                            files_here += e.is_file(follow_symlinks=False)
                        except OSError:
                            pass
                        if len(found) + files_here >= limit:
                            stopped = True
                            break
        except OSError:
            continue  # unreadable (permissions): skipped quietly, as a whole, as before
        entries.sort(key=lambda e: e.name)
        subfolders = []
        for n, e in enumerate(entries, 1):
            if n % WALK_CHECK_EVERY == 0 and _clock() > deadline:
                return found, True, False
            if e.name.startswith(".") or _not_a_real_folder(e, device):
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name not in SKIP:
                        subfolders.append(Path(e.path))
                elif e.is_file(follow_symlinks=False):
                    found.append(Path(e.path).relative_to(root).as_posix())
                    if limit and len(found) >= limit:
                        return found, True, False
            except OSError:
                continue
        if stopped or _clock() > deadline:
            return found, True, False
        stack.extend(reversed(subfolders))  # depth first, in name order
    return found, True, True


def files_in(root: Path, under: str = "", limit: int = 0) -> List[str]:
    """A project's files, repo-relative: in a git repo exactly `git ls-files -co --exclude-standard` (limited to
    the folder `under` if given); in a plain folder a walk (see _listing), at most `limit` files if given."""
    return _listing(root, under, limit)[0]


MAX_FOLDER_FILES = 500  # a linked folder is fingerprinted file by file on every recall, so it has to stay small


def _folder_files(root: Path, path: str) -> Optional[List[str]]:
    """The files in a linked folder, as repo-relative paths: what git tracks or would track, so build output and
    ignored files don't count. None if there are too many to fingerprint on every recall. Unchanged from before
    folder mode: without a usable git listing (a plain folder, no git, or git failing) it's every file that isn't
    hidden, not the bounded walk, so a folder's fingerprint never changes with the upgrade.
    Raises OSError (a permission error) when any part of it can't be listed or looked at: a fingerprint of only
    the files that could be seen would read as "changed" (and an empty listing as "missing"), so _now says
    UNREADABLE instead. A file that's gone from the listing (FileNotFoundError) is left out, as before."""
    names = _git_list(root, path)
    if names is None or names == GIT_FAILED:
        names = _walk_files(root, root / path)
    names = [n for n in sorted(names) if not n.startswith(FOLDER + "/") and _is_file_or_raise(root / n)]
    return names if len(names) <= MAX_FOLDER_FILES else None


def _walk_files(root: Path, base: Path) -> List[str]:
    """Every file under `base` that isn't hidden (nor in a hidden folder), as root-relative paths, as rglob listed
    them, but raising the first error a folder gives instead of skipping that folder (rglob hides them)."""
    def fail(error: OSError):
        raise error
    out = []
    for folder, dirs, files in os.walk(base, onerror=fail):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        here = Path(folder)
        out += [(here / f).relative_to(root).as_posix() for f in files
                if not f.startswith(".") and _is_file_or_raise(here / f)]
    return out


def _is_file_or_raise(target: Path) -> bool:
    """is_file, except that an error other than "not there" is raised, not read as False."""
    try:
        return stat.S_ISREG(target.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


# A memory can depend on one part of a file instead of the whole file: "shop/api/v1.py#product" follows the
# function `product`, "README.md#Releasing" a section, "config.yml#timeout" a setting. Then only a change to that
# part flags the memory, not every edit to a big file.

_LEAD = (r"(?:(?:export|default|public|private|protected|internal|static|async|final|abstract|override|pub|def|class|"
         r"function|func|fn|fun|const|let|var|val|type|interface|struct|enum|impl|trait|module|object|namespace|"
         r"macro_rules!)\s+)+")
_NOT_A_DEFINITION = re.compile(r"^\s*(?:return|await|yield|if|elif|else|while|for|throw|raise|new|assert|print|del)\b")


def split_link(root: Path, link: str) -> Tuple[str, str]:
    """"shop/a.py#product" -> ("shop/a.py", "product"); a plain path -> (path, ""). A real file whose name
    happens to contain # stays whole. A path that can't be looked at (a permission error on a folder above it, which
    Python before 3.14 raises) is split as usual: reading it then gives server.UNREADABLE, never an error here."""
    if "#" not in link:
        return link, ""
    try:
        if (root / link).exists():
            return link, ""
    except OSError:
        pass
    path, _, name = link.rpartition("#")
    return (path, name.strip()) if path and name.strip() else (link, "")


def is_markdown(path: str) -> bool:
    """Whether a linked file is Markdown (.md, .markdown), whose fenced code blocks hold no headings."""
    return Path(path).suffix.lower() in (".md", ".markdown")


_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")


def _in_fence(lines: List[str]) -> List[bool]:
    """For each line, whether it's part of a fenced code block (CommonMark's basic rule): opened by 3+ backticks
    or tildes indented up to 3 spaces (a backtick fence's info string can't hold a backtick), closed by the same
    character, at least as many, indented up to 3 spaces, with only spaces or tabs after; an unclosed fence runs
    to the end of the file."""
    out, fence = [], ""
    for line in lines:
        if fence:
            out.append(True)
            m = _FENCE_CLOSE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = ""
            continue
        m = _FENCE_OPEN.match(line)
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence = m.group(1)
        out.append(bool(fence))
    return out


def section_text(text: str, name: str, markdown: bool = False) -> Optional[str]:
    """The part of a file called `name`: a function, class or setting (through the last line indented under it),
    or a Markdown section (through the next heading of the same level). None if the file has no such part.
    With `markdown` (the file is .md or .markdown, see is_markdown), a line in a fenced code block never starts
    or ends a section, so a `# comment` in a code sample isn't taken for a heading."""
    lines = text.replace("\r\n", "\n").split("\n")
    fenced = _in_fence(lines) if markdown else [False] * len(lines)
    word = re.escape(name)
    heading = re.compile(r"^(#{1,6})\s+" + word + r"\s*#*\s*$", re.I)
    for i, line in enumerate(lines):
        m = heading.match(line)
        if m and not fenced[i]:
            level = len(m.group(1))
            end = next((j for j in range(i + 1, len(lines))
                        if not fenced[j] and re.match(r"^#{1," + str(level) + r"}\s", lines[j])), len(lines))
            return "\n".join(l.rstrip() for l in lines[i:end]).strip()
    tries = [re.compile(r"^(\s*)" + _LEAD + r"[\w.<>\[\]*&\s]*?\b" + word + r"\b"),          # def product / class Product
             re.compile(r"^(\s*)[\"']?" + word + r"[\"']?\s*(?::|=|\+=)"),                    # timeout: 30 / "name": ... / X = 1
             re.compile(r"^(\s*)[\w<>\[\],*&\s]*?\b" + word + r"\s*\(")]                    # int product(... / product(p) {
    for pattern in tries:
        for i, line in enumerate(lines):
            m = pattern.match(line)
            if not m or _NOT_A_DEFINITION.match(line):
                continue
            indent = len(m.group(1).expandtabs(4))
            end = i + 1
            while end < len(lines):
                nxt = lines[end]
                if nxt.strip() and len(nxt.expandtabs(4)) - len(nxt.expandtabs(4).lstrip()) <= indent:
                    if nxt.strip()[0] in "})]":  # the line that closes it
                        end += 1
                    break
                end += 1
            return "\n".join(l.rstrip() for l in lines[i:end]).strip()
    return None


# Listing a text file's parts, for a person to pick one to link (the dashboard's Add a note). Every part listed is
# one section_text finds by that name, starting at the line it was listed from, so linking it links that part.
MAX_PARTS = 300
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_LEAD_AT = re.compile(r"^(\s*)" + _LEAD)
_SETTING = re.compile(r"^(\s*)[\"']?([A-Za-z_][\w.-]*)[\"']?\s*(?::|=|\+=)")
_C_STYLE = re.compile(r"^\s*[\w<>\[\],*&:]+[\s*&]+([A-Za-z_]\w*)\s*\(")
_CLASSY = {"class", "struct", "interface", "enum", "trait", "type", "object", "module", "namespace", "impl"}
_FUNCY = {"def", "function", "func", "fn", "fun", "macro_rules!"}
_BINDING = {"const", "let", "var", "val"}
_FIELD = re.compile(r"[^(=]*?\b([A-Za-z_]\w*)\s*(?:=(?!=)|;)")  # the name a field or constant is given
_NOT_SETTINGS = {"try", "else", "finally", "except", "do", "case", "default", "with", "match", "loop", "begin", "end"}


def part_kind(first_line: str) -> str:
    """What kind of part starts at this line: "section" (a Markdown heading), "class", "function", "setting", or
    "part" when the line doesn't say."""
    if _HEADING.match(first_line):
        return "section"
    lead = _LEAD_AT.match(first_line)
    if lead:
        words, rest = set(lead.group(0).split()), first_line[lead.end():]
        if words & _CLASSY:
            return "class"
        if words & _FUNCY or re.search(r"=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|\w+\s*=>)", rest):
            return "function"  # `const total = (items) => ...` too
        if _FIELD.match(rest) or words & _BINDING and "(" not in rest:
            return "setting"
        return "function" if "(" in rest else "part"
    if _SETTING.match(first_line):
        return "setting"
    if _C_STYLE.match(first_line) and first_line.rstrip().endswith(("{", ")")):
        return "function"
    return "part"


def _candidates(line: str, setting_indent: Optional[int]) -> List[str]:
    """Names a part starting at this line of code could be linked by."""
    if _NOT_A_DEFINITION.match(line):
        return []
    lead = _LEAD_AT.match(line)
    if lead:
        rest = line[lead.end():]
        assigned = _FIELD.match(rest)  # a field or constant: `Map<K, V> cache = ...` is linked as cache
        if assigned:
            return [assigned.group(1)]
        found = re.findall(r"[A-Za-z_]\w*", rest)[:1]
        before_paren = re.match(r"[^(]*?\b([A-Za-z_]\w*)\s*\(", rest)
        if before_paren:
            found.insert(0, before_paren.group(1))
        return found
    setting = _SETTING.match(line)
    if setting:
        name = setting.group(2)
        top = len(setting.group(1).expandtabs(4)) == setting_indent
        return [name] if top and name not in _NOT_SETTINGS else []
    c_style = _C_STYLE.match(line)
    if c_style and line.rstrip().endswith(("{", ")")):
        return [c_style.group(1)]
    return []


def parts_of(text: str, markdown: bool = False) -> List[dict]:
    """The parts of a text file a link can point at, in file order: [{"name", "kind", "line"}] (line counts from 1;
    kind as part_kind). For Markdown (`markdown`, see is_markdown) its headings, never one in a fenced code block;
    for other files functions, classes and top-level settings. Each one is checked against section_text: listed
    only if section_text(text, name, markdown) finds the part starting at that line, so a name that would link
    something else (an earlier match) isn't listed. Names a link can't hold ("#", ",", "@") are left out. At most
    MAX_PARTS."""
    lines = text.replace("\r\n", "\n").split("\n")
    found, seen = [], set()
    if markdown:
        fenced = _in_fence(lines)
        candidates = [(i, [m.group(2)]) for i, line in enumerate(lines)
                      if not fenced[i] for m in [_HEADING.match(line)] if m]
    else:
        first = text.lstrip()[:1]
        setting_indent = 0
        if first in "{[":  # JSON: the settings are the keys one level in
            setting_indent = next((len(m.group(1).expandtabs(4)) for line in lines
                                   for m in [_SETTING.match(line)] if m), 0)
        candidates = [(i, _candidates(line, setting_indent)) for i, line in enumerate(lines) if line.strip()]
    for i, names in candidates:
        for name in names:
            if len(found) >= MAX_PARTS:
                return found
            if not name or name != name.strip() or name in seen or any(c in name for c in "#,@"):
                continue
            part = section_text(text, name, markdown)
            if part is None or part.split("\n", 1)[0] != lines[i].strip():
                continue
            seen.add(name)
            found.append({"name": name, "kind": part_kind(lines[i]), "line": i + 1})
            break
    return found


def _section_print(text: str, name: str, markdown: bool = False) -> str:
    part = section_text(text, name, markdown)
    return "missing" if part is None else hashlib.sha1(part.encode("utf-8")).hexdigest()[:12]


def _file_print(path: Path, stop=None, like: Optional[str] = None) -> str:
    """A whole linked file's fingerprint: for a .docx or .xlsx, the hash of what it says (dochash) as "c1-" + 12
    hex, the length of the other fingerprints, so saving it again unchanged keeps it; otherwise `fingerprint`.
    `like` is the saved fingerprint this one will be compared with: if that's a byte fingerprint (no marker,
    recorded before content fingerprints), this is one too. Team memory files are never rewritten for that: a
    link gets the content fingerprint when the memory is next shared, confirmed or edited (_relink)."""
    from . import dochash
    if dochash.wanted(path, like):
        found = dochash.digest(path, stop)
        if found:
            return dochash.MARK + found[:12]
    return fingerprint(path, stop)


def as_before(path: str, saved: Optional[str]) -> bool:
    """Whether a part link's saved hash on a .docx, .xlsx or .pdf is from before their parts could be linked (no
    "c1-" marker; normally "missing", since the part was looked for in the file's decoded bytes). Such a link is
    read exactly that old way, so the upgrade flags nothing; confirming it gives it a part hash (dochash)."""
    from . import dochash
    return dochash.has_parts(path) and bool(saved) and not dochash.marked(saved)


def _part_print(target: Path, path: str, name: str, like: Optional[str] = None, stop=None) -> str:
    """The hash of the part `name` of a file: a section of a Word file, a sheet of an Excel file or a page of a PDF
    (dochash.part_hash, "c1-" + 12 hex) unless `like` was saved the old way (as_before); else the part of the text
    (_section_print)."""
    from . import dochash
    if dochash.has_parts(path) and not as_before(path, like):
        return dochash.part_hash(target, name, stop)
    server.must_be_here(target)
    return _section_print(target.read_bytes().decode("utf-8", errors="replace"), name, is_markdown(path))


def _now(root: Path, link: str, like: Optional[str] = None, changing: bool = False) -> str:
    """The fingerprint of a linked file, folder or part of a file as it is now; "missing" if it's certainly gone
    (server.absent; or, for a folder, empty or too big to follow); server.UNREADABLE if it may be there but
    couldn't be read (a permission error, a folder that can't be listed). A folder's fingerprint covers the names and contents of its files, by
    their bytes. server.NOT_DOWNLOADED for a cloud file not on this computer, or a folder holding
    one: never read. `like`: the saved fingerprint it will be compared with (see _file_print and _part_print). `changing`: a
    file that kept changing, or a PDF that couldn't be read just now, raises server.FileChanging instead."""
    try:
        path, name = split_link(root, link)
        target = root / path
        if name:
            if not target.is_file():
                return server.absent(target, root)
            if server.not_downloaded(target):
                return server.NOT_DOWNLOADED
            return _part_print(target, path, name, like)
        if target.is_file():
            return server.NOT_DOWNLOADED if server.not_downloaded(target) else _file_print(target, like=like)
        if not target.is_dir():
            return server.absent(target, root)
        names = _folder_files(root, path)
        if not names:
            try:
                with os.scandir(target) as entries:  # empty, or can't be listed (then it isn't known to be empty)
                    next(entries, None)
            except OSError:
                return server.UNREADABLE
            return "missing"
        if any(server.not_downloaded(root / file) for file in names):
            return server.NOT_DOWNLOADED  # its fingerprint would need every file's bytes
        h = hashlib.sha1()
        for file in names:
            h.update(f"{file}\0{fingerprint(root / file)}\n".encode("utf-8"))
        return h.hexdigest()[:12]
    except server.NotDownloaded:
        return server.NOT_DOWNLOADED
    except OSError as e:
        if changing and isinstance(e, server.FileChanging):
            raise
        if isinstance(e, (FileNotFoundError, NotADirectoryError)):  # gone while it was looked at
            return server.absent(root / split_link(root, link)[0], root)
        return server.UNREADABLE  # a permission error, or any other: whether it's there is unknown


MAX_MOVE_SEARCH = 4000  # files looked through when a linked file is gone, to see where it went


MAX_MOVE_SIZE = 512_000  # bigger files aren't read when looking for where a linked file went

# Where a part link went, kept in memory so a gone part isn't searched for on every recall:
# (root, link, saved) -> ("hit", file it was found in) or ("miss", hash of the candidate files' names, sizes, mtimes).
_PART_MOVES: Dict[tuple, tuple] = {}
MAX_PART_MOVES = 256
_PART_MOVES_LOCK = threading.Lock()


def _has_part(root: Path, file: str, name: str, saved: str, budget: Optional["SearchBudget"] = None) -> bool:
    """Whether `file` has the part `name`, unchanged (its part hash is `saved`). A part of a document
    (dochash.part_hash) is read within the search's budget, as same_contents reads a moved document: one over
    MAX_MOVE_SIZE only if it fits in what's left of its bytes. Raises server.OutOfTime when its time is up, and
    pdfpart.Busy when a PDF couldn't be read just now (that's not knowing, not "no such part here")."""
    from . import dochash, pdfpart
    try:
        target = root / file
        size = target.stat().st_size
        if dochash.has_parts(file) and dochash.marked(saved):
            budget = budget or _budget()
            if size > MAX_MOVE_SIZE:
                if size > budget.big_bytes:
                    return False
                budget.big_bytes -= size
            return dochash.part_hash(target, name, stop=budget.read_limit(size)) == saved
        if size > MAX_MOVE_SIZE:
            return False
        server.must_be_here(target)
        text = target.read_bytes().decode("utf-8", errors="replace")
    except pdfpart.Busy:
        raise
    except OSError:  # gone, unreadable, or kept changing while it was read (server.FileChanging)
        return False
    # a cheap look for the name first (case-blind, as Markdown headings match), before the part regexes
    return name.lower() in text.lower() and _section_print(text, name, is_markdown(file)) == saved


def _candidates_seen(root: Path, files: List[str], pool: List[str]) -> str:
    """A hash of what a part search looked through: the repo's file list plus each candidate's size and mtime."""
    h = hashlib.sha1("\0".join(files).encode("utf-8"))
    for f in pool:
        try:
            st = (root / f).stat()
            h.update(f"\n{f}\0{st.st_size}\0{st.st_mtime_ns}".encode("utf-8"))
        except OSError:
            h.update(f"\n{f}\0gone".encode("utf-8"))
    return h.hexdigest()


MAX_MOVE_HASH = 200_000_000  # bytes of documents over MAX_MOVE_SIZE one staleness check may read


class SearchBudget:
    """What one staleness check (a check_staleness, a confirm, a pass of team.changed) may spend looking for moved
    files, however many are missing: SEARCH_SECONDS in all for comparing contents, and MAX_MOVE_HASH bytes of big
    documents. The file list is made once per folder and shared.
    The SEARCH_SECONDS clock starts once, when the first file list is in hand (or at the first out_of_time check, if
    that comes first), and is never restarted within the check. Not counted against it: git's listing (its own
    10 s timeout) and, in a git repo, checking that each listed file still exists before the first MAX_MOVE_SEARCH
    are kept. A plain-folder walk made before the clock starts has its own SEARCH_SECONDS; one made after it shares
    the clock's deadline."""

    def __init__(self):
        self.deadline: Optional[float] = None  # set once, by _start
        self.big_bytes = MAX_MOVE_HASH
        self.lists: Dict[str, List[str]] = {}

    def _start(self) -> None:
        if self.deadline is None:  # a second listing in the same check never restarts the clock
            self.deadline = _clock() + SEARCH_SECONDS

    def out_of_time(self) -> bool:
        self._start()
        return _clock() > self.deadline

    def spend(self, size: int) -> bool:
        """Takes `size` bytes from big_bytes if they fit (see read_limit)."""
        if size > self.big_bytes:
            return False
        self.big_bytes -= size
        return True

    def read_limit(self, checked: int) -> "server.ReadLimit":
        """The `stop` for hashing one file whose size was `checked` before it was opened (and, over MAX_MOVE_SIZE,
        already taken from big_bytes). Its first read may take up to `checked` bytes, as before, so a small file
        still costs nothing. Any byte past that (it grew before it was opened) and every re-read (it changed while
        it was read, server.blob_hash) comes out of big_bytes, so a file being written can't make a search read
        more than its budget."""
        free = [checked]

        def spend(size: int) -> bool:
            extra, free[0] = size - free[0], 0
            return extra <= 0 or self.spend(extra)
        return server.ReadLimit(self.out_of_time, spend)

    def files(self, root: Path) -> List[str]:
        key = str(root)
        if key not in self.lists:
            walk_deadline = self.deadline if self.deadline is not None else _clock() + SEARCH_SECONDS
            files = _listing(root, limit=MAX_MOVE_SEARCH, deadline=walk_deadline)[0]
            self.lists[key] = [f for f in files if (root / f).is_file()
                               and not f.startswith(FOLDER + "/")][:MAX_MOVE_SEARCH]
        self._start()  # the search's clock starts with the list in hand
        return self.lists[key]


_SEARCH = contextvars.ContextVar("mnemolith_search", default=None)


@contextmanager
def search_pass():
    """Makes every moved-file search inside it share one SearchBudget (an outer pass's, if there is one)."""
    if _SEARCH.get() is not None:
        yield _SEARCH.get()
        return
    previous = _SEARCH.set(SearchBudget())
    try:
        yield _SEARCH.get()
    finally:
        _SEARCH.reset(previous)


def _budget() -> SearchBudget:
    return _SEARCH.get() or SearchBudget()


def same_contents(root: Path, pool: List[str], saved: str, same, budget: SearchBudget) -> Optional[str]:
    """The first file in `pool` whose hash (`same`) is `saved`, until the budget's deadline (checked before each
    file and between chunks of a file). Files over MAX_MOVE_SIZE are read only if they aren't text (is_binary)
    and fit in what's left of the budget's bytes, so a moved PDF is found without reading a folder of videos."""
    for f in pool:
        if budget.out_of_time():
            break
        target = root / f
        try:
            size = target.stat().st_size
            if size > MAX_MOVE_SIZE:
                if size > budget.big_bytes or not is_binary(target):
                    continue
                budget.big_bytes -= size
            if same(target, stop=budget.read_limit(size)) == saved:
                return f
        except server.OutOfTime:
            break
        except OSError:  # gone, unreadable, or kept changing while it was read (server.FileChanging)
            continue
    return None


def _keep_part_move(key: tuple, value: tuple) -> None:
    with _PART_MOVES_LOCK:
        _PART_MOVES.pop(key, None)
        while len(_PART_MOVES) >= MAX_PART_MOVES:
            _PART_MOVES.pop(next(iter(_PART_MOVES)))  # the oldest
        _PART_MOVES[key] = value


def moved_to(root: Path, link: str, saved: str = "", same=None) -> Optional[str]:
    """Where a linked file went, if it was renamed or moved: the link to use now, or None. A file with the same
    contents somewhere else is a sure match (for a part link: a file with the same part, unchanged); otherwise
    the only file with the same name is taken to be it.
    `same` hashes a file the way `saved` was made: by default the team fingerprint of the kind `saved` is
    (_file_print), or for a personal link server.file_hash.
    A part search is cached per (root, link, saved): a hit is reused while that file still has the part, a miss
    while the candidate files are unchanged (names, sizes and mtimes; nothing is read).
    Searches inside one search_pass share its SearchBudget; a search on its own gets a fresh one."""
    path, name = split_link(root, link)
    if (root / path).exists():
        return None
    part_search = bool(name and saved and saved != "missing")
    key = (str(root), link, saved)
    with _PART_MOVES_LOCK:
        cached = _PART_MOVES.get(key) if part_search else None
    budget = _budget()
    from . import pdfpart
    try:
        if cached and cached[0] == "hit" and _has_part(root, cached[1], name, saved, budget):
            return f"{cached[1]}#{name}"
    except (server.OutOfTime, pdfpart.Busy):  # couldn't tell this time: the hit is kept for the next search
        return None
    files = budget.files(root)
    base = Path(path).name
    same_name = [f for f in files if Path(f).name == base]
    found = None
    pool = same_name + [f for f in files if Path(f).suffix == Path(path).suffix and f not in same_name]
    if saved and not name:
        found = same_contents(root, pool, saved, same or (lambda p, stop=None: _file_print(p, stop, like=saved)),
                              budget)
    elif part_search:
        seen = _candidates_seen(root, files, pool)
        if not (cached and cached == ("miss", seen)):
            looked_at_all = True
            for f in pool:
                try:
                    if budget.out_of_time():
                        raise server.OutOfTime()
                    if _has_part(root, f, name, saved, budget):
                        found = f
                        break
                except server.OutOfTime:
                    looked_at_all = False
                    break
                except pdfpart.Busy:  # a PDF that couldn't be read just now: the others may still have the part
                    looked_at_all = False
            if found or looked_at_all:  # a search cut short, or with a PDF unread, isn't remembered as a miss
                _keep_part_move(key, ("hit", found) if found else ("miss", seen))
    if found is None and len(same_name) == 1:
        found = same_name[0]
    if found is None:
        return None
    return f"{found}#{name}" if name else found


def describe(link: str, root: Path) -> str:
    """A link in words: "a.py", "`product` in a.py", and for a PDF's page "page 3 in paper.pdf" (as Mender's
    evidence says it)."""
    path, name = split_link(root, link)
    return f"{part_words(path, name)} in {path}" if name else path


def part_words(path: str, name: str) -> str:
    """A part's name as a link reads it: "page 3" for a PDF's page-3, else "`name`"."""
    if path.lower().endswith(".pdf"):
        from . import pdfpart
        page = pdfpart.page_number(name)
        if page is not None:
            return f"page {page}"
    return f"`{name}`"


# ---------- links in plain words (Claude Desktop, hints.plain) ----------
# describe and part_words above are the developer wording: what check_staleness stores as a stale reason and what a
# terminal shows. In plain mode the same link reads as the dashboard shows it (ui.describe_link): section “Pricing”
# in plan.docx, sheet “Q3” in budget.xlsx, page 3 in report.pdf, function “product” in a.py. Stored reasons are never
# rewritten; plain_reason turns them into plain words when they're shown.
PART_KINDS = {".docx": "section", ".xlsx": "sheet", ".pdf": "page"}  # the same as ui.DOCUMENT_PARTS
MAX_KIND_FILE = 1_000_000  # as ui.MAX_PART_FILE: a bigger text file isn't read to tell a part's kind


def kind_of_part(path: str, name: str, root: Optional[Path] = None) -> str:
    """What part `name` of `path` is, as ui.describe_link says it: "section" (Word or Markdown), "sheet" (Excel),
    "page" (a PDF's page-3), else for a text file "function", "class" or "setting" from the part's first line (read
    from `root`), else "part". Best effort: anything that can't be read is "part"."""
    kind = PART_KINDS.get(Path(path).suffix.lower()) or ("section" if is_markdown(path) else "")
    if kind == "page":
        from . import pdfpart
        return kind if pdfpart.page_number(name) is not None else "part"
    if kind or root is None:
        return kind or "part"
    try:
        full = root / path
        if not full.is_file() or full.stat().st_size > MAX_KIND_FILE or is_binary(full):
            return "part"
        found = section_text(full.read_bytes().decode("utf-8", errors="replace"), name)
    except (OSError, ValueError):
        # OSError: gone, unreadable, no permission, or not downloaded (server.NotDownloaded, Windows).
        # ValueError: a path the system can't take (a NUL byte), or text that can't be decoded (UnicodeDecodeError).
        # Documents (.docx, .xlsx, .pdf) are never opened here: their kind comes from the suffix. Anything else is a
        # bug and is raised.
        return "part"
    return part_kind(found.split("\n", 1)[0]) if found else "part"


def plain_part(path: str, name: str, root: Optional[Path] = None) -> str:
    """A part in plain words: section “Pricing”, sheet “Q3”, page 3, function “product”, part “x”."""
    kind = kind_of_part(path, name, root)
    if kind == "page":
        from . import pdfpart
        return f"page {pdfpart.page_number(name)}"
    return f"{kind} “{name}”"


def plain_link(link: str, root: Path) -> str:
    """A link (no hash) in plain words: "plan.docx", or section “Pricing” in plan.docx."""
    path, name = split_link(root, link)
    return f"{plain_part(path, name, root)} in {path}" if name else path


def shown_link(link: str, root: Path) -> str:
    """A link as a reply shows it: plain words in plain mode (hints.plain), else describe's."""
    return plain_link(link, root) if hints.plain() else describe(link, root)


# A part as describe and part_words write it, inside a stale reason: "`Pricing` in plan.docx changed",
# "`product` is no longer in a.py". The file runs to the next word, comma, semicolon, colon, bracket or full stop.
# The name runs from the first backtick to the first backtick followed by one of the verbs, so a heading with its own
# backticks ("`Install `uv`` in README.md") keeps them, as the dashboard shows it.
_DEV_PART = re.compile(r"`([^\n]+?)` (in|is no longer in|wasn't in the saved version of) (.+?)"
                       r"(?= changed\b| since\b| moved\b| was\b|, |; |: |\)|\.(?:\s|$)|$)", re.M)
# A hash some older versions kept in a reason (as the dashboard's plainDetails strips it): "@<hex>", "@c1-<hex>",
# "@missing", "@changing"
_OLD_HASH = re.compile(r"@(?:c\d+-)?[0-9a-f]{7,40}\b|@missing\b|@changing\b")


def plain_reason(text: str, root: Optional[Path] = None) -> str:
    """A reason (or any text describe wrote) with old hashes left out and each "`name` in path" (also "is no longer
    in", and Mender's "wasn't in the saved version of") in plain words. Nothing else changes."""
    text = _OLD_HASH.sub("", text)
    return _DEV_PART.sub(lambda m: f"{plain_part(m.group(3), m.group(1), root)} {m.group(2)} {m.group(3)}", text)


def shown_reason(text: str, root: Optional[Path] = None) -> str:
    """A stored reason as a reply shows it: plain words in plain mode, else as stored."""
    return plain_reason(text, root) if hints.plain() else text


def changed(mem: Memory, root: Path, unread: Optional[list] = None) -> List[str]:
    """What happened to the files this memory depends on since it was last confirmed: ["a.py changed", ...].
    Files listed without a fingerprint (typed by hand) aren't tracked until the memory is confirmed. `unread`, when
    given, gets the links that couldn't be read (server.UNREADABLE): not changed as far as anyone can tell, but not
    checked either, so never "still matches"."""
    with search_pass():
        return _changed(mem, root, unread)


def _changed(mem: Memory, root: Path, unread: Optional[list] = None) -> List[str]:
    out = []
    for link, saved in mem.files:
        if not saved:
            continue
        try:
            now = _now(root, link, like=saved, changing=True)  # a byte fingerprint is compared by bytes until confirmed
        except server.FileChanging as e:
            from . import pdfpart
            if isinstance(e, pdfpart.Busy):
                continue  # a PDF that couldn't be read just now: nothing is known, so nothing is said
            now = "missing"  # a file being written, as before
        if now == server.UNREADABLE and unread is not None:
            unread.append(link)
        if now in (saved, server.NOT_DOWNLOADED, server.UNREADABLE):  # not downloaded here, or couldn't be read:
            continue                                                   # unchanged, as far as this computer can tell
        what = describe(link, root)
        if now != "missing":
            out.append(f"{what} changed")
            continue
        new = moved_to(root, link, saved)
        path, name = split_link(root, link)
        if new:
            out.append(f"{path} moved to {split_link(root, new)[0]}")
        elif name and (root / path).is_file():
            out.append(f"{part_words(path, name)} is no longer in {path}")
        else:
            out.append(f"{path} was deleted")
    return out


def linkable(path: str) -> bool:
    """Whether a memory may depend on this path: inside the repo, and not one of team memory's own files, which
    change every time anyone shares something and would flag the memory over and over."""
    p = Path(path.rpartition("#")[0] or path) if "#" in path else Path(path)
    if p.is_absolute() or ".." in p.parts:
        return False
    rel = p.as_posix().rstrip("/")
    return rel not in (INDEX, ".mnemolith", FOLDER) and not rel.startswith(FOLDER + "/")


def _need(root: Path, name: str) -> Memory:
    mem = find(root, name)
    if mem is None:
        raise TeamError(f"There's no team memory called {name.removeprefix(PREFIX)} in {FOLDER}/memories/.")
    if not mem.readable:
        raise TeamError(f"{mem.name} was written by a newer Mnemolith. Update Mnemolith to change it.")
    if conflicted(mem):
        raise TeamError(hints.team_conflict(mem.name))
    if mem.problem:
        raise TeamError(f"{mem.name} can't be read: {mem.problem}. Fix {mem.path.relative_to(root).as_posix()} first.")
    return mem


def _stamp(root: Path, by: str = "") -> str:
    from datetime import date
    who = " ".join((by or author(root)).split())
    return date.today().isoformat() + (f" by {who}" if who else "")


def _relink(root: Path, mem: Memory) -> None:
    """Records each linked file as it is now, following files that moved. Raises if one is simply gone."""
    links = []
    with search_pass():
        for link, _saved in mem.files:
            if not linkable(link):
                continue
            if _now(root, link) == "missing":
                link = moved_to(root, link, _saved) or link
            links.append(link)
    gone = [shown_link(link, root) for link in links if _now(root, link) == "missing"]
    if gone and hints.plain():
        raise TeamError(f"{mem.name} depends on {', '.join(gone)}, which no longer exists. Take that file out of the "
                        f"files listed at the top of {mem.path.relative_to(root).as_posix()} (or point it at the right "
                        f"file), then confirm again; or retire the memory.")
    if gone:
        raise TeamError(f"{mem.name} depends on {', '.join(gone)}, which no longer exists. Take that line out of "
                        f"`files:` in {mem.path.relative_to(root).as_posix()} (or point it at the right file), "
                        f"then confirm again; or retire the memory.")
    mem.files = [(link, _now(root, link)) for link in dict.fromkeys(links)]
    _refuse_not_downloaded(mem.files, root)


def _refuse_not_downloaded(files, root: Optional[Path] = None) -> None:
    """A fingerprint can't be recorded for a file that isn't downloaded (or that Windows couldn't say about), or
    that couldn't be read: say so, and change nothing."""
    online = [link for link, now in files if now == server.NOT_DOWNLOADED]
    if online:
        raise TeamError(server.not_here_sentence(
            [(link, server.cloud_state(root / split_link(root, link)[0]) if root else server.ONLINE)
             for link in online]))
    unread = [link for link, now in files if now == server.UNREADABLE]
    if unread:  # never recorded as "missing" (it may be there) or with a guess
        raise TeamError(server.unreadable_sentence(unread))


def confirm(root: Path, name: str, by: str = "") -> Memory:
    """Says a memory is still true: records the current fingerprint of each file it depends on, and who
    confirmed it and when, in its file. A linked file that was renamed or moved is followed to its new place."""
    mem = _need(root, name)
    _relink(root, mem)
    mem.meta.setdefault("mnemolith", str(FORMAT))
    mem.meta["confirmed"] = _stamp(root, by)
    _write(mem)
    return mem


def edit(root: Path, name: str, text: str, allow_soft: bool = False, by: str = "") -> Memory:
    """Changes what a team memory says. The new wording goes through the secret check, and the files it depends
    on are recorded as they are now, since whoever rewrote it just looked."""
    mem = _need(root, name)
    text = text.strip()
    if not text:
        raise TeamError("The new wording is empty. To stop using a memory, retire it instead.")
    if _too_long(text):
        raise TeamError("Not changed. " + _too_long(text))
    findings = scan_secrets(text)
    if findings and (not allow_soft or any(f["hard"] for f in findings)):
        raise SecretFound(findings)
    mem.text = text
    _relink(root, mem)
    mem.meta.setdefault("mnemolith", str(FORMAT))
    mem.meta["edited"] = _stamp(root, by)
    mem.meta.pop("confirmed", None)
    _write(mem)
    write_index(root)
    return mem


# ---------- joining ----------

def _settings() -> dict:
    try:
        settings = json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8"))
        return settings if isinstance(settings, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_settings(settings: dict) -> None:
    from . import engine
    engine.check_scratch_home(config.SETTINGS_FILE)  # a scratch run never writes the real settings
    config.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, config.SETTINGS_FILE)


def _key(root: Path) -> str:
    return str(root.resolve())


def joined(root: Path) -> bool:
    """Whether this person chose to use this repo's team memory. Stored on their machine, not in the repo.
    False while git can't be used on this computer (needs_git): team memory is off then."""
    return _key(root) in config.team_repos() and not gitutil.blocked(root)


def _set_joined(root: Path, on: bool) -> None:
    settings = _settings()
    team = [p for p in settings.get("team", []) if isinstance(p, str) and p != _key(root)] \
        if isinstance(settings.get("team"), list) else []
    settings["team"] = team + ([_key(root)] if on else [])
    _save_settings(settings)


def _ignored(root: Path) -> bool:
    try:
        out = gitutil.run(root, "check-ignore", "-q", FOLDER + "/README.md", capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


ATTRIBUTES = ".gitattributes"
MERGE_RULE = "mnemolith.md merge=union"
MERGE_NOTE = "# Mnemolith: when two branches both add team memories, keep both lines of the list instead of conflicting"


def ensure_merge_rule(root: Path) -> bool:
    """Makes sure the repo's .gitattributes tells git to merge mnemolith.md by keeping both sides' lines. Without
    it, two people who each share a memory on their own branch get a merge conflict in that one file every time.
    Returns whether the file changed. Never in Claude Desktop."""
    if hints.desktop():
        return False
    path = root / ATTRIBUTES
    try:
        server.must_be_here(path)  # kept online only (Windows): neither read nor written, the rule isn't added
        raw = path.read_bytes().decode("utf-8", errors="replace") if path.exists() else ""
    except OSError:
        return False
    if re.search(r"^\s*mnemolith\.md\s+.*\bmerge=", raw, re.M):
        return False  # already has a rule, ours or one the team chose
    newline = "\r\n" if "\r\n" in raw else "\n"
    add = (("" if not raw or raw.endswith(("\n", "\r")) else newline) + MERGE_NOTE + newline + MERGE_RULE + newline)
    with open(path, "a", encoding="utf-8", newline="") as f:
        f.write(add)
    return True


def init(root: Path) -> dict:
    """Starts a team memory in this repo, or joins the one that's there. Returns {created, count, ignored}.
    Starting one also writes mnemolith.md and its merge rule, so the first two people to share don't collide.
    Joining never touches the repo."""
    created = not exists(root)
    (folder(root) / "memories").mkdir(parents=True, exist_ok=True)
    readme = folder(root) / "README.md"
    if not readme.exists():
        readme.write_text(README, encoding="utf-8")
    if created:
        write_index(root)
        ensure_merge_rule(root)
    _set_joined(root, True)
    _set_listed("team_declined", root, False)
    mark_seen(root)
    return {"created": created, "count": len(current(root)), "ignored": _ignored(root)}


def leave(root: Path) -> bool:
    """Stops using this repo's team memory on this machine. The repo's files are never touched."""
    was = joined(root)
    _set_joined(root, False)
    allow_ai(root, False)
    _set_listed("team_declined", root, True)  # they chose not to use it: stop suggesting it
    return was


def declined(root: Path) -> bool:
    """Whether this person ran `mnemolith team remove` here, so nothing should suggest joining again."""
    return _listed("team_declined", root)


# ---------- search ----------

_vectors: Optional[Dict[str, List[float]]] = None  # text hash -> embedding, also kept on disk between sessions


def _cache_file() -> Path:
    return config.HOME / "team-vectors.json"


def _cache_id() -> str:
    return "fake" if config.FAKE_EMBEDDER else config.MODEL


def _text_key(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _embeddings(texts: List[str]) -> List[List[float]]:
    """Embeddings for memory texts. Each text is embedded once and remembered, since team memories rarely change
    and recall runs on every task."""
    global _vectors
    if _vectors is None:
        try:
            data = json.loads(_cache_file().read_text(encoding="utf-8"))
            _vectors = data["vectors"] if data.get("model") == _cache_id() else {}
        except (OSError, ValueError, KeyError, AttributeError):
            _vectors = {}
    missing = [t for t in dict.fromkeys(texts) if _text_key(t) not in _vectors]
    if missing:
        for text, vec in zip(missing, server.embed_many(missing)):
            _vectors[_text_key(text)] = [round(float(x), 5) for x in vec]
        while len(_vectors) > MAX_CACHED:
            _vectors.pop(next(iter(_vectors)))  # oldest first
        from . import engine
        engine.check_scratch_home(_cache_file())  # a scratch run never writes the real cache (not an OSError: not swallowed)
        try:
            _cache_file().parent.mkdir(parents=True, exist_ok=True)
            tmp = _cache_file().with_suffix(".tmp")
            tmp.write_text(json.dumps({"model": _cache_id(), "vectors": _vectors}), encoding="utf-8")
            os.replace(tmp, _cache_file())
        except OSError:
            pass  # the cache only saves time
    return [_vectors[_text_key(t)] for t in texts]


def _cosine(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def search(root: Path, vector: List[float], limit: int = 5, floor: float = 0.0) -> List[Tuple[float, Memory]]:
    """This repo's team memories closest in meaning to a query, best first. Empty unless this person joined."""
    if not exists(root) or not joined(root):
        return []
    mems = current(root)
    if not mems:
        return []
    scored = [(_cosine(vector, v), m) for m, v in zip(mems, _embeddings([m.one_line for m in mems]))]
    scored = [s for s in scored if s[0] >= floor]
    scored.sort(key=lambda s: -s[0])
    return scored[:limit]


def line(mem: Memory, root: Path, score: Optional[float] = None) -> str:
    """A team memory as recall shows it, saying so if the files it depends on changed."""
    unread = []
    what = changed(mem, root, unread)
    if what and hints.plain():
        what = [plain_reason(w, root) for w in what]
    note = f" (possibly outdated: {', '.join(what)} since this was confirmed; check the files before relying on it)" \
        if what else ""
    if unread and not what:  # never shown as if it matched: its files weren't checked
        names = ", ".join(plain_link(link, root) if hints.plain() else link for link in unread)
        note = f" (couldn't check {names}: it may be out of date until {'it' if len(unread) == 1 else 'they'} can be read)"
    sim = f" (similarity {score:.2f})" if score is not None and not hints.plain() else ""
    return f"[{mem.id}]{sim} {mem.one_line}{note}"


# ---------- the secret check ----------
#
# Everything that goes into the repo through Mnemolith passes this first. "Hard" findings are refused outright.
# "Soft" ones might be fine (a commit id looks like a key), so a person can look and decide; an AI tool can't.

_HARD = [
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("an AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("a GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b")),
    ("a GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("a Stripe key", re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("an API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("a Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("a Google login token", re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}")),
    ("a Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("an npm token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}\b")),
    ("a PyPI token", re.compile(r"\bpypi-[A-Za-z0-9_-]{30,}")),
    ("a SendGrid key", re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}")),
    ("a DigitalOcean token", re.compile(r"\bdop_v1_[a-f0-9]{40,}\b")),
    ("a login token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{20,}=*")),
    ("a login token (JWT)", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}")),
    ("a web address with a password in it", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@")),
]
_KEYWORD = (r"password|passwd|pwd|pw|passphrase|passcode|secret|token|api[ _-]?key|access[ _-]?key|"
            r"private[ _-]?key|auth[ _-]?key|credentials?")
# A name and a password together: "login is admin / hunter2", "creds: admin:hunter2".
_PAIR = re.compile(r"(?i)\b(?:login|log[- ]in|creds?|credentials?|username|user)\b\s*(?:is|are|=|:)?\s*"
                   r"[\w.@-]{2,}\s*[/:]\s*([^\s\"'`,;/:]{5,})")
# A password straight after the word: "ssh in with password Tr0ub4dor".
_AFTER = re.compile(r"(?i)\b(?:password|passwd|pwd|pw|passphrase|passcode)\s+[\"'`]?([^\s\"'`,;]{6,})")
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_ID_NUMBER = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
# NAME=value, the way config and .env files write it: password: x, DB_PASSWORD=x, SECRET_KEY='x'.
_ASSIGNED = re.compile(r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_-])*(" + _KEYWORD.replace("[ _-]", "[_-]") +
                       r")(?:[_-][A-Za-z0-9]+)*[\"'`]?\s*[=:]\s*[\"'`]?([^\s\"'`,;]{4,})")
# The same, said in words: "the admin password is hunter2", "staging token was abc123". Common words after "is"
# ("the password is stored in Vault", "the token is required") are how people talk about a secret, not the secret.
_SAID = re.compile(r"(?i)\b(" + _KEYWORD + r")(?:\s+(?:for|of|on|to)\s+[\w.@/-]+)?\s+(?:is|was|=|:)\s+"
                   r"[\"'`]?([^\s\"'`,;]{4,})")
_WORDS = re.compile(r"^(?:[a-z]+(?:ed|ing|ly|able|ible)|stored|kept|set|read|in|on|at|the|an|not|never|always|"
                    r"only|now|still|same|different|available|missing|wrong|correct|valid|invalid|empty|blank|"
                    r"also|just|from|with|what|where|whatever|unique|random|long|short|strong|weak|secret|private|"
                    r"public|shared|sent|reset|unset|rotated|per|each|every|one|two|three|four|five|this|that|"
                    r"there|here|kept|held|done|gone|due|case|less|more|most|much|many|some|any|none|null|"
                    r"true|false|optional|required|changeme|redacted|hidden|example)$")
_PLACEHOLDER = re.compile(r"^(?:[$<{(\[%].*|[A-Z][A-Z0-9_]*|\*+|[xX]+|\.+|(?i:none|null|true|false|required|optional|"
                          r"changeme|redacted|hidden|example|your[\w-]*|process\.env\S*|os\.environ\S*|env\S*|"
                          r"bearer|basic|jwt|oauth\S*|sha\d*|rs\d+|hs\d+|bcrypt|argon2\w*|scrypt))$")
_SOFT = [
    ("a long random-looking string, which is what keys look like", re.compile(r"\b(?=[A-Za-z_-]*\d)(?=[\d_-]*[A-Za-z])[A-Za-z0-9_-]{32,}\b")),
    ("a folder on your computer, with your user name in it", re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)[^\s/\\]+")),
]


def _card_shaped(raw: str, digits: List[int]) -> bool:
    """A card network's number: its prefix and length, grouped the way cards are printed if it's grouped at all.
    Keeps timestamps, build ids and long row ids from being refused just because they happen to pass the checksum."""
    n, head = len(digits), "".join(map(str, digits[:4]))
    two, four = int(head[:2]), int(head)
    network = ((head[0] == "4" and n in (13, 16, 19))                                     # Visa
               or ((51 <= two <= 55 or 2221 <= four <= 2720) and n == 16)                 # Mastercard
               or (two in (34, 37) and n == 15)                                           # American Express
               or ((head.startswith("6011") or two == 65 or 644 <= int(head[:3]) <= 649) and 16 <= n <= 19)  # Discover
               or (3528 <= four <= 3589 and 16 <= n <= 19)                                # JCB
               or ((300 <= int(head[:3]) <= 305 or two in (36, 38, 39)) and 14 <= n <= 19)  # Diners Club
               or (two == 62 and 16 <= n <= 19))                                          # UnionPay
    groups = [len(g) for g in re.split(r"[ -]", raw.strip()) if g]
    printed = (len(groups) == 1 or groups in ([4, 6, 5], [4, 6, 4])
               or (all(g == 4 for g in groups[:-1]) and 1 <= groups[-1] <= 4))
    return network and printed


def _luhn(digits: List[int]) -> bool:
    """The checksum real card numbers pass and most other long numbers don't."""
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0 and len(set(digits)) > 1


def _masked(found: str) -> str:
    found = found.strip()
    return (found[:4] + "…") if len(found) > 6 else "…"


def scan_secrets(text: str) -> List[dict]:
    """Things in a memory that look like credentials or private details: [{what, hard, shown}]. shown is only the
    first few characters, so a secret is never printed or logged in full."""
    found, spans = [], []

    def add(what: str, hard: bool, start: int, end: int) -> None:
        if not any(s < end and start < e for s, e in spans):  # not already reported as something else
            spans.append((start, end))
            found.append({"what": what, "hard": hard, "shown": _masked(text[start:end])})

    for what, pattern in _HARD:
        for m in pattern.finditer(text):
            add(what, True, m.start(), m.end())
    def mixed(value: str) -> bool:
        return bool(re.search(r"\d|[^\w]", value) and re.search(r"[A-Za-z]", value))

    def harmless(value: str) -> bool:
        # where a secret lives ("token: $GITHUB_TOKEN"), a word about it ("is stored"), or a small number ("TTL=3600")
        return bool(len(value) < 4 or _PLACEHOLDER.match(value) or _WORDS.match(value.lower())
                    or re.fullmatch(r"\d{1,5}", value))

    for pattern in (_ASSIGNED, _SAID):
        for m in pattern.finditer(text):
            value = m.group(2).rstrip(".)!?")
            if not harmless(value):
                add(f"a {m.group(1).lower()} written out", mixed(value), m.start(2), m.start(2) + len(value))
    for m in _AFTER.finditer(text):
        value = m.group(1).rstrip(".)!?")
        if re.search(r"\d", value) and not harmless(value):  # "with password Tr0ub4dor", "passcode 884213"
            add("a password written out", mixed(value), m.start(1), m.start(1) + len(value))
    for m in _PAIR.finditer(text):
        value = m.group(1).rstrip(".)!?")
        if mixed(value) and not harmless(value):  # "login is admin / hunter2"
            add("a login and password written out", True, m.start(1), m.start(1) + len(value))
    for m in _CARD.finditer(text):
        digits = [int(c) for c in m.group(0) if c.isdigit()]
        if 13 <= len(digits) <= 19 and _card_shaped(m.group(0), digits) and _luhn(digits):
            add("a card number", True, m.start(), m.end())
    for m in _ID_NUMBER.finditer(text):
        add("what looks like a Social Security number", False, m.start(), m.end())
    for what, pattern in _SOFT:
        for m in pattern.finditer(text):
            add(what, False, m.start(), m.end())
    return found


class SecretFound(TeamError):
    """Refused: the text looks like it contains a secret. overridable is True when a person may decide it's fine."""

    def __init__(self, findings: List[dict]):
        self.findings = findings
        self.overridable = not any(f["hard"] for f in findings)
        listed = "; ".join(f"{f['what']} ({f['shown']})" for f in findings)
        super().__init__(f"Not shared: this looks like it contains {listed}. Team memories are visible to everyone "
                         f"who can see the repo, so secrets never go in them.")


# ---------- adding and sharing ----------

MOVED = "moved to team memory"  # why a personal memory was retired when it was shared; recall hides these
MAX_IMPORT = 30  # starter memories: the most a team should have to review in one pull request
INDEX = "mnemolith.md"
INDEX_NOTE = ("<!-- Generated by Mnemolith from .mnemolith/team/memories/. Don't edit this file: edit the memory's "
              "own file, then run `mnemolith team sync`. -->")


def author(root: Path) -> str:
    try:
        out = gitutil.run(root, "config", "user.name", capture_output=True, text=True, timeout=5, encoding="utf-8")
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def slug(text: str) -> str:
    """A file name from a memory's first words, in whatever language it's written."""
    words = re.findall(r"[^\W_]+", text.lower())
    name = ""
    for w in words[:8]:
        w = w[:24]  # languages written without spaces give one very long "word"
        if len(name) + len(w) > 48:
            break
        name += ("-" if name else "") + w
    return name or "memory"


def _free_name(root: Path, text: str) -> str:
    base, taken = slug(text), {p.stem.lower() for p in (folder(root) / "memories").glob("*.md")}
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def add(root: Path, text: str, files: Optional[List[str]] = None, allow_soft: bool = False,
        by: str = "", index: bool = True, max_files: Optional[int] = None, stored: bool = False) -> Memory:
    """Writes a new team memory file, after the secret check. Raises SecretFound if the check finds something
    (allow_soft lets a person accept findings that only might be secrets; certain ones are always refused)."""
    from datetime import date
    text = text.strip()
    if not text:
        raise TeamError("There's nothing to share: the memory is empty.")
    if _too_long(text):
        raise TeamError("Not shared. " + _too_long(text))
    if not exists(root):
        raise TeamError(hints.team_none_yet())
    # the same check as personal links; `stored`: links saved before (promote), see server.hash_in_part's proven
    problem = server.link_problem(files or [], root, proven=stored)
    if problem:
        raise TeamError(f"Not shared: {problem}")
    from . import portability
    named, _missing = portability.mentioned_paths(text, root)  # "v1 (shop/api/v1.py) is frozen" depends on that file
    linked = []
    for path in dict.fromkeys([server.relative(p, root) for p in (files or []) if p.strip()] + named):
        if not linkable(path):
            continue
        now = _now(root, path)
        if now != "missing":
            linked.append((path, now))
    _refuse_not_downloaded(linked, root)
    parts = {split_link(root, link)[0] for link, _ in linked if split_link(root, link)[1]}
    linked = [(link, fp) for link, fp in linked if link not in parts]  # a part of a file replaces the whole file
    if max_files is not None:
        linked = linked[:max_files]  # the files passed come first, then ones the text names
    findings = scan_secrets("\n".join([text] + [path for path, _ in linked]))
    if findings and (not allow_soft or any(f["hard"] for f in findings)):
        raise SecretFound(findings)
    (folder(root) / "memories").mkdir(parents=True, exist_ok=True)
    name = _free_name(root, text)
    meta = {"mnemolith": str(FORMAT), "status": "active"}
    who = by or author(root)
    if who:
        meta["author"] = " ".join(who.split())
    meta["created"] = date.today().isoformat()
    mem = Memory(name, folder(root) / "memories" / f"{name}.md", text, meta, linked)
    _write(mem)
    _saw(root, name)
    if index:
        write_index(root)
    return mem


def similar(root: Path, text: str, at: float = 0.85) -> Optional[Memory]:
    """The team memory that already says this, if there is one."""
    mems = current(root)
    if not mems or not text.strip():
        return None
    vecs = _embeddings([" ".join(text.split())[:MAX_TEXT]] + [m.one_line for m in mems])
    score, best = max(((_cosine(vecs[0], v), i) for i, v in enumerate(vecs[1:])), default=(0.0, 0))
    return mems[best] if score >= at else None


def promote(root: Path, project: str, memory_id: str, allow_soft: bool = False) -> Memory:
    """Shares one of this person's own memories with the team: writes it as a team memory file and retires the
    personal one, so the same fact isn't known twice."""
    got = server.run("MEM.GET", memory_id)
    if got is None:
        raise TeamError(f"No memory with id {memory_id}.")
    d = dict(zip(got[0::2], got[1::2]))
    if d["project"] != project:
        raise TeamError(f"{memory_id} belongs to {d['project']}, not to this repo ({project}).")
    if d["status"] != "active":
        raise TeamError(f"{memory_id} isn't current (it's {'replaced' if d['status'] == 'superseded' else 'outdated'}), "
                        f"so it can't be shared. Confirm or fix it first.")
    same = similar(root, d["text"])
    if same:
        raise TeamError(hints.team_edit_that(same.name, same.one_line[:200]))
    paths = [f.rsplit("@", 1)[0] for f in d["files"].split(",") if f]
    # a part link with "#" in its name, saved before those were refused, points at nothing: left out, and said
    dropped = [p for p in paths if server.hash_in_part(p, root, proven=True)]
    paths = [p for p in paths if p not in dropped]
    mem = add(root, d["text"], paths, allow_soft, stored=True)
    server.run("MEM.STATUS", memory_id, "superseded", "REASON", f"{MOVED} {mem.id}")
    if dropped:
        mem.note = (server.left_out(dropped) + " Add the right file to the team memory's `files:` if it depends on "
                    "one.")
    return mem


def unshare(root: Path, project: str, name: str) -> Tuple[Memory, str]:
    """Takes a memory back out of the team's: it becomes one of this person's own again, and the team's copy is
    retired (its file stays, so the history does). Returns (the retired team memory, the new personal id)."""
    mem = _need(root, name)
    if mem.status != "active":
        raise TeamError(f"{mem.name} is already {mem.status}.")
    size = len(" ".join(mem.text.split()))  # a personal memory has the same limit as one saved with remember
    if size > server.MAX_FACT:
        raise TeamError(hints.team_too_long(mem.name, size, server.MAX_FACT))
    paths = []
    for link, _ in mem.files:
        path, name = split_link(root, link)
        if not (root / path).is_file():
            continue  # a folder, or a file that's gone
        if name and ("," in name or "@" in name or _now(root, link) == "missing"):
            link = path  # a part a personal link can't hold, or that's gone: the whole file instead
        paths.append(link)
    paths = list(dict.fromkeys(paths))
    try:
        linked = server.link_files(paths, root) if paths else ""
    except server.FileBusy as e:
        raise TeamError(str(e))
    new_id, _outcome, _related = server.add_memory(project, mem.text.strip(), linked,
                                                   vector=server.embed(mem.text.strip()))
    mem.meta["status"] = "retired"
    mem.meta["retired"] = _stamp(root) + ", moved back to a personal memory"
    _write(mem)
    write_index(root)
    return mem, new_id


def retire(root: Path, name: str, by: str = "") -> Memory:
    mem = _need(root, name)
    mem.meta["status"] = "retired"
    mem.meta["retired"] = _stamp(root, by)
    _write(mem)
    write_index(root)
    return mem


def conflicted(mem: Memory) -> bool:
    """Two people changed this memory and git couldn't merge them: the file still has git's conflict markers."""
    try:
        raw = mem.path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(re.search(r"^<{7} ", raw, re.M) and re.search(r"^>{7} ", raw, re.M))


_CONFLICT = re.compile(r"^<{7} [^\n]*\n(.*?)(?:^\|{7} [^\n]*\n.*?)?^={7}\n(.*?)^>{7} [^\n]*\n?", re.M | re.S)


def _resolved(raw: str, which: str) -> str:
    """A conflicted file with every conflict settled one way: "mine" (what was here) or "theirs" (what came in)."""
    return _CONFLICT.sub(lambda m: m.group(1 if which == "mine" else 2), raw.replace("\r\n", "\n"))


def sides(mem: Memory) -> Optional[Tuple[str, str]]:
    """The two wordings of a memory that git couldn't merge: (the one here, the one that came in). Works whether
    the two people changed one sentence or each wrote the whole file. None if the file isn't in conflict, or
    the wording is the same on both sides and only the header differs."""
    try:
        raw = mem.path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not _CONFLICT.search(raw.replace("\r\n", "\n")):
        return None
    mine = " ".join(parse(_resolved(raw, "mine"))[2].split())[:MAX_TEXT]
    theirs = " ".join(parse(_resolved(raw, "theirs"))[2].split())[:MAX_TEXT]
    return (mine, theirs) if mine != theirs and (mine or theirs) else None


def keep(root: Path, name: str, which: str) -> Memory:
    """Settles a conflicted memory by keeping one side whole: "mine" or "theirs". The file is rewritten without
    git's markers; the user still has to `git add` it and commit, as with any conflict."""
    if which not in ("mine", "theirs"):
        raise TeamError("Say which version to keep: mine or theirs.")
    mem = find(root, name)
    if mem is None:
        raise TeamError(f"There's no team memory called {name.removeprefix(PREFIX)} in {FOLDER}/memories/.")
    if not conflicted(mem):
        raise TeamError(f"{mem.name} isn't in conflict, so there's nothing to choose between.")
    raw = mem.path.read_bytes().decode("utf-8", errors="replace")
    settled = _resolved(raw, which)
    if not parse(settled)[2].strip():
        raise TeamError(f"That side of {mem.name} is empty. Keep the other one, or edit the file by hand.")
    with open(mem.path, "w", encoding="utf-8", newline="\r\n" if "\r\n" in raw else "\n") as f:
        f.write(settled)
    write_index(root)
    return find(root, name)


def index_text(root: Path) -> str:
    """mnemolith.md: one line per team memory, for teammates (and their AI tools) who don't have Mnemolith.
    Sorted by name so two branches adding memories merge cleanly. A memory that fails the secret check, which
    can only happen if someone typed a secret into a file by hand, is left out."""
    lines = ["# Team memory", "", INDEX_NOTE, "",
             "What this team wants every AI coding tool to know about this project. One line per memory; the full "
             "files are in `.mnemolith/team/memories/`.", ""]
    rows = [f"- {server._one_line(m.one_line)} ({m.name})" for m in current(root)
            if not conflicted(m) and not scan_secrets(m.text)]
    return "\n".join(lines + (rows or ["_No team memories yet._"])) + "\n"


def _rows(text: str) -> List[str]:
    return sorted({line.strip() for line in text.replace("\r\n", "\n").split("\n") if line.startswith("- ")})


def index_outdated(root: Path) -> bool:
    """Whether mnemolith.md lists something other than the team's current memories. The order of its lines
    doesn't matter: after a merge that kept both branches' lines, it's still right."""
    path = root / INDEX
    if any(conflicted(m) for m in load(root)):
        return False  # settle the conflict first: rebuilding now would drop that memory from the list
    try:
        have = path.read_text(encoding="utf-8") if path.exists() else None
    except OSError:
        return False
    if have is None:
        return True
    if re.search(r"^[<=>]{7}", have, re.M):
        return True  # the list itself was left in conflict (a repo without the merge rule): rebuild it
    return _rows(have) != _rows(index_text(root))


def write_index(root: Path) -> bool:
    """Rebuilds mnemolith.md. Returns whether it changed. Claude Desktop never creates it (it writes no pointer or
    index files into the person's folder) but keeps one that's already there up to date."""
    if (hints.desktop() and not (root / INDEX).exists()) or not index_outdated(root):
        return False
    if any(conflicted(m) for m in load(root)):
        return False
    path = root / INDEX
    raw = path.read_bytes().decode("utf-8", errors="replace") if path.exists() else ""
    tmp = path.with_name(path.name + ".mnemolith-tmp")
    with open(tmp, "w", encoding="utf-8", newline="\r\n" if "\r\n" in raw else "\n") as f:
        f.write(index_text(root))
    os.replace(tmp, path)
    return True


def notes_to_import(root: Path) -> dict:
    """Notes in CLAUDE.md, AGENTS.md and Cursor rules that could become team memories: {notes, held_back_count,
    more}. Leaves out what the team already has, anything that fails the secret check, and notes that don't
    read like a fact about the project. A notes file kept online only (Windows: server.not_downloaded) isn't
    read: it's listed in not_downloaded."""
    from . import portability
    have = {" ".join(m.text.lower().split()).rstrip(".") for m in load(root)}
    files = portability.note_files(root)
    rels = [p.relative_to(root).as_posix() for p in files]
    notes, seen, held_back_count, online = [], set(), 0, []
    for path, rel in zip(files, rels):
        try:
            server.must_be_here(path)
            raw = path.read_text(encoding="utf-8", errors="replace")
        except server.NotDownloaded:
            online.append(rel)
            continue
        except OSError:
            continue
        for found in portability.split_notes(raw):
            text = found["text"]
            key = " ".join(text.lower().split()).rstrip(".")
            if found["weak"] or key in seen or key in have or key.split(": ", 1)[-1] in have:
                continue
            seen.add(key)
            linked, missing = portability.mentioned_paths(text, root, skip=rels)
            if missing:
                continue  # mentions a file that doesn't exist, so it's probably already out of date
            if scan_secrets(text):
                held_back_count += 1
                continue
            notes.append({"text": text, "files": linked, "from": rel})
    return {"notes": notes[:MAX_IMPORT], "more": max(0, len(notes) - MAX_IMPORT), "held_back_count": held_back_count,
            "not_downloaded": online}


def import_notes(root: Path) -> List[Memory]:
    made = [add(root, n["text"], n["files"], index=False) for n in notes_to_import(root)["notes"]]
    write_index(root)
    return made


# ---------- choices this person made ----------

def _listed(key: str, root: Path) -> bool:
    value = _settings().get(key)
    return isinstance(value, list) and _key(root) in value


def _set_listed(key: str, root: Path, on: bool) -> None:
    settings = _settings()
    old = settings.get(key) if isinstance(settings.get(key), list) else []
    settings[key] = [p for p in old if isinstance(p, str) and p != _key(root)] + ([_key(root)] if on else [])
    _save_settings(settings)


def unseen(root: Path) -> List[str]:
    """Names of team memories that arrived (from a pull, or a teammate's share) since this person last looked."""
    seen = _settings().get("team_seen")
    known = seen.get(_key(root)) if isinstance(seen, dict) else None
    if not isinstance(known, list):
        return []  # never looked: nothing to compare with, so nothing is called new
    return [m.name for m in current(root) if m.name not in known]


def _saw(root: Path, name: str) -> None:
    """A memory this person just wrote isn't news to them."""
    settings = _settings()
    seen = settings.get("team_seen") if isinstance(settings.get("team_seen"), dict) else {}
    known = seen.get(_key(root))
    if isinstance(known, list) and name not in known:
        seen[_key(root)] = sorted(known + [name])
        settings["team_seen"] = seen
        _save_settings(settings)


def twins(root: Path, at: float = 0.80) -> List[Tuple[Memory, Memory, float]]:
    """Pairs of team memories that say nearly the same thing, or contradict each other: it takes a person to
    tell which. Happens when two people share the same fact on different branches."""
    mems = current(root)
    if len(mems) < 2 or len(mems) > 400:
        return []
    vecs = _embeddings([m.one_line for m in mems])
    try:
        import numpy as np
        a = np.array(vecs, dtype="float32")
        a /= np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-9)
        sim = a @ a.T
        pairs = [(i, j, float(sim[i, j])) for i in range(len(mems)) for j in range(i + 1, len(mems)) if sim[i, j] >= at]
    except ImportError:
        pairs = [(i, j, c) for i in range(len(mems)) for j in range(i + 1, len(mems))
                 if (c := _cosine(vecs[i], vecs[j])) >= at]
    return [(mems[i], mems[j], score) for i, j, score in sorted(pairs, key=lambda p: -p[2])]


def mark_seen(root: Path) -> None:
    settings = _settings()
    seen = settings.get("team_seen") if isinstance(settings.get("team_seen"), dict) else {}
    names = sorted(m.name for m in load(root))
    if seen.get(_key(root)) != names:
        seen[_key(root)] = names
        settings["team_seen"] = seen
        _save_settings(settings)


def ai_allowed(root: Path) -> bool:
    """Whether this person said their AI tools may share memories with this repo's team when asked to."""
    return _listed("team_ai", root)


def allow_ai(root: Path, on: bool) -> None:
    _set_listed("team_ai", root, on)


def warning_on() -> bool:
    """Whether to show "everyone with access to this repo will see this" before sharing. On until turned off."""
    return _settings().get("team_warning") is not False


def set_warning(on: bool) -> None:
    settings = _settings()
    settings["team_warning"] = bool(on)
    _save_settings(settings)


FEEDBACK = ("Team memory is new. Tell us what's confusing or missing: "
            "https://github.com/anishchugh05/mnemolith/issues or hello@mnemolith.dev")

VISIBILITY = ("This memory will be visible to everyone with access to this repo. If the repo is public, "
              "that's anyone on the internet.")


def overlaps(root: Path, own: List[Tuple[str, str]], shared: List[Memory], at: float = 0.80) -> Dict[str, Tuple[str, float]]:
    """Which team memories are very close in meaning to one of this person's own: team id -> (own id, similarity).
    They either say the same thing (the personal copy can go) or disagree (someone should look)."""
    if not own or not shared:
        return {}
    vecs = _embeddings([text for _id, text in own] + [m.one_line for m in shared])
    own_vecs, shared_vecs = vecs[:len(own)], vecs[len(own):]
    out = {}
    for mem, sv in zip(shared, shared_vecs):
        score, own_id = max((_cosine(sv, ov), oid) for (oid, _t), ov in zip(own, own_vecs))
        if score >= at:
            out[mem.id] = (own_id, score)
    return out


# ---------- starter memories, drafted by the user's own AI tool ----------
#
# Mnemolith has no AI of its own and needs no API key. To give a new team memory something to start with, it
# asks the AI tool the user already has (Claude Code, run once, non-interactively) to read the repo and share
# what a new teammate's AI would need. Everything it writes passes the secret check and lands as files to review.

STARTER_ENV = "MNEMOLITH_TEAM_STARTER"  # set for that one run: the most team memories the repo may end up with
STARTER_PROMPT = """Read this repository and give its team memory a useful start.

First call the Mnemolith recall tool with "project setup, conventions and decisions" to see what the team already has.
Then look through the repo: the README and docs, build and test config, CI, and the main source folders.

Share what a new teammate's AI coding tool would most need to know and would otherwise get wrong, each as one
call to share_with_team(fact=..., files=[...]):
- how to build, test, run and release it, when that isn't obvious
- conventions the code follows that a newcomer would break
- decisions and the reason for them, where the repo states the reason
- who or what owns which part, and what must not be changed
- setup gotchas

Rules:
- Aim for 10 to 20 memories, at most {limit}. Fewer good ones beat many weak ones: each one is something the
  team has to review, and something every AI reads.
- Leave out what changes nothing about how someone works on the code: benchmark numbers, feature lists,
  limitations that are simply documented, history that no longer matters.
- One fact per memory, written so it makes sense on its own months from now.
- files= is how everyone learns the memory may be out of date, so link only where the fact is set or enforced:
  one or two places, three at most. Link the code or config that holds the fact, not docs that describe it;
  link README.md only when the fact lives nowhere else.
- When the fact is about one function, class, setting or section of a bigger file, link that part, not the
  whole file: "mnemolith/server.py#recall", "pyproject.toml#artifacts", "README.md#Releasing". Then the memory
  is only flagged when that part changes.
- Only what the repo actually says or shows. Do not guess, and do not invent reasons.
- Nothing temporary, nothing about a single bug, and never a password, key or token.
- Do not edit, create or commit any file yourself.

When you are done, reply with one line: how many you shared."""
STARTER_MAX_FILES = 3
STARTER_TOOLS = ["Read", "Glob", "Grep", "Bash(git log:*)", "Bash(ls:*)", "mcp__mnemolith__recall",
                 "mcp__mnemolith__share_with_team"]

POINTER_MARK = "<!-- mnemolith:team -->"
POINTER = ("Team knowledge for AI tools is in mnemolith.md. If you don't have Mnemolith's recall tool, read that file "
           "before starting work.")


def starter_limit() -> Optional[int]:
    """During a starter run, the most team memories the repo may hold; None the rest of the time."""
    try:
        return int(os.environ[STARTER_ENV])
    except (KeyError, ValueError):
        return None


# The AI tools that can draft starter memories, in the order they're offered: (key, name people know it by).
STARTER_TOOLS_BY = [("claude", "Claude Code"), ("codex", "Codex"), ("cursor", "Cursor")]
# Cursor's read-only "ask" mode can't call tool servers, so Cursor drafts in its normal mode with its sandbox
# on (which limits the commands it can run), and Mnemolith checks afterwards that it changed no other files.
CURSOR_MODE = os.environ.get("MNEMOLITH_STARTER_CURSOR_MODE", "agent")


def _cursor_binary() -> Optional[str]:
    """Cursor's command-line agent: `cursor-agent`, or `agent` in newer versions. A plain `agent` on PATH could
    be some other program, so it only counts if it says it's Cursor's."""
    import shutil
    found = shutil.which("cursor-agent")
    if found:
        return found
    found = shutil.which("agent")
    if not found:
        return None
    try:
        out = subprocess.run([found, "--help"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
                             encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return found if "cursor" in (out.stdout + out.stderr).lower() else None


def _runs(binary: str) -> bool:
    """Whether a tool's command actually starts. A command on PATH can still be broken: a launcher whose real
    program is missing, or one the system blocked."""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                             encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


BROKEN: List[str] = []  # tools found on PATH that didn't start, for the message when none work


OFFERED = ("claude", "cursor")  # Codex can draft only when asked for by name, until it reliably finds Mnemolith's tools


def starter_tools(include_all: bool = False) -> List[Tuple[str, str, str]]:
    """The AI tools installed here that can draft starter memories, and actually start: [(key, name, path)]."""
    import shutil
    found = {"claude": shutil.which("claude"), "codex": shutil.which("codex"), "cursor": _cursor_binary()}
    BROKEN.clear()
    usable = []
    for key, name in STARTER_TOOLS_BY:
        if not found[key] or (key not in OFFERED and not include_all):
            continue
        if _runs(found[key]):
            usable.append((key, name, found[key]))
        else:
            BROKEN.append(name)
    return usable


def starter_server(root: Path, limit: int = MAX_IMPORT) -> List[str]:
    """How the drafting tool starts Mnemolith for that one run: this exact Python, told on its command line (not
    through environment variables, which some tools don't pass on) that it's a capped starter run in this repo."""
    import sys
    return [sys.executable, "-m", "mnemolith", "serve", "--starter", str(len(load(root)) + limit), "--repo", str(root)]


def _toml(value) -> str:
    return json.dumps(value)  # a JSON string or array of strings is also valid TOML


def starter_command(root: Path, tool: str, binary: str, config_file: Path, limit: int = MAX_IMPORT) -> List[str]:
    """The command that has one AI tool read the repo and draft starter memories. Each is held to reading files
    and calling Mnemolith, as far as that tool allows: Claude Code by an explicit list of tools, Codex by its
    read-only sandbox, Cursor by its sandbox and a check afterwards that it changed nothing else. Whatever the tool, the secret check, the cap on how many
    memories and the cap on linked files apply, because Mnemolith enforces them itself."""
    server = starter_server(root, limit)
    prompt = STARTER_PROMPT.format(limit=limit)
    if tool == "claude":
        config_file.write_text(json.dumps({"mcpServers": {"mnemolith": {"command": server[0], "args": server[1:]}}}),
                               encoding="utf-8")
        return [binary, "-p", prompt, "--mcp-config", str(config_file), "--strict-mcp-config",
                "--allowedTools", *STARTER_TOOLS]
    if tool == "codex":
        return [binary, "exec", "--sandbox", "read-only", "-C", str(root),
                "-c", 'approval_policy="never"',
                "-c", f"mcp_servers.mnemolith.command={_toml(server[0])}",
                "-c", f"mcp_servers.mnemolith.args={_toml(server[1:])}",
                "-c", "mcp_servers.mnemolith.startup_timeout_sec=120",
                prompt]
    if tool == "cursor":
        mode = ["--mode", CURSOR_MODE] if CURSOR_MODE in ("ask", "plan") else []  # its normal mode has no flag
        return [binary, "-p", "--output-format", "text", "--approve-mcps", "--trust", "--sandbox", "enabled", *mode,
                "--workspace", str(root), prompt]
    raise TeamError(f"Can't draft starter memories with {tool}.")


CURSOR_BACKUP = "cursor-mcp-before-draft.json"  # in ~/.mnemolith while a Cursor drafting run has Cursor's config


def restore_cursor_config() -> bool:
    """Puts Cursor's config back if a drafting run was killed before it could (the terminal closed, the computer
    slept and the run was ended). Does nothing while that run is still going. True if it restored something."""
    import base64
    from . import engine
    backup = config.HOME / CURSOR_BACKUP
    engine.check_scratch_home(backup)  # a scratch run never reads, rewrites or deletes the real home's files
    try:
        saved = json.loads(backup.read_text(encoding="utf-8"))
        path, pid = Path(saved["path"]), int(saved["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    from .engine import _alive  # Windows-safe: there, os.kill(pid, 0) would end the process
    try:
        running = pid != os.getpid() and _alive(pid)
    except OSError:
        running = True  # can't tell: leave the file to the run
    if running:
        return False
    if saved.get("content") is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(base64.b64decode(saved["content"]))
    backup.unlink(missing_ok=True)
    return True


class CursorServer:
    """For a Cursor run: Cursor's command-line agent only reads tool servers from its config file, so this
    points the file's "mnemolith" entry at the starter server for the run, and puts the file back exactly as it
    was afterwards, byte for byte (or removes it, if there wasn't one). It's the user's own config in their home
    folder, never anything in the repo. A copy waits in ~/.mnemolith until then, so a run that's killed outright
    is put right by the next mnemolith command."""

    def __init__(self, root: Path, limit: int = MAX_IMPORT):
        from . import connect
        self.path = connect.cursor_config()
        self.server = starter_server(root, limit)
        self.before: Optional[bytes] = None
        self._signals: dict = {}

    def __enter__(self):
        import base64
        import signal
        from . import engine
        engine.check_scratch_home(config.HOME / CURSOR_BACKUP)  # a scratch run never writes the real home
        restore_cursor_config()  # a run killed earlier left its copy: put that back first
        self.before = self.path.read_bytes() if self.path.exists() else None
        try:
            data = json.loads(self.before.decode("utf-8")) if self.before and self.before.strip() else {}
        except ValueError:
            raise TeamError(f"{self.path} isn't valid JSON, so Mnemolith won't change it. Fix it, or draft with another tool.")
        if not isinstance(data, dict):
            raise TeamError(f"{self.path} isn't a JSON object, so Mnemolith won't change it.")
        config.HOME.mkdir(parents=True, exist_ok=True)
        (config.HOME / CURSOR_BACKUP).write_text(json.dumps({
            "path": str(self.path), "pid": os.getpid(),
            "content": base64.b64encode(self.before).decode() if self.before is not None else None}), encoding="utf-8")
        servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
        servers["mnemolith"] = {"command": self.server[0], "args": self.server[1:]}
        data["mcpServers"] = servers
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        for sig in ("SIGTERM", "SIGHUP"):  # closing the terminal ends the run like Ctrl+C does, so the file goes back
            if hasattr(signal, sig):
                try:
                    self._signals[sig] = signal.signal(getattr(signal, sig), _stop)
                except (ValueError, OSError):
                    pass  # not the main thread
        return self

    def __exit__(self, *exc):
        import signal
        for sig, old in self._signals.items():
            try:
                signal.signal(getattr(signal, sig), old)
            except (ValueError, OSError):
                pass
        if self.before is None:
            try:
                self.path.unlink()
            except OSError:
                pass
        else:
            self.path.write_bytes(self.before)
        (config.HOME / CURSOR_BACKUP).unlink(missing_ok=True)
        return False


def _stop(*_):
    raise KeyboardInterrupt


def outside_changes(root: Path, before: set) -> List[str]:
    """Files a drafting run changed outside the team memory files: it shouldn't have, so the user is told."""
    now = set((_git(root, "status", "--porcelain") or "").splitlines())
    paths = []
    for line in sorted(now - before):
        path = line[3:].strip().strip('"')
        if path.startswith(FOLDER) or path.startswith(".mnemolith") or path in (INDEX, ATTRIBUTES):
            continue
        paths.append(path)
    return paths


def git_state(root: Path) -> set:
    return set((_git(root, "status", "--porcelain") or "").splitlines())


def pointer_files(root: Path) -> List[Path]:
    """Notes files AI tools read on their own (CLAUDE.md, AGENTS.md) that don't point at mnemolith.md yet. One kept
    online only isn't read, so it isn't listed (pointer_files_not_downloaded)."""
    out = []
    for name in ("CLAUDE.md", "AGENTS.md"):
        path = root / name
        try:
            if not path.is_file():
                continue
            server.must_be_here(path)
            if POINTER_MARK not in path.read_text(encoding="utf-8", errors="replace"):
                out.append(path)
        except OSError:  # server.NotDownloaded too
            pass
    return out


def pointer_files_not_downloaded(root: Path) -> List[Path]:
    """CLAUDE.md and AGENTS.md when they're kept online only (Windows): neither read nor written."""
    return [root / name for name in ("CLAUDE.md", "AGENTS.md")
            if (root / name).is_file() and server.not_downloaded(root / name)]


def add_pointer(root: Path) -> List[Path]:
    """Adds one line to CLAUDE.md / AGENTS.md telling AI tools without Mnemolith to read mnemolith.md. No AI tool
    reads that file by itself; they do read these. Never in Claude Desktop, which doesn't write notes files into
    the person's folder."""
    done = []
    if hints.desktop():
        return done
    for path in pointer_files(root):
        try:
            server.must_be_here(path)  # went online only since it was listed: left alone
        except server.NotDownloaded:
            continue
        raw = path.read_bytes().decode("utf-8", errors="replace")
        newline = "\r\n" if "\r\n" in raw else "\n"
        gap = "" if not raw else newline if raw.endswith(("\n", "\r")) else newline * 2
        with open(path, "a", encoding="utf-8", newline="") as f:
            f.write(gap + POINTER_MARK + newline + POINTER + newline)
        done.append(path)
    return done


# ---------- checking a pull request ----------
#
# Run in CI (see `mnemolith team action`): which team memories depend on something this branch changed, without
# the memory itself being confirmed, edited or retired in the same branch. Needs only git: no engine, no model.

def _git(root: Path, *args: str) -> Optional[str]:
    try:
        out = gitutil.run(root, *args, capture_output=True, text=True, timeout=30, encoding="utf-8")
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _git_bytes(root: Path, *args: str) -> Optional[bytes]:
    """_git's output as bytes, for a document's version from history."""
    try:
        out = gitutil.run(root, *args, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def pr_check(root: Path, base: str) -> List[dict]:
    """[{name, text, path, why}] for each team memory this branch may have made out of date."""
    start = (_git(root, "merge-base", base, "HEAD") or "").strip()
    if not start:
        raise TeamError(f"Couldn't compare with {base}. In CI, check out with full history (fetch-depth: 0).")
    # what the branch changed, uncommitted edits included: in CI they're the same, and locally that's what you want
    touched = {f for f in (_git(root, "diff", "--name-only", start) or "").splitlines() if f}
    touched |= {f for f in (_git(root, "ls-files", "--others", "--exclude-standard") or "").splitlines() if f}
    found = []
    for mem in current(root):
        own = mem.path.relative_to(root).as_posix()
        if own in touched:
            continue  # someone looked at it in this branch: confirmed, reworded or new
        why = []
        for link, _saved in mem.files:
            path, name = split_link(root, link)
            if name:
                if path not in touched:
                    continue
                from . import dochash
                if dochash.has_parts(path) and not as_before(path, _saved):  # a section, sheet or page: by bytes
                    before = _git_bytes(root, "show", f"{start}:{path}")
                    try:
                        was = dochash.part_of_bytes(before, Path(path).suffix, name) if before is not None else "missing"
                        now = _now(root, link, changing=True)
                    except server.FileChanging:  # a PDF that couldn't be read just now: nothing to say about it
                        continue
                    if now == server.UNREADABLE:
                        continue  # couldn't be read: nothing to say about it
                else:
                    if server.not_downloaded(root / path):
                        continue  # not on this computer: nothing to compare it with
                    before = _git(root, "show", f"{start}:{path}")
                    after = (root / path).read_bytes().decode("utf-8", errors="replace") if (root / path).is_file() else None
                    was = _section_print(before, name, is_markdown(path)) if before is not None else "missing"
                    now = _section_print(after, name, is_markdown(path)) if after is not None else "missing"
                if was != now:
                    why.append(f"`{name}` in `{path}` {'changed' if now != 'missing' else 'is gone'}")
            elif path in touched:
                why.append(f"`{path}` {'changed' if (root / path).exists() else 'was deleted or moved'}")
            elif any(f.startswith(path.rstrip("/") + "/") for f in touched):
                why.append(f"files in `{path}/` changed")
        if why:
            found.append({"name": mem.name, "text": mem.one_line, "path": own, "why": why})
    return found


def pr_description(root: Path, base: str = "") -> str:
    """A description for a pull request that adds team memories, for the person opening it to paste: what the files
    are, what to review, and how teammates start using it. Lists the memories this branch adds or changes compared
    with base (origin/main, or origin/master), or all of them when the branch can't be compared."""
    mems = current(root)
    start = ""
    for ref in ([base] if base else ["origin/main", "origin/master"]):
        start = (_git(root, "merge-base", ref, "HEAD") or "").strip()
        if start:
            break
    new_here = start and _git(root, "cat-file", "-e", f"{start}:{FOLDER}/README.md") is None
    if start:
        touched = {f for f in (_git(root, "diff", "--name-only", start, "--", FOLDER) or "").splitlines() if f}
        touched |= {f for f in (_git(root, "ls-files", "--others", "--exclude-standard", "--", FOLDER) or "").splitlines() if f}
        mems = [m for m in mems if m.path.relative_to(root).as_posix() in touched]
    n = len(mems)
    listed = "\n".join(f"- {m.one_line if len(m.one_line) <= 120 else m.one_line[:119].rstrip() + '…'}" for m in mems[:10])
    listed += f"\n- …and {n - 10} more" if n > 10 else ""
    what = (f"This sets up team memory for this repo with {n} {'memory' if n == 1 else 'memories'}" if new_here or not start
            else f"This adds or changes {n} team {'memory' if n == 1 else 'memories'}")
    return f"""## Team memory for our AI coding tools

{what} for [Mnemolith](https://mnemolith.dev/team.html): things our AI tools (Claude Code, Cursor, Codex) should know \
about this repo, one small file each in `.mnemolith/team/memories/`.

- Each one is linked to the code it describes, and flagged for everyone when that code changes.
- Changes to team memory come through pull requests like this one, so we review them like code.
- `mnemolith.md` lists them one line each, for anyone not using Mnemolith.

**What to review:** each memory is true, worth every teammate's AI knowing, and has nothing private in it.
{(chr(10) + listed + chr(10)) if n else ""}
**To use it after this merges:** install Mnemolith (`curl -fsSL https://mnemolith.dev/install.sh | sh`, or \
[other ways](https://mnemolith.dev/install.html)), then run `mnemolith team init` in your copy of the repo. \
Nothing changes for anyone who doesn't.
"""


COMMENT_MARK = "<!-- mnemolith-team-check -->"  # how the workflow finds its own comment to update it


def pr_comment(found: List[dict]) -> str:
    """The pull request comment for pr_check's findings, as Markdown. Empty if there's nothing to say."""
    if not found:
        return ""
    n = len(found)
    lines = [COMMENT_MARK, f"### {n} team {'memory' if n == 1 else 'memories'} may be out of date after this pull request", "",
             "Your team's AI tools rely on these. Each depends on something this pull request changes, and "
             "wasn't updated with it:", ""]
    for f in found:
        lines += [f"- **{f['text']}**", f"  {'; '.join(f['why'])}. Memory: `{f['name']}`"]
    first = found[0]["name"]
    commands = [(f"mnemolith team confirm {first}", "still true"), (f"mnemolith team edit {first} \"...\"", "reword it"),
                (f"mnemolith team retire {first}", "no longer true")]
    wide = max(len(c) for c, _ in commands)
    lines += ["", "Check the code, then in this branch:", "", "```sh",
              *(f"{c.ljust(wide)}  # {why}" for c, why in commands), "```"]
    if n > 1:
        lines += ["", "For the others, use their names in place of that one."]
    lines += ["", "Commit the change and push; this comment updates.", "",
              "<sub>Checked by [Mnemolith](https://mnemolith.dev/team.html) team memory.</sub>"]
    return "\n".join(lines) + "\n"


WORKFLOW = ".github/workflows/mnemolith-team.yml"
WORKFLOW_TEXT = """# Comments on a pull request when it changes something a team memory depends on, so out-of-date
# knowledge is caught in review. Written by `mnemolith team action`; yours to edit.
# Actions are pinned to exact commits (the version is in the comment), so a moved tag can't change what runs.
name: Team memory check

on:
  pull_request:

permissions:
  contents: read
  pull-requests: write

jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: astral-sh/setup-uv@d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86 # v5.4.2
      - name: Check team memories against this pull request
        env:
          BASE: ${{ github.base_ref }}  # passed as a variable, never pasted into the command itself
        run: uvx mnemolith team check --base "origin/$BASE" --markdown > team-memory.md
      - name: Comment on the pull request
        continue-on-error: true  # pull requests from forks can't comment
        env:
          GH_TOKEN: ${{ github.token }}
          PR: ${{ github.event.pull_request.number }}
        run: |
          # one comment per pull request, updated on each push instead of a new one every time
          old=$(gh api "repos/$GITHUB_REPOSITORY/issues/$PR/comments" --paginate \\
                --jq '.[] | select(.body | contains("<!-- mnemolith-team-check -->")) | .id' | tail -n 1)
          if [ ! -s team-memory.md ] && [ -n "$old" ]; then
            printf '%s\\n%s\\n' '<!-- mnemolith-team-check -->' \\
              'All team memories this pull request touches are up to date now.' > team-memory.md
          fi
          if [ -s team-memory.md ]; then
            if [ -n "$old" ]; then
              gh api -X PATCH "repos/$GITHUB_REPOSITORY/issues/comments/$old" -F body=@team-memory.md > /dev/null
            else
              gh pr comment "$PR" --body-file team-memory.md
            fi
          fi
"""


def write_workflow(root: Path) -> bool:
    path = root / WORKFLOW
    if hints.desktop() or path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(WORKFLOW_TEXT, encoding="utf-8")
    return True
