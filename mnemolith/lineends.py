"""
How git would store a file's line endings, worked out without running git for each file. Used only on Windows
(server.AS_GIT_STORES), where the working copy usually has CRLF and git stores LF, so the hash of the raw bytes
isn't the git blob Mender looks up.

The rules are git's own (convert.c, convert_attrs and crlf_to_git, when a file is checked in):
- the `text` attribute (else the old `crlf` one): set means text, unset (`-text`, `binary`) means never converted,
  `text=auto` means converted unless git's binary test says it isn't text;
- an `eol` attribute makes a file text (or keeps it auto under `text=auto`);
- with none of those, core.autocrlf true or input works like `text=auto`, and false or unset converts nothing.
Converting means CRLF becomes LF; a lone CR stays.

core.autocrlf (and core.attributesFile, core.ignorecase) come from one `git config --list --show-origin` per
repo, so every level git reads counts (Git for Windows sets autocrlf in its system config). It's asked again only
when one of the files that answer came from, a file an include/includeIf points to, the repo's, worktree's or
user's config file, or a GIT_CONFIG* variable changes (_config_stamp). .gitattributes files are read from the
working tree, as `git add` does, plus .git/info/attributes and the global attributes file. Not read: the system
attributes file (Git for Windows' only sets diff drivers), filter (LFS), ident and working-tree-encoding.
A plain folder, or a repo where git isn't usable (gitutil), keeps the raw bytes: nothing is converted there.
If `git config` fails or times out, or an attributes file is there but can't be read, the answer is UNKNOWN
(hashed raw) and nothing is remembered: git is asked again on a later call, at most every RETRY_SECONDS;
meanwhile server._same_raw_bytes accepts either form, so nothing is flagged for it.

Not modelled: git also keeps CRLF in a text=auto (or autocrlf) file whose version in the index already has CRLF
(convert.c, has_crlf_in_index), which can't be seen without reading the index. server covers what that breaks
with one `git cat-file -e` when a link is saved, and when an old raw hash would be upgraded: if git has the raw
blob, that one is used (server._as_git_has_it, _same_raw_bytes). What's left: a link saved to such a file while
it's edited and not yet added to git saves the LF hash, which git never gets; staleness and moves are right for
it, but Mender finds no old version of it.
"""
import errno
import os
import re
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from . import gitutil

RAW, TEXT, AUTO = "raw", "text", "auto"  # never converted; always CRLF -> LF; CRLF -> LF unless binary
UNKNOWN = "unknown"  # git's settings couldn't be read just now: hashed raw, and staleness accepts either form
RETRY_SECONDS = 5.0  # after a failed `git config`, the most often it's asked again for one repo

_settings = {}  # repo top -> (config stamp, files it covers, (autocrlf, attributes file, ignorecase))
_failed = {}  # repo top -> time.monotonic() of its last failed `git config`, which is never kept as an answer
_rules = {}  # attributes file -> ((mtime_ns, size), [(pattern, [(name, value)])], {macro: [(name, value)]})
_lock = threading.Lock()


def rule(path: Path) -> str:
    """RAW, TEXT or AUTO: what git does to this file's line endings when it's checked in (see the module's doc).
    UNKNOWN when git's settings couldn't be read (git failed or timed out); asked again RETRY_SECONDS later."""
    top = gitutil.dot_git(Path(path).parent)
    if top is None or not gitutil.usable():
        return RAW
    rel = _relative(Path(path), top)
    if rel is None:
        return RAW
    settings = _git_settings(top)
    if settings is None:
        return UNKNOWN
    autocrlf, attributes_file, icase = settings
    try:
        attrs = attributes(top, rel, attributes_file, icase)
    except Unreadable:
        return UNKNOWN
    return action(attrs.get("text"), attrs.get("crlf"), attrs.get("eol"), autocrlf)


def action(text, crlf, eol, autocrlf) -> str:
    """convert.c's crlf_action for checking in, from the attributes' values (True set, False unset, None
    unspecified, else the string) and core.autocrlf (True, False or "input")."""
    found = _from_attribute(text)
    if found is None:
        found = _from_attribute(crlf)
    if found != RAW and eol in ("lf", "crlf") and found != AUTO:
        found = TEXT
    if found is None:
        found = AUTO if autocrlf in (True, "input") else RAW
    return found


