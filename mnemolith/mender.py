"""
Mender: drafts the fix for memories that went stale, and waits for you to approve it.

When a file a memory depends on changes, Mnemolith marks the memory stale. Mender then tries to draft what's true
now, two ways, neither of which needs an API key or sends anything anywhere:

1. Rules, in plain code. Many changes are mechanical: `postgres:16` became `mysql:8`, `redis==5.0.0` became
   `redis==5.2.1`, a file moved, or only a comment changed. Mender compares the version of each file the memory
   was saved against (from git) with the file now, and rewrites the memory to match, or suggests it's still true.
2. Your AI tool. For changes rules can't settle, the AI tool you already use (Claude Code, Cursor, Codex) reads
   the stale memories with `list_stale` and submits a draft with `propose_fix`.

Either way, a draft is only a suggestion: nothing changes until you approve it in the dashboard. Approving is
refused if the files changed again after the draft was made (it would be based on old code), or if the memory was
already settled some other way. Drafts from AI tools are checked against the code: quotes and new version numbers
must actually appear in the files, or the draft is marked unverified.

Mender is optional. `mnemolith setup` asks whether to turn it on; `mnemolith mender on|off` changes it later.
"""
import difflib
import json
import hashlib
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import config, gitutil, hints, server

SETTINGS_FILE = config.SETTINGS_FILE
DRAFTS_KEY = "mnemolith:mender:"  # mnemolith:mender:<project> -> JSON {memory id: draft}
MAX_FILE_BYTES = 400_000          # bigger files aren't diffed (they're rarely what a memory is about)


# ---------- on / off ----------

def enabled() -> bool:
    return config.mender_enabled()


def set_enabled(on: bool) -> None:
    try:
        settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            settings = {}
    except (OSError, ValueError):
        settings = {}
    from . import engine
    engine.check_scratch_home(SETTINGS_FILE)  # a scratch run never writes the real settings
    settings["mender"] = bool(on)
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)


# ---------- the drafts store (in the engine, so the dashboard and every AI session share it) ----------

def load_drafts(project: str) -> Dict[str, dict]:
    raw = server.db().get(DRAFTS_KEY + project)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def save_drafts(project: str, drafts: Dict[str, dict]) -> None:
    server.db().set(DRAFTS_KEY + project, json.dumps(drafts) if drafts else "")  # the engine has no DEL


def put_draft(project: str, draft: dict) -> None:
    drafts = load_drafts(project)
    drafts[draft["memory_id"]] = draft
    save_drafts(project, drafts)


def drop_draft(project: str, memory_id: str) -> None:
    drafts = load_drafts(project)
    if drafts.pop(memory_id, None) is not None:
        save_drafts(project, drafts)


# ---------- reading memories and files ----------

def _pairs(reply) -> dict:
    return dict(zip(reply[0::2], reply[1::2]))


def _links(files: str) -> List[Tuple[str, str]]:
    """"a.py@<hash>,b.yml@<hash>" -> [("a.py", "<hash>"), ...]"""
    return [tuple(f.rsplit("@", 1)) for f in files.split(",") if "@" in f]


def _file_links(root: Path, files: str) -> List[Tuple[str, str, str]]:
    """"a.py@<hash>,b.py#product@<hash>" -> [("a.py", "a.py", "<hash>"), ("b.py#product", "b.py", "<hash>")]:
    each link, the file it's in, and its saved hash. The saved hash is the whole file's; the rules then compare
    only the part (see _part_versions)."""
    from . import team
    return [(link, team.split_link(root, link)[0], saved) for link, saved in _links(files)]


def _file_of(root: Path, link: str) -> str:
    from . import team
    return team.split_link(root, link)[0]


def _label(root: Path, link: str) -> str:
    from . import team
    return team.describe(link, root)


BINARY_NOTE = "binary file, not compared"
# What a part of a document is, and what the document is, for saying which part changed (ui.DOCUMENT_PARTS, ui.KINDS)
DOCUMENT_PART_KINDS = {".docx": ("section", "Word document"), ".xlsx": ("sheet", "Excel workbook"),
                       ".pdf": ("page", "PDF")}


def _not_compared(link: str, path: str, now: Optional[str] = None) -> str:
    """Says a file the rules don't compare changed: "plan.docx changed (binary file, not compared)", or for a part
    of a Word, Excel or PDF file the part and its kind: "section “Pricing” in plan.docx changed (Word document, not
    compared)", "sheet “Q1” in …", "page 3 in …". `link` is the saved link (path#part), `now` where the file is now
    when it moved."""
    from . import pdfpart
    now = now or path
    name = link[len(path) + 1:] if link.startswith(path + "#") else ""
    kinds = DOCUMENT_PART_KINDS.get(Path(now).suffix.lower())
    if not name or not kinds:
        return f"{now} changed ({BINARY_NOTE})"
    part_kind, file_kind = kinds
    page = pdfpart.page_number(name) if part_kind == "page" else None
    words = f"page {page}" if page is not None else f"{'part' if part_kind == 'page' else part_kind} “{name}”"
    return f"{words} in {now} changed ({file_kind}, not compared)"


def _binary_changed(root: Path, path: str, saved: str) -> bool:
    """Whether `path` is a file that isn't text (team.is_binary: a document, picture, archive, or anything with a
    NUL byte) and differs from the saved version. The rules don't compare such files line by line: decoded bytes
    say nothing about a fact, so the memory is left for a decision."""
    from . import team
    p = _inside(root, path)
    try:
        if p is None or not p.is_file() or not team.is_binary(p):
            return False
    except server.NotDownloaded:
        return False  # never read; content_hashes below would say NOT_DOWNLOADED, which isn't a change
    return server.content_hashes([path], root, like={path: saved})[path] not in (  # unread: can't tell
        saved, server.NOT_DOWNLOADED, server.UNREADABLE)


def get_memory(memory_id: str) -> Optional[dict]:
    got = server.run("MEM.GET", memory_id)
    return _pairs(got) if got else None


def needs_decision(memory: dict) -> bool:
    """Stale because a linked file changed (not retired on purpose by someone)."""
    return memory.get("status") == "stale" and server.status_reason(memory["id"]).endswith(server.FILE_CHANGE)


