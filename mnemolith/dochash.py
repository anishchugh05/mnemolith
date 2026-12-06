"""Whole .docx and .xlsx files hashed by what they say, not by their bytes.

Word and Excel rewrite a file on every save (dates, app version, zip timestamps, styles, member order), so a
byte hash flags a memory when someone only opened and saved its document. The content hash reads what a person
sees instead:
- .docx: the text of the body, then of the headers, footers, footnotes, endnotes and comments, with tables and
  accepted insertions, without deleted text or the duplicate text-box fallback. A field counts by its instruction
  ("DATE \\@ yyyy-MM-dd"), not its shown result, since Word refreshes results on save. Plus the targets of
  hyperlinks and the bytes of the pictures (word/media), each as a sorted list, so renumbering doesn't count.
- .xlsx: each sheet in workbook order: its name, then each cell's reference and value (shared strings resolved,
  numbers compared as numbers). A cell with a formula counts by its formula, not its cached result: the result
  follows from the formula and the cells, and Excel rewrites results of NOW() and what depends on it on save.
Left out: document properties, settings, styles, themes, calcChain, thumbnails, zip metadata and member order.

It's stored with a recipe marker, MARK ("c1-"), so a saved hash says how it was made: a hash without it is a byte
hash and is compared by bytes, as before. A recipe change gets a new marker.

A file that can't be read this way gets "" and is byte-hashed instead, the same file always the same way: not a
zip (an encrypted Office file is an OLE file), a damaged zip, not Word or Excel inside, a DTD in its XML, more
than MAX_MEMBERS members, more than MAX_UNZIPPED bytes unzipped or MAX_XML of them XML. Only standard library: zipfile, an
incremental ElementTree parser whose finished elements are cleared, hashlib.
"""
import hashlib
import os
import posixpath
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

from . import server

MARK = "c1-"  # recipe 1; a saved hash with another (or no) marker isn't comparable with this one
MARKED = re.compile(r"^c\d+-")
SUFFIXES = (".docx", ".xlsx")

# A Word or Excel file's text and pictures are a small fraction of this. A file that unzips to more is a zip bomb
# or a giant data dump: it's byte-hashed. Tied to team.MAX_MOVE_HASH (200 MB), what one staleness check may read of
# big documents when looking for a moved file, so one document never needs more than a whole check's budget.
MAX_UNZIPPED = 200_000_000
# Of that, XML parsed: parsing runs at about 16 MB/s (32.8 MB of sheet XML, 1M cells, took 1.95 s on a 2026 Mac),
# so 20 MB keeps the first hash of a version under ~1.5 s; after that it's cached (server.stat_cached). That's
# ~600,000 cells, or a Word body of thousands of pages; pictures are only hashed, which is fast, and don't count.
MAX_XML = 20_000_000
MAX_MEMBERS = 5000  # a .docx or .xlsx has tens of members; pictures or sheets add one each
MAX_DIRECTORY = MAX_MEMBERS * 512  # bytes of zip directory read, so a lying member count can't bypass the cap
# Elements open at once. Word's deepest real nesting (a table in a text box in a table cell, with runs, fields and
# drawing markup) is a few dozen levels, a sheet's is 5; 200 leaves room for that several times over, while an
# unclosed run of 3,000,000 <w:p> (15 MB of XML) cost 1.1 GB before this cap (03-reviewer finding 1).
MAX_DEPTH = 200
# Word and Excel write only these. Others (lzma, bz2) are byte-hashed, so their decompressors' own errors and
# memory needs never come into it.
METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
CHUNK = 1 << 16

W = ("http://schemas.openxmlformats.org/wordprocessingml/2006/main", "http://purl.oclc.org/ooxml/wordprocessingml/main")
MATH = ("http://schemas.openxmlformats.org/officeDocument/2006/math", "http://purl.oclc.org/ooxml/officeDocument/math")
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
WORD_PARTS = re.compile(r"^word/(header|footer)\d*\.xml$|^word/(footnotes|endnotes|comments)\.xml$")


class Unreadable(Exception):
    """Not read as a document: over a cap, a DTD, or not Word or Excel inside. The byte hash is used."""


class _BadSeek(OSError):
    pass


# What makes a file fall back to its byte hash. Not OSError (a real read error: the file counts as missing, as
# for any hash), server.OutOfTime or server.FileChanging (the caller handles those). MemoryError too: the caps
# should keep it from happening, and if it does, the file is byte-hashed instead of failing the check.
_FALLBACK = (Unreadable, _BadSeek, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError,
             ValueError, KeyError, IndexError, struct.error, ET.ParseError, UnicodeError, MemoryError)