def _from_attribute(value) -> Optional[str]:
    if value is True or value == "input":
        return TEXT
    if value is False:
        return RAW
    return AUTO if value == "auto" else None


def _relative(path: Path, top: Path) -> Optional[str]:
    try:
        return Path(os.path.abspath(path)).relative_to(top).as_posix()
    except ValueError:
        pass
    try:  # gitutil.dot_git may have found the repo through the real (symlink-free) folder
        return path.resolve().relative_to(top.resolve()).as_posix()
    except (ValueError, OSError, RuntimeError):
        return None


def _bool(value: Optional[str]):
    if value is None:  # "[core] autocrlf" with no "=": true
        return True
    v = value.strip().lower()
    if v == "input":
        return "input"
    return v in ("true", "yes", "on", "1")


def _config_stamp(top: Path, more=()) -> tuple:
    """What git's settings here depend on that can be seen without running git: the GIT_CONFIG* variables and the
    mtime and size of the repo's config files (common and worktree), the user's (GIT_CONFIG_GLOBAL, ~/.gitconfig,
    $XDG_CONFIG_HOME/git/config) and `more`: the files the last answer came from (the system config among them)
    and the ones its include and includeIf lines point to, whether they're there yet or not."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    files = [os.environ.get("GIT_CONFIG_GLOBAL"), Path.home() / ".gitconfig",
             (Path(xdg) if xdg else Path.home() / ".config") / "git" / "config"]
    for git_dir in dict.fromkeys(d for d in (_git_dir(top), _own_git_dir(top)) if d is not None):
        files += [git_dir / "config", git_dir / "config.worktree"]
    stamp = [tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith("GIT_CONFIG")))]
    for f in [*files, *more]:
        try:
            st = os.stat(f) if f else None
            stamp.append((str(f), st.st_mtime_ns, st.st_size) if st else None)
        except OSError:
            stamp.append((str(f), None))
    return tuple(stamp)


def _git_settings(top: Path) -> Optional[tuple]:
    """(autocrlf, attributes file, ignorecase) for this repo, or None if `git config` failed or timed out. A failure
    is never kept as an answer: git is asked again on a later call, at most every RETRY_SECONDS."""
    key = str(top)
    with _lock:
        hit, failed = _settings.get(key), _failed.get(key)
    if hit and hit[0] == _config_stamp(top, hit[1]):
        return hit[2]
    if failed is not None and time.monotonic() - failed < RETRY_SECONDS:
        return None
    before = _config_stamp(top)  # taken before git runs, so a change while it runs is seen next time
    try:
        out = gitutil.run(top, "config", "-z", "--show-origin", "--list", capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        out = None
    if out is None or out.returncode not in (0, 1):  # 1: nothing is set, an answer. Anything else isn't.
        with _lock:
            _failed[key] = time.monotonic()
        return None
    autocrlf, attributes_file, icase = False, None, False
    origins = []  # every file the answer came from, and every file an include line names
    fields = (out.stdout or b"").split(b"\0") if out.returncode == 0 else []
    for origin, entry in zip(fields[0::2], fields[1::2]):  # -z --show-origin: "file:<path>" NUL "key\nvalue" NUL
        origin = origin.decode("utf-8", errors="replace")
        source = top / origin[len("file:"):] if origin.startswith("file:") else None  # relative to `top`
        if source is not None and source not in origins:
            origins.append(source)
        name, nl, value = entry.decode("utf-8", errors="replace").partition("\n")
        value = value if nl else None
        if name == "core.autocrlf":
            autocrlf = _bool(value)
        elif name == "core.ignorecase":
            icase = _bool(value) is True
        elif name == "core.attributesfile" and value:
            attributes_file = os.path.expanduser(value)
        elif name.startswith(("include.", "includeif.")) and name.endswith(".path") and value:
            target = Path(os.path.expanduser(value))  # relative to the file the include line is in
            origins.append(target if target.is_absolute() or source is None else source.parent / target)
            own = _own_git_dir(top)
            if name.startswith("includeif.onbranch:") and own is not None:
                origins.append(own / "HEAD")  # whether it applies changes with the branch checked out
    more = tuple(origins)
    stamp = before + _config_stamp(top, more)[len(before):]
    with _lock:
        _failed.pop(key, None)
        _settings[key] = (stamp, more, (autocrlf, attributes_file, icase))
    return autocrlf, attributes_file, icase


def _global_attributes(attributes_file: Optional[str]) -> Path:
    if attributes_file:
        return Path(attributes_file)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "git" / "attributes"


def _info_attributes(top: Path) -> Optional[Path]:
    """$GIT_DIR/info/attributes."""
    git_dir = _git_dir(top)
    return git_dir / "info" / "attributes" if git_dir else None


def _own_git_dir(top: Path) -> Optional[Path]:
    """The repo's own git folder: for a linked worktree, its folder under .git/worktrees (config.worktree there)."""
    dot = top / ".git"
    try:
        if dot.is_dir():
            return dot
        line = dot.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return (top / line[len("gitdir:"):].strip()).resolve() if line.startswith("gitdir:") else None