def _git(root: Path, *args: str, stdin: Optional[str] = None) -> Optional[str]:
    try:
        r = gitutil.run(root, *args, input=stdin, capture_output=True, text=True,
                        timeout=10, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def old_version(root: Path, blob: str) -> Optional[str]:
    """A file's contents as they were when the memory was saved, if git has that version (it does once the
    file was committed or staged at that version)."""
    if not blob or blob == "missing" or not re.fullmatch(r"[0-9a-f]{40}", blob):
        return None
    out = _git(root, "cat-file", "-p", blob)
    return out if out is not None and len(out) <= MAX_FILE_BYTES else None


def current_version(root: Path, path: str) -> Optional[str]:
    p = _inside(root, path)
    if p is None or not p.is_file():
        return None
    try:
        if p.stat().st_size > MAX_FILE_BYTES or server.not_downloaded(p):  # not downloaded: never read
            return None
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _unread(root: Path, path: str) -> bool:
    """Whether a linked file may be there but couldn't be read (server.UNREADABLE: a permission error, a folder
    that can't be listed)."""
    return server.content_hashes([path], root).get(path) == server.UNREADABLE


def _inside(root: Path, path: str) -> Optional[Path]:
    p = (root / path).resolve()
    r = root.resolve()
    return p if p == r or r in p.parents else None


def find_move(root: Path, path: str, blob: str) -> Optional[str]:
    """Where a missing file went: another file with exactly the saved contents, or git's own rename detection
    (for files that were moved and edited). Returns the new repo-relative path, or None. In a plain folder (no
    git), only the same contents count, among the folder's files (team.files_in). A document's content hash
    ("c1-...", dochash) isn't a git blob, so it's never looked up in git's index: it's searched for like in a plain
    folder (the files git lists, in a git repo), then git's rename detection."""
    from . import dochash
    if dochash.marked(blob):
        return _same_contents_in_folder(root, path, blob) or _git_rename(root, path)
    if blob and blob != "missing":
        index = _git(root, "ls-files", "-s")
        if index is None and server.git_top_of(root) is None:
            return _same_contents_in_folder(root, path, blob)
        for line in (index or "").splitlines():
            meta, _, other = line.partition("\t")
            parts = meta.split()
            if len(parts) >= 2 and parts[1] == blob and other != path and (root / other).is_file():
                return other
        untracked = [u for u in (_git(root, "ls-files", "-o", "--exclude-standard") or "").splitlines() if u]
        if untracked:
            hashes = server.content_hashes(untracked, root, like={u: blob for u in untracked})
            for other in untracked:
                if hashes.get(other) == blob:
                    return other
    return _git_rename(root, path)


def _git_rename(root: Path, path: str) -> Optional[str]:
    for line in (_git(root, "diff", "HEAD", "-M40%", "--name-status") or "").splitlines():
        cols = line.split("\t")
        if len(cols) == 3 and cols[0].startswith("R") and cols[1] == path:
            return cols[2]
    return None


def _same_contents_in_folder(root: Path, path: str, blob: str) -> Optional[str]:
    """A plain folder's file with the saved contents (`blob`: a git blob hash, or a document's content hash,
    compared as server.file_hash makes it): same name first, then same suffix, then the rest, within team's time
    and size budgets (shared with the search_pass it's in, if any)."""
    from . import team
    budget = team._budget()
    files = [f for f in budget.files(root) if f != path]
    name, suffix = Path(path).name, Path(path).suffix
    pool = sorted(files, key=lambda f: (Path(f).name != name, Path(f).suffix != suffix))
    return team.same_contents(root, pool, blob, lambda p, stop=None: server.file_hash(p, stop, like=blob), budget)


# ---------- the rules ----------

TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")
TOKEN_CHARS = re.compile(r"[A-Za-z0-9_.\-]")
VERSION = re.compile(r"\d+(?:\.\d+)+")
# A contraction's ending ("couldn't", "wasn’t", "we're", "I'll"): with it, it's one word, so a swap never takes or
# changes a piece of it. A possessive "'s" isn't one ("Postgres's" still swaps "Postgres"), nor a prefixed quoted
# string (f'hello', r'old/dir').
CONTRACTION = r"['’](?i:t|re|ve|ll|d|m)(?!['’A-Za-z])"  # any case: "don't", "DON'T", "Don’t"
SWAP_WORD = re.compile(TOKEN.pattern + r"(?:" + CONTRACTION + r")*")
CONTRACTION_AT = re.compile(r"(?<=[A-Za-z])" + CONTRACTION)
# A number used as a value: an optional sign ("-" or "+") and then an optional "v", before either hex (0x1F) or
# digits with optional dotted parts (1.2.3) and an optional exponent (1e6, 2.5e-3), then either a unit of 1-3
# letters or a percent sign (30s, 512MB, 10%), or "-", "+" or "." parts (0.5.0-beta.1)
NUMBER = re.compile(r"[-+]?v?(?:0[xX][0-9A-Fa-f]+"
                    r"|\d+(?:\.\d+)*(?:[eE][-+]?\d+)?(?:[A-Za-z]{1,3}|%|(?:[-+.][0-9A-Za-z]+)+)?)")
COMMENT = re.compile(r"^\s*(#|//|/\*|\*|--|;|<!--|%)")
# Names people write with particular capitals, so "Postgres" -> "MySQL", not "Mysql"
NAMES = {n.lower(): n for n in (
    "MySQL", "PostgreSQL", "Postgres", "SQLite", "MariaDB", "MongoDB", "Redis", "Valkey", "Memcached", "DynamoDB",
    "CockroachDB", "ClickHouse", "Cassandra", "Elasticsearch", "OpenSearch", "Kafka", "RabbitMQ", "NATS",
    "Node", "Deno", "Bun", "npm", "pnpm", "Yarn", "Python", "Poetry", "uv", "pip", "Ruby", "Go", "Rust", "Java",
    "Kotlin", "TypeScript", "JavaScript", "React", "Vue", "Svelte", "Angular", "Next.js", "Nuxt", "Vite", "Webpack",
    "Jest", "Vitest", "pytest", "Django", "Flask", "FastAPI", "Rails", "Spring", "Express", "Nginx", "Caddy",
    "Apache", "Docker", "Podman", "Kubernetes", "Terraform", "AWS", "GCP", "Azure", "GitHub", "GitLab",
    "Ubuntu", "Debian", "Alpine", "Gunicorn", "Uvicorn", "Celery", "Sidekiq", "GraphQL", "gRPC", "Prisma")}
# Words too common to mean a changed line is about the memory
COMMON = {"the", "and", "for", "with", "this", "that", "our", "use", "uses", "used", "are", "was", "were", "has",
          "have", "not", "but", "you", "its", "all", "any", "can", "into", "from", "when", "then", "than", "also",
          "set", "run", "runs", "need", "needs", "make", "file", "files", "project", "should", "must", "will",
          "via", "per", "true", "false", "yes", "none", "null"}
# Words a swap may never replace or bring in: "the" -> "what" or "file contents" -> "it now" rewrites prose, not
# a value. Only for swaps; what counts as related (COMMON, _key_words) stays as it is. Value words (true -> false,
# yes -> no) are left out: a value change is never blocked.
SWAP_COMMON = (COMMON - {"true", "false", "yes", "none", "null"}) | {
    "it", "its", "is", "a", "an", "of", "to", "in", "on", "at", "by", "or", "as", "be", "what", "which", "who", "now",
    "here", "there", "so", "if"}


def _tokens(text: str) -> List[str]:
    return [t.rstrip(".-") for t in TOKEN.findall(text) if t.rstrip(".-")]


def _swap_tokens(text: str) -> List[str]:
    return [t.rstrip(".-") for t in SWAP_WORD.findall(text) if t.rstrip(".-")]


def _key_words(text: str) -> set:
    """The words in a memory that a changed line would have to mention to be about it."""
    return {t.lower() for t in _tokens(text)
            if (len(t) >= 3 or any(c.isdigit() for c in t)) and t.lower() not in COMMON}


def _word_re(word: str) -> re.Pattern:
    # never inside a contraction: "couldn" isn't a word in "couldn't", nor "t"
    return re.compile(r"(?<![A-Za-z0-9_])(?<![A-Za-z]['’])" + re.escape(word)
                      + r"(?![A-Za-z0-9_])(?!" + CONTRACTION + ")", re.IGNORECASE)


def _styled(new: str, found: str) -> str:
    """The replacement, written the way the memory wrote the old word (and with a known name's own capitals)."""
    if found.isupper() and len(found) > 1:
        return new.upper()
    if new.lower() in NAMES and any(c.isupper() for c in found):
        return NAMES[new.lower()]
    if found[:1].isupper() and new[:1].islower():
        return new[:1].upper() + new[1:]
    return new


def _changed_span(old: str, new: str) -> Tuple[str, str]:
    """The part of a line that changed, widened to whole words: "image: postgres:16" vs "image: mysql:8"
    -> ("postgres:16", "mysql:8"). A contraction is one word ("couldn't" -> "wasn't")."""
    def in_word(k):
        return TOKEN_CHARS.match(old[k]) or CONTRACTION_AT.match(old, k)
    i = 0
    while i < min(len(old), len(new)) and old[i] == new[i]:
        i += 1
    while i > 0 and in_word(i - 1):
        i -= 1
    j = 0
    while j < min(len(old), len(new)) - i and old[len(old) - 1 - j] == new[len(new) - 1 - j]:
        j += 1
    while j > 0 and in_word(len(old) - j):
        j -= 1
    return old[i:len(old) - j].strip(), new[i:len(new) - j].strip()


def _line_pairs(old_lines: List[str], new_lines: List[str], around: Optional[list] = None) -> Tuple[
        List[Tuple[str, str]], List[str], List[str]]:
    """Changed lines, as (old, new) pairs where a line was edited, plus lines only removed and only added. With
    `around`, also each pair's whole changed block (old lines, new lines), in the order of the pairs."""
    pairs, removed, added = [], [], []
    sm = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        olds, news = old_lines[i1:i2], new_lines[j1:j2]
        used = set()
        for o in olds:
            best, best_j = 0.0, None
            for j, n in enumerate(news):
                if j in used:
                    continue
                r = difflib.SequenceMatcher(None, o, n).ratio()
                if r > best:
                    best, best_j = r, j
            if best_j is not None and best >= 0.45:
                used.add(best_j)
                pairs.append((o, news[best_j]))
                if around is not None:
                    around.append(("\n".join(olds), "\n".join(news)))
            else:
                removed.append(o)
        added += [n for j, n in enumerate(news) if j not in used]
    return pairs, removed, added


def swaps_for(old_line: str, new_line: str) -> List[Tuple[str, str]]:
    """Value swaps one edited line implies, most specific first: the whole changed value ("postgres:16" ->
    "mysql:8"), then single words and versions inside it ("postgres" -> "mysql"). An empty list when the line only
    added something, or renames code and changes more (see _line_swaps)."""
    return _line_swaps(old_line, new_line)[0]


def _line_swaps(old_line: str, new_line: str, old_around: str = "",
                new_around: str = "") -> Tuple[List[Tuple[str, str]], bool]:
    """swaps_for, and whether the line is unsure: it renames code ("inside" -> "rel_inside") and changes something
    else too ("if inside(path, REPO):" -> "rel = rel_inside(path, REPO)"). An unsure line gives no swaps, and the
    rules then give no draft at all (a garbled draft costs more than a missing one).
    Only a real replacement makes a swap. Not one where the old value is still in the new line ("Path" ->
    "Path, stop=None", "saved" -> "saved, now": something was only added), and not a word that's still there
    ("checks and adapters" -> "checks, adapters and roles" doesn't make "adapters" -> "roles"), nor in the rest of
    the changed block (`old_around`, `new_around`: a line split in two keeps its words in the other half)."""
    out = []
    new_all, old_all = new_line + "\n" + new_around, old_line + "\n" + old_around
    new_words = {t.lower() for t in _tokens(new_all) + _swap_tokens(new_all)}
    old_words = {t.lower() for t in _tokens(old_all) + _swap_tokens(old_all)}
    o, n = _changed_span(old_line, new_line)
    ot, nt = _swap_tokens(o), _swap_tokens(n)
    if o and n and o != n and not _word_re(o).search(n) and not (ot and all(t.lower() in new_words for t in ot)):
        out.append((o, n))
    pairs, contraction = [], False
    sm = difflib.SequenceMatcher(None, [t.lower() for t in ot], [t.lower() for t in nt], autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "replace" and i2 - i1 == j2 - j1:
            for a, b in zip(ot[i1:i2], nt[j1:j2]):
                if CONTRACTION_AT.search(a) or CONTRACTION_AT.search(b):
                    contraction = True  # a contraction is prose, never a value: only the whole span may swap it
                elif a.lower() != b.lower() and a.lower() not in new_words and b.lower() not in old_words:
                    pairs.append((a, b))
    renames = [(a, b) for a, b in pairs
               if _code_rename(a, b, old_line, new_line) or _code_line(a, b, old_line, new_line)]
    if renames:
        renamed = old_line
        for a, b in renames:
            renamed = _identifier_re(a).sub(lambda m: b, renamed)
        if renamed != new_line:
            return [], True  # renamed and changed more: no draft (Anish, 2026-12-07)
    if any(_number_to_word(a, b) for a, b in pairs) or (
            any(NUMBER.fullmatch(t) for t in ot) and not any(c.isdigit() for c in n)):
        # a number used as a value became a word: no swap from this line at all, not even the whole value.
        # "postgres:16" -> "mysql:latest" with postgres -> mysql would make "MySQL 16", and with the whole value
        # alone "mysql:latest. Postgres is our DB." (b4, retries 2 and 3)
        return [], False
    if contraction:
        pairs = []  # nor its neighbours: (doesn't, never) refused with (retry, retries) kept made "doesn't retries"
    if len(o.split()) > 1 or len(n.split()) > 1:
        # a reworded span: a name in it isn't the changed value ("The folder Mnemolith keeps ..." -> "The folder
        # Claude keeps ..." isn't Mnemolith -> Claude). The whole value ("postgres:16" -> "mysql:8") still swaps.
        # Then none of the span's words swap: "| Postgres | 16 |" -> "| MySQL | 8 |" without the name would make
        # "Postgres, version 8", half a change.
        if any((a, b) not in renames and (_name_like(a) or _name_like(b)) for a, b in pairs):
            pairs = []
    out += [p for p in pairs if p not in out]
    return out, False


def _name_like(token: str) -> bool:
    """A known name (NAMES), or a word the line writes with a capital ("Mnemolith", "Claude")."""
    return token.lower() in NAMES or token[:1].isupper()


def _number_to_word(old: str, new: str) -> bool:
    """A number used as a value (NUMBER) that became something with no digit: "17380" -> "port", "16" -> "latest"."""
    return NUMBER.fullmatch(old) is not None and not any(c.isdigit() for c in new)


def _lone_contraction(side: str) -> bool:
    """One word, and a contraction ("doesn't", "wasn’t")."""
    return len(side.split()) == 1 and CONTRACTION_AT.search(side) is not None


IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DOTTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
PLAIN_WORD = re.compile(r"[A-Za-z][a-z]*")
# Punctuation a swap may never bring into a memory: a value doesn't come with brackets, "=", "," lists or quotes
CODE_PUNCT = set("()[]{}=,;<>\"'`")


def _code_like(token: str, *lines: str, dotted: bool = True) -> bool:
    """Whether a word from a line is code, not a value or plain English: it has "_" or inner capitals (rel_inside,
    LinkGone), is a dotted name (server.confirm; only when `dotted`), or is called in the line (inside(...)).
    Known names (MySQL) aren't code."""
    if token.lower() in NAMES or not (IDENTIFIER.fullmatch(token) or DOTTED.fullmatch(token)):
        return False
    if "_" in token or (dotted and DOTTED.fullmatch(token)) or re.search(r"[a-z][A-Z]", token):
        return True
    return any(re.search(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"\s*\(", line) for line in lines)


def _code_rename(old: str, new: str, *lines: str) -> bool:
    """Whether old -> new renames code. A dotted new name alone doesn't make it one: a plain word that becomes a
    host or file name ("localhost" -> "db.internal") is a value change, swapped in prose too."""
    return _code_like(old, *lines) or _code_like(new, *lines, dotted=False)


CODE_LINE = re.compile(r"^\s*(?:(?:async\s+)?def|class)\s+[A-Za-z_]|^\s*(?:import\s+[A-Za-z_]|from\s+[\w.]+\s+import\s)")


def _code_line(old: str, new: str, old_line: str, new_line: str) -> bool:
    """Whether old -> new comes from code that names things, so it's a code rename whatever the words look like: a
    def or class line, an import, or a type annotation of the swapped name ("p: Path" inside a call's brackets,
    "-> Path", "x: Path = …", "List[Path]"). A YAML or config line ("image: postgres:16") isn't one."""
    if CODE_LINE.match(old_line) or CODE_LINE.match(new_line):
        return True
    return _annotated(old, old_line) or _annotated(new, new_line)


def _annotated(token: str, line: str) -> bool:
    t = r"(?:[\w.]+\[)*" + re.escape(token) + r"(?![\w.])"
    return any(re.search(p, line) for p in (
        r"->\s*" + t,                                  # a return type
        r"\([^)]*[\w*]\s*:\s*" + t,                    # a parameter's type, inside a call's brackets
        r"^\s*[\w.]+\s*:\s*" + t + r"[\]\s,]*=",       # a variable's type, with a value after it
        r"[A-Za-z_][\w.]*\[[^=]*?(?<![\w.'\"])" + re.escape(token) + r"(?![\w.'\"])"))  # a type in List[…]


def _identifier_re(word: str) -> re.Pattern:
    """An identifier exactly as written (case counts), never part of a longer one."""
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(word) + r"(?![A-Za-z0-9_])")


def _code_mention(text: str, start: int, end: int) -> bool:
    """Whether the word at text[start:end] is written as code: anywhere in a `backtick span` ("`from guard import
    inside`"), called (inside(...)) or dotted (guard.inside, inside.module). A dot after the word counts only when
    a name follows it, so a sentence's full stop ("inside. Then") never does."""
    before, after = text[start - 1:start], text[end:end + 1]
    if after == "(" or before == "." or re.match(r"\.[A-Za-z_]", text[end:end + 2]):
        return True
    return any(m.start() < start and end < m.end() for m in CODE_SPAN.finditer(text))


def _usable_swap(old: str, new: str) -> bool:
    if not old or not new or len(old) > 120 or len(new) > 120:
        return False
    if old.isdigit() and len(old) < 2:  # "8" -> "9" alone is too easy to match by accident
        return False
    if _common_swap(old, new):
        return False
    if _number_to_word(old, new):
        return False  # a number used as a value became a name ("17380" -> "port"): the memory's number may still hold
    if _lone_contraction(old) or _lone_contraction(new):
        return False  # "doesn't" -> "does" alone flips every "doesn't" in the memory: prose, never a value
    if (set(new) & CODE_PUNCT) - set(old):
        return False  # brings in code punctuation: "name" -> "name, is_markdown(file)" is code, not a value
    return len(old) >= 2


def _common_swap(old: str, new: str) -> bool:
    """A swap of common words, not of a value: one word for another where either is common ("file" -> "it"),
    or a span where one side is nothing but common words ("file contents" -> "it now"). A value next to a common
    word ("is 30s" -> "is 60s") isn't one."""
    ot, nt = [t.lower() for t in _tokens(old)], [t.lower() for t in _tokens(new)]
    if len(ot) <= 1 and len(nt) <= 1:
        return any(t in SWAP_COMMON for t in ot + nt)
    return any(side and all(t in SWAP_COMMON for t in side) for side in (ot, nt))


def apply_swaps(text: str, swaps: List[Tuple[str, str]], code=()) -> Tuple[str, List[Tuple[str, str]]]:
    """Rewrites a memory with the swaps that appear in it. Returns the new text and the swaps used. A value swap
    matches whatever the case and keeps the memory's capitals. A code rename (in `code`, or code by its look: see
    _code_like) matches only the identifier exactly as written; when the old name is a plain word ("inside"), only
    where the memory writes it as code, never in prose ("inside pytest"). Link and fingerprint text
    ("path@<git blob hash>", "a.py#product@1a2b3c4d5e6f") is never changed."""
    used = []
    for old, new in swaps:
        if not _usable_swap(old, new) or _example_side(text, old):
            continue
        hit = []
        if (old, new) in code or _code_rename(old, new):
            pattern, plain = _identifier_re(old), PLAIN_WORD.fullmatch(old) is not None

            def swap(m, seg, new=new, plain=plain):
                if plain and not _code_mention(seg, m.start(), m.end()):
                    return m.group(0)
                hit.append(1)
                return new
        else:
            pattern = _word_re(old)

            def swap(m, seg, new=new):
                hit.append(1)
                return _styled(new, m.group(0))
        def change(seg, pattern=pattern, swap=swap):
            return pattern.sub(lambda m: swap(m, seg), seg)
        text = "".join(s if _unclear_link(s) else _outside_links(s, change) for s in _sentences(text))
        if hit:
            used.append((old, new))
    return text, used


ARROW = re.compile(r"\s*(?:→|->)\s*")


def _example_side(text: str, value: str) -> bool:
    """Whether the memory writes `value` as one side of an "A → B" or "A -> B" pair: an example of a change
    ("0.5.0b1 → 0.5.0-beta.1"), not a value that holds now, so it's never swapped."""
    word = _word_re(value)
    for m in ARROW.finditer(text):
        sides = text[:m.start()].split()[-1:] + text[m.end():].split()[:1]
        if any(word.search(side) for side in sides):
            return True
    return False


# Link and fingerprint text in a memory: path@<hash>, path#part@<hash>, path@c1-<hex>, path@missing
LINK_HASH = (r"@(?:<[^<>\n]{1,60}>|c1-(?:<[^<>\n]{1,60}>|[0-9a-f]{6,64})"
             r"|[0-9a-f]{6,64}(?![A-Za-z0-9_])|missing(?![A-Za-z0-9_]))")
LINK_TEXT = re.compile(r"[^\s`'\"(),;@]+" + LINK_HASH)
CODE_SPAN = re.compile(r"`[^`\n]*`")
LINK_WORDS_BACK = 6  # how many space-separated words a link's path or part name may reach back over, unquoted
_PATH_WORDS = re.compile(r"((?:[^\s`'\"(),;@]+ ){1,%d})$" % LINK_WORDS_BACK)


def _link_spans(text: str) -> List[Tuple[int, int]]:
    """Where link and fingerprint text is in a memory, as (start, end), sorted and not overlapping:
    - a whole `backtick span` that holds an @hash form ("`docs/My Guide.md@<hash>`", "`plan.docx#Pricing
      details@c1-…`");
    - outside backticks, a path@hash (LINK_TEXT), reaching back over spaces to the farthest of the
      LINK_WORDS_BACK words before it that holds "/" or "#" ("docs/My Guide.md@…", "plan.docx#Pricing details@…").
      The limit: an unquoted path with spaces and no "/" or "#" before them ("My Guide.md@…") is protected only from
      its last word; quoted in backticks, it's protected whole."""
    spans = [m.span() for m in CODE_SPAN.finditer(text) if re.search(LINK_HASH, m.group(0))]
    for m in LINK_TEXT.finditer(text):
        start = m.start()
        if any(a <= start < b for a, b in spans):
            continue
        back = _PATH_WORDS.search(text[:start])
        if back:
            at = back.start(1)
            for w in re.finditer(r"[^ ]+", back.group(1)):
                if "/" in w.group(0) or "#" in w.group(0):
                    start = at + w.start()
                    break
        spans.append((start, m.end()))
    out = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((a, b))
    return out


def _unclear_link(sentence: str) -> bool:
    """Whether a sentence holds a link form outside backticks: anything ending in @<hash>, @c1-…, @<40 hex> or
    @missing ("Read Q3 Reports/budget.xlsx#Q1@c1-…", "see setup.md@…"). Where such a link starts can't be told (a
    folder or file name may have spaces or brackets), so no swap of any kind is made in that sentence (Anish, round
    4). A link in backticks is clear: it's protected whole, and the rest of its sentence still swaps."""
    return re.search(LINK_HASH, CODE_SPAN.sub(" ", sentence)) is not None


def _outside_links(text: str, change) -> str:
    """change(piece) on each piece of text between link texts (_link_spans); the links stay exactly as they are."""
    out, at = [], 0
    for a, b in _link_spans(text):
        out += [change(text[at:a]), text[a:b]]
        at = b
    return "".join(out + [change(text[at:])])


def _without_links(text: str) -> str:
    """The text with each link text replaced by a space, for counting words outside them."""
    out, at = [], 0
    for a, b in _link_spans(text):
        out += [text[at:a], " "]
        at = b
    return "".join(out + [text[at:]])


def _related(line: str, key_words: set) -> bool:
    return bool({t.lower() for t in _tokens(line)} & key_words)


def draft_with_rules(memory: dict, root: Path) -> Optional[dict]:
    """A draft for a stale memory, worked out from what changed in its linked files, or None when the change
    needs judgment (then the AI tool can propose one)."""
    text = memory["text"]
    if _unclear_link(text):
        return None  # a link form outside backticks anywhere in the memory: no rules draft at all (Anish, round 4)
    links = _file_links(root, memory.get("files", ""))
    if not links:
        return None
    # a whole document saved with a byte hash is compared by bytes (server.file_hash)
    current = server.content_hashes([p for _, p, _ in links], root, changing=True,
                                    like={p: saved for link, p, saved in links if link == p})
    if server.CHANGING in current.values():
        return None  # a file is being written right now: read as "missing", it would be drafted as deleted
    if server.UNREADABLE in current.values():
        return None  # a file couldn't be read: whether it changed (or is there at all) is unknown
    key_words = _key_words(text)
    new_text = text
    files, evidence, swaps_used = [], [], []
    undecided = False   # a change we can't judge from the files alone
    touched = False     # a change that's about this memory

    for link, path, saved in links:
        part = link[len(path):]  # "#product" for a part of a file, else ""
        now = current.get(path)
        if now == saved:
            files.append(link)
            continue
        if now == server.NOT_DOWNLOADED:  # can't be compared without downloading it: kept as it was
            files.append(link)
            evidence.append(_not_downloaded_evidence(root, path))
            continue
        if now == "missing":
            moved = find_move(root, path, saved)
            if not moved:
                undecided = True  # deleted: whether the fact still holds is a human (or AI) call
                evidence.append({"kind": "file", "label": f"{path} was deleted", "detail": ""})
                continue
            files.append(moved + part)
            evidence.append({"kind": "file", "label": f"{path} moved to {moved}", "detail": ""})
            before = new_text
            moves = [(path, moved)] + (
                [(Path(path).name, Path(moved).name)] if Path(path).name != Path(moved).name else [])
            new_text, used = apply_swaps(new_text, moves)
            swaps_used += used
            # the old path is one side of an "A → B" example, so it wasn't swapped and the text still names it
            undecided |= any(_example_side(before, old) for old, _ in moves)
            touched |= new_text != before
            if _binary_changed(root, moved, saved):
                return None  # moved and changed, and not text: needs judgment (change_evidence says so)
            # the moved file may also have been edited
            old_body, new_body = old_version(root, saved), current_version(root, moved)
            if old_body is not None and new_body is not None:
                old_body, new_body, gone = _part_versions(root, link, old_body, new_body, moved)
                if gone:
                    return None  # the part was renamed or removed: needs judgment (change_evidence names it)
            if old_body is not None and new_body is not None and old_body != new_body:
                verdict = _compare(old_body, new_body, new_text, key_words, path)
                if verdict["unsure"]:
                    return None  # a line about this memory renames code and changes more: needs judgment
                new_text, undecided, touched = verdict["text"], undecided or verdict["undecided"], touched or verdict["touched"]
                swaps_used += verdict["swaps"]
                evidence += verdict["evidence"]
            continue
        if _binary_changed(root, path, saved):
            return None  # not text: the rules don't compare it, so it needs judgment (change_evidence says so)
        files.append(link)
        old_body, new_body = old_version(root, saved), current_version(root, path)
        if old_body is None or new_body is None:
            undecided = True  # the saved version isn't in git (never committed), so there's nothing to compare
            evidence.append({"kind": "file", "label": f"{_label(root, link)} changed, but the saved version isn't in git",
                             "detail": ""})
            continue
        old_body, new_body, gone = _part_versions(root, link, old_body, new_body, path)
        if gone:
            return None  # the part was renamed or removed: needs judgment (change_evidence names it)
        verdict = _compare(old_body, new_body, new_text, key_words, path)
        if verdict["unsure"]:
            return None  # a line about this memory renames code and changes more: needs judgment
        new_text, undecided, touched = verdict["text"], undecided or verdict["undecided"], touched or verdict["touched"]
        swaps_used += verdict["swaps"]
        evidence += verdict["evidence"]

    if new_text != text:
        reason = "; ".join(f"{a} → {b}" for a, b in _dedupe(swaps_used))
        return _draft(memory, "replace", new_text, f"Changed in the linked files: {reason}.", files, root,
                      evidence, warnings=["Other changed lines may matter too: check the diff."] if undecided else [])
    if undecided or touched:
        return None
    # every changed line was a comment, whitespace, or about something this memory doesn't mention
    return _draft(memory, "confirm", text, "Only lines this memory doesn't mention changed (or only comments).",
                  files, root, evidence or change_evidence(memory, root))


def _part_versions(root: Path, link: str, old_body: str, new_body: str, path: str) -> Tuple[
        Optional[str], Optional[str], Optional[dict]]:
    """What the rules compare for a link: the whole old and new file, or for a part of a file (path#symbol) only
    that part in each version. The third value is evidence naming the part when it's missing from one of them
    (then nothing is compared). `path` is where the file is now."""
    from . import team
    linked, name = team.split_link(root, link)
    if not name:
        return old_body, new_body, None
    md = team.is_markdown(linked)
    old_part, new_part = team.section_text(old_body, name, md), team.section_text(new_body, name, md)
    if old_part is None:
        return None, None, {"kind": "file", "label": f"`{name}` wasn't in the saved version of {path}", "detail": ""}
    if new_part is None:
        return None, None, {"kind": "file", "label": f"`{name}` is no longer in {path}", "detail": ""}
    return old_part, new_part, None


def _compare(old_body: str, new_body: str, text: str, key_words: set, path: str) -> dict:
    around = []
    pairs, removed, added = _line_pairs(old_body.splitlines(), new_body.splitlines(), around)
    swaps, related, evidence, value_lines, code, unsure = [], False, [], [], set(), False
    for (o, n), (old_block, new_block) in zip(pairs, around):
        if COMMENT.match(o) and COMMENT.match(n):
            continue
        if o.strip() == n.strip():
            continue
        o_span, n_span = _changed_span(o, n)
        # an edited line is about the memory only if what changed in it is: "postgres:16" -> "postgres:17"
        # doesn't touch "we use Postgres"
        # A span of nothing but value words ("True" -> "False") has no key word of its own (they're in COMMON),
        # so the line counts as related when the line as a whole shares a key word with the memory ("DEBUG").
        values_only = _values_only(o_span) and _values_only(n_span)
        if (_related(o_span, key_words) or _related(n_span, key_words)
                or (values_only and (_related(o, key_words) or _related(n, key_words)))):
            related = True
            if values_only:
                value_lines.append((o, n))
            else:
                line_swaps, line_unsure = _line_swaps(o, n, old_block, new_block)
                swaps += line_swaps
                code |= {(a, b) for a, b in line_swaps if _code_rename(a, b, o, n) or _code_line(a, b, o, n)}
                unsure |= line_unsure
            evidence.append({"kind": "diff", "label": path, "detail": f"- {o.strip()}\n+ {n.strip()}"})
    for line, sign in [(l, "-") for l in removed] + [(l, "+") for l in added]:
        if not line.strip() or COMMENT.match(line):
            continue
        if _related(line, key_words):
            related = True
            evidence.append({"kind": "diff", "label": path, "detail": f"{sign} {line.strip()}"})
    new_text, used = apply_swaps(text, swaps, code)
    # a changed value the memory gives as an example ("0.5.0b1 → 0.5.0-beta.1"): whether the rest still holds is a
    # judgment, so no rules draft at all (b4, 2026-12-13)
    unsure |= any(_usable_swap(a, b) and _example_side(text, a) for a, b in swaps)
    unexplained_value = False
    for o, n in value_lines:
        new_text, value_used = _apply_value_swap(new_text, o, n)
        used += value_used
        unexplained_value |= not value_used
    # Related lines that no swap explains (a line added or removed outright, or an edit the memory words
    # differently) need judgment, so the change isn't settled by rules.
    explained = (bool(used) and not unexplained_value
                 and not removed_or_added_related(removed, added, key_words))
    return {"text": new_text, "swaps": used, "touched": related, "evidence": evidence[:6],
            "undecided": related and not explained, "unsure": unsure}


VALUE_WORDS = {"true", "false", "yes", "no", "none", "null"}


def _values_only(span: str) -> bool:
    tokens = [t.lower() for t in _tokens(span)]
    return bool(tokens) and all(t in VALUE_WORDS for t in tokens)


def _sentences(text: str) -> List[str]:
    """The memory cut into sentences, each keeping the space after it, so "".join() gives the text back."""
    return re.split(r"(?<=[.!?])(?=\s)", text)


def _apply_value_swap(text: str, old_line: str, new_line: str) -> Tuple[str, List[Tuple[str, str]]]:
    """A value-word swap ("true" -> "false") from one edited line, made only in the sentences that share a key
    word with the line and hold the old word. Each of those must hold it exactly once and not hold the new word
    yet, or nothing changes: "Debug is true in dev, but false in prod." or a "true" about something else is
    left for judgment. Swaps are lowercased, so _styled writes them the memory's way ("false", not "False")."""
    line_words = _key_words(old_line) | _key_words(new_line)
    for a, b in swaps_for(old_line, new_line):
        a, b = a.lower(), b.lower()
        if not _usable_swap(a, b) or _example_side(text, a):
            continue
        old_re, new_re = _word_re(a), _word_re(b)
        parts = _sentences(text)
        bare = [_without_links(s) for s in parts]  # link text never counts, and is never changed
        hits = [i for i, s in enumerate(bare)
                if _related(s, line_words) and old_re.search(s) and not _unclear_link(parts[i])]
        if not hits or any(len(old_re.findall(bare[i])) != 1 or new_re.search(bare[i]) for i in hits):
            continue
        for i in hits:
            parts[i] = _outside_links(parts[i], lambda seg: old_re.sub(lambda m: _styled(b, m.group(0)), seg))
        return "".join(parts), [(a, b)]
    return text, []


def removed_or_added_related(removed: List[str], added: List[str], key_words: set) -> bool:
    return any(_related(l, key_words) and not COMMENT.match(l) for l in removed + added if l.strip())


def _not_downloaded_evidence(root: Path, path: str) -> dict:
    if server.cloud_state(root / path) == server.UNSURE:
        return {"kind": "file", "label": f"Windows couldn't say whether {path} is downloaded",
                "detail": "so it wasn't read or compared; it counts as unchanged"}
    return {"kind": "file", "label": f"{path} isn't downloaded on this computer",
            "detail": "kept online only, so it wasn't compared; it counts as unchanged"}


def change_evidence(memory: dict, root: Path, limit: int = 8) -> List[dict]:
    """The lines that changed in a memory's linked files, as evidence to show next to a draft."""
    out = []
    for link, path, saved in _file_links(root, memory.get("files", "")):
        if server.not_downloaded(root / path):  # kept online only: never read, so nothing to compare
            out.append(_not_downloaded_evidence(root, path))
            continue
        old, now = old_version(root, saved), current_version(root, path)
        if now is None and _unread(root, path):  # may be there: never called deleted
            out.append({"kind": "file", "label": f"{path} couldn't be read, so it wasn't compared", "detail": ""})
            continue
        if now is None and server.certainly_gone(root / path, root):
            moved = find_move(root, path, saved)
            out.append({"kind": "file", "label": f"{path} moved to {moved}" if moved else f"{path} was deleted", "detail": ""})
            if moved and _binary_changed(root, moved, saved):
                out.append({"kind": "file", "label": _not_compared(link, path, moved), "detail": ""})
                continue
            moved_now = current_version(root, moved) if moved else None
            if old is not None and moved_now is not None:
                gone = _part_versions(root, link, old, moved_now, moved)[2]
                out += [gone] if gone else []
            continue
        if _binary_changed(root, path, saved):
            out.append({"kind": "file", "label": _not_compared(link, path), "detail": ""})
            continue
        if old is None or now is None or old == now:
            continue
        old, now, gone = _part_versions(root, link, old, now, path)
        if gone:
            out.append(gone)
            continue
        if old == now:
            continue
        lines = [l for l in difflib.unified_diff(old.splitlines(), now.splitlines(), lineterm="", n=0)
                 if l[:1] in "+-" and not l.startswith(("+++", "---")) and l[1:].strip()]
        if lines:
            shown = [f"{l[0]} {l[1:].strip()}" for l in lines[:limit]]
            out.append({"kind": "diff", "label": path, "detail": "\n".join(shown) + ("\n…" if len(lines) > limit else "")})
    return out


def _dedupe(items):
    seen, out = set(), []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _draft(memory: dict, kind: str, text: str, reason: str, files: List[str], root: Path,
           evidence: List[dict], by: str = "rules", warnings: Optional[List[str]] = None) -> dict:
    paths = sorted(set(files) | {p for p, _ in _links(memory.get("files", ""))})
    draft = {"memory_id": memory["id"], "kind": kind, "text": " ".join(text.split()), "reason": reason,
             "files": _dedupe(files), "file_hashes": server.content_hashes(paths, root), "evidence": evidence,
             "by": by, "warnings": warnings or [], "created_at": int(time.time() * 1000)}
    if by == "rules":
        draft["rules_version"] = RULES_VERSION
    return draft


# The version of the rules a rules draft was made with. Raise it when the rules change what they draft: each stored
# rules draft from an older version (one without it is version 1) is then drafted again once, even if its files
# didn't change. Drafts from AI tools and dismissed ones are never redone for it.
# 2: no swap from a line that only added something, no code renames in prose, link text left alone (2026-12-07).
# 3: no swap of a piece of a word, a number to a word, a name out of a reworded span, or an example pair's side (b4).
RULES_VERSION = 3


def _old_rules(draft: dict) -> bool:
    """A rules draft made by an older version of the rules (RULES_VERSION)."""
    return (draft.get("by") == "rules" and not draft.get("dismissed")
            and draft.get("rules_version", 1) < RULES_VERSION)


# ---------- keeping drafts up to date ----------

def drifted(draft: dict, root: Path) -> bool:
    """True when a file the draft was based on changed after it was drafted."""
    saved = draft.get("file_hashes") or {}
    if not saved:
        return False
    now = server.content_hashes(list(saved), root, like=saved)
    return any(now[f] not in (h, server.NOT_DOWNLOADED, server.UNREADABLE)  # not downloaded or unread: can't tell
               for f, h in saved.items())


def drift_message(draft: dict) -> str:
    """Why an out-of-date draft can't be approved, and what gets a fresh one: reloading redoes a rules draft,
    but a draft from an AI tool only comes back if the tool drafts it again."""
    again = ("Reload the dashboard to get a fresh draft." if draft.get("by") == "rules"
             else f"Ask {by_label(draft.get('by', ''))} to draft it again, or dismiss this draft.")
    return f"The files changed again since this was drafted, so it may be out of date. {again}"


def refresh(project: str, root: Optional[Path]) -> Dict[str, dict]:
    """Drafts for this project's stale memories: drops drafts whose memory was settled some other way, redoes
    rule drafts whose files changed again or that older rules made (RULES_VERSION), and drafts any new stale
    memory the rules can handle. Returns the
    current drafts. Does nothing when Mender is off. In a folder that isn't in a git repo the rules draft
    nothing (they compare the saved version of each file from git history); AI tools' drafts are kept."""
    if not enabled():
        return {}
    if root is not None and server.git_top_of(root) is None:
        root = None
    drafts = load_drafts(project)
    before = json.dumps(drafts, sort_keys=True)
    stale = {}
    for mid, status, files, text in server.run("MEM.LIST", project, "STATUS", "stale"):
        stale[mid] = {"id": mid, "status": status, "files": files, "text": text}
    for mid in list(drafts):
        if mid not in stale or not needs_decision(stale[mid]):
            del drafts[mid]
    if root is not None:
        for mid, memory in stale.items():
            if mid in drafts and drafts[mid].get("dismissed"):
                if not drifted(drafts[mid], root):
                    continue  # you dismissed this one and nothing changed since
                del drafts[mid]
            existing = drafts.get(mid)
            if existing and not drifted(existing, root) and not _old_rules(existing):
                continue  # still matches the files (and, for a rules draft, today's rules made it)
            if not needs_decision(memory):
                continue
            new = draft_with_rules(personal_as_memory(root, memory), root)
            if new:
                drafts[mid] = new  # the files moved on: a fresh rules draft replaces the old one, whoever wrote it
            elif existing and existing.get("by") == "rules":
                del drafts[mid]  # an AI tool's draft stays, shown as out of date, until the tool drafts it again
    if json.dumps(drafts, sort_keys=True) != before:
        save_drafts(project, drafts)
    return drafts


# ---------- drafts from AI tools ----------

QUOTE = re.compile(r'"([^"\n]{4,200})"|“([^”\n]{4,200})”|`([^`\n]{2,200})`')


def _in_repo(root: Path, needle: str) -> bool:
    out = _git(root, "grep", "-I", "-F", "-q", "-i", "--", needle)
    if out is None and server.git_top_of(root) is None:
        return _in_folder(root, needle)  # a plain folder (or no git)
    return out is not None


def _in_folder(root: Path, needle: str) -> bool:
    """Like `git grep -I -F -i` in a plain folder: whether a text file (team.files_in, not binary, at most
    MAX_FILE_BYTES) holds `needle`, ignoring case. Stops at team's time budget."""
    from . import team
    deadline = team._clock() + team.SEARCH_SECONDS
    want = needle.lower()
    for f in team._listing(root, limit=team.MAX_MOVE_SEARCH, deadline=deadline)[0]:
        if team._clock() > deadline:
            break
        target = root / f
        try:
            if target.stat().st_size > MAX_FILE_BYTES or server.not_downloaded(target) or team.is_binary(target):
                continue
            if want in target.read_bytes().decode("utf-8", errors="replace").lower():
                return True
        except OSError:
            continue
    return False


def ground(memory: dict, new_text: str, reason: str, root: Optional[Path]) -> List[str]:
    """Checks a draft from an AI tool against the code. Returns warnings for claims that can't be found:
    quotes in the reason, and numbers or versions in the new memory that weren't in the old one."""
    if root is None:
        return ["Couldn't check this draft against the files: the repo's location isn't known."]
    bodies = []
    for _link, path, saved in _file_links(root, memory.get("files", "")):
        for body in (old_version(root, saved), current_version(root, path)):
            if body:
                bodies.append(body.lower())
    seen = "\n".join(bodies)
    warnings = []
    for groups in QUOTE.findall(reason or ""):
        quote = next(g for g in groups if g).strip()
        if quote.lower() not in seen and not _in_repo(root, quote):
            warnings.append(f"The reason quotes “{quote}”, which isn't in the linked files or the repo.")
    old_numbers = {t.lower() for t in _tokens(memory["text"]) if any(c.isdigit() for c in t)}
    for t in _tokens(new_text):
        if any(c.isdigit() for c in t) and len(t) >= 2 and t.lower() not in old_numbers:
            if t.lower() not in seen and not _in_repo(root, t):
                warnings.append(f"“{t}” isn't in the linked files or the repo.")
    return _dedupe(warnings)[:4]


def propose(memory_id: str, new_text: str, reason: str, still_true: bool, by: str,
            files: Optional[List[str]], root: Optional[Path]) -> str:
    """Saves a draft from an AI tool for the user to approve. Returns a message for the AI."""
    memory = get_memory(memory_id)
    if memory is None:
        return f"No memory with id {memory_id}."
    if not needs_decision(memory):
        return (f"{memory_id} isn't waiting for a decision (it's {memory['status']}), so there's nothing to fix. "
                f"Call list_stale to see the ones that are.")
    text = " ".join((new_text or "").split())
    if not still_true and not text:
        return "Pass new_text (what's true now), or still_true=True if the memory is still right."
    if len(text) > 2000:
        return "That's too long for one memory. Keep it to a sentence or two."
    if root is None:
        return "Couldn't find this project's repo, so the draft can't be checked against the files."
    linked = [p for p, _ in _links(memory.get("files", ""))]
    paths = [server.relative(p, root) for p in (files or [])] or linked
    # only links passed now are checked: a link already saved stays as it was (even a part of a document from
    # before those were refused), so its memory can still be fixed
    problem = server.link_problem(paths if files else [], root)
    if problem:
        return f"Not saved: {problem}"
    paths = [p for p in paths if _inside(root, _file_of(root, p)) is not None]
    unread = [p for p in paths if server.content_hashes([p], root)[p] == server.UNREADABLE]
    if unread:  # is_file is False for a file that can't be read: never called missing, never drafted on a guess
        return server.unreadable_sentence(unread)
    missing = [p for p in paths if not (root / _file_of(root, p)).is_file()]
    if missing:
        return f"These files don't exist: {', '.join(missing)}. Pass the files the new fact depends on now."
    rules = personal_as_memory(root, memory)  # its old versions, found in git history for part links
    evidence = change_evidence(rules, root)
    if still_true:
        draft = _draft(memory, "confirm", memory["text"], " ".join((reason or "Still true.").split())[:600], paths,
                       root, evidence, by=by)
    else:
        draft = _draft(memory, "replace", text, " ".join((reason or "").split())[:600] or "Drafted by your AI tool.",
                       paths, root, evidence, by=by, warnings=ground(rules, text, reason, root))
    put_draft(memory["project"], draft)
    note = f" Unverified: {' '.join(draft['warnings'])}" if draft["warnings"] else ""
    return hints.draft_saved(memory_id, note)


# ---------- approving ----------

class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


BY_LABEL = {"rules": "Mender's rules"}


def by_label(by: str) -> str:
    return BY_LABEL.get(by, by.replace("-", " ").title() if by and by != "unknown" else "your AI tool")


def _refuse_gone_parts(files: List[str], root: Path) -> None:
    """An approval can't record a part of a file that's gone (it would be saved as missing and never flagged
    again), so it's refused, naming the part. Whole files that are gone are left out, as before."""
    parts = [f for f in files if f != _file_of(root, f)]
    now = server.content_hashes(parts, root)
    gone = [f for f in parts if now[f] == "missing"]
    if gone:
        from . import team
        what = " and ".join(f"{team.part_words(*team.split_link(root, f))} is no longer in {_file_of(root, f)}"
                            for f in gone)
        raise Refused(409, f"{what}, so this can't be confirmed or reworded as is. Retire it.")


def _link_files(files: List[str], root: Path) -> str:
    try:
        return server.link_files(files, root) if files else ""
    except server.FileBusy as e:  # a linked file is being written right now: refuse, nothing is saved
        raise Refused(409, str(e))


def approve(project: str, memory_id: str, root: Optional[Path], text: Optional[str] = None) -> dict:
    """Applies a draft: replaces the memory with the drafted (or edited) text linked to the current files, or
    confirms it's still true. Refuses if the files changed since the draft, or the memory was already settled."""
    drafts = load_drafts(project)
    draft = drafts.get(memory_id)
    if not draft or draft.get("dismissed"):
        raise Refused(404, f"There's no draft for {memory_id}.")
    memory = get_memory(memory_id)
    if memory is None or not needs_decision(memory):
        drop_draft(project, memory_id)
        raise Refused(409, f"{memory_id} was already settled some other way, so the draft was dropped.")
    if root is None:
        raise Refused(409, f"The dashboard doesn't know where the {project} repo is yet. Add it with Add project.")
    if drifted(draft, root):
        raise Refused(409, drift_message(draft))
    links = list(draft.get("files", []))
    now = server.content_hashes(links, root) if links else {}
    unread = [f for f in links if now[f] == server.UNREADABLE]
    if unread:  # never dropped (is_file is False for a file that can't be read) nor saved: nothing changes
        raise Refused(409, server.unreadable_sentence(unread))
    # only a file that's certainly gone is left out (a gone part is refused by _refuse_gone_parts below)
    files = [f for f in links if not server.certainly_gone(root / _file_of(root, f), root)]
    who = by_label(draft.get("by", ""))
    before = {"old_id": memory_id, "old_reason": server.status_reason(memory_id), "old_files": memory.get("files", ""),
              "by": draft.get("by", ""), "draft": draft}
    if draft["kind"] == "confirm" and text is None:
        _refuse_gone_parts(files, root)
        server.run("MEM.FILES", memory_id, _link_files(files, root),
                   "REASON", f"confirmed still true (suggested by {who})")
        server.run("MEM.STATUS", memory_id, "active", "REASON", f"confirmed still true (suggested by {who})")
        drop_draft(project, memory_id)
        _record(project, memory_id, dict(before, kind="confirm"))
        return {"ok": True, "message": f"{memory_id} confirmed still true."}
    new_text = " ".join((text if text is not None else draft["text"]).split())
    if not new_text:
        raise Refused(400, "The memory can't be empty.")
    if len(new_text) > 2000:
        raise Refused(400, "That's too long for one memory. Keep it to a sentence or two.")
    if new_text == " ".join(memory["text"].split()):
        _refuse_gone_parts(files, root)
        server.run("MEM.FILES", memory_id, _link_files(files, root),
                   "REASON", "confirmed still true")
        server.run("MEM.STATUS", memory_id, "active", "REASON", "confirmed still true")
        drop_draft(project, memory_id)
        _record(project, memory_id, dict(before, kind="confirm"))
        return {"ok": True, "message": f"{memory_id} confirmed still true."}
    _refuse_gone_parts(files, root)
    new_id, _outcome, _related = server.add_memory(project, new_text, _link_files(files, root),
                                                   source="mender")
    if new_id == memory_id:
        server.run("MEM.STATUS", memory_id, "active", "REASON", "confirmed still true")
    else:
        edited = text is not None and " ".join(text.split()) != draft["text"]
        how = f"drafted by {who}" + (", edited" if edited else "") + ", approved in the dashboard"
        server.run("MEM.STATUS", memory_id, "superseded", "REASON", f'replaced by {new_id}: "{new_text}" ({how})')
    drop_draft(project, memory_id)
    _record(project, new_id, dict(before, kind="replace" if new_id != memory_id else "confirm", new_id=new_id))
    return {"ok": True, "new_id": new_id, "message": f"{memory_id} replaced by {new_id}. Your AI tools will use the new fact."}


# ---------- reverting an approved fix, any time later ----------

APPLIED_KEY = "mnemolith:mender-applied:"  # mnemolith:mender-applied:<project> -> JSON {memory id now in use: record}
MAX_APPLIED = 300


def applied(project: str) -> Dict[str, dict]:
    raw = server.db().get(APPLIED_KEY + project)
    try:
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _record(project: str, memory_id: str, record: dict) -> None:
    """Remembers what an approval changed, so it can be reverted from the memory's details later."""
    records = applied(project)
    record["at"] = int(time.time() * 1000)
    records[memory_id] = record
    if len(records) > MAX_APPLIED:
        for old in sorted(records, key=lambda k: records[k].get("at", 0))[:len(records) - MAX_APPLIED]:
            del records[old]
    server.db().set(APPLIED_KEY + project, json.dumps(records))


def _forget(project: str, memory_id: str) -> None:
    records = applied(project)
    if records.pop(memory_id, None) is not None:
        server.db().set(APPLIED_KEY + project, json.dumps(records) if records else "")


def fix_info(project: str, memory_id: str) -> Optional[dict]:
    """How Mender fixed this memory, if it did and that can still be reverted."""
    record = applied(project).get(memory_id)
    if not record:
        return None
    current = get_memory(memory_id)
    if current is None or current.get("status") != "active":
        return None  # changed again since: reverting would undo more than this fix
    return {"kind": record["kind"], "old_id": record["old_id"], "by": by_label(record.get("by", "")),
            "at": record.get("at")}


def revert(project: str, memory_id: str, root: Optional[Path]) -> dict:
    """Takes back a fix you approved: the new memory is retired, and the old one goes back to waiting for a decision,
    linked to the files it had. Mender won't suggest the same fix again until the files change."""
    record = applied(project).get(memory_id)
    if not record or fix_info(project, memory_id) is None:
        raise Refused(404, f"{memory_id} isn't a fix Mender made that can still be reverted.")
    old_id = record["old_id"]
    old = get_memory(old_id)
    if old is None:
        _forget(project, memory_id)
        raise Refused(404, f"{old_id} no longer exists.")
    if record["kind"] == "replace":
        server.run("MEM.STATUS", memory_id, "stale", "REASON", f"fix reverted in the dashboard; {old_id} is back")
    if record.get("old_files") is not None and record["old_files"] != old.get("files", ""):
        server.run("MEM.FILES", old_id, record["old_files"], "REASON", "fix reverted")
    reason = record.get("old_reason") or ""
    if not reason.endswith(server.FILE_CHANGE):
        reason = "a linked file changed since this was saved"
    server.run("MEM.STATUS", old_id, "stale", "REASON", reason)
    _forget(project, memory_id)
    # Don't suggest the fix that was just reverted again, until the files change.
    drafts = load_drafts(project)
    hashes = (record.get("draft") or {}).get("file_hashes") or {}
    if root is not None and hashes:
        hashes = server.content_hashes(list(hashes), root)
    drafts[old_id] = {"memory_id": old_id, "dismissed": True, "reverted": True, "file_hashes": hashes,
                      "previous": record.get("draft")}
    save_drafts(project, drafts)
    what = f"{memory_id} retired and {old_id} is back" if record["kind"] == "replace" else f"{old_id} is back"
    return {"ok": True, "old_id": old_id,
            "message": f"Fix reverted: {what}, waiting for your decision. Mender won't suggest that fix again unless the files change."}


def waiting(project: str) -> int:
    """How many drafted fixes are waiting for approval in this project (as of the last check)."""
    return sum(1 for d in load_drafts(project).values() if not d.get("dismissed"))


def dismiss(project: str, memory_id: str, root: Optional[Path]) -> dict:
    """Hides a draft without changing the memory. Mender won't draft it again until its files change."""
    drafts = load_drafts(project)
    if memory_id not in drafts:
        raise Refused(404, f"There's no draft for {memory_id}.")
    keep = drafts[memory_id].get("file_hashes") or {}
    if root is not None and keep:
        keep = server.content_hashes(list(keep), root)
    previous = drafts[memory_id] if not drafts[memory_id].get("dismissed") else drafts[memory_id].get("previous")
    drafts[memory_id] = {"memory_id": memory_id, "dismissed": True, "file_hashes": keep, "previous": previous}
    save_drafts(project, drafts)
    return {"ok": True, "message": "Draft dismissed. The memory is still waiting for a decision."}


def undismiss(project: str, memory_id: str) -> dict:
    """Brings back a draft you just dismissed (the dashboard's Undo)."""
    drafts = load_drafts(project)
    entry = drafts.get(memory_id)
    if not entry or not entry.get("dismissed") or not entry.get("previous"):
        raise Refused(404, f"There's no dismissed draft for {memory_id} to bring back.")
    drafts[memory_id] = entry["previous"]
    save_drafts(project, drafts)
    return {"ok": True, "message": "Draft back."}


# ---------- what an AI tool sees ----------

NOTHING_STALE = "No stale memories: every memory's linked files still match. Nothing to fix."
NOTHING_WAITING = "No stale memories are waiting for a fix."  # when not every linked file could be checked


def describe_stale(project: str, root: Optional[Path], limit: int = 10) -> str:
    """The stale memories waiting for a decision, with what changed in their files, for list_stale."""
    drafts = refresh(project, root)
    rows = [r for r in server.run("MEM.LIST", project, "STATUS", "stale")]
    waiting = []
    for mid, status, files, text in rows:
        memory = {"id": mid, "status": status, "files": files, "text": text}
        if needs_decision(memory):
            waiting.append(memory)
    team_part = describe_team_stale(project, root, limit)
    if not waiting:
        return team_part or NOTHING_STALE
    out = []
    for memory in waiting[:limit]:
        mid = memory["id"]
        draft = drafts.get(mid)
        lines = [f"[{mid}] \"{memory['text']}\"", f"  Why stale: {server.status_reason(mid)}."]
        if draft and not draft.get("dismissed"):
            what = "still true" if draft["kind"] == "confirm" else f"\"{draft['text']}\""
            lines.append(f"  A draft is already waiting for the user's approval ({by_label(draft.get('by', ''))}): {what}. "
                         f"Skip this one unless you think the draft is wrong.")
        if root is not None:
            for link, path, saved in _file_links(root, personal_as_memory(root, memory)["files"]):
                now = current_version(root, path)
                old = old_version(root, saved)
                if now is None and _unread(root, path):  # may be there: never called deleted
                    lines.append(f"  {path}: couldn't be read just now, so it wasn't compared.")
                elif now is None and server.certainly_gone(root / path, root):
                    moved = find_move(root, path, saved)
                    lines.append(f"  {path}: deleted" + (f" (looks moved to {moved})" if moved else ""))
                elif _binary_changed(root, path, saved):
                    lines.append(f"  {_not_compared(link, path)}: read it as it is now.")
                elif old is None:
                    lines.append(f"  {_label(root, link)}: changed; the saved version isn't in git, so read the file "
                                 f"as it is now.")
                elif now is not None and old != now:
                    diff = list(difflib.unified_diff(old.splitlines(), now.splitlines(), f"a/{path}", f"b/{path}",
                                                     lineterm="", n=1))
                    body = "\n".join("    " + d for d in diff[2:40])
                    lines.append(f"  {path} changed:\n{body}" + ("\n    ..." if len(diff) > 42 else ""))
        out.append("\n".join(lines))
    more = f"\n\n(and {len(waiting) - limit} more)" if len(waiting) > limit else ""
    return ("Stale memories waiting for a decision. For each one without a draft, check the files, then call "
            "propose_fix with what's true now (or still_true=True). Base it only on what you read in the repo, and "
            "say in the reason what you checked. The user approves each draft in the dashboard; nothing changes "
            "until then.\n\n" + "\n\n".join(out) + more + ("\n\n" + team_part if team_part else ""))


# ---------- team memories ----------
#
# A team memory lives in a file in the repo, not in the engine, and records each linked file by a fingerprint of
# its contents (see team.py) rather than by a git blob. To use the same rules, Mender looks through the file's git
# history for the version with that fingerprint, then drafts exactly as it does for a personal memory. Drafts stay
# on this computer, in the engine; only an approved fix is written to the memory's file, for the user to commit.

TEAM_DRAFTS_KEY = "mnemolith:mender-team:"  # mnemolith:mender-team:<project> -> JSON {team id: draft}
HISTORY_DEPTH = 200  # commits looked through for the version of a file a team memory was confirmed against


def load_team_drafts(project: str) -> Dict[str, dict]:
    raw = server.db().get(TEAM_DRAFTS_KEY + project)
    try:
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def save_team_drafts(project: str, drafts: Dict[str, dict]) -> None:
    server.db().set(TEAM_DRAFTS_KEY + project, json.dumps(drafts) if drafts else "")


def _history_blobs(root: Path, path: str):
    """(blob id, contents) of each version of a file in recent history, newest first. One `git cat-file --batch`
    for all of them, so a long history doesn't mean hundreds of git processes on every dashboard load."""
    commits = (_git(root, "log", "--format=%H", "-n", str(HISTORY_DEPTH), "--", path) or "").split()
    if not commits:
        return
    asks = "".join(f"{c}:{path}\n" for c in commits).encode()
    try:
        r = gitutil.run(root, "cat-file", "--batch", input=asks, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return
    out, i = r.stdout, 0
    while i < len(out):
        end = out.find(b"\n", i)
        if end < 0:
            return
        head = out[i:end].split()
        i = end + 1
        if len(head) != 3 or head[1] != b"blob":
            continue  # "<name> missing": the file wasn't there in that commit
        size = int(head[2])
        data, i = out[i:i + size], i + size + 1
        yield head[0].decode(), data


def team_old_blob(root: Path, link: str, saved: str) -> Optional[str]:
    """The git blob of a linked file as it was when the team memory was last confirmed: the version in history
    whose fingerprint (or, for a part of a file, whose part) matches the one the memory recorded."""
    from . import team
    path, name = team.split_link(root, link)
    for blob, data in _history_blobs(root, path):
        if len(data) > MAX_FILE_BYTES:
            continue
        if name:
            match = team._section_print(data.decode("utf-8", errors="replace"), name, team.is_markdown(path)) == saved
        else:
            match = _team_print_of(data, path, saved) == saved
        if match:
            return blob
    return None


def _team_print_of(data: bytes, path: str, saved: str) -> str:
    """team._file_print of a version of a whole file from git history, of the kind `saved` is: a document's
    content fingerprint ("c1-" + 12 hex) when `saved` is one, else the byte fingerprint."""
    from . import dochash
    if dochash.marked(saved) and dochash.is_document(path):
        found = dochash.of_bytes(data, Path(path).suffix)
        if found:
            return dochash.MARK + found[:12]
    return hashlib.sha1(data.replace(b"\r\n", b"\n")).hexdigest()[:12]


def team_as_memory(root: Path, mem) -> dict:
    """A team memory in the shape the rules work on: its linked files, each with the git blob it was confirmed
    against when history has it (an empty hash when it doesn't, which the rules treat as needing judgment).
    Folders are left out: a folder's change is a call for a person or an AI, not for the rules."""
    return {"id": mem.id, "status": "stale", "files": rules_files(root, mem.files), "text": mem.text}


def rules_files(root: Path, links, personal: bool = False) -> str:
    """Linked files in the shape the rules work on, "path@<git blob>": a saved hash that isn't a git blob (a team
    fingerprint, or the hash of a part of a file) becomes the blob of the version in history it matches, or ""
    when history has none, which the rules treat as needing judgment. A personal memory's whole-file links
    already hold a git blob (or a document's content hash, which the rules compare as it is) and stay as they
    are. A team link to a document whose content fingerprint still matches gets the document's current hash, so
    the rules see it unchanged even if it was saved again. Part links, team or personal, keep their #symbol, so the
    rules compare only the part and a fix stays linked to it."""
    from . import dochash, team
    out = []
    for link, saved in links:
        path, name = team.split_link(root, link)
        if personal and not name:
            out.append(f"{link}@{saved}")
            continue
        if not saved or (root / path).is_dir():
            continue
        if not name and dochash.marked(saved) and team._now(root, link, like=saved) == saved:
            out.append(f"{link}@{server.file_hash(root / path)}")  # same content (maybe saved again): unchanged
            continue
        blob = team_old_blob(root, link, saved) or ""
        out.append(f"{link}@{blob}")
    return ",".join(dict.fromkeys(out))


def personal_as_memory(root: Path, memory: dict) -> dict:
    """A personal memory in the shape the rules work on: see rules_files. Unchanged when it has no part links."""
    links = _links(memory.get("files", ""))
    if not any("#" in link for link, _ in links):
        return memory
    return dict(memory, files=rules_files(root, links, personal=True))


def _team_flagged(root: Path) -> Dict[str, object]:
    from . import team
    with team.search_pass():  # one time and size budget for every moved file in the pass
        return {m.id: m for m in team.current(root) if team.changed(m, root)}


def refresh_team(project: str, root: Optional[Path]) -> Dict[str, dict]:
    """Drafts for this repo's flagged team memories, kept up to date the same way as personal ones. Empty when
    Mender is off or this person doesn't use the repo's team memory."""
    from . import team
    if not enabled() or root is None or not team.joined(root):
        return {}
    drafts = load_team_drafts(project)
    before = json.dumps(drafts, sort_keys=True)
    flagged = _team_flagged(root)
    for tid in list(drafts):
        if tid not in flagged:
            del drafts[tid]  # confirmed, reworded or retired some other way
    for tid, mem in flagged.items():
        existing = drafts.get(tid)
        if existing and existing.get("dismissed") and not drifted(existing, root):
            continue
        if existing and not existing.get("dismissed") and not drifted(existing, root) and not _old_rules(existing):
            continue  # still matches the files (and, for a rules draft, today's rules made it)
        new = draft_with_rules(team_as_memory(root, mem), root)
        if new and new.get("kind") == "replace" and team.scan_secrets(new.get("text", "")):
            new = None  # the new value from the file looks like a key or password: never offer it for the repo
        if new:
            drafts[tid] = new  # a fresh rules draft replaces an out-of-date one, whoever wrote it
        elif existing and (existing.get("dismissed") or existing.get("by") == "rules"):
            del drafts[tid]  # an AI tool's draft stays, shown as out of date, until the tool drafts it again
    if json.dumps(drafts, sort_keys=True) != before:
        save_team_drafts(project, drafts)
    return drafts


def propose_team(project: str, memory_id: str, new_text: str, reason: str, still_true: bool, by: str,
                 root: Optional[Path]) -> str:
    """Saves a draft from an AI tool for a flagged team memory. Returns a message for the AI."""
    from . import team
    if root is None:
        return "Couldn't find this project's repo, so the draft can't be checked against the files."
    mem = team.find(root, memory_id)
    if mem is None:
        return f"No team memory with id {memory_id}."
    if not team.changed(mem, root):
        return f"{memory_id} isn't flagged as possibly outdated, so there's nothing to fix."
    text = " ".join((new_text or "").split())
    if not still_true and not text:
        return "Pass new_text (what's true now), or still_true=True if the memory is still right."
    if len(text) > 2000:
        return "That's too long for one memory. Keep it to a sentence or two."
    if text and team.scan_secrets(text):
        return "Not saved: the new wording looks like it contains a password or key, and team memories are visible to everyone on the repo."
    memory = team_as_memory(root, mem)
    paths = [p.rsplit("@", 1)[0] for p in memory["files"].split(",") if p]
    evidence = change_evidence(memory, root)
    if still_true:
        draft = _draft(memory, "confirm", mem.text, " ".join((reason or "Still true.").split())[:600], paths, root,
                       evidence, by=by)
    else:
        draft = _draft(memory, "replace", text, " ".join((reason or "").split())[:600] or "Drafted by your AI tool.",
                       paths, root, evidence, by=by, warnings=ground(memory, text, reason, root))
    drafts = load_team_drafts(project)
    drafts[mem.id] = draft
    save_team_drafts(project, drafts)
    note = f" Unverified: {' '.join(draft['warnings'])}" if draft["warnings"] else ""
    return hints.team_draft_saved(mem.id, note)


def approve_team(project: str, memory_id: str, root: Optional[Path], text: Optional[str] = None) -> dict:
    """Applies a draft to a team memory's file: rewords it, or records that it's still true. The user commits."""
    from . import team
    drafts = load_team_drafts(project)
    draft = drafts.get(memory_id)
    if not draft or draft.get("dismissed"):
        raise Refused(404, f"There's no draft for {memory_id}.")
    if root is None:
        raise Refused(409, f"The dashboard doesn't know where the {project} repo is yet. Add it with Add project.")
    mem = team.find(root, memory_id)
    if mem is None or not team.changed(mem, root):
        drafts.pop(memory_id, None)
        save_team_drafts(project, drafts)
        raise Refused(409, f"{memory_id} was already settled some other way, so the draft was dropped.")
    if drifted(draft, root):
        raise Refused(409, drift_message(draft))
    who = f"{team.author(root) or 'you'} (suggested by {by_label(draft.get('by', ''))})"
    new_text = " ".join((text if text is not None else draft["text"]).split())
    try:
        if (draft["kind"] == "confirm" and text is None) or new_text == " ".join(mem.text.split()):
            done = team.confirm(root, mem.name, by=who)
            message = f"Confirmed {done.name}."
        else:
            if not new_text:
                raise Refused(400, "The memory can't be empty.")
            done = team.edit(root, mem.name, new_text, by=who)
            message = f"Reworded {done.name}."
    except team.TeamError as e:
        raise Refused(409, str(e).replace("Not shared", "Not changed"))
    drafts.pop(memory_id, None)
    save_team_drafts(project, drafts)
    path = done.path.relative_to(root).as_posix()
    return {"ok": True, "message": f"{message} Commit {path} so your team gets it too."}


def dismiss_team(project: str, memory_id: str, root: Optional[Path]) -> dict:
    drafts = load_team_drafts(project)
    if memory_id not in drafts:
        raise Refused(404, f"There's no draft for {memory_id}.")
    keep = drafts[memory_id].get("file_hashes") or {}
    if root is not None and keep:
        keep = server.content_hashes(list(keep), root)
    drafts[memory_id] = {"memory_id": memory_id, "dismissed": True, "file_hashes": keep}
    save_team_drafts(project, drafts)
    return {"ok": True, "message": "Draft dismissed. The team memory is still flagged."}


def describe_team_stale(project: str, root: Optional[Path], limit: int = 10) -> str:
    """The flagged team memories, with what changed, for list_stale. Empty when there are none."""
    from . import team
    if root is None or not team.joined(root):
        return ""
    drafts = refresh_team(project, root)
    flagged = list(_team_flagged(root).values())
    if not flagged:
        return ""
    out = []
    for mem in flagged[:limit]:
        lines = [f"[{mem.id}] \"{mem.one_line}\"", f"  Why flagged: {', '.join(team.changed(mem, root))}."]
        draft = drafts.get(mem.id)
        if draft and not draft.get("dismissed"):
            what = "still true" if draft["kind"] == "confirm" else f"\"{draft['text']}\""
            lines.append(f"  A draft is already waiting ({by_label(draft.get('by', ''))}): {what}. Skip this one "
                         f"unless you think the draft is wrong.")
        memory = team_as_memory(root, mem)
        for entry in memory["files"].split(","):
            if not entry:
                continue
            link, saved = entry.rsplit("@", 1)
            path = _file_of(root, link)  # a part link (path#symbol) shows its whole file's diff here
            old, now = old_version(root, saved), current_version(root, path)
            if now is None and not (root / path).exists():
                lines.append(f"  {path}: deleted or moved")
            elif _binary_changed(root, path, saved):
                lines.append(f"  {_not_compared(link, path)}: read it as it is now.")
            elif old is None:
                lines.append(f"  {path}: changed; the confirmed version isn't in git history, so read the file as it is now.")
            elif now is not None and old != now:
                diff = list(difflib.unified_diff(old.splitlines(), now.splitlines(), f"a/{path}", f"b/{path}",
                                                 lineterm="", n=1))
                body = "\n".join("    " + d for d in diff[2:40])
                lines.append(f"  {path} changed:\n{body}" + ("\n    ..." if len(diff) > 42 else ""))
        out.append("\n".join(lines))
    return ("Team memories (shared with everyone on this repo) flagged as possibly outdated. Draft fixes the same way, "
            "with propose_fix and their team: id. " + hints.team_fix_becomes() + "\n\n" + "\n\n".join(out))
