"""
`mnemolith ui`: a local dashboard for seeing and fixing what your AI tools remember.

A small HTTP server on this machine serves one page (ui/index.html) and a JSON API it calls.
Only this machine can reach it, and every API request must carry a secret token that's created fresh
each time the dashboard starts. That stops other websites open in your browser from reading or
changing your memories through it.
"""
import json
import os
import platform
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlparse

import redis

from . import __version__, config, connect, dochash, engine, hints, mender, pdfpart, portability, server, team
from . import repos as repo_tools

PAGE = Path(__file__).resolve().parent / "ui" / "index.html"
FONTS = {f.name: f for f in (PAGE.parent / "fonts").glob("*.woff2")}  # only these files are ever served
DEFAULT_PORT = int(os.environ.get("MNEMOLITH_UI_PORT", "7381"))
STATUSES = ("active", "stale", "superseded")


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---------- reading memories ----------

def _pairs(reply) -> dict:
    return dict(zip(reply[0::2], reply[1::2]))


def _files(files: str, root: Optional[Path] = None, texts: Optional[dict] = None) -> list:
    """"a.py@<hash>,README.md#Setup@<hash>" -> [{"path": "a.py", "hash": "<hash>", ...}, ...]: each link as it's
    stored ("path", "hash") and as a person reads it (see describe_link). `root`, the project's folder when it's
    known, tells a code part's kind (function, class, setting) and a real file whose name holds "#". `texts`: one
    cache for a whole request (files read, part kinds found), so a list of memories reads each file once."""
    out = []
    texts = {} if texts is None else texts
    for f in files.split(","):
        if f:
            path, _, h = f.rpartition("@") if "@" in f else (f, "", "")
            out.append({"path": path, "hash": h, **describe_link(path, root, texts)})
    return out