def _git_dir(top: Path) -> Optional[Path]:
    """The repo's git folder (its common one, for a worktree or submodule whose .git is a file), or None."""
    dot = top / ".git"
    try:
        if dot.is_dir():
            return dot
        line = dot.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    git_dir = (top / line[len("gitdir:"):].strip()).resolve()
    try:
        common = (git_dir / "commondir").read_text(encoding="utf-8", errors="replace").strip()
        git_dir = (git_dir / common).resolve()
    except OSError:
        pass
    return git_dir


def attributes(top: Path, rel: str, attributes_file: Optional[str] = None, icase: bool = False) -> dict:
    """The attributes git gives repo-relative path `rel`: name -> True, False, None (unspecified) or a string.
    Lowest priority first: the global file, then .gitattributes from the top folder down to the file's own,
    then .git/info/attributes. In each, later lines win, and a macro (`binary`, or an `[attr]` line) set on a
    path sets what it stands for."""
    folders = rel.split("/")[:-1]
    sources = [(_global_attributes(attributes_file), "", True), (top / ".gitattributes", "", True)]
    sources += [(top.joinpath(*folders[:i], ".gitattributes"), "/".join(folders[:i]), False)
                for i in range(1, len(folders) + 1)]
    info = _info_attributes(top)
    if info is not None:
        sources.append((info, "", True))
    parsed = [(base, *_read(path, icase, macros_allowed)) for path, base, macros_allowed in sources]
    macros = {"binary": [("diff", False), ("merge", False), ("text", False)]}
    for _base, _lines, defined in parsed:
        macros.update(defined)
    state = {}

    def put(name, value, depth=0):
        state[name] = value
        if value is True and name in macros and depth < 8:
            for n, v in macros[name]:
                put(n, v, depth + 1)

    name_part = rel.rsplit("/", 1)[-1]
    for base, lines, _defined in parsed:
        if base:
            here = rel[len(base) + 1:]
        else:
            here = rel
        for pattern, settings in lines:
            if pattern.fullmatch(name_part if pattern.basename else here):
                for n, v in settings:
                    put(n, v)
    return state


class _Pattern:
    def __init__(self, regex, basename):
        self.regex, self.basename = regex, basename

    def fullmatch(self, s):
        return self.regex.fullmatch(s)


class Unreadable(OSError):
    """An attributes file that's there but couldn't be read: the rule is UNKNOWN, never a guess without it."""


_ABSENT = (errno.ENOENT, errno.ENOTDIR)  # what git, too, takes for "no attributes file here"


def _read(path: Path, icase: bool, macros_allowed: bool) -> tuple:
    """([(pattern, [(name, value)])], {macro: [(name, value)]}) for one attributes file; empty if it's not there.
    Kept while the file's mtime and size stay the same. Raises Unreadable if it's there but can't be read."""
    try:
        st = path.stat()
        if stat.S_ISDIR(st.st_mode):
            return [], {}  # a folder with that name: git ignores it, and so does this
        stamp = (st.st_mtime_ns, st.st_size, icase, macros_allowed)
        with _lock:
            hit = _rules.get(str(path))
        if hit and hit[0] == stamp:
            return hit[1], hit[2]
        from . import server  # server imports this module
        server.must_be_here(path)  # kept online only (Windows): never read, the rule is UNKNOWN
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError as e:
        if e.errno in _ABSENT:
            return [], {}
        raise Unreadable(f"{path}: {e}") from e
    lines, macros = [], {}
    for line in text.splitlines():
        line = line.lstrip(" \t\r\n")
        if not line or line.startswith("#"):
            continue
        pattern, rest = _first_word(line)
        settings = [_setting(word) for word in rest.split()]
        if pattern.startswith("[attr]"):
            if macros_allowed:
                macros[pattern[len("[attr]"):]] = settings
            continue
        if not pattern or pattern.startswith("!") or pattern.endswith("/"):
            continue  # negative patterns aren't allowed, and a folder pattern never matches a file
        lines.append((_compile(pattern, icase), settings))
    with _lock:
        _rules[str(path)] = (stamp, lines, macros)
    return lines, macros