def is_document(path) -> bool:
    return Path(path).suffix.lower() in SUFFIXES


def marked(saved: str) -> bool:
    """Whether a saved hash is a content hash (has a recipe marker), not a byte hash."""
    return bool(MARKED.match(saved or ""))


def wanted(path, like=None) -> bool:
    """Whether `path` is hashed by content: a .docx or .xlsx, unless `like`, the hash it will be compared with, is
    a byte hash (saved before this, or for a file that couldn't be read): that one is compared by bytes."""
    return is_document(path) and (not like or like == "missing" or marked(like))


def digest(path: Path, stop=None) -> str:
    """The content hash of a .docx or .xlsx (40 hex), or "" if it can't be read as one (the caller byte-hashes it).
    Kept like the other hashes (server.stat_cached). `stop` is asked between chunks (server.OutOfTime). A
    server.ReadLimit `stop` (a moved-file search) is charged the file's size before it's opened, as blob_hash does,
    and then every unzipped byte; when it says no, server.FileChanging. A file that changes while it's read is read
    again, at most server.HASH_ATTEMPTS reads in all, then server.FileChanging."""
    # cached whatever its size: a small zip can hold megabytes of XML, and parsing is the slow part
    return server.stat_cached("doc", path, lambda: _settled(path, stop), min_size=0)


def _settled(path: Path, stop=None) -> str:
    for _ in range(server.HASH_ATTEMPTS):
        got = _once(path, stop)
        if got is not None:
            return got
    raise server.FileChanging(f"{path} kept changing while it was hashed")


def _once(path: Path, stop=None):
    """One read: the hash, "" (byte-hash it), or None if the file changed while it was read."""
    with open(path, "rb") as f:
        before = os.fstat(f.fileno())
        if isinstance(stop, server.ReadLimit) and not stop.spend(before.st_size):
            raise server.FileChanging(f"{path} changed size, and the search has no room to read it at its new size")
        try:
            got = of_file(_Upto(f, before.st_size), path.suffix.lower(), stop)
        except (server.OutOfTime, server.FileChanging):
            raise
        except _FALLBACK:
            got = ""
        after = os.fstat(f.fileno())
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        return None  # caught mid-write: what was read may be half of each version
    return got


def of_bytes(data: bytes, suffix: str) -> str:
    """digest() of a file's bytes held in memory (a version from git history); "" if it can't be read as one."""
    import io
    try:
        return of_file(io.BytesIO(data), suffix.lower())
    except _FALLBACK:
        return ""


class _Upto:
    """The first `size` bytes of an open file, the way zipfile reads it: a file that grows while it's read can't
    make it read past the size fstat gave."""

    def __init__(self, f, size: int):
        self.f, self.size, self.pos = f, size, 0

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = 0) -> int:
        pos = offset if whence == 0 else self.pos + offset if whence == 1 else self.size + offset
        if pos < 0:
            raise _BadSeek("negative seek")  # what a real file says; zipfile expects it on a tiny file
        self.pos = pos
        return pos

    def read(self, n: int = -1) -> bytes:
        left = max(0, self.size - self.pos)
        n = left if n is None or n < 0 else min(n, left)
        self.f.seek(self.pos)
        data = self.f.read(n)
        self.pos += len(data)
        return data


def _directory_ok(f) -> bool:
    """Checks the zip's end record before zipfile reads its directory: at most MAX_MEMBERS members and
    MAX_DIRECTORY bytes of directory. False if there's no end record (not a zip) or it's a ZIP64 file: zipfile
    takes a ZIP64 end record (found by the locator just before the plain one) over the plain record, so the plain
    record's counts would prove nothing. ZIP64 is refused outright rather than judged: Office writes it only past
    4 GB or 65,535 parts, far over MAX_UNZIPPED and MAX_MEMBERS, so no real .docx or .xlsx loses its content hash."""
    end = f.seek(0, 2)
    start = max(0, end - (22 + 65535))
    f.seek(start)
    tail = f.read()
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        return False
    if start + at >= 20:
        f.seek(start + at - 20)
        if f.read(4) == b"PK\x06\x07":
            return False
    _sig, _disk, _start, _here, total, size, _offset, _note = struct.unpack("<4s4H2LH", tail[at:at + 22])
    return total < 0xFFFF and total <= MAX_MEMBERS and size <= MAX_DIRECTORY and size < 0xFFFFFFFF