# What kind of file a link points at, in words, from its suffix.
KINDS = {
    "Word document": (".docx", ".doc", ".docm", ".odt", ".rtf", ".pages"),
    "Excel workbook": (".xlsx", ".xls", ".xlsm", ".ods", ".numbers"),
    "PowerPoint": (".pptx", ".ppt", ".odp", ".key"),
    "PDF": (".pdf",),
    "Markdown": (".md", ".markdown"),
    "Text": (".txt", ".text", ".rst", ".log"),
    "CSV": (".csv", ".tsv"),
    "Image": (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic", ".svg", ".ico"),
    "Python": (".py", ".pyi"), "JavaScript": (".js", ".mjs", ".cjs", ".jsx"), "TypeScript": (".ts", ".tsx"),
    "Java": (".java",), "Kotlin": (".kt", ".kts"), "Go": (".go",), "Rust": (".rs",), "Ruby": (".rb",),
    "PHP": (".php",), "C": (".c", ".h"), "C++": (".cpp", ".cc", ".cxx", ".hpp", ".hh"), "C#": (".cs",),
    "Swift": (".swift",), "Scala": (".scala",), "Shell script": (".sh", ".bash", ".zsh"), "SQL": (".sql",),
    "HTML": (".html", ".htm"), "CSS": (".css", ".scss"), "JSON": (".json",), "YAML": (".yml", ".yaml"),
    "TOML": (".toml",), "XML": (".xml",),
}
_KIND_OF = {suffix: kind for kind, suffixes in KINDS.items() for suffix in suffixes}
DOCUMENT_PARTS = {".docx": "section", ".xlsx": "sheet", ".pdf": "page"}  # what a part of one is (dochash.part_state)
MAX_PART_FILE = 1_000_000  # a text file bigger than this isn't read to list its parts or tell a part's kind


def kind_of(path: str) -> str:
    """"Plan 2027.docx" -> "Word document"; "File" when the suffix says nothing we know."""
    return _KIND_OF.get(PurePosixPath(path).suffix.lower(), "File")


def describe_link(link: str, root: Optional[Path] = None, texts: Optional[dict] = None) -> dict:
    """A link without its hash ("docs/Plan.docx", "README.md#Setup") in a person's words: {"file", "name", "folder",
    "kind", "part", "part_kind"}. part is "" for a whole file. part_kind is "section" for a part of a Markdown file
    or a Word (.docx) file, "sheet" for an Excel (.xlsx) file, "page" for a PDF's "page-3" (all from the name, with
    nothing read); for other text files "function", "class" or "setting" when the part's first line says (read
    from `root`, which must be the project's folder), else "part". `texts` caches files read, for a list of
    links."""
    if root:
        file, part = team.split_link(root, link)
    else:  # split as split_link does, without asking the disk whether a file's own name holds the "#"
        file, _, part = link.rpartition("#")
        part = part.strip()
        if not file or not part:
            file, part = link, ""
    p = PurePosixPath(file)
    kind = "Folder" if root and (root / file).is_dir() else kind_of(file)
    part_kind = ""
    if part:
        part_kind = (DOCUMENT_PARTS.get(p.suffix.lower()) or ("section" if team.is_markdown(file) else "")
                     or _part_kind(root, file, part, texts))
        if part_kind == "page" and pdfpart.page_number(part) is None:
            part_kind = "part"
    return {"file": file, "name": p.name, "folder": "" if str(p.parent) == "." else p.parent.as_posix(),
            "kind": kind, "part": part, "part_kind": part_kind}


# A code part's kind, kept across requests while its file is unchanged (same size, modification time and inode):
# finding a part scans the whole file (team.section_text), so a list of memories linked to parts of one big file
# would otherwise scan it once per part on every refresh.
MAX_KINDS_KEPT = 4096
KIND_SECONDS = 0.15  # the most one request spends finding parts it hasn't seen; the rest read "part" this time
_kinds: dict = {}
_kinds_lock = threading.Lock()


def _part_kind(root: Optional[Path], file: str, part: str, texts: Optional[dict]) -> str:
    """The kind of a code part ("function", "class", "setting"), or "part" when it can't be told. `texts` is the
    request's cache. Its keys are tuples, ("text", file), ("kind", file, part) and ("deadline",), so no file name
    can collide with them. Only a definitive answer is kept across requests: one found in the file's text, or one
    about a file that is stably too big or not text. A failed stat or read shows "part" this time and is tried again
    next time."""
    full = _inside(root, file) if root else None
    if full is None:
        return "part"
    texts = {} if texts is None else texts
    if ("kind", file, part) in texts:
        return texts[("kind", file, part)]
    try:
        st = full.stat()
    except OSError:
        return "part"  # not kept: maybe it's there next time
    key = (str(full), st.st_size, st.st_mtime_ns, st.st_ino, part)
    with _kinds_lock:
        kept = _kinds.get(key)
    if kept is None:
        deadline = texts.setdefault(("deadline",), time.monotonic() + KIND_SECONDS)
        if time.monotonic() > deadline:
            return "part"  # not kept: a later request finds it
        if ("text", file) not in texts:
            try:
                small = full.is_file() and st.st_size <= MAX_PART_FILE and not team.is_binary(full)
                if small:
                    server.must_be_here(full)  # kept online only (Windows): never read; "part" below
                texts[("text", file)] = full.read_bytes().decode("utf-8", errors="replace") if small else None
            except OSError:
                texts[("kind", file, part)] = "part"  # this request only; never kept as an answer
                return "part"
        text = texts[("text", file)]
        found = team.section_text(text, part) if text is not None else None
        kept = team.part_kind(found.split("\n", 1)[0]) if found else "part"
        with _kinds_lock:
            while len(_kinds) >= MAX_KINDS_KEPT:
                _kinds.pop(next(iter(_kinds)))  # the oldest
            _kinds[key] = kept
    texts[("kind", file, part)] = kept
    return kept


def _inside(root: Path, rel: str) -> Optional[Path]:
    """root/rel, if that's inside the project's folder once symlinks are followed; None for an absolute path, one
    with "..", or one that leads outside (a symlink pointing out of the folder)."""
    if not rel or "\0" in rel:
        return None
    if PurePosixPath(rel.replace("\\", "/")).is_absolute() or Path(rel).is_absolute() or Path(rel).drive:
        return None
    if ".." in PurePosixPath(rel.replace("\\", "/")).parts:
        return None
    try:
        full = (root / rel).resolve()
        full.relative_to(root.resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    return full


def all_memories() -> list:
    """Every memory, read in one batch. The engine numbers memories m1, m2, ... and never deletes them,
    so reading ids in order until a run of missing ones finds them all."""
    found, start, batch = [], 1, 200
    while True:
        pipe = server.db().pipeline(transaction=False)
        for n in range(start, start + batch):
            pipe.execute_command("MEM.GET", f"m{n}")
        replies = pipe.execute()
        for r in replies:
            if r is not None:
                found.append(_pairs(r))
        if all(r is None for r in replies[-50:]):
            return found
        start += batch


def repo_locations() -> dict:
    """project -> repo folder, as recorded by the MCP server when an AI used Mnemolith there."""
    keys = [k for k in server.db().keys("*") if k.startswith(server.REPO_KEY)]
    pipe = server.db().pipeline(transaction=False)  # one round trip; the engine has no MGET
    for k in keys:
        pipe.get(k)
    values = pipe.execute() if keys else []
    return {k[len(server.REPO_KEY):]: v for k, v in zip(keys, values) if v}


def repo_for(project: str) -> Optional[Path]:
    """The project's recorded folder when it can be listed, else None (no record, gone, or can't be opened).
    server.folder_state never raises: Path.is_dir can (a permission error on a folder above it, Python before
    3.14), which made a request fail instead of showing the "couldn't open" notice."""
    path = server.db().get(server.REPO_KEY + project)
    return Path(path) if path and server.folder_state(path) == "" else None


def _folder_refusal(project: str) -> Optional[str]:
    """When the project has a recorded folder that's gone or can't be opened: why nothing can be linked there, and
    how to point Mnemolith at it (hints.project_folder_not_saved). None when there's no record."""
    if not server.recorded_folder(project):
        return None
    folder, problem = server.project_root(project)
    if not problem:
        return None
    return hints.project_folder_not_saved(project, str(folder), server.shown_folder(folder), problem == "gone")


def conflicts(project: str) -> list:
    rows = server.run("MEM.CONFLICTS", project)
    return [{"new_id": n, "new_text": nt, "old_id": o, "old_text": ot, "similarity": float(sim)}
            for n, nt, o, ot, sim in rows]


def last_reason(memory_id: str) -> str:
    """Why a memory has its current status, from the latest status change in its history."""
    why = _pairs(server.run("MEM.WHY", memory_id) or [])
    for _t, event, details in reversed(why.get("history", [])):
        if "->" in event:
            return details
    return ""


# The engine has one "stale" status for two different situations: the file check found a linked file changed
# (needs a decision), or someone retired the memory on purpose (already decided). The reason tells them apart.
FILE_CHANGE = "since this was saved"


def memory_summary(m: dict, root: Optional[Path] = None, texts: Optional[dict] = None) -> dict:
    out = {"id": m["id"], "text": m["text"], "status": m["status"], "source": m["source"],
           "created_at": int(m["created_at"]), "files": _files(m["files"], root, texts)}
    if m["status"] == "stale":
        out["reason"] = last_reason(m["id"])
        out["retired"] = not out["reason"].endswith(FILE_CHANGE)
    return out


# ---------- API ----------

REMOVED_REASON = "project removed from the dashboard"


def removed_projects() -> dict:
    """project -> when it was removed from the dashboard (ms)."""
    keys = [k for k in server.db().keys("*") if k.startswith(repo_tools.HIDDEN_KEY)]
    pipe = server.db().pipeline(transaction=False)
    for k in keys:
        pipe.get(k)
    values = pipe.execute() if keys else []
    return {k[len(repo_tools.HIDDEN_KEY):]: int(v) for k, v in zip(keys, values) if v and v.isdigit()}


def api_projects(_q, _body) -> dict:
    repos = repo_locations()
    removed = removed_projects()
    memories = all_memories()
    # A removed project stays hidden until something new happens in it: a memory saved after the removal
    # (an AI tool used it again), or adding it back from the dashboard (which clears the mark).
    for m in memories:
        if m["project"] in removed and int(m["created_at"]) > removed[m["project"]]:
            del removed[m["project"]]
    projects = {}
    for m in memories:
        if m["project"] in removed:
            continue
        p = projects.setdefault(m["project"], {"name": m["project"], "counts": dict.fromkeys(STATUSES + ("retired",), 0)})
        status = m["status"]
        if status == "stale" and not last_reason(m["id"]).endswith(FILE_CHANGE):
            status = "retired"
        p["counts"][status] += 1
    for name, repo in repos.items():  # added repos show up even before they have any memories
        if name in removed:
            continue
        projects.setdefault(name, {"name": name, "counts": dict.fromkeys(STATUSES + ("retired",), 0)})
    for name, p in projects.items():
        repo = repos.get(name)
        p["repo"] = repo if repo and Path(repo).is_dir() else None
        p["github"] = _github(p["repo"]) if p["repo"] else None
    on = mender.enabled()
    for name, p in projects.items():
        p["fixes"] = mender.waiting(name) if on and p["counts"]["stale"] else 0
    order = sorted(projects.values(), key=lambda p: (-p["counts"]["stale"], p["name"].lower()))
    # the folder picker opens on this computer: the page says where to look for it (the taskbar or Alt+Tab on Windows)
    return {"projects": order, "version": __version__, "mender": on, "platform": platform.system()}


# "owner/name" of a project folder's GitHub remote, or None (a plain folder, or a git repo without one). Reading it
# runs `git config`, about 4 ms a project, so the answer is kept a minute per folder instead of on every page load.
GITHUB_SECONDS = 60.0
_githubs: dict = {}


def _github(folder: str) -> Optional[str]:
    now = time.monotonic()
    hit = _githubs.get(folder)
    if hit and now - hit[0] < GITHUB_SECONDS:
        return hit[1]
    value = repo_tools.github_remote(Path(folder))
    _githubs[folder] = (now, value)
    return value


def api_discover(_q, _body) -> dict:
    added = {str(Path(v).resolve()) for v in repo_locations().values() if Path(v).is_dir()}
    found = repo_tools.discover()
    for r in found:
        r["added"] = str(Path(r["path"]).resolve()) in added
        del r["modified"]
    return {"repos": found}


def api_add(_q, body) -> dict:
    try:
        return {"project": repo_tools.add(_need(body, "path"))}
    except repo_tools.RepoError as e:
        raise ApiError(400, str(e))


def api_remove(_q, body) -> dict:
    """Removes a project from the dashboard: retires its memories (so AI tools stop using them; their history
    is kept) and hides it from the list."""
    name = _need(body, "name")
    to_retire = []
    for m in all_memories():
        if m["project"] != name:
            continue
        if m["status"] == "active" or (m["status"] == "stale" and last_reason(m["id"]).endswith(FILE_CHANGE)):
            to_retire.append(m["id"])
    before = {}
    for memory_id in to_retire:
        m = _pairs(server.run("MEM.GET", memory_id))
        before[memory_id] = {"status": m["status"], "reason": last_reason(memory_id) if m["status"] == "stale" else ""}
    if to_retire:
        pipe = server.db().pipeline(transaction=False)
        for memory_id in to_retire:
            pipe.execute_command("MEM.STATUS", memory_id, "stale", "REASON", REMOVED_REASON)
        pipe.execute()
    repo = repo_for(name)
    repo_tools.remove(name)
    return {"ok": True, "retired": len(to_retire),
            "undo": {"name": name, "repo": str(repo) if repo else None, "memories": before}}


def api_unremove(_q, body) -> dict:
    """Undoes Remove project: brings the project back and puts its memories back the way they were."""
    name = _need(body, "name")
    memories = body.get("memories") or {}
    if not isinstance(memories, dict):
        raise ApiError(400, "memories must be an object.")
    for memory_id, was in memories.items():
        got = server.run("MEM.GET", memory_id)
        if got is None or _pairs(got)["project"] != name or not isinstance(was, dict):
            continue
        if was.get("status") == "active":
            server.run("MEM.STATUS", memory_id, "active", "REASON", "project removal undone")
        elif was.get("status") == "stale" and str(was.get("reason", "")).endswith(FILE_CHANGE):
            server.run("MEM.STATUS", memory_id, "stale", "REASON", was["reason"])
    repo = body.get("repo")
    if isinstance(repo, str) and repo and Path(repo).is_dir():
        server.db().set(server.REPO_KEY + name, repo)
    server.db().set(repo_tools.HIDDEN_KEY + name, "")
    return {"ok": True}


def api_undo(_q, body) -> dict:
    """Undoes a decision made in Needs a decision: the memory goes back to waiting (stale, with the reason it went
    stale), linked to the file versions it had, and a memory saved to replace it is retired again."""
    memory_id = _need(body, "id")
    reason = _need(body, "reason")
    if not reason.endswith(FILE_CHANGE):
        raise ApiError(400, "Only a decision about a stale memory can be undone here.")
    got = server.run("MEM.GET", memory_id)
    if got is None:
        raise ApiError(404, "No memory with that id.")
    files = body.get("files")
    if isinstance(files, str) and files != _pairs(got)["files"]:
        server.run("MEM.FILES", memory_id, files, "REASON", "undone in the dashboard")
    new_id = body.get("new_id")
    if isinstance(new_id, str) and new_id:
        new = server.run("MEM.GET", new_id)
        if new is not None and _pairs(new)["project"] == _pairs(got)["project"]:
            server.run("MEM.STATUS", new_id, "stale", "REASON", f"undone in the dashboard (it was replacing {memory_id})")
    server.run("MEM.STATUS", memory_id, "stale", "REASON", reason)
    return {"ok": True}


def api_pick(_q, _body) -> dict:
    try:
        return {"path": repo_tools.pick_folder()}
    except repo_tools.RepoError as e:
        raise ApiError(501, str(e))


def api_memories(q, _body) -> dict:
    project = _need(q, "project")
    status = q.get("status", "any")
    if status not in STATUSES + ("retired", "any"):
        raise ApiError(400, "status must be active, stale, retired, superseded or any")
    query = q.get("q", "").strip()
    by_id = {m["id"]: m for m in all_memories() if m["project"] == project}
    engine_status = "stale" if status == "retired" else status
    repo = repo_for(project)
    texts = {}  # each linked file is read once for the whole list
    if query:
        hits = server.run("MEM.SEARCH", project, 50, "STATUS", engine_status, "VECTOR", *server.embed(query))
        items = [dict(memory_summary(by_id[mid], repo, texts), score=round(float(sc), 3))
                 for mid, sc, _t in hits if mid in by_id]
    else:
        items = [memory_summary(m, repo, texts) for m in by_id.values()
                 if engine_status == "any" or m["status"] == engine_status]
        items.sort(key=lambda m: -m["created_at"])
    if status in ("stale", "retired"):  # split the engine's one "stale" into its two meanings
        items = [m for m in items if m.get("retired") == (status == "retired")]
    fixed = mender.applied(project)
    for m in items:
        if m["id"] in fixed and m["status"] == "active":
            m["fixed"] = True
    return {"memories": items}


def api_attention(q, _body) -> dict:
    """What needs a decision in this project: memories that went stale, and possible duplicates or contradictions.
    Checks the project's files first (when its repo location is known), like recall does. folder_state: "" when
    the recorded folder could be listed (or none is recorded), "gone" or "unreadable" (folder_missing says it).
    couldnt_check: the linked files of current memories that couldn't be read (server.couldnt_check), or None.
    team_changed: the current team memories whose linked files changed since they were confirmed, by team id:
    [{"id", "name", "text", "changed", "files"}] ("changed" as team.changed words it; "files" as describe_link
    words each link, with nothing read)."""
    project = _need(q, "project")
    repo = repo_for(project)
    recorded = server.recorded_folder(project)
    problem = server.project_root(project)[1] if recorded else ""  # its folder is gone, or can't be opened
    if problem:
        repo = None  # nothing is checked there (check_staleness wouldn't either)
    snap = {}  # this request's own snapshot: another request in this process may run check_staleness meanwhile
    just_went_stale = server.check_staleness(project, repo, report=snap) if repo else []
    if snap.get("folder"):  # the folder went (or turned unreadable) between the two looks: what the check found wins
        problem = "gone" if snap["folder"]["gone"] else "unreadable"
        recorded, repo = recorded or snap["folder"]["folder"], None
    unread = server.couldnt_check(server.add_team_unread(snap)) if repo else None  # files that couldn't be read
    stale, texts = [], {}
    for m in all_memories():
        if m["project"] == project and m["status"] == "stale":
            summary = memory_summary(m, repo, texts)
            if not summary["retired"]:
                if repo:  # show what each file's contents are now, next to what the memory was based on
                    now = server.content_hashes([f["path"] for f in summary["files"]], repo,  # in the saved kind
                                                like={f["path"]: f["hash"] for f in summary["files"]})
                    for f in summary["files"]:
                        f["now"] = now.get(f["path"])
                        if f["now"] == "missing":  # certainly gone (even if saved as missing), or only the
                            #                        part, or a folder or other thing that isn't a file?
                            f["file_gone"] = server.certainly_gone(repo / (f.get("file") or f["path"]), repo)
                stale.append(summary)
    stale.sort(key=lambda m: -m["created_at"])
    on = mender.enabled()
    if on and stale:
        drafts = mender.refresh(project, repo)
        for m in stale:
            d = drafts.get(m["id"])
            if d and not d.get("dismissed"):
                m["draft"] = {"kind": d["kind"], "text": d["text"], "reason": d["reason"], "files": d["files"],
                              "evidence": d.get("evidence", []), "warnings": d.get("warnings", []),
                              "by": mender.by_label(d.get("by", "")), "rules": d.get("by") == "rules",
                              "created_at": d.get("created_at"), "drifted": bool(repo) and mender.drifted(d, repo)}
            elif d:
                m["draft_dismissed"] = "reverted" if d.get("reverted") else True
    # the current team memories whose linked files changed, from the same look at their files (add_team_unread):
    # they're decided in the Team memory section, and "Needs a decision" never says everything matches meanwhile
    # "files": its links as describe_link says them with no root, so no file is read (a code part is then "part")
    shared = [{"id": mid, "name": mid.split(":", 1)[1], "text": found["text"], "changed": found["changed"],
               "files": [describe_link(link) for link in found.get("links", [])]}
              for mid, found in sorted((snap.get("team_changed") or {}).items())] if repo else []
    return {"stale": stale, "conflicts": conflicts(project), "checked_files": repo is not None,
            "repo": str(repo) if repo else None, "just_went_stale": len(just_went_stale), "mender": on,
            "folder_missing": {"path": recorded, "gone": problem == "gone"} if problem else None,
            "folder_state": problem, "couldnt_check": unread, "team_changed": shared}


def _draft_target(body) -> tuple:
    memory_id = _need(body, "id")
    got = server.run("MEM.GET", memory_id)
    if got is None:
        raise ApiError(404, "No memory with that id.")
    project = _pairs(got)["project"]
    return project, memory_id, repo_for(project)


def api_mender_approve(_q, body) -> dict:
    project, memory_id, repo = _draft_target(body)
    if repo is None and _folder_refusal(project):  # gone or can't be opened: never "add it", never another folder
        raise ApiError(409, _folder_refusal(project))
    text = body.get("text")
    if text is not None and not isinstance(text, str):
        raise ApiError(400, "text must be a string.")
    try:
        return mender.approve(project, memory_id, repo, text)
    except mender.Refused as e:
        raise ApiError(e.status, str(e))


def api_mender_dismiss(_q, body) -> dict:
    project, memory_id, repo = _draft_target(body)
    try:
        return mender.dismiss(project, memory_id, repo)
    except mender.Refused as e:
        raise ApiError(e.status, str(e))


def api_mender_undismiss(_q, body) -> dict:
    project, memory_id, repo = _draft_target(body)
    try:
        return mender.undismiss(project, memory_id)
    except mender.Refused as e:
        raise ApiError(e.status, str(e))


def api_mender_revert(_q, body) -> dict:
    project, memory_id, repo = _draft_target(body)
    try:
        return mender.revert(project, memory_id, repo)
    except mender.Refused as e:
        raise ApiError(e.status, str(e))


def api_settings(_q, _body) -> dict:
    return {"mender": mender.enabled(), "mender_forced": bool(os.environ.get("MNEMOLITH_MENDER")),
            "team_warning": team.warning_on()}


def api_settings_save(_q, body) -> dict:
    if not isinstance(body.get("mender"), bool) and not isinstance(body.get("team_warning"), bool):
        raise ApiError(400, "mender or team_warning must be true or false.")
    if isinstance(body.get("mender"), bool):
        mender.set_enabled(body["mender"])
        connect.refresh_instructions()
    if isinstance(body.get("team_warning"), bool):
        team.set_warning(body["team_warning"])
    return api_settings(None, None)


# ---------- team memory: files in the repo (see team.py) ----------

def _team_repo(d: dict) -> Path:
    project = _need(d, "project")
    repo = repo_for(project)
    if repo is None:
        raise ApiError(409, f"The dashboard doesn't know where the {project} repo is yet. Add it with Add project, "
                            f"then try again.")
    return repo


def _team_error(e: Exception) -> ApiError:
    return ApiError(409, str(e))


def api_team(q, _body) -> dict:
    """This repo's team memory, as the files say right now: who can see what, and which memories need a look."""
    project = _need(q, "project")
    repo = repo_for(project)
    if repo is None or repo_tools.git_top(repo) is None:
        return {"available": False}
    out = {"available": True, "exists": team.exists(repo), "joined": team.joined(repo), "memories": [],
           "ai": team.ai_allowed(repo), "warning": team.warning_on(), "folder": team.FOLDER, "index": team.INDEX}
    if not out["exists"]:
        return out
    mems = team.load(repo)
    live = team.current(repo)
    close = {}
    if out["joined"] and live:  # your own memories that say nearly the same thing as a team one
        own = [(m["id"], m["text"]) for m in all_memories() if m["project"] == project and m["status"] == "active"][:300]
        try:
            close = team.overlaps(repo, own, live)
        except Exception:
            close = {}
        texts = dict(own)
    new = set(team.unseen(repo)) if out["joined"] else set()
    try:
        team_drafts = mender.refresh_team(project, repo) if out["joined"] else {}
    except Exception:
        team_drafts = {}  # drafts need the engine; the team list doesn't
    out["mender"] = mender.enabled()
    try:
        twin = {}
        for a, b, _score in team.twins(repo):
            twin.setdefault(a.name, b.name)
            twin.setdefault(b.name, a.name)
    except Exception:
        twin = {}
    unread = {}  # name -> its links that couldn't be read: not checked, so never shown as matching
    with team.search_pass():  # one time and size budget for every moved file on the page
        changes = {m.name: team.changed(m, repo, unread.setdefault(m.name, [])) for m in mems
                   if m.readable and not m.problem}
    for m in mems:
        what = changes.get(m.name, [])
        item = {"id": m.id, "name": m.name, "text": m.one_line, "status": m.status, "author": m.meta.get("author", ""),
                "created": m.meta.get("created", ""), "path": m.path.relative_to(repo).as_posix(),
                "files": [{"path": p, "hash": fp, **describe_link(p, repo)} for p, fp in m.files], "changed": what,
                "moved": bool(what) and all(" moved to " in w for w in what),
                "conflicted": team.conflicted(m), "unreadable": not m.readable, "problem": m.problem,
                "confirmed": m.meta.get("confirmed", ""), "edited": m.meta.get("edited", ""),
                "new": m.name in new, "twin": twin.get(m.name, ""), "unchecked": unread.get(m.name, [])}
        if m.problem:
            item["text"] = "This memory's file can't be read"
        d = team_drafts.get(m.id)
        if d and not d.get("dismissed") and what:
            item["draft"] = {"kind": d["kind"], "text": d["text"], "reason": d.get("reason", ""),
                             "by": mender.by_label(d.get("by", "")), "warnings": d.get("warnings", []),
                             "drifted": mender.drifted(d, repo)}
        if item["conflicted"]:
            both = team.sides(m)
            item["sides"] = list(both) if both else None
            item["text"] = "Two versions of this memory" if both else "This memory is in conflict"
        if m.id in close:
            own_id, score = close[m.id]
            item["close"] = {"id": own_id, "text": texts[own_id], "score": round(score, 2)}
        out["memories"].append(item)
    out["count"] = len(live)
    out["new"] = len(new)
    if out["joined"]:
        team.mark_seen(repo)
    out["index_outdated"] = team.index_outdated(repo) and (not hints.desktop() or (repo / team.INDEX).exists())
    out["ignored"] = team._ignored(repo)
    return out


# Claude Desktop writes no files into the person's folder besides the memories they chose to share (team.py)
NO_FILES_IN_DESKTOP_TEAM = ("Mnemolith doesn't write team memory files, mnemolith.md or notes files into your folder "
                            "from Claude Desktop. Use Mnemolith in a terminal or another tool to start a team memory.")


def _and_index(repo: Path) -> str:
    """" and mnemolith.md" for a message about what to commit, unless Claude Desktop didn't write one."""
    return f" and {team.INDEX}" if (repo / team.INDEX).exists() or not hints.desktop() else ""


def api_team_join(_q, body) -> dict:
    repo = _team_repo(body)
    if repo_tools.git_top(repo) is None:
        raise ApiError(409, "This folder isn't in a git repo. Team memory needs one: it's kept as files in the repo, "
                            "so your team gets it with the code. Your own memories work in any folder.")
    if hints.desktop() and not team.exists(repo):
        raise ApiError(409, NO_FILES_IN_DESKTOP_TEAM)
    result = team.init(repo)
    return {"message": "Started a team memory in this repo. Commit .mnemolith/team/, mnemolith.md and "
                       ".gitattributes when you're ready."
            if result["created"] else "You're using this repo's team memory now. Restart any AI tool that's open."}


def api_team_leave(_q, body) -> dict:
    team.leave(_team_repo(body))
    return {"message": "Stopped using this repo's team memory on this computer. The repo's files weren't touched."}


def api_team_share(_q, body) -> dict:
    """Shares one of your memories with the team. A finding that only might be a secret comes back as
    needs_confirm, for a person to look at; a certain one is refused."""
    memory_id = _need(body, "id")
    got = server.run("MEM.GET", memory_id)
    if got is None:
        raise ApiError(404, "No memory with that id.")
    project = _pairs(got)["project"]
    repo = _team_repo({"project": project})
    if not team.joined(repo):
        raise ApiError(409, "You aren't using this repo's team memory yet. Turn it on under Team memory first.")
    try:
        mem = team.promote(repo, project, memory_id, allow_soft=body.get("allow_soft") is True)
    except team.SecretFound as e:
        if e.overridable:
            return {"needs_confirm": True, "findings": [f"{f['what']} ({f['shown']})" for f in e.findings]}
        raise _team_error(e)
    except team.TeamError as e:
        raise _team_error(e)
    if body.get("stop_asking") is True:
        team.set_warning(False)
    return {"ok": True, "id": mem.id, "path": mem.path.relative_to(repo).as_posix(),
            "message": f"Shared with your team as {mem.name}. Commit {mem.path.relative_to(repo).as_posix()}"
                       f"{_and_index(repo)} when you're ready." + (f" {mem.note}" if mem.note else "")}


def _team_change(body, change, done: str) -> dict:
    repo = _team_repo(body)
    try:
        mem = change(repo, _need(body, "name"))
    except team.TeamError as e:
        raise _team_error(e)
    return {"ok": True, "message": done.format(name=mem.name, path=mem.path.relative_to(repo).as_posix())}


def api_team_confirm(_q, body) -> dict:
    return _team_change(body, team.confirm, "Confirmed {name}. Commit {path} so it's confirmed for your team too.")


def api_team_retire(_q, body) -> dict:
    return _team_change(body, team.retire, "Retired {name}. Commit {path} so it's retired for your team too.")


def api_team_edit(_q, body) -> dict:
    """Rewords a team memory. Like sharing, a maybe-secret comes back as needs_confirm for a person to decide."""
    repo = _team_repo(body)
    try:
        mem = team.edit(repo, _need(body, "name"), _need(body, "text"), allow_soft=body.get("allow_soft") is True)
    except team.SecretFound as e:
        if e.overridable:
            return {"needs_confirm": True, "findings": [f"{f['what']} ({f['shown']})" for f in e.findings]}
        raise ApiError(409, str(e).replace("Not shared", "Not changed"))
    except team.TeamError as e:
        raise _team_error(e)
    path = mem.path.relative_to(repo).as_posix()
    return {"ok": True, "message": f"Changed {mem.name}. Commit {path}{_and_index(repo)} so your team gets the "
                                   f"new wording."}


def api_team_keep(_q, body) -> dict:
    repo = _team_repo(body)
    try:
        mem = team.keep(repo, _need(body, "name"), _need(body, "which"))
    except team.TeamError as e:
        raise _team_error(e)
    path = mem.path.relative_to(repo).as_posix()
    return {"ok": True, "message": f"Kept that version of {mem.name}. Now `git add {path}` and commit, to finish the merge."}


def api_team_fix(_q, body) -> dict:
    """Approves (optionally edited) or dismisses Mender's draft for a flagged team memory."""
    repo = _team_repo(body)
    project = _need(body, "project")
    memory_id = "team:" + _need(body, "name")
    text = body.get("text")
    if text is not None and not isinstance(text, str):
        raise ApiError(400, "text must be a string.")
    try:
        if body.get("dismiss") is True:
            return mender.dismiss_team(project, memory_id, repo)
        return mender.approve_team(project, memory_id, repo, text)
    except mender.Refused as e:
        raise ApiError(e.status, str(e))


def api_team_sync(_q, body) -> dict:
    repo = _team_repo(body)
    if hints.desktop() and not (repo / team.INDEX).exists():
        raise ApiError(409, NO_FILES_IN_DESKTOP_TEAM)
    changed = team.write_index(repo)
    return {"message": f"Updated {team.INDEX}. Commit it with your other changes." if changed
            else f"{team.INDEX} is already up to date."}


def api_team_ai(_q, body) -> dict:
    if not isinstance(body.get("on"), bool):
        raise ApiError(400, "on must be true or false.")
    team.allow_ai(_team_repo(body), body["on"])
    return {"message": "Your AI tools may share memories with this team when you ask them to. Restart any that are open."
            if body["on"] else "Your AI tools can no longer share memories with this team."}


def api_memory(q, _body) -> dict:
    why = server.run("MEM.WHY", _need(q, "id"))
    if why is None:
        raise ApiError(404, "No memory with that id.")
    d = _pairs(why)
    repo = repo_for(d["project"])
    return {"fix": mender.fix_info(d["project"], d["id"]),
            "can_share": bool(repo) and d["status"] == "active" and team.exists(repo) and team.joined(repo),
            "share_warning": team.warning_on(),
            "id": d["id"], "text": d["text"], "project": d["project"], "status": d["status"],
            "source": d["source"], "session": d["session"], "created_at": int(d["created_at"]),
            "files": _files(d["files"], repo),
            "history": [{"at": int(t), "event": e, "details": det} for t, e, det in d["history"]],
            "retired": d["status"] == "stale" and not next(
                (det for _t, e, det in reversed(d["history"]) if "->" in e), "").endswith(FILE_CHANGE)}


def api_confirm(_q, body) -> dict:
    memory_id = _need(body, "id")
    got = server.run("MEM.GET", memory_id)
    if got is None:
        raise ApiError(404, "No memory with that id.")
    project = _pairs(got)["project"]
    repo = repo_for(project)
    # a recorded folder that's gone or can't be opened: server.confirm refuses (FolderGone), never another folder
    if repo is None and _files(_pairs(got)["files"]) and not server.recorded_folder(project):
        raise ApiError(409, "Can't re-link this memory's files from here: the dashboard doesn't know where the "
                            f"{project} folder is yet. Open your AI tool in that folder once, or add it with Add "
                            f"project, then try again.")
    try:
        server.confirm(memory_id, repo)
    except (server.LinkGone, server.FileBusy) as e:
        raise ApiError(409, str(e))
    return {"ok": True}


def api_retire(_q, body) -> dict:
    """Retires a memory. With "replacement" (what's true now), also saves that as a new memory, linked to the
    same files at their current versions, and marks it as replacing the old one, so AI tools learn the new
    fact in their next session instead of only losing the old one."""
    memory_id = _need(body, "id")
    reason = (body.get("reason") or "").strip()
    replacement = " ".join((body.get("replacement") or "").split())
    got = server.run("MEM.GET", memory_id)
    if got is None:
        raise ApiError(404, "No memory with that id.")
    if not replacement:
        server.run("MEM.STATUS", memory_id, "stale", "REASON", reason or "retired from the dashboard")
        return {"ok": True}
    if len(replacement) > 2000:
        raise ApiError(400, "That's too long for one memory. Keep it to a sentence or two.")
    old = _pairs(got)
    paths = [f["path"] for f in _files(old["files"])]
    repo = repo_for(old["project"])
    # a part link with "#" in its name, saved before those were refused, points at nothing: left out, and said
    dropped = [p for p in paths if repo and server.hash_in_part(p, repo, proven=True)]
    paths = [p for p in paths if p not in dropped]
    try:
        linked = server.link_files(paths, repo) if paths and repo else ""
    except server.FileBusy as e:
        raise ApiError(409, str(e))
    new_id, _outcome, _related = server.add_memory(old["project"], replacement, linked, source="dashboard")
    why = f'replaced by {new_id}: "{replacement}"' + (f". Why: {reason}" if reason else "")
    server.run("MEM.STATUS", memory_id, "superseded", "REASON", why)
    return {"ok": True, "new_id": new_id, **({"note": server.left_out(dropped)} if dropped else {})}


def api_resolve(_q, body) -> dict:
    keep_both = bool(body.get("keep_both"))
    try:
        server.run("MEM.RESOLVE", _need(body, "new_id"), _need(body, "old_id"), "KEEP" if keep_both else "SUPERSEDE")
    except redis.ResponseError as e:
        raise ApiError(409, str(e))
    return {"ok": True}


def _repo_or_error(project: str) -> Path:
    repo = repo_for(project)
    if repo is None and _folder_refusal(project):
        raise ApiError(409, _folder_refusal(project))
    if repo is None:
        raise ApiError(409, f"The dashboard doesn't know where the {project} folder is yet. "
                            f"Add it with Add project, then try again.")
    return repo


def api_import_scan(q, _body) -> dict:
    project = _need(q, "project")
    try:
        return portability.scan(project, _repo_or_error(project))
    except portability.NotesError as e:
        raise ApiError(400, str(e))


def api_import(_q, body) -> dict:
    project = _need(body, "project")
    keys = body.get("keys")
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise ApiError(400, "Missing keys.")
    try:
        return portability.apply(project, _repo_or_error(project), keys)
    except portability.NotesError as e:
        raise ApiError(400, str(e))


def api_export(q, _body) -> dict:
    project = q.get("project") or None
    return {"filename": portability.export_filename(project),
            "data": portability.export([project] if project else None)}


# ---------- Add a note, and rewording your own memories ----------
# These save into the project the dashboard names (MEM.ADD <project> ..., linked from that project's folder), never
# into the project of the folder the dashboard process happens to run in (server.project_name / repo_root).

MAX_LISTED = 200   # files /api/files returns at most
MAX_WALKED = 5000  # files a plain folder's walk lists at most, before the search filters them


def _file_entry(root: Path, rel: str) -> dict:
    """A file a note can link: "text" (not team.is_binary) and "has_parts" (a text file, or a .docx, .xlsx or .pdf
    whose sections, sheets or pages can be linked: see api_parts)."""
    full = root / rel
    if server.not_downloaded(full):  # kept online only (Windows): not sniffed, and no parts offered
        return {"path": rel, **describe_link(rel, root), "text": False, "has_parts": False, "downloaded": False}
    try:
        text = not team.is_binary(full)
    except server.NotDownloaded:  # it went online only just now
        return {"path": rel, **describe_link(rel, root), "text": False, "has_parts": False, "downloaded": False}
    return {"path": rel, **describe_link(rel, root), "text": text,  # root: "a#b.md" is one file
            "has_parts": text or dochash.has_parts(rel), "downloaded": True}


def api_files(q, _body) -> dict:
    """The project's files a note can be linked to (team.files_in: what git tracks or would track, or a plain
    folder's walk), those whose path holds `q` (any case), at most MAX_LISTED. Nothing outside the project's folder:
    a symlink that leads out of it is left out."""
    project = _need(q, "project")
    root = _repo_or_error(project)
    query = q.get("q", "").strip().lower()
    listed = team.files_in(root, limit=MAX_WALKED)
    files, more = [], len(listed) >= MAX_WALKED
    for rel in listed:
        if query and query not in rel.lower():
            continue
        if not team.linkable(rel) or _inside(root, rel) is None or _private_at(root, rel) or not (root / rel).is_file():
            continue
        if len(files) >= MAX_LISTED:
            more = True
            break
        files.append(_file_entry(root, rel))
    return {"files": files, "more": more}


def _private(rel: str) -> bool:
    """A file that can hold passwords or keys: an .env file (.env, .env.local, ...), or anything inside .git. Names
    are compared lower-cased: on macOS and Windows disks .ENV and .Git/config are the same files."""
    parts = [part.lower() for part in PurePosixPath(rel.replace("\\", "/")).parts]
    return ".git" in parts or bool(parts) and parts[-1].startswith(".env")


def _private_at(root: Path, rel: str) -> bool:
    """_private for the path as written and for the file it really is: a symlink in the folder that leads to an
    .env file or into .git is refused too. When where it really leads can't be worked out, it's refused (True):
    in doubt, a file is never taken as safe to read."""
    if _private(rel):
        return True
    full = _inside(root, rel)
    if full is None:
        return False
    try:
        return _private(full.relative_to(root.resolve()).as_posix())
    except (OSError, ValueError):
        return True  # refuse when in doubt


def _project_file(root: Path, path: str) -> str:
    """`path` as a link's path in this project, if it names a file inside the project's folder; else ApiError."""
    rel = server.relative(path, root) if not Path(path).is_absolute() else path
    if _inside(root, rel) is None or not team.linkable(rel):
        raise ApiError(400, f"{path} isn't in this project's folder.")
    if _private_at(root, rel):
        raise ApiError(400, f"{rel} can hold passwords or keys, so it can't be linked or read here.")
    if not (root / rel).is_file():
        raise ApiError(404, f"There's no file {rel} in this project's folder.")
    return rel


_NO_PARTS = {
    ".docx": "has no headings, so it's linked as a whole file. A heading is a paragraph with an outline level (Word's "
             "Heading styles have one).",
    ".xlsx": "has no sheets whose names a link can hold (no \"#\", \",\" or \"@\"), so it's linked as a whole file.",
    ".pdf": "has no pages with text (a scanned page has none), so it's linked as a whole file.",
}
_READ_AS = {".docx": "a Word document", ".xlsx": "an Excel workbook", ".pdf": "a PDF"}


def _document_parts(full: Path, name: str) -> dict:
    """{"parts", "message"} for a .docx, .xlsx or .pdf (dochash.parts)."""
    suffix = full.suffix.lower()
    try:
        found, problem = dochash.parts(full)
    except pdfpart.Busy:
        return {"parts": [], "message": f"{name} couldn't be read just now (it took too long, or the computer is "
                                        f"busy). Try again in a moment."}
    except server.FileChanging:
        return {"parts": [], "message": f"{name} is being written right now. Try again in a moment."}
    except OSError:
        problem, found = dochash.UNREADABLE, []
    if problem:
        return {"parts": [], "message": f"{name} can't be read as {_READ_AS[suffix]} (it may be damaged, protected "
                                        f"or too big), so it's linked as a whole file."}
    return {"parts": found, "message": "" if found else f"{name} {_NO_PARTS[suffix]}"}


def api_parts(q, _body) -> dict:
    """The parts of one of the project's files a note can be linked to: a text file's (team.parts_of: each with its
    "line"), a Word file's headings (each with its "level"), an Excel file's sheets, a PDF's pages that have text
    (dochash.parts). Any other file that isn't text has none: it's linked as a whole file."""
    project = _need(q, "project")
    root = _repo_or_error(project)
    rel = _project_file(root, _need(q, "path"))
    out = _file_entry(root, rel)
    full = root / rel
    if not out["downloaded"] or server.not_downloaded(full):
        return dict(out, parts=[], message=f"{out['name']} isn't downloaded on this computer (kept online only), and "
                                           f"Mnemolith doesn't download files to read them, so its parts can't be "
                                           f"listed. Open it once, or choose \"Always keep on this device\", then "
                                           f"try again.")
    if not out["text"] and dochash.has_parts(rel):
        return dict(out, **_document_parts(full, out["name"]))
    if not out["text"]:
        return dict(out, parts=[], message=f"{out['name']} is linked as a whole file.")
    if full.stat().st_size > MAX_PART_FILE:
        return dict(out, parts=[], message=f"{out['name']} is too big to list its parts. Link the whole file.")
    server.must_be_here(full)
    text = full.read_bytes().decode("utf-8", errors="replace")  # read as team._now reads a part
    return dict(out, parts=team.parts_of(text, team.is_markdown(rel)), message="")


def _note_text(body) -> str:
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ApiError(400, "Write the note first.")
    size = len(" ".join(text.split()))  # counted as remember counts it
    if size > server.MAX_FACT:
        raise ApiError(400, f"That's {size:,} characters, too long for one memory (the limit is {server.MAX_FACT:,}). "
                            f"Keep it to a sentence or two, and link the file that holds the details.")
    return text.strip()


def _note_links(root: Path, links) -> list:
    """The links a note asked for, checked: inside the project's folder, allowed (server.link_problem, whose own
    sentence is shown), and pointing at a file, or a part, that's there now."""
    if not isinstance(links, list) or not all(isinstance(x, str) for x in links):
        raise ApiError(400, "files must be a list of paths.")
    out = []
    for link in dict.fromkeys(x.strip() for x in links if x.strip()):
        file, part = team.split_link(root, link)
        _project_file(root, file)
        problem = server.link_problem([link], root)
        if problem:
            raise ApiError(400, f"Not saved: {problem}")
        if part and server.content_hashes([link], root)[link] == "missing":
            raise ApiError(400, f"Not saved: {file} has no part called \"{part}\". Pick one from its list of parts, "
                                f"or link the whole file.")
        out.append(server.relative(link, root))
    return out


def _close_ones(close) -> list:
    return [{"id": mid, "text": text, "similarity": round(sc, 2)} for mid, sc, text in close]


def api_note(_q, body) -> dict:
    """Saves a note a person wrote into the project they chose, linked to files or parts of files in its folder.
    Like remember: a note the engine finds already known is not stored again (outcome "duplicate"), and a very
    close one is saved and named (outcome "possible_conflict", with `related`), as are other close memories."""
    project = _need(body, "project")
    text = _note_text(body)
    root = _repo_or_error(project)
    links = _note_links(root, body.get("files") or [])
    vector = server.embed(text)
    try:
        linked = server.link_files(links, root) if links else ""
    except server.FileBusy as e:
        raise ApiError(409, str(e))
    mem_id, outcome, related = server.add_memory(project, text, linked, source="dashboard", vector=vector)
    if outcome == "duplicate":
        return {"ok": True, "id": mem_id, "outcome": outcome, "related": None, "close": [],
                "message": f"You already have this as {mem_id}, so nothing new was saved."}
    related_sim, close, _others = server.nearby(project, vector, mem_id, related)
    out = {"ok": True, "id": mem_id, "outcome": outcome, "related": None, "close": _close_ones(close),
           "message": f"Saved as {mem_id}."}
    if outcome == "possible_conflict" and related:
        old = _pairs(server.run("MEM.GET", related) or [])
        out["related"] = {"id": related, "text": old.get("text", ""),
                          "similarity": round(related_sim, 2) if related_sim is not None else None}
        out["message"] += f" It may say the same as {related}; keep one of them under Needs a decision."
    elif close:
        out["message"] += f" Possible duplicate of {close[0][0]}."
    return out


REWORDED = "reworded in the dashboard (was {old})"


def api_memory_edit(_q, body) -> dict:
    """Rewords one of your own memories: saves the new wording as a new memory that replaces the old one, in one
    engine command (MEM.ADD <project> <text> ... REPLACES <old id>), in the old memory's project. Its links are
    copied as they were saved, hashes and all, so a file change isn't hidden by rewording: a memory waiting for a
    decision (stale since a linked file changed) is still waiting after it. Only active or stale memories; a
    retired or replaced one, or a team memory, is refused."""
    memory_id = _need(body, "id")
    if memory_id.startswith(team.PREFIX):
        raise ApiError(409, "That's a team memory. Change its wording on the Team memory page, so your team gets it "
                            "too.")
    text = _note_text(body)
    got = server.run("MEM.GET", memory_id)
    if got is None:
        raise ApiError(404, "No memory with that id.")
    old = _pairs(got)
    reason = last_reason(memory_id) if old["status"] == "stale" else ""
    if old["status"] == "superseded":
        raise ApiError(409, f"{memory_id} was already replaced by a newer memory, so it can't be changed. Change the "
                            f"newer one instead.")
    if old["status"] == "stale" and not reason.endswith(FILE_CHANGE):
        raise ApiError(409, f"{memory_id} was retired, so it can't be changed.")
    if " ".join(text.split()) == " ".join(old["text"].split()):
        raise ApiError(400, "That's the same wording as before. Nothing changed.")
    vector = server.embed(text)  # the slow part, done before the last look at the memory
    # Retired or replaced meanwhile (by another tool)? The engine refuses a replaced one itself, but would take a
    # retired one and bring it back as active, so its status and reason are read again right before the save.
    # (Only an engine command that checks the reason too could close the last moment between the two.)
    now = _pairs(server.run("MEM.GET", memory_id) or [])
    if now.get("status") != old["status"] or (old["status"] == "stale" and last_reason(memory_id) != reason):
        raise ApiError(409, f"Not saved: {memory_id} changed while you were editing it, so nothing was changed. "
                            f"Reload it and try again.")
    try:
        new_id, outcome, related = server.add_memory(old["project"], text, old.get("files", ""), source="dashboard",
                                                     vector=vector, replaces=memory_id)
    except redis.ResponseError as e:
        if "unknown MEM.ADD option" in str(e):
            raise ApiError(409, hints.old_engine_dashboard())
        if str(e).startswith("REPLACES:"):
            raise ApiError(409, f"Not saved: {memory_id} changed while saving, so nothing was changed. Reload it and "
                                f"try again.")
        raise
    out = {"ok": True, "id": new_id, "old_id": memory_id, "status": old["status"], "related": None,
           "message": f"Saved the new wording as {new_id}; it replaces {memory_id}."}
    # The new memory exists and the old one is replaced. What follows only records that, so a failure here is told
    # as a note with the new id, never as an error (a retry would be refused: the old memory is already replaced).
    recorded = False
    try:
        # The engine records the replace on the old memory ("replaced by <new>: ..."); this records it on the new
        # one, in one call. A memory made from a stale one is set stale with a reason that names the rewording and
        # ends with the old file-change reason ("... since this was saved"), so it still waits for that decision.
        why = REWORDED.format(old=memory_id) + (f"; {reason}" if old["status"] == "stale" else "")
        server.run("MEM.STATUS", new_id, old["status"], "REASON", why)
        recorded = True
        _close_conflicts_of(old["project"], memory_id, new_id)
        if outcome == "possible_conflict" and related:
            out["related"] = {"id": related, "text": _pairs(server.run("MEM.GET", related) or []).get("text", "")}
    except (redis.RedisError, server.EngineDown) as e:
        left = ""
        if old["status"] == "stale" and not recorded:
            left = (f" For now {new_id} shows as active; it's flagged again when its files are next checked, "
                    f"because it still has the old file versions.")
        out["note"] = (f"The new wording is saved as {new_id}, but the dashboard couldn't finish recording the "
                       f"change: {e}.{left}")
    return out


def _close_conflicts_of(project: str, memory_id: str, new_id: str) -> None:
    """After `memory_id` is reworded as `new_id`: closes an open "possible duplicate or contradiction" pair between
    the old memory and a neighbour only when the engine has paired that same neighbour with the new wording, so the
    decision moved to the new pair and none is lost. The engine compares the new wording with its nearest memory
    only, so every other pair of the old memory stays open (it shows the replaced memory). Closed with KEEP, the
    engine's only way to close a pair without retiring either memory."""
    rows = server.run("MEM.CONFLICTS", project)
    re_paired = {older if newer == new_id else newer for newer, _nt, older, _ot, _sim in rows
                 if new_id in (newer, older)}
    for newer, _nt, older, _ot, _sim in rows:
        if memory_id in (newer, older) and (older if newer == memory_id else newer) in re_paired:
            server.run("MEM.RESOLVE", newer, older, "KEEP")


def api_tools(_q, _body) -> dict:
    installed = connect.detected()
    tools = [{"id": t, "label": connect.LABELS[t], "installed": t in installed,
              "connected": t != "claude-code" and connect.CHECKS[t]()} for t in connect.TOOLS]
    for tool in tools:
        if tool["id"] == "claude-desktop":
            _desktop_via(tool)
        elif tool["id"] == "claude-code":
            _claude_code_state(tool)
    return {"tools": tools, "uninstall": _uninstall_command()}


def _claude_code_state(tool: dict) -> None:
    """Claude Code's answer, read from its config files (never `claude mcp get`, which starts the server): "state"
    is connected / not connected / unknown (its settings couldn't be read, so the page offers neither Connect nor
    Disconnect), "where" is where the entry was found, "detail" says what couldn't be read, "older" is a note when Claude Code
    has Mnemolith only under an older name (Connect replaces it)."""
    entry = connect.claude_code_entry()
    tool.update(state=entry.state, where=entry.where, detail=entry.detail, connected=entry.state == "connected",
                older=connect.older_entry_note(entry),
                note=connect.unknown_note(entry) if entry.state == "unknown" else "")
    tool["installed"] = tool["installed"] or connect.claude_code_seen(entry)  # not only `claude` on this PATH


def _desktop_via(tool: dict) -> None:
    """How Claude Desktop reaches Mnemolith, for the page: via "extension" (the Mnemolith extension is installed;
    enabled True/False/None as Desktop's settings say), "unknown" (Desktop's extension list couldn't be read, so
    the page offers no Connect either), or "config" (our entry in claude_desktop_config.json, or nothing yet).
    old_entry: our entry is there too, so Claude sees two memory stores; the page offers to remove it."""
    ext = connect.claude_desktop_extension()
    tool["old_entry"] = tool["connected"]
    if not ext:
        tool["via"] = "config"
        return
    tool["via"] = "extension" if ext["installed"] else "unknown"
    tool["enabled"] = ext["enabled"]
    tool["folder"] = ext["folder"]
    tool["folder_name"] = Path(ext["folder"]).name if ext["folder"] else ""
    tool["installed"] = True


def _tool(body) -> str:
    tool = _need(body, "tool")
    if tool not in connect.TOOLS:
        raise ApiError(400, "Unknown tool.")
    return tool


def api_tool_connect(_q, body) -> dict:
    tool = _tool(body)
    if tool == "claude-desktop":
        # Claude Desktop isn't opened in a folder, so the page asks for one: without it, the entry would be the
        # home folder's "claude-desktop" project, a second, empty memory store next to the person's folder.
        refusal = connect.desktop_extension_refusal()
        if refusal:
            raise ApiError(409, refusal)
        folder = body.get("folder")
        if not isinstance(folder, str) or not folder.strip():
            raise ApiError(400, "Choose the folder Claude Desktop's memories belong to first.")
        done, message = connect.connect_claude_desktop(folder.strip())
    else:
        done, message = connect.CONNECTORS[tool]()
    if not done:
        raise ApiError(409, message)
    return {"message": message}


def api_tool_disconnect(_q, body) -> dict:
    done, message = connect.DISCONNECTORS[_tool(body)]()
    if not done:
        raise ApiError(409, message)
    return {"message": message}


def _uninstall_command() -> str:
    from .cli import _uninstall_command as cmd
    return cmd()


def _need(d: dict, key: str) -> str:
    value = d.get(key)
    if not value or not isinstance(value, str):
        raise ApiError(400, f"Missing {key}.")
    return value


ROUTES = {
    ("GET", "/api/projects"): api_projects,
    ("GET", "/api/memories"): api_memories,
    ("GET", "/api/attention"): api_attention,
    ("GET", "/api/memory"): api_memory,
    ("POST", "/api/confirm"): api_confirm,
    ("POST", "/api/retire"): api_retire,
    ("POST", "/api/resolve"): api_resolve,
    ("GET", "/api/discover"): api_discover,
    ("POST", "/api/projects/add"): api_add,
    ("POST", "/api/projects/remove"): api_remove,
    ("POST", "/api/pick-folder"): api_pick,
    ("GET", "/api/import/scan"): api_import_scan,
    ("POST", "/api/import"): api_import,
    ("GET", "/api/export"): api_export,
    ("GET", "/api/files"): api_files,
    ("GET", "/api/parts"): api_parts,
    ("POST", "/api/note"): api_note,
    ("POST", "/api/memory/edit"): api_memory_edit,
    ("GET", "/api/tools"): api_tools,
    ("POST", "/api/tools/connect"): api_tool_connect,
    ("POST", "/api/tools/disconnect"): api_tool_disconnect,
    ("POST", "/api/mender/approve"): api_mender_approve,
    ("POST", "/api/mender/dismiss"): api_mender_dismiss,
    ("POST", "/api/mender/undismiss"): api_mender_undismiss,
    ("POST", "/api/mender/revert"): api_mender_revert,
    ("POST", "/api/undo"): api_undo,
    ("POST", "/api/projects/unremove"): api_unremove,
    ("GET", "/api/team"): api_team,
    ("POST", "/api/team/join"): api_team_join,
    ("POST", "/api/team/leave"): api_team_leave,
    ("POST", "/api/team/share"): api_team_share,
    ("POST", "/api/team/confirm"): api_team_confirm,
    ("POST", "/api/team/retire"): api_team_retire,
    ("POST", "/api/team/edit"): api_team_edit,
    ("POST", "/api/team/keep"): api_team_keep,
    ("POST", "/api/team/fix"): api_team_fix,
    ("POST", "/api/team/sync"): api_team_sync,
    ("POST", "/api/team/ai"): api_team_ai,
    ("GET", "/api/settings"): api_settings,
    ("POST", "/api/settings"): api_settings_save,
}


# ---------- HTTP ----------

# Idempotency: the page sends an Idempotency-Key with every change it asks for, and the same key again if it retries
# after a dropped connection. A repeated key gets the first answer back instead of doing the change twice (which
# for Approve or Retire would save a second memory).
_IDEMPOTENT: dict = {}           # key -> (when, status, response)
_IDEMPOTENT_LOCK = threading.Lock()
_IDEMPOTENT_TTL = 600.0


def _idempotent_get(key: str):
    now = time.monotonic()
    with _IDEMPOTENT_LOCK:
        for k in [k for k, (t, _s, _r) in _IDEMPOTENT.items() if now - t > _IDEMPOTENT_TTL]:
            del _IDEMPOTENT[k]
        hit = _IDEMPOTENT.get(key)
        return hit[1:] if hit else None


def _idempotent_put(key: str, status: int, response: dict) -> None:
    with _IDEMPOTENT_LOCK:
        _IDEMPOTENT[key] = (time.monotonic(), status, response)

MODE_TAG = b'<meta name="mnemolith-mode" content="">'


def page_mode(embedded: bool) -> str:
    """What the page needs to word itself right, for its mnemolith-mode tag: "plain" when the person may have no
    terminal (hints.plain), "embedded" when this dashboard runs inside an AI tool's Mnemolith server (open_dashboard)
    and stops with it."""
    return " ".join(word for word, on in (("plain", hints.plain()), ("embedded", embedded)) if on)


def page(embedded: bool = False) -> bytes:
    """index.html with its mode filled in. The page can't ask the API before it has a token, and its no-token
    screen needs the mode too, so the mode comes with the page."""
    return PAGE.read_bytes().replace(MODE_TAG, MODE_TAG.replace(b'content=""',
                                                                 f'content="{page_mode(embedded)}"'.encode()), 1)


def make_handler(token: str, port: int, embedded: bool = False):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "mnemolith"

        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "connect-src 'self'; img-src data:; font-src 'self'; base-uri 'none'; form-action 'none'; "
                             "frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: dict) -> None:
            self._send(status, json.dumps(data).encode(), "application/json; charset=utf-8")

        def _handle(self, method: str) -> None:
            # A website can point a domain it controls at 127.0.0.1 ("DNS rebinding"); the Host header gives it away
            if self.headers.get("Host") not in allowed_hosts:
                return self._json(403, {"error": "Forbidden host."})
            url = urlparse(self.path)
            if method == "GET" and url.path in ("/", "/index.html"):
                return self._send(200, page(embedded), "text/html; charset=utf-8")
            if method == "GET" and url.path.startswith("/fonts/") and url.path[7:] in FONTS:
                return self._send(200, FONTS[url.path[7:]].read_bytes(), "font/woff2")
            route = ROUTES.get((method, url.path))
            if route is None:
                return self._json(404, {"error": "Not found."})
            if not secrets.compare_digest(self.headers.get("X-Mnemolith-Token", ""), token):
                return self._json(401, {"error": hints.dashboard_token()})
            body = {}
            if method == "POST":
                # requiring JSON means a cross-site form can't post here without the browser asking first
                if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                    return self._json(415, {"error": "Send JSON."})
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(min(length, 1_000_000)) or b"{}")
                except ValueError:
                    return self._json(400, {"error": "Invalid JSON."})
                if not isinstance(body, dict):
                    return self._json(400, {"error": "Invalid JSON."})
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            key = (self.headers.get("Idempotency-Key") or "")[:100] if method == "POST" else ""
            if key:
                seen = _idempotent_get(f"{url.path} {key}")
                if seen:
                    return self._json(*seen)
            try:
                result = route(query, body)
                if key:
                    _idempotent_put(f"{url.path} {key}", 200, result)
                self._json(200, result)
            except ApiError as e:
                if key:
                    _idempotent_put(f"{url.path} {key}", e.status, {"error": str(e)})
                self._json(e.status, {"error": str(e)})
            except server.EngineDown as e:
                self._json(503, {"error": str(e)})
            except (redis.ConnectionError, redis.TimeoutError):
                self._json(503, {"error": hints.engine_stopped()})
            except Exception as e:  # never crash the server over one request
                self._json(500, {"error": f"Something went wrong: {e}"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


class DashboardError(Exception):
    """The dashboard couldn't start; the message says why."""


class DashboardServer(ThreadingHTTPServer):
    """The dashboard's HTTP server. Binding a port that's already in use must fail, so start() moves on to the next
    one. On Mac and Linux it does. On Windows, SO_REUSEADDR (which HTTPServer asks for) lets a second program bind a
    port that's in use, so there it's off and the port is taken exclusively (SO_EXCLUSIVEADDRUSE)."""

    def server_bind(self):
        if os.name == "nt":
            self.allow_reuse_address = False
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()


def start(port: Optional[int] = None, open_browser: bool = True,
          embedded: bool = False) -> Tuple[str, ThreadingHTTPServer]:
    """Gets the dashboard ready: starts the engine if it isn't running, and opens the first free port from `port`
    (DEFAULT_PORT if not given) to 9 above it, with a fresh token. Returns (address, server); the caller runs
    server.serve_forever(). Writes nothing to stdout, so the MCP server can call it: there stdout carries the
    protocol. embedded: it runs inside an AI tool's Mnemolith server (in_background), which the page says when it
    stops. Raises engine.EngineError or DashboardError."""
    engine.ensure_running()
    token = secrets.token_urlsafe(24)
    first = port or DEFAULT_PORT
    httpd = None
    for candidate in range(first, first + 10):  # if the port is taken, try the next few
        try:
            httpd = DashboardServer(("127.0.0.1", candidate), make_handler(token, candidate, embedded))
            port = candidate
            break
        except OSError:
            continue
    if httpd is None:
        raise DashboardError(f"Couldn't find a free port between {first} and {first + 9}.")
    httpd.daemon_threads = True
    url = f"http://127.0.0.1:{port}/#token={token}"  # after #, so it's never sent in a request or logged
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    if not config.FAKE_EMBEDDER:
        threading.Thread(target=lambda: _quietly(server.embedder), daemon=True).start()  # makes first search fast
    return url, httpd


def serve(port: Optional[int] = None, open_browser: bool = True) -> int:
    """`mnemolith ui`: the dashboard in the foreground until Ctrl+C."""
    try:
        if engine.probe() != "ours":
            print("Starting the engine...", flush=True)
        url, httpd = start(port, open_browser)
    except engine.EngineError as e:
        print(e)
        return 1
    except DashboardError as e:
        print(f"{e} Pass one with --port.")
        return 1
    print(f"Mnemolith dashboard: {url}\nPress Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        httpd.server_close()
    return 0


# The dashboard the open_dashboard tool runs inside the MCP server's own process: one per process, in a daemon
# thread, so it stops when the AI tool ends the server.
_background = None  # (address, server, thread)
_background_lock = threading.Lock()


def in_background() -> str:
    """The address of this process's background dashboard, started on the first call and reused after (started
    again if its thread has ended). Writes nothing to stdout. Raises what start() raises."""
    global _background
    with _background_lock:
        if _background is not None and _background[2].is_alive():
            return _background[0]
        url, httpd = start(open_browser=False, embedded=True)
        thread = threading.Thread(target=_serve_quietly, args=(httpd,), name="mnemolith-dashboard", daemon=True)
        thread.start()
        _background = (url, httpd, thread)
        return url


def _serve_quietly(httpd: ThreadingHTTPServer) -> None:
    try:
        httpd.serve_forever()
    except Exception:
        pass  # the next open_dashboard call starts a new one
    finally:
        httpd.server_close()


_OPEN = "import sys, webbrowser; sys.exit(0 if webbrowser.open(sys.argv[1]) else 1)"


def open_in_browser(url: str, wait: float = 10) -> bool:
    """Opens url in the default browser with webbrowser.open (on Windows the default-browser association, on a Mac
    the default browser, elsewhere $BROWSER or xdg-open and the like). Runs it in a child Python whose output goes
    nowhere: in the MCP server stdout carries the protocol, and a browser command webbrowser starts would otherwise
    write into it. True if it opened, or is still opening after `wait` seconds (some browser commands only return
    when the browser closes); False if it couldn't."""
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)  # no console window flashing up on Windows
    hide = {"creationflags": no_window} if os.name == "nt" else {}
    try:
        child = subprocess.Popen([sys.executable, "-I", "-c", _OPEN, url], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **hide)
    except OSError:
        return False
    try:
        return child.wait(timeout=wait) == 0
    except subprocess.TimeoutExpired:
        return True


def _quietly(fn) -> None:
    try:
        fn()
    except Exception:
        pass
