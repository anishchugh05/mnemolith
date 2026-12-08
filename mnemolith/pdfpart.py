"""PDF pages as parts of a file a memory can link to: "paper.pdf#page-3" (pages count from 1).

A page counts by its text as pypdf extracts it, with every run of white space read as one space. pypdf's text can
differ between its versions, so pyproject.toml pins pypdf to one minor version and that version ("7.3") is mixed
into every page hash: moving the pin changes every page hash, so each page link is flagged once.

A PDF can be made to loop or to blow up memory in a parser, so pypdf never runs in Mnemolith's own process: a
short-lived child Python (`python -I`, so nothing in the current folder is imported) gets the file's bytes on stdin
and answers in JSON, for every page asked for at once (one child per file and request, see page_states). Sending
the bytes and waiting for the answer both run under one deadline, SECONDS, and `stop`; the child is killed when
either runs out, and always on the way out. It's asked to stay under MAX_MEMORY where the system allows it (Linux;
macOS doesn't).

Two kinds of failure:
- Sure ones give a state that's kept with the file's version (server.stat_cached): a file over MAX_BYTES, with more
  than MAX_PAGES pages, that needs a password to open, or that pypdf can't parse is UNREADABLE (an encrypted one
  that opens with the empty password is read); a page pypdf fails on is PAGE_ERROR.
  Such a link reads "missing", and a new one is refused.
- "Couldn't tell": the child didn't start, crashed, ran out of memory or of time. That raises Busy (a
  server.FileChanging), never cached: a staleness check keeps the saved hash, as for a file being written, and a
  new link is refused with "try again".

What a page's hash doesn't cover: pictures (a scanned page has no text, so it can't be linked), annotations, form
fields, and how the text looks. Page numbers are positions: a page added or removed before page 3 makes "page-3"
another page, which flags its memories as changed (or, past the end, missing).
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import dochash, server

MAX_BYTES = dochash.MAX_UNZIPPED  # 200 MB, the most of one document a hash may read
MAX_PAGES = 5000
SECONDS = 10.0       # one request (the pages asked for, or every page to list them), child start-up included
MAX_MEMORY = 1 << 30  # 1 GB of address space for the child, where setrlimit works
POLL = 0.05
PAGE = re.compile(r"^page-([1-9][0-9]{0,8})$", re.I)
ALL = "all"


class Busy(server.FileChanging):
    """The PDF couldn't be read just now (the child didn't start, crashed, ran out of memory or time): nothing is
    known about it, so nothing is cached, a check keeps the saved hash and a new link is refused."""


# Run as `python -I -c WORKER <pages> <seconds> <max pages> <max memory>`, the PDF on stdin; <pages> is "all" or
# "1,3". Prints one JSON object: {"version": "7.3", "pages": N, "texts": {"3": sha1 of the page's text, "" when it
# has none, or null when extracting it failed}, "partial": true if time ran out first}; or {"error": ...} when the
# file can't be read, with "transient": true when that may not happen next time (out of memory).
WORKER = r"""
import hashlib, io, json, logging, sys, time, warnings
def main():
    wanted, seconds, max_pages, memory = sys.argv[1], float(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    except Exception:
        pass
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    try:
        import pypdf
        out = {"version": ".".join(pypdf.__version__.split(".")[:2])}
        data = sys.stdin.buffer.read()
        reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("encrypted")
        count = len(reader.pages)
        out["pages"] = count
        if count > max_pages:
            raise ValueError("too many pages")
        pages = range(1, count + 1) if wanted == "all" else [int(n) for n in wanted.split(",")]
        deadline = time.monotonic() + seconds
        texts = out["texts"] = {}
        for n in pages:
            if n > count:
                continue
            if time.monotonic() > deadline:
                out["partial"] = True
                break
            try:
                text = " ".join((reader.pages[n - 1].extract_text() or "").split())
            except MemoryError:
                raise
            except Exception:
                texts[str(n)] = None
                continue
            texts[str(n)] = hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest() if text else ""
    except MemoryError:
        out = {"error": "MemoryError", "transient": True}
    except BaseException as e:
        out = {"error": type(e).__name__}
    sys.stdout.write(json.dumps(out))
main()
"""


def page_number(name: str):
    """"page-3" -> 3; None for any other name (case ignored)."""
    m = PAGE.match(name.strip())
    return int(m.group(1)) if m else None


def page_state(path: Path, name: str, stop=None) -> str:
    """dochash.part_state for a page of a PDF: MARK + 12 hex, or NO_PART (not a page name), PAST_END, NO_TEXT,
    PAGE_ERROR or UNREADABLE. Raises Busy when that can't be told just now."""
    return page_states(path, [name], stop)[name]


def page_states(path: Path, names, stop=None) -> dict:
    """page_state for several pages of one PDF, read by one child. Each page's answer is kept on its own too, so a
    later page_state of one of them doesn't read the file again while it's unchanged."""
    numbers = sorted({n for n in map(page_number, names) if n is not None})
    got = _read(path, stop, ",".join(map(str, numbers))) if numbers else {}
    if len(numbers) > 1:
        for n in numbers:
            server.stat_cached(f"pdf\0{n}", path, lambda: got, min_size=0)
    return {name: _state(got, page_number(name)) for name in names}


def page_states_of(f, size: int, names) -> dict:
    """page_states of an open binary file of `size` bytes (a version from git history)."""
    numbers = sorted({n for n in map(page_number, names) if n is not None})
    got = _settle_answer(_ask(f, size, None, ",".join(map(str, numbers))), numbers) if numbers else {}
    return {name: _state(got, page_number(name)) for name in names}


def page_count(path: Path, name: str, stop=None):
    """How many pages the PDF has, from the same (kept) read as page_state; None if it can't be read."""
    n = page_number(name)
    got = _read(path, stop, str(n)) if n is not None else {"error": "not a page"}
    return got.get("pages") if "error" not in got else None


def pages(path: Path) -> tuple:
    """dochash.parts for a PDF: its pages that have text, [{"name": "page-3", "kind": "page", "page": 3}], and ""
    or UNREADABLE (the file can't be read, or no page could be). A file too slow to read whole within SECONDS
    lists the pages read by then. Raises Busy when it can't be told just now."""
    got = _read(path, None, ALL)
    if "error" in got:
        return [], dochash.UNREADABLE
    texts = got.get("texts", {})
    if texts and all(v is None for v in texts.values()):
        return [], dochash.UNREADABLE
    found = [{"name": f"page-{n}", "kind": "page", "page": n}
             for n in sorted(map(int, texts)) if texts[str(n)]]
    return found[:dochash.MAX_PARTS], ""


def _state(got: dict, n) -> str:
    if n is None:
        return dochash.NO_PART
    if "error" in got:
        return dochash.UNREADABLE
    if n > got.get("pages", 0):
        return dochash.PAST_END
    text = got.get("texts", {}).get(str(n))
    if text is None:
        return dochash.PAGE_ERROR
    if not text:
        return dochash.NO_TEXT
    recipe = f"mnemolith {dochash.MARK} .pdf page pypdf {got.get('version', '')}\n{text}"
    return dochash.MARK + hashlib.sha1(recipe.encode()).hexdigest()[:12]


def _settle_answer(got: dict, numbers) -> dict:
    """The child's answer, or Busy if it says nothing sure: a transient error, or time ran out before a page
    asked for was read."""
    if got.get("transient"):
        raise Busy(f"the PDF couldn't be read just now ({got.get('error')})")
    if "error" not in got and numbers:
        count = got.get("pages", 0)
        if any(n <= count and str(n) not in got.get("texts", {}) for n in numbers):
            raise Busy("the PDF's pages couldn't all be read in time")
    return got


def _read(path: Path, stop, wanted: str) -> dict:
    """The child's answer for this file as it is now, kept while the file is unchanged (server.stat_cached); a
    Busy answer is never kept. A file that changes while it's read is read again, at most server.HASH_ATTEMPTS
    reads, then server.FileChanging; a server.ReadLimit `stop` is charged the file's size first, as
    dochash.digest does."""
    numbers = [] if wanted == ALL else [int(n) for n in wanted.split(",")]

    def settled():
        for _ in range(server.HASH_ATTEMPTS):
            with open(path, "rb") as f:
                before = os.fstat(f.fileno())
                if isinstance(stop, server.ReadLimit) and not stop.spend(before.st_size):
                    raise server.FileChanging(f"{path} changed size, and the search has no room to read it")
                got = _ask(f, before.st_size, stop, wanted)
                after = os.fstat(f.fileno())
            if (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns):
                return _settle_answer(got, numbers)
        raise server.FileChanging(f"{path} kept changing while it was read")
    return server.stat_cached(f"pdf\0{wanted}", path, settled, min_size=0)


def _ask(f, size: int, stop, wanted: str) -> dict:
    """Sends the first `size` bytes of `f` to a child Python running WORKER and returns its answer. A file over
    MAX_BYTES gives {"error": ...} without a child. Busy when the child can't start, fails, gives no answer or runs
    out of SECONDS. The bytes are written from a thread and the answer read from another, so a child that stops
    reading or writing can't block this one: the deadline and `stop` (server.OutOfTime) are asked every POLL
    seconds throughout, and the child is killed on the way out."""
    if size > MAX_BYTES:
        return {"error": "too big"}
    deadline = time.monotonic() + SECONDS
    try:
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", WORKER, wanted, str(max(SECONDS - 1.0, 0.5)), str(MAX_PAGES),
             str(MAX_MEMORY)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise Busy(f"couldn't start a Python to read the PDF ({e})")
    answer = []

    def feed():
        try:
            left = size
            while left > 0:
                chunk = f.read(min(server.HASH_CHUNK, left))
                if not chunk:
                    break
                left -= len(chunk)
                child.stdin.write(chunk)
            child.stdin.close()
        except (OSError, ValueError):  # the child stopped reading (it failed, or was killed)
            pass

    def drain():
        try:
            answer.append(child.stdout.read())
        except (OSError, ValueError):
            pass
    threads = [threading.Thread(target=feed, daemon=True), threading.Thread(target=drain, daemon=True)]
    try:
        for t in threads:
            t.start()
        while child.poll() is None:
            if stop is not None and stop():
                raise server.OutOfTime()
            if time.monotonic() > deadline:
                raise Busy("reading the PDF took too long")
            time.sleep(POLL)
        threads[1].join(max(deadline - time.monotonic(), POLL))
        if child.returncode != 0 or not answer:
            raise Busy(f"the Python reading the PDF stopped (exit {child.returncode})")
        try:
            got = json.loads(answer[0].decode("utf-8"))
        except (ValueError, UnicodeError):
            raise Busy("the Python reading the PDF gave no answer")
        if not isinstance(got, dict):
            raise Busy("the Python reading the PDF gave no answer")
        return got
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        for t in threads:
            t.join(1.0)
        for pipe in (child.stdin, child.stdout):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