class _Unzip:
    """Reads members of one zip, counting every unzipped byte against MAX_UNZIPPED and the search's ReadLimit."""

    def __init__(self, zf: zipfile.ZipFile, stop):
        self.zf, self.stop, self.left, self.xml_left = zf, stop, MAX_UNZIPPED, MAX_XML
        self.names = {i.filename for i in zf.infolist()}

    def chunks(self, name: str):
        with self.zf.open(name) as member:
            while True:
                chunk = member.read(CHUNK)
                if not chunk:
                    return
                self.left -= len(chunk)
                if self.left < 0:
                    raise Unreadable("unzips to more than MAX_UNZIPPED")
                if isinstance(self.stop, server.ReadLimit) and not self.stop.spend(len(chunk)):
                    raise server.FileChanging("the search has no room to unzip it")
                if self.stop is not None and self.stop():
                    raise server.OutOfTime()
                yield chunk

    def events(self, name: str):
        """(event, element) for a member's XML, start and end, streamed: each element is cleared and dropped from
        its parent once it ends, so what's held is the open elements plus at most one CHUNK's worth of parsed
        ones, whatever the size of the file. A DTD (and with it any entity declaration) is refused before
        the parser sees it; OOXML never has one. So is any NUL byte, which rules out UTF-16 and UTF-32, where
        "<!DOCTYPE" wouldn't show as these bytes."""
        parser = ET.XMLPullParser(events=("start", "end"))
        open_ = []
        carry = b""
        for chunk in self.chunks(name):
            self.xml_left -= len(chunk)
            if self.xml_left < 0:
                raise Unreadable("more than MAX_XML bytes of XML")
            seen = carry + chunk
            if b"<!DOCTYPE" in seen or b"<!ENTITY" in seen or b"\0" in chunk:
                raise Unreadable(f"{name} has a DTD or isn't UTF-8")
            carry = seen[-8:]
            parser.feed(chunk)
            yield from _cleared(parser.read_events(), open_)
        parser.close()
        yield from _cleared(parser.read_events(), open_)

    def bytes_of(self, name: str) -> str:
        h = hashlib.sha1()
        for chunk in self.chunks(name):
            h.update(chunk)
        return h.hexdigest()


def _cleared(events, open_):
    for event, elem in events:
        if event == "start":
            open_.append(elem)
            if len(open_) > MAX_DEPTH:
                raise Unreadable("nested deeper than MAX_DEPTH")
            yield event, elem
            continue
        yield event, elem
        open_.pop()
        elem.clear()
        if open_:
            del open_[-1][:]  # every earlier child of the parent has ended too


def of_file(f, suffix: str, stop=None) -> str:
    """The content hash of an open .docx or .xlsx (a seekable binary file). Raises one of _FALLBACK if it can't
    be read as one."""
    if not _directory_ok(f):
        raise Unreadable("not a zip, or its directory is too big")
    f.seek(0)
    with zipfile.ZipFile(f) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_MEMBERS or sum(i.file_size for i in infos) > MAX_UNZIPPED:
            raise Unreadable("too many members, or says it unzips to more than MAX_UNZIPPED")
        if any(i.compress_type not in METHODS for i in infos):
            raise Unreadable("compressed with something other than deflate")
        z = _Unzip(zf, stop)
        h = hashlib.sha1(f"mnemolith {MARK} {suffix}\n".encode())
        if suffix == ".docx":
            _docx(z, h)
        elif suffix == ".xlsx":
            _xlsx(z, h)
        else:
            raise Unreadable(suffix)
        return h.hexdigest()


def _ns(tag: str):
    """"{namespace}name" -> (namespace, name)."""
    if tag[:1] == "{":
        ns, _, name = tag[1:].partition("}")
        return ns, name
    return "", tag


# ---------- Word ----------

def _docx(z: _Unzip, h) -> None:
    if "word/document.xml" not in z.names:
        raise Unreadable("no word/document.xml")
    _word_text(z, "word/document.xml", h)
    others = []
    for name in sorted(z.names):
        m = WORD_PARTS.match(name)
        if m:
            part = hashlib.sha1()
            if _word_text(z, name, part):  # an empty header or a footnotes file of separators only doesn't count
                others.append(f"{m.group(1) or m.group(2)} {part.hexdigest()}")
    links = []
    for name in sorted(z.names):
        if name.startswith("word/_rels/") and name.endswith(".rels"):
            for event, elem in z.events(name):
                if event == "start" and _ns(elem.tag)[1] == "Relationship" and \
                        elem.get("Type", "").endswith("/hyperlink"):
                    links.append(elem.get("Target", ""))
    media = [z.bytes_of(name) for name in sorted(z.names) if name.startswith("word/media/") and not name.endswith("/")]
    for line in sorted(others):
        h.update(f"\x1epart {line}\n".encode())
    for target in sorted(links):
        h.update(f"\x1elink {target}\n".encode("utf-8", "surrogatepass"))
    for picture in sorted(media):
        h.update(f"\x1emedia {picture}\n".encode())