_C_ESCAPES = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}


def _first_word(line: str) -> tuple:
    """The pattern and the rest of the line. A pattern starting with a quote is C-quoted (git's unquote_c_style:
    \\a \\b \\f \\n \\r \\t \\v \\\\ \\" and three octal digits for a byte, so a UTF-8 name can be spelled byte by
    byte); if it isn't a valid one, git takes the line as unquoted, and so does this."""
    if line.startswith('"'):
        quoted = _unquote_c(line)
        if quoted is not None:
            return quoted
    m = re.match(r"(\S+)(.*)", line, re.S)
    return m.group(1), m.group(2)


def _unquote_c(line: str) -> Optional[tuple]:
    out, i = bytearray(), 1
    while i < len(line):
        c = line[i]
        if c == '"':
            return out.decode("utf-8", errors="replace"), line[i + 1:]
        if c != "\\":
            out += c.encode("utf-8", errors="surrogateescape")
            i += 1
            continue
        nxt = line[i + 1:i + 2]
        if nxt in _C_ESCAPES:
            out.append(_C_ESCAPES[nxt])
            i += 2
        elif re.fullmatch(r"[0-3][0-7]{2}", line[i + 1:i + 4]):  # git takes \4xx to \7xx as no valid quoting
            out.append(int(line[i + 1:i + 4], 8))
            i += 4
        else:
            return None
    return None  # no closing quote


def _setting(word: str) -> tuple:
    if word.startswith("-"):
        return word[1:], False
    if word.startswith("!"):
        return word[1:], None
    name, eq, value = word.partition("=")
    return (name, value) if eq else (name, True)


class _Invalid(Exception):
    """A pattern git's wildmatch gives up on (an unclosed "[", an unknown "[:class:]", a "\" at the end): it
    matches nothing, as in git."""


NOTHING = re.compile("(?!)")

# wildmatch's [:class:] names, by git's own ASCII ctype (git-compat-util.h), as regex class contents
_CLASSES = {"alnum": "A-Za-z0-9", "alpha": "A-Za-z", "blank": " \\t", "cntrl": "\\x00-\\x1f\\x7f", "digit": "0-9",
            "graph": "!-~", "lower": "a-z", "print": " -~", "punct": "!-/:-@\\[-`{-~", "space": "\\t\\n\\r ",
            "upper": "A-Z", "xdigit": "0-9A-Fa-f"}


def _compile(pattern: str, icase: bool) -> _Pattern:
    """A gitattributes pattern (git's wildmatch, with WM_PATHNAME) as a regex. With no "/" it matches the file's
    name at any depth; otherwise the path from the attributes file's folder, with "**" for any number of folders.
    A pattern git can't use matches nothing."""
    flags = re.S | (re.I if icase else 0)
    try:
        if "/" not in pattern:
            return _Pattern(re.compile(_segment(pattern), flags), True)
        segments = _segments(pattern.lstrip("/"))
        out, last = "", len(segments) - 1
        for i, seg in enumerate(segments):
            if seg == "**":  # "**/" anywhere: any folders or none; "/**" at the end: everything inside
                out += ".*" if i == last else "(?:.*/)?"
            else:
                out += _segment(seg) + ("" if i == last else "/")
        return _Pattern(re.compile(out, flags), False)
    except (_Invalid, re.error):
        return _Pattern(NOTHING, "/" not in pattern)


def _segments(pattern: str) -> list:
    """The pattern split at each "/" that isn't inside a bracket expression or escaped."""
    out, i, here = [], 0, 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            i = _bracket(pattern, i)[1]
            continue
        if c == "/":
            out.append(pattern[here:i])
            here = i + 1
        i += 1
    out.append(pattern[here:])
    return out


def _segment(seg: str) -> str:
    out, i = "", 0
    while i < len(seg):
        c = seg[i]
        if c == "*":
            while i + 1 < len(seg) and seg[i + 1] == "*":
                i += 1
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif c == "[":
            part, i = _bracket(seg, i)
            out += part
            continue
        elif c == "\\":
            if i + 1 >= len(seg):
                raise _Invalid("a \\ at the end")
            i += 1
            out += re.escape(seg[i])
        else:
            out += re.escape(c)
        i += 1
    return out


def _bracket(seg: str, i: int) -> tuple:
    """The bracket expression starting at seg[i] ("["), read as git's wildmatch.c (dowild) reads it: "!" or "^"
    first negates; a "]" first is a character; "\" escapes; "a-z" is a range (none if it runs backwards, like
    "z-a"); "-" first, last or right after a range is a character; "[:alpha:]" and the other classes; "[:" not
    closed by ":]" is a "[" character. Never matches "/". Returns (regex, index after the closing "]")."""
    j = i + 1
    negated = j < len(seg) and seg[j] in "!^"
    j += negated
    items, prev, first = [], None, True
    while True:
        if j >= len(seg):
            raise _Invalid("no closing ]")
        c = seg[j]
        if c == "]" and not first:
            break
        first = False
        if c == "\\":
            j += 1
            if j >= len(seg):
                raise _Invalid("a \\ at the end")
            items.append(re.escape(seg[j]))
            prev = seg[j]
        elif c == "-" and prev is not None and j + 1 < len(seg) and seg[j + 1] != "]":
            j += 1
            high = seg[j]
            if high == "\\":
                j += 1
                if j >= len(seg):
                    raise _Invalid("a \\ at the end")
                high = seg[j]
            if prev <= high:
                items.append(re.escape(prev) + "-" + re.escape(high))
            prev = None
        elif c == "[" and seg[j + 1:j + 2] == ":":
            close = seg.find("]", j + 2)
            if close < 0:
                raise _Invalid("no closing ]")
            if close - (j + 2) - 1 < 0 or seg[close - 1] != ":":  # not a class: "[" is a character
                items.append(re.escape("["))
                prev = "["
            else:
                name = seg[j + 2:close - 1]
                if name not in _CLASSES:
                    raise _Invalid(f"no class [:{name}:]")
                items.append(_CLASSES[name])
                prev, j = None, close
        else:
            items.append(re.escape(c))
            prev = c
        j += 1
    body = "".join(items)
    if negated:
        return "[^/" + body + "]", j + 1
    return ("(?!/)[" + body + "]" if body else "(?!)"), j + 1


# git's text check (convert.c, gather_stats and convert_is_binary): a file with a lone CR or a NUL, or with more
# than one byte in 128 that isn't printable, isn't text, and AUTO leaves it alone.
_NOT_PRINTABLE = bytes(b for b in range(256) if (b < 32 and b not in b"\b\t\n\r\x1b\x0c") or b == 127)
_KEEP_NOT_PRINTABLE = bytes(b for b in range(256) if b not in _NOT_PRINTABLE)


class Stats:
    """git's counts for its text check, gathered chunk by chunk."""

    def __init__(self):
        self.crlf = self.cr = self.lf = self.nul = self.not_printable = self.total = 0
        self.last = b""

    def add(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.crlf += chunk.count(b"\r\n") + (self.last == b"\r" and chunk[:1] == b"\n")
        self.cr += chunk.count(b"\r")
        self.lf += chunk.count(b"\n")
        self.nul += chunk.count(b"\0")
        self.not_printable += len(chunk.translate(None, _KEEP_NOT_PRINTABLE))
        self.total += len(chunk)
        self.last = chunk[-1:]

    def binary(self) -> bool:
        not_printable = self.not_printable - (self.last == b"\x1a")  # a DOS end-of-file mark at the end is fine
        printable = self.total - self.cr - self.lf - self.not_printable
        return self.cr > self.crlf or self.nul > 0 or (printable >> 7) < not_printable

    def converts(self, how: str) -> bool:
        """Whether git would change these bytes when checking them in under rule `how`."""
        return self.crlf > 0 and (how == TEXT or (how == AUTO and not self.binary()))