SKIP, KEEP = "skip", "keep"  # what's done with a field's shown result


def _on(val) -> bool:
    """A Word on/off value: no w:val means on."""
    return val is None or val.strip().lower() in ("1", "true", "on")


def _form_state(form: dict) -> str:
    """A legacy form field's state as hashed: "[x]"/"[ ]" for a checkbox (its checked value, else its default,
    else off), "[<chosen entry>|<entries>]" for a dropdown. "" for any other field."""
    if "checked" in form or "default" in form:
        return "[x]" if form.get("checked", form.get("default", False)) else "[ ]"
    if "entries" in form or "result" in form:
        entries = form.get("entries", [])
        try:
            chosen = entries[int(form.get("result", "0"))]
        except (ValueError, IndexError):
            chosen = form.get("result", "")
        return "[" + chosen + "|" + "\x1f".join(entries) + "]"
    return ""


def _word_text(z: _Unzip, name: str, h) -> bool:
    """Feeds a Word part's text into `h`, one non-empty paragraph per line (a line break inside one is "\\v"),
    fields as {instruction}. A field's shown result is skipped, except what a person entered in a legacy form field:
    a FORMTEXT's text, and a FORMCHECKBOX's or FORMDROPDOWN's state from its ffData. Whether it had any text."""
    # open fields, innermost last: [instruction so far, its result: False (not yet), SKIP or KEEP, instruction
    # emitted, form state from ffData]
    fields = []
    fallback = 0   # inside mc:Fallback: a copy of the mc:Choice before it
    form = None    # inside a field's ffData: {"box": ..., "list": ...}
    within = ""    # inside ffData's checkBox or ddList
    line = []
    wrote = False

    def emit_field(field, outer):
        # a field inside another's shown result (a PAGEREF in a table of contents) is part of that result
        if not field[2] and not any(f[1] == SKIP for f in outer):
            line.append("{" + " ".join(field[0].split()) + "}" + _form_state(field[3]))
        field[2] = True

    for event, elem in z.events(name):
        ns, tag = _ns(elem.tag)
        if ns == MC and tag == "Fallback":
            fallback += 1 if event == "start" else -1
            continue
        if fallback or (ns not in W and not (ns in MATH and tag == "t")):
            continue
        val = elem.get(f"{{{ns}}}val")
        if event == "start":
            if tag == "fldChar":
                kind = elem.get(f"{{{ns}}}fldCharType", "")
                if kind == "begin":
                    fields.append(["", False, False, {}])
                elif kind == "separate" and fields:
                    emit_field(fields[-1], fields[:-1])
                    fields[-1][1] = KEEP if fields[-1][0].split()[:1] == ["FORMTEXT"] else SKIP
                elif kind == "end" and fields:
                    emit_field(fields.pop(), fields)
            elif tag == "fldSimple":
                emit_field([elem.get(f"{{{ns}}}instr", ""), False, False, {}], fields)
                fields.append(["", SKIP, True, {}])  # what it holds is its shown result
            elif tag == "ffData" and fields:
                form = fields[-1][3]
            elif form is not None and tag in ("checkBox", "ddList"):
                within = tag
            elif within == "checkBox" and tag in ("default", "checked"):
                form[tag] = _on(val)
            elif within == "ddList" and tag == "result":
                form["result"] = val or "0"
            elif within == "ddList" and tag == "listEntry":
                form.setdefault("entries", []).append(val or "")
            continue
        if tag == "ffData":
            form, within = None, ""
            continue
        if tag in ("checkBox", "ddList"):
            within = ""
            continue
        # end of an element: its text is complete
        if tag == "p":
            text = "".join(line).strip()
            line = []
            if text:
                h.update(text.encode("utf-8", "surrogatepass") + b"\n")
                wrote = True
        elif tag == "fldSimple" and fields:
            fields.pop()
        elif tag == "instrText" and fields:
            fields[-1][0] += elem.text or ""
        elif any(f[1] == SKIP for f in fields):
            continue  # a field's shown result
        elif tag == "t":
            line.append(elem.text or "")
        elif tag == "tab":
            line.append("\t")
        elif tag in ("br", "cr"):
            line.append("\v")  # not "\n", which ends a paragraph; neither can be in XML text as a character
    text = "".join(line).strip()  # text after the last paragraph (not in valid Word XML, but never lost)
    if text:
        h.update(text.encode("utf-8", "surrogatepass") + b"\n")
        wrote = True
    return wrote


# ---------- Excel ----------

def _xlsx(z: _Unzip, h) -> None:
    if "xl/workbook.xml" not in z.names:
        raise Unreadable("no xl/workbook.xml")
    targets = {}
    if "xl/_rels/workbook.xml.rels" in z.names:
        for event, elem in z.events("xl/_rels/workbook.xml.rels"):
            if event == "start" and _ns(elem.tag)[1] == "Relationship":
                target = elem.get("Target", "")
                full = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
                targets[elem.get("Id", "")] = full
    # Workbook-wide inputs a formula can read, since formulas count by their text, not their result: defined names
    # (name, scope, value; sorted, so their order doesn't count), the date system, and whether a sheet is hidden.
    sheets, defined, date1904 = [], [], False
    for event, elem in z.events("xl/workbook.xml"):
        tag = _ns(elem.tag)[1]
        if event == "start" and tag == "sheet":
            rid = next((v for k, v in elem.attrib.items() if k.startswith("{") and _ns(k)[1] == "id"), "")
            sheets.append((elem.get("name", ""), elem.get("state", "visible"), targets.get(rid, "")))
        elif event == "start" and tag == "workbookPr":
            date1904 = elem.get("date1904", "0").strip().lower() in ("1", "true")
        elif event == "end" and tag == "definedName":
            defined.append(f"{elem.get('name', '')}\x1f{elem.get('localSheetId', '')}\x1f{(elem.text or '').strip()}")
    h.update(f"\x1edate1904 {int(date1904)}\n".encode())
    for name in sorted(defined):
        h.update(f"\x1ename {name}\n".encode("utf-8", "surrogatepass"))
    strings = _shared_strings(z) if "xl/sharedStrings.xml" in z.names else []
    for sheet, state, part in sheets:
        if part not in z.names:  # a sheet whose part can't be found: damaged, so byte-hashed, never left out
            raise Unreadable(f"sheet {sheet!r} has no part")
        h.update(f"\x1esheet {sheet}\x1f{state}\n".encode("utf-8", "surrogatepass"))
        _cells(z, part, strings, h)


def _shared_strings(z: _Unzip) -> list:
    out, text, phonetic = [], [], 0
    for event, elem in z.events("xl/sharedStrings.xml"):
        tag = _ns(elem.tag)[1]
        if tag == "rPh":  # a phonetic reading shown above the text, not the text
            phonetic += 1 if event == "start" else -1
        elif event == "end" and tag == "t" and not phonetic:
            text.append(elem.text or "")
        elif event == "end" and tag == "si":
            out.append("".join(text))
            text = []
    return out


def _cells(z: _Unzip, part: str, strings: list, h) -> None:
    cell = None
    phonetic = 0
    for event, elem in z.events(part):
        tag = _ns(elem.tag)[1]
        if event == "start":
            if tag == "c":
                cell = {"r": elem.get("r", ""), "t": elem.get("t", "n"), "v": None, "f": None, "is": []}
            elif tag == "rPh":
                phonetic += 1
            continue
        if cell is None:
            continue
        if tag == "rPh":
            phonetic -= 1
        elif tag == "v":
            cell["v"] = elem.text or ""
        elif tag == "f":
            cell["f"] = (elem.text or "").strip()
        elif tag == "t" and not phonetic:
            cell["is"].append(elem.text or "")  # an inline string's text
        elif tag == "c":
            line = _cell_line(cell, strings)
            if line:
                h.update(line.encode("utf-8", "surrogatepass"))
            cell = None


def _cell_line(cell: dict, strings: list) -> str:
    """One cell as hashed: "A1 n 42", "B2 s text", "C3 f SUM(A1:A2)"; "" for a cell with nothing in it (Excel
    keeps or drops empty formatted cells as it likes)."""
    if cell["f"] is not None:
        return f"{cell['r']}\x1ff\x1f{cell['f']}\n"  # by formula, never its cached result (see the top)
    kind, value = cell["t"], cell["v"]
    if kind == "inlineStr":  # Excel turns these into shared strings on save: hashed the same
        kind, value = "s", "".join(cell["is"])
    elif kind == "s":
        if value is None or not value.strip():
            return ""
        value = strings[int(value)]
    elif kind == "str":
        kind = "s"
    if value is None or (kind != "s" and not value.strip()):
        return ""
    if kind == "n":
        try:
            value = repr(float(value))  # "20", "20.0" and "2E1" are one number; digits that differ still differ
        except ValueError:
            value = value.strip()
    return f"{cell['r']}\x1f{kind}\x1f{value}\n"
