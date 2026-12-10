"""Parts of documents: a Word section ("plan.docx#Pricing"), an Excel sheet ("budget.xlsx#Q1") and a PDF page
("paper.pdf#page-3") can be linked, each hashed by what it says (dochash.part_state, pdfpart), so saving the file
again without edits flags nothing, and an edit flags only the part it's in. A PDF page without text, a page past
the end, a heading or sheet that isn't there and a file that can't be read are refused. Links saved before (normally
"...@missing") are read exactly as before.

The documents are made up here: Word and Excel files with zipfile, in the shapes Word and Excel write (a "re-save"
changes what the research saw them change: rsids, run splits, member order, part and rId names, Excel's shared
strings, cached results and calcChain, a DATE field's result), and PDFs as hand-written PDF objects. No engine, no
Java, no network: the engine is an in-memory stand-in and config.HOME is a tmp folder. pypdf runs in a child
Python (pdfpart). Run with `python -m pytest tests`.
"""
import builtins
import os
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from mnemolith import config, dochash, engine, mender, pdfpart, server, team, ui

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
PR = "http://schemas.openxmlformats.org/package/2006/relationships"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def zipit(path: Path, members: dict, order=None) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name in order or members:
            data = members[name]
            z.writestr(name, data.encode() if isinstance(data, str) else data)
    return path


def rels(*items) -> str:
    return f'<Relationships xmlns="{PR}">' + "".join(
        f'<Relationship Id="{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{t}" '
        f'Target="{target}"' + (' TargetMode="External"' if t == "hyperlink" else "") + "/>"
        for i, t, target in items) + "</Relationships>"


# ---------- made-up Word files ----------

# Heading levels come from outline levels, never from style names: "Heading1".."Heading3" carry one (as Word's
# built-in heading styles do), "Sub" is based on Heading2, "Fake" is *named* "heading 1" but has none, "Body9" has
# outline level 9 (body text).
STYLES = (f'<w:styles xmlns:w="{W}">'
          '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
          + "".join(f'<w:style w:type="paragraph" w:styleId="Heading{n}"><w:name w:val="heading {n}"/>'
                    f'<w:basedOn w:val="Normal"/><w:pPr><w:outlineLvl w:val="{n - 1}"/></w:pPr></w:style>'
                    for n in (1, 2, 3))
          + '<w:style w:type="paragraph" w:styleId="Sub"><w:name w:val="Sub"/><w:basedOn w:val="Heading2"/></w:style>'
          '<w:style w:type="paragraph" w:styleId="Fake"><w:name w:val="heading 1"/></w:style>'
          '<w:style w:type="paragraph" w:styleId="Body9"><w:pPr><w:outlineLvl w:val="9"/></w:pPr></w:style>'
          '<w:style w:type="character" w:styleId="Heading1Char"><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
          "</w:styles>")


def runs(text: str, word: bool) -> str:
    if word and len(text) > 3:  # Word splits a run, adds proofing marks
        return (f'<w:r><w:t xml:space="preserve">{text[:3]}</w:t></w:r><w:proofErr w:type="spellStart"/>'
                f'<w:r><w:t xml:space="preserve">{text[3:]}</w:t></w:r>')
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def para_xml(item, word: bool, ids: dict) -> str:
    rsid = ' w:rsidR="00AB12CD"' if word else ""
    kind = item[0]
    if kind == "h":  # ("h", level, text): a heading by its style
        return f'<w:p{rsid}><w:pPr><w:pStyle w:val="Heading{item[1]}"/></w:pPr>{runs(item[2], word)}</w:p>'
    if kind == "styled":  # ("styled", style id, text)
        return f'<w:p{rsid}><w:pPr><w:pStyle w:val="{item[1]}"/></w:pPr>{runs(item[2], word)}</w:p>'
    if kind == "outline":  # ("outline", level, text): a heading by its own outline level
        return f'<w:p{rsid}><w:pPr><w:outlineLvl w:val="{item[1] - 1}"/></w:pPr>{runs(item[2], word)}</w:p>'
    if kind == "p":
        return f"<w:p{rsid}>{runs(item[1], word)}</w:p>"
    if kind == "date":  # a DATE field: Word refreshes its shown result on every save
        if word:
            return (f'<w:p{rsid}>{runs("Printed on: ", word)}<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                    '<w:r><w:instrText xml:space="preserve"> DATE  \\@ "yyyy-MM-dd"</w:instrText></w:r>'
                    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>' + runs("2026-12-06", False)
                    + '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>')
        return (f'<w:p>{runs("Printed on: ", word)}<w:fldSimple w:instr=" DATE \\@ &quot;yyyy-MM-dd&quot; ">'
                + runs("2001-01-01", False) + "</w:fldSimple></w:p>")
    if kind == "img":
        return f'<w:p{rsid}><w:r><w:drawing><a:blip xmlns:a="urn:a" r:embed="{ids["img"]}"/></w:drawing></w:r></w:p>'
    if kind == "link":
        return f'<w:p{rsid}><w:hyperlink r:id="{ids["link"]}">{runs(item[1], word)}</w:hyperlink></w:p>'
    raise ValueError(kind)


PLAN = [("p", "Draft plan, not for sharing."),
        ("h", 1, "Scope"), ("p", "We sell widgets."),
        ("h", 1, "Pricing"), ("p", "Prices start at 10."), ("date",),
        ("h", 2, "Discounts"), ("p", "Schools get 10 percent off."), ("img",),
        ("h", 1, "Support"), ("link", "our help site"), ("p", "Email us."),
        ("h", 1, "pricing"), ("p", "Old prices started at 8.")]  # the same heading again: the first one wins


def docx(path: Path, paras=None, word: bool = False, image: bytes = PNG, link: str = "https://example.com/help",
         header: str = "Draft", comment: str = "Check this", styles: str = STYLES, strict: bool = False) -> Path:
    """A made-up Word file as a library writes it, or (word) as Word writes the same document back after a save
    with no edits: rsids, split runs, the DATE field as fldChar with today's result, other rIds and part names,
    more in styles and settings, members in another order. `strict`: in Strict OOXML's namespaces (Word's "Strict
    Open XML Document"), for the Word markup, r:id/r:embed and the relationship types."""
    ids = {"link": "rId9", "img": "rId12", "head": "rId4"} if word else {"link": "rIdL", "img": "rIdI", "head": "rIdH"}
    img = "media/image2.png" if word else "media/image1.png"
    body = "".join(para_xml(item, word, ids) for item in (PLAN if paras is None else paras))
    members = {
        "[Content_Types].xml": "<Types/>",
        "_rels/.rels": rels(("rId1", "officeDocument", "word/document.xml")),
        "docProps/core.xml": f"<cp>{'2026-12-06T10:00:00Z' if word else '2001-01-01T00:00:00Z'}</cp>",
        "word/document.xml": (f'<w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>{body}'
                              f'<w:sectPr><w:headerReference r:id="{ids["head"]}"/></w:sectPr></w:body></w:document>'),
        "word/styles.xml": styles.replace("</w:styles>", "<w:latentStyles/></w:styles>") if word else styles,
        "word/settings.xml": f'<w:settings xmlns:w="{W}">{"<w:rsids/>" if word else ""}</w:settings>',
        "word/_rels/document.xml.rels": rels((ids["link"], "hyperlink", link), (ids["img"], "image", img),
                                             (ids["head"], "header", "header1.xml")),
        "word/" + img: image,
        "word/header1.xml": f'<w:hdr xmlns:w="{W}"><w:p>{runs(header, False)}</w:p></w:hdr>',
        "word/comments.xml": (f'<w:comments xmlns:w="{W}"><w:comment w:id="0"><w:p>{runs(comment, False)}</w:p>'
                              "</w:comment></w:comments>"),
    }
    if strict:
        members = {name: data.replace(W, W_STRICT).replace(R, R_STRICT) if isinstance(data, str) else data
                   for name, data in members.items()}
    return zipit(path, members, list(reversed(list(members))) if word else None)


W_STRICT = "http://purl.oclc.org/ooxml/wordprocessingml/main"
R_STRICT = "http://purl.oclc.org/ooxml/officeDocument/relationships"


def sections(path: Path, names=("Scope", "Pricing", "Discounts", "Support")) -> dict:
    return {n: dochash.part_state(path, n) for n in names}


def edited(paras, old: str, new: str):
    return [tuple(new if x == old else x for x in item) for item in paras]


# ---------- made-up Excel files ----------

def xlsx(path: Path, sheets=None, names=(), date1904=False, excel=False) -> Path:
    """sheets: [(name, state, {ref: value})], in workbook order; a value is a number, a string, or ("f", formula,
    cached result). As a library writes it (inline strings, no cached results), or (excel) as Excel writes it:
    shared strings in order of first use, cached results, calcChain, parts named by position, other rIds."""
    sheets = sheets if sheets is not None else [
        ("Q1", "visible", {"A1": "Revenue", "B1": 100, "B2": ("f", "B1*Rate", 110)}),
        ("Q2", "visible", {"A1": "Revenue", "B1": 120}),
        ("Notes", "hidden", {"A1": "Draft numbers"})]
    strings = []
    members = {}
    wb_sheets, wb_rels = [], []
    for i, (name, state, cells) in enumerate(sheets, 1):
        rid, part = (f"rId{i + 2}", f"worksheets/sheet{i}.xml") if excel else (f"rIdS{name}", f"worksheets/{name}.xml")
        attr = f' state="{state}"' if state != "visible" else ""
        wb_sheets.append(f'<sheet name="{name}" sheetId="{i}"{attr} r:id="{rid}"/>')
        wb_rels.append((rid, "worksheet", part))
        xml = []
        for ref, value in cells.items():
            if isinstance(value, tuple):
                cached = f"<v>{value[2]}</v>" if excel else ""
                xml.append(f'<c r="{ref}"><f>{value[1]}</f>{cached}</c>')
            elif isinstance(value, str):
                if excel:
                    if value not in strings:
                        strings.append(value)
                    xml.append(f'<c r="{ref}" t="s"><v>{strings.index(value)}</v></c>')
                else:
                    xml.append(f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>')
            else:
                xml.append(f'<c r="{ref}"><v>{float(value) if excel else value}</v></c>')
        members["xl/" + part] = f'<worksheet xmlns="{S}"><sheetData><row r="1">{"".join(xml)}</row></sheetData></worksheet>'
    # a name is (name, value), or (name, value, the position of the sheet it belongs to) as localSheetId
    defined = "".join(f'<definedName name="{d[0]}"' + (f' localSheetId="{d[2]}"' if len(d) > 2 else "")
                      + f">{d[1]}</definedName>" for d in names)
    members["xl/workbook.xml"] = (f'<workbook xmlns="{S}" xmlns:r="{R}"><workbookPr date1904="{int(date1904)}"/>'
                                  f'<sheets>{"".join(wb_sheets)}</sheets><definedNames>{defined}</definedNames></workbook>')
    if excel:
        wb_rels.append(("rId99", "sharedStrings", "sharedStrings.xml"))
        members["xl/sharedStrings.xml"] = f'<sst xmlns="{S}">' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>"
        members["xl/calcChain.xml"] = f'<calcChain xmlns="{S}"><c r="B2" i="1"/></calcChain>'
        members["docProps/core.xml"] = "<cp>2026-12-06T10:00:00Z</cp>"
    members["xl/_rels/workbook.xml.rels"] = rels(*wb_rels)
    return zipit(path, members, list(reversed(list(members))) if excel else None)


def sheet_hashes(path: Path, names=("Q1", "Q2", "Notes")) -> dict:
    return {n: dochash.part_state(path, n) for n in names}


# ---------- made-up PDFs ----------

def text_page(s: str) -> str:
    return f"BT /F1 12 Tf 72 720 Td ({s}) Tj ET"


IMAGE_PAGE = "q 100 0 0 100 72 600 cm /Im1 Do Q"  # a picture and nothing else: a scanned page


def pdf(path: Path, pages) -> Path:
    """A PDF whose pages draw `pages` (content streams), with a font /F1 and a picture /Im1 on every page."""
    objs, kids, n, font, image = {}, [], 3, 1000, 1001
    for content in pages:
        page, stream = n, n + 1
        n += 2
        kids.append(page)
        objs[page] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {stream} 0 R "
                      f"/Resources << /Font << /F1 {font} 0 R >> /XObject << /Im1 {image} 0 R >> >> >>").encode()
        data = content.encode()
        objs[stream] = b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"
    objs[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[2] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    objs[font] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    objs[image] = (b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
                   b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream")
    out, offsets = bytearray(b"%PDF-1.4\n"), {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += b"%d 0 obj\n" % num + objs[num] + b"\nendobj\n"
    xref, top = len(out), max(objs) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % top
    for i in range(1, top):
        out += (b"%010d 00000 n \n" % offsets[i]) if i in offsets else b"0000000000 65535 f \n"
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (top, xref)
    path.write_bytes(bytes(out))
    return path


PAPER = [text_page("Introduction to widgets"), IMAGE_PAGE, text_page("Prices go up in May")]


# ---------- fixtures ----------

class FakeDb:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value
        return True


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    monkeypatch.setattr(team, "_vectors", None)
    for var in ("MNEMOLITH_REPO", "MEMORY_REPO", "MNEMOLITH_PROJECT", "MEMORY_PROJECT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_added_folders", {})
    monkeypatch.setattr(server, "_registered", set())
    monkeypatch.setattr(server, "_hashes", {})
    fake = FakeDb()
    monkeypatch.setattr(server, "db", lambda: fake)
    monkeypatch.setattr(engine, "client", lambda *a, **k: fake)
    return tmp_path


@pytest.fixture
def folder(home):
    root = home / "notes"
    root.mkdir()
    docx(root / "plan.docx")
    xlsx(root / "budget.xlsx")
    pdf(root / "paper.pdf", PAPER)
    (root / "README.md").write_text("# Notes\n\n## Intro\n\nHello.\n", encoding="utf-8")
    assert server.git_top_of(root) is None, "tmp_path must not be inside a git repo for these tests"
    return root


@pytest.fixture
def repo(folder):
    git(folder, "init", "-q")
    git(folder, "config", "user.email", "t@example.com")
    git(folder, "config", "user.name", "t")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "one")
    return folder


@pytest.fixture
def mems(monkeypatch):
    """An in-memory stand-in for the engine's memory commands."""
    mems = {}

    def run(*args):
        cmd = args[0]
        if cmd == "MEM.LIST":
            want = args[args.index("STATUS") + 1] if "STATUS" in args else "active"
            return [(m, d["status"], d["files"], d["text"]) for m, d in mems.items() if want in ("any", d["status"])]
        if cmd == "MEM.GET":
            d = mems.get(args[1])
            return None if d is None else [x for k, v in dict(d, id=args[1]).items() for x in (k, v)]
        if cmd == "MEM.STATUS":
            mems[args[1]]["status"] = args[2]
            mems[args[1]]["reason"] = args[4]
            return "OK"
        if cmd == "MEM.FILES":
            mems[args[1]]["files"] = args[2]
            return "OK"
        if cmd == "MEM.ADD":
            mid = f"m{len(mems) + 1}"
            files = args[args.index("FILES") + 1] if "FILES" in args else ""
            mems[mid] = {"status": "active", "text": args[2], "project": args[1], "files": files}
            return [mid, "stored", ""]
        if cmd in ("MEM.SEARCH", "MEM.CONFLICTS"):
            return []
        if cmd == "MEM.WHY":
            return ["history", [("1", "active->stale", mems[args[1]].get("reason", ""))]]
        raise AssertionError(args)

    monkeypatch.setattr(server, "run", run)
    return mems


# ---------- Word sections ----------

def test_a_word_section_hash_is_marked_and_as_long_as_a_text_part_hash(folder):
    got = dochash.part_state(folder / "plan.docx", "Pricing")
    assert got.startswith("c1-") and len(got) == 3 + 12 and int(got[3:], 16) >= 0
    assert team._now(folder, "plan.docx#Pricing") == got == server.content_hashes(["plan.docx#Pricing"], folder)[
        "plan.docx#Pricing"]
    assert team.FINGERPRINT.match(got)  # a team memory file accepts it


def test_saving_a_word_file_again_without_edits_keeps_every_section_hash(home):
    before = sections(docx(home / "a.docx"))
    after = sections(docx(home / "b.docx", word=True))  # also the DATE field's result refreshed, as fldChar
    assert before == after and all(v.startswith("c1-") for v in before.values())
    assert len(set(before.values())) == 4


def test_an_edit_in_one_section_flags_that_section_only(home):
    before = sections(docx(home / "a.docx"))
    after = sections(docx(home / "b.docx", edited(PLAN, "We sell widgets.", "We sell gadgets.")))
    assert [n for n in before if before[n] != after[n]] == ["Scope"]


def test_a_section_holds_its_subsections_and_ends_at_the_next_heading_of_its_level(home):
    before = sections(docx(home / "a.docx"))
    after = sections(docx(home / "b.docx", edited(PLAN, "Schools get 10 percent off.", "Schools get 20 percent off.")))
    assert [n for n in before if before[n] != after[n]] == ["Pricing", "Discounts"]
    # text after the last heading of level 1 belongs to that section, and the text before the first to none
    first = sections(docx(home / "c.docx", edited(PLAN, "Draft plan, not for sharing.", "Final plan.")))
    assert first == before


def test_a_duplicate_heading_links_the_first_one(home):
    before = sections(docx(home / "a.docx"))
    second = sections(docx(home / "b.docx", edited(PLAN, "Old prices started at 8.", "Old prices started at 7.")))
    assert second == before  # the second "pricing" section isn't the one linked
    assert dochash.part_state(home / "a.docx", "PRICING") == before["Pricing"]  # case doesn't matter
    assert dochash.part_state(home / "a.docx", "  pricing ") == before["Pricing"]


def test_a_heading_is_found_by_outline_level_never_by_style_name(home):
    paras = [("styled", "Fake", "Looks like a heading"), ("p", "a"),
             ("styled", "Body9", "Body text"), ("p", "b"),
             ("outline", 2, "Direct"), ("p", "c"),
             ("styled", "Sub", "Based"), ("p", "d"),
             ("styled", "NoSuchStyle", "Unknown style"), ("p", "e")]
    path = docx(home / "a.docx", paras)
    assert dochash.part_state(path, "Looks like a heading") == dochash.NO_PART
    assert dochash.part_state(path, "Body text") == dochash.NO_PART
    assert dochash.part_state(path, "Unknown style") == dochash.NO_PART  # Normal, the default style: no level
    assert dochash.parts(path) == ([{"name": "Direct", "kind": "section", "level": 2},
                                    {"name": "Based", "kind": "section", "level": 2}], "")
    # "Based" (level 2, from Heading2 through Sub) ends "Direct" (level 2)
    edit = docx(home / "b.docx", edited(paras, "d", "D"))
    assert dochash.part_state(path, "Direct") == dochash.part_state(edit, "Direct")
    assert dochash.part_state(path, "Based") != dochash.part_state(edit, "Based")


def test_a_picture_or_link_in_a_section_counts_for_that_section_only(home):
    before = sections(docx(home / "a.docx"))
    picture = sections(docx(home / "b.docx", image=PNG + b"edited"))
    assert [n for n in before if before[n] != picture[n]] == ["Pricing", "Discounts"]
    link = sections(docx(home / "c.docx", link="https://example.com/new-help"))
    assert [n for n in before if before[n] != link[n]] == ["Support"]


def test_headers_footers_and_comments_belong_to_no_section(home):
    before = sections(docx(home / "a.docx"))
    after = sections(docx(home / "b.docx", header="Final", comment="Looks good"))
    assert after == before
    assert dochash.digest(home / "a.docx") != dochash.digest(home / "b.docx")  # the whole file does change


def test_the_whole_file_hash_is_the_same_as_before_parts(home):
    # _word_text and _xlsx were reshaped to share their readers with parts: what they hash must not move, or
    # every saved c1- link would flag. These are the hashes the code before parts (2766173) gave for these files.
    assert dochash.digest(docx(home / "a.docx"))[:12] == WHOLE_BEFORE["docx"]
    assert dochash.digest(docx(home / "b.docx", word=True))[:12] == WHOLE_BEFORE["docx"]
    assert dochash.digest(xlsx(home / "c.xlsx"))[:12] == WHOLE_BEFORE["xlsx"]
    assert dochash.digest(xlsx(home / "d.xlsx", excel=True))[:12] == WHOLE_BEFORE["xlsx"]


WHOLE_BEFORE = {"docx": "8a7580733ca5", "xlsx": "0a28b2dd73c9"}  # the first 12 hex of each (a team fingerprint's length)


def test_word_headings_are_listed_once_with_their_level(home):
    paras = PLAN + [("h", 2, "Q&amp;A #2"), ("h", 3, "Who, what"), ("h", 3, "a@b"),
                    ("h", 2, "  Spaced   out "), ("p", "x")]
    found, problem = dochash.parts(docx(home / "a.docx", paras))
    assert problem == ""
    assert found == [{"name": "Scope", "kind": "section", "level": 1},
                     {"name": "Pricing", "kind": "section", "level": 1},
                     {"name": "Discounts", "kind": "section", "level": 2},
                     {"name": "Support", "kind": "section", "level": 1},
                     {"name": "Spaced out", "kind": "section", "level": 2}]  # the second "pricing" isn't offered
    for p in found:  # every name listed links that heading's section
        assert dochash.part_state(home / "a.docx", p["name"]).startswith("c1-")


# ---------- Excel sheets ----------

def test_saving_an_excel_file_again_without_edits_keeps_every_sheet_hash(home):
    before = sheet_hashes(xlsx(home / "a.xlsx"))
    after = sheet_hashes(xlsx(home / "b.xlsx", excel=True))  # shared strings, cached results, calcChain
    assert before == after and len(set(before.values())) == 3
    assert all(v.startswith("c1-") and len(v) == 15 for v in before.values())


def test_a_cell_edit_flags_its_sheet_only(home):
    before = sheet_hashes(xlsx(home / "a.xlsx"))
    sheets = [("Q1", "visible", {"A1": "Revenue", "B1": 100, "B2": ("f", "B1*Rate", 110)}),
              ("Q2", "visible", {"A1": "Revenue", "B1": 125}),
              ("Notes", "hidden", {"A1": "Draft numbers"})]
    after = sheet_hashes(xlsx(home / "b.xlsx", sheets))
    assert [n for n in before if before[n] != after[n]] == ["Q2"]


def test_a_sheet_reorder_flags_nothing(home):
    sheets = [("Q1", "visible", {"A1": "Revenue", "B1": 100, "B2": ("f", "B1*Rate", 110)}),
              ("Q2", "visible", {"A1": "Revenue", "B1": 120}),
              ("Notes", "hidden", {"A1": "Draft numbers"})]
    before = sheet_hashes(xlsx(home / "a.xlsx", sheets, excel=True))
    after = sheet_hashes(xlsx(home / "b.xlsx", [sheets[2], sheets[0], sheets[1]], excel=True))
    assert before == after


def test_a_sheet_reorder_with_a_sheet_scoped_name_flags_nothing(home):
    # an AutoFilter and a print area are names scoped to one sheet by its position (localSheetId), which Excel
    # rewrites when the sheets move
    sheets = [("Q1", "visible", {"A1": "Revenue", "B1": 100}), ("Q2", "visible", {"A1": "Costs", "B1": 120}),
              ("Notes", "visible", {"A1": "Draft"})]
    names = [("_xlnm._FilterDatabase", "Q2!$A$1:$B$1", 1), ("_xlnm.Print_Area", "Notes!$A$1", 2), ("Rate", "1.1")]
    before = sheet_hashes(xlsx(home / "a.xlsx", sheets, names=names, excel=True))
    moved = [("_xlnm._FilterDatabase", "Q2!$A$1:$B$1", 2), ("_xlnm.Print_Area", "Notes!$A$1", 0), ("Rate", "1.1")]
    after = sheet_hashes(xlsx(home / "b.xlsx", [sheets[2], sheets[0], sheets[1]], names=moved, excel=True))
    assert before == after
    # the scope still counts: the same name scoped to another sheet is another name
    other = [("_xlnm._FilterDatabase", "Q2!$A$1:$B$1", 0), names[1], names[2]]
    assert sheet_hashes(xlsx(home / "c.xlsx", sheets, names=other, excel=True)) != before


def test_an_empty_heading_ends_a_section_but_cant_be_linked_or_listed(home):
    paras = [("h", 1, "Alpha"), ("p", "x"), ("h", 1, ""), ("p", "y"), ("h", 2, "Gamma"), ("p", "w"),
             ("h", 1, "Beta"), ("p", "z")]
    before = docx(home / "a.docx", paras)
    after = docx(home / "b.docx", edited(paras, "y", "Y"))
    assert dochash.part_state(before, "Alpha") == dochash.part_state(after, "Alpha")  # the empty heading ended it
    assert dochash.part_state(before, "Beta") == dochash.part_state(after, "Beta")
    assert [p["name"] for p in dochash.parts(before)[0]] == ["Alpha", "Gamma", "Beta"]
    lower = docx(home / "c.docx", [("h", 1, "Alpha"), ("p", "x"), ("h", 2, ""), ("p", "y")])
    edit = docx(home / "d.docx", [("h", 1, "Alpha"), ("p", "x"), ("h", 2, ""), ("p", "Y")])
    assert dochash.part_state(lower, "Alpha") != dochash.part_state(edit, "Alpha")  # a lower level is inside it


@pytest.mark.parametrize("algorithm", ["RC4-128", "AES-256"])
def test_an_encrypted_pdf_is_read_only_when_it_opens_without_a_password(home, algorithm):
    # Encrypted with pypdf's own writer (hand-writing RC4 or AES into a test PDF isn't practical). An owner password
    # only limits printing or copying, and the file opens without one: it's read like any other. A password needed
    # to open it can't be given, so it can't be read.
    from pypdf import PdfReader, PdfWriter
    plain = pdf(home / "plain.pdf", PAPER)
    for user, name in (("", "open.pdf"), (PAPER[0], "locked.pdf")):  # any non-empty text locks it
        writer = PdfWriter(clone_from=PdfReader(plain))
        writer.encrypt(user, name, algorithm=algorithm)  # user (opening) password, then owner password
        with open(home / name, "wb") as f:
            writer.write(f)
        assert PdfReader(home / name).is_encrypted
    assert dochash.part_state(home / "open.pdf", "page-1") == dochash.part_state(plain, "page-1")
    assert dochash.part_state(home / "locked.pdf", "page-1") == dochash.UNREADABLE
    assert "locked.pdf can't be read as a PDF" in server.link_problem(["locked.pdf#page-1"], home)
    assert server.link_problem(["open.pdf#page-3"], home) == ""


def test_a_strict_word_files_pictures_and_links_count_for_their_section(home):
    before = sections(docx(home / "a.docx", strict=True))
    assert "purl.oclc.org" in zipfile.ZipFile(home / "a.docx").read("word/document.xml").decode()
    picture = sections(docx(home / "b.docx", strict=True, image=PNG + b"edited"))
    assert [n for n in before if before[n] != picture[n]] == ["Pricing", "Discounts"]
    link = sections(docx(home / "c.docx", strict=True, link="https://example.com/new-help"))
    assert [n for n in before if before[n] != link[n]] == ["Support"]
    assert dochash.digest(home / "a.docx") != dochash.digest(home / "b.docx")  # the whole file counted it already


def test_text_added_on_another_sheet_shifts_shared_strings_but_flags_nothing_else(home):
    sheets = [("Q1", "visible", {"A1": "Revenue", "B1": 100}),
              ("Q2", "visible", {"A1": "Costs", "B1": 120})]
    before = sheet_hashes(xlsx(home / "a.xlsx", sheets, excel=True), ("Q1", "Q2"))
    shifted = [("Q1", "visible", {"A1": "Revenue", "A2": "New note first", "B1": 100}), sheets[1]]
    path = xlsx(home / "b.xlsx", shifted, excel=True)
    assert '<v>2</v>' in zipfile.ZipFile(path).read("xl/worksheets/sheet2.xml").decode()  # "Costs" moved from 1 to 2
    after = sheet_hashes(path, ("Q1", "Q2"))
    assert after["Q2"] == before["Q2"] and after["Q1"] != before["Q1"]


def test_a_defined_name_or_the_date_system_flags_every_sheet(home):
    before = sheet_hashes(xlsx(home / "a.xlsx", names=[("Rate", "1.1")]))
    name = sheet_hashes(xlsx(home / "b.xlsx", names=[("Rate", "1.2")]))
    dates = sheet_hashes(xlsx(home / "c.xlsx", names=[("Rate", "1.1")], date1904=True))
    assert all(before[n] != name[n] and before[n] != dates[n] for n in before)


def test_a_sheet_is_found_by_its_name_with_case_ignored_and_a_renamed_one_is_missing(home):
    path = xlsx(home / "a.xlsx")
    assert dochash.part_state(path, "q1") == dochash.part_state(path, "Q1")
    assert dochash.part_state(path, "Q3") == dochash.NO_PART
    renamed = [("Q1 final", "visible", {"A1": "Revenue", "B1": 100, "B2": ("f", "B1*Rate", 110)})]
    assert dochash.part_hash(xlsx(home / "b.xlsx", renamed), "Q1") == "missing"


def test_a_sheet_hidden_or_shown_flags_that_sheet(home):
    before = sheet_hashes(xlsx(home / "a.xlsx"))
    sheets = [("Q1", "visible", {"A1": "Revenue", "B1": 100, "B2": ("f", "B1*Rate", 110)}),
              ("Q2", "visible", {"A1": "Revenue", "B1": 120}),
              ("Notes", "visible", {"A1": "Draft numbers"})]
    after = sheet_hashes(xlsx(home / "b.xlsx", sheets))
    assert [n for n in before if before[n] != after[n]] == ["Notes"]


def test_excel_sheets_are_listed_without_names_a_link_cant_hold(folder):
    sheets = [("Q1", "visible", {"A1": 1}), ("Q#2", "visible", {}), ("A,B", "visible", {}), ("x@y", "visible", {}),
              ("Notes", "hidden", {})]
    found, problem = dochash.parts(xlsx(folder / "odd.xlsx", sheets))
    assert problem == "" and found == [{"name": "Q1", "kind": "sheet", "hidden": False},
                                       {"name": "Notes", "kind": "sheet", "hidden": True}]
    assert "\",\" or \"@\"" in server.link_problem(["odd.xlsx#A,B"], folder)
    assert "\",\" or \"@\"" in server.link_problem(["odd.xlsx#x@y"], folder)
    assert "a \"#\" in it" in server.link_problem(["odd.xlsx#Q#2"], folder)


# ---------- PDF pages ----------

def test_a_pdf_page_hash_is_its_text_with_the_pypdf_version(folder):
    one = dochash.part_state(folder / "paper.pdf", "page-1")
    three = dochash.part_state(folder / "paper.pdf", "Page-3")
    assert one.startswith("c1-") and len(one) == 15 and one != three
    assert pdfpart._state({"version": "7.3", "pages": 3, "texts": {"1": "ab"}}, 1) != \
        pdfpart._state({"version": "7.4", "pages": 3, "texts": {"1": "ab"}}, 1)  # another pypdf minor: another hash
    import importlib.metadata
    pinned = importlib.metadata.version("pypdf").rsplit(".", 1)[0]
    pyproject = (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert f'"pypdf>={pinned},<' in pyproject  # the version mixed in is the pinned minor


def test_an_edit_on_one_page_flags_that_page_only(home):
    before = [dochash.part_state(pdf(home / "a.pdf", PAPER), f"page-{n}") for n in (1, 3)]
    edit = [text_page("Introduction to widgets"), IMAGE_PAGE, text_page("Prices go up in June")]
    after = [dochash.part_state(pdf(home / "b.pdf", edit), f"page-{n}") for n in (1, 3)]
    assert before[0] == after[0] and before[1] != after[1]
    spaced = [text_page("Introduction   to widgets"), IMAGE_PAGE, text_page("Prices go up in May")]
    assert dochash.part_state(pdf(home / "c.pdf", spaced), "page-1") == before[0]  # white space runs are one


def test_an_image_only_page_and_a_page_past_the_end_are_refused(folder):
    assert dochash.part_state(folder / "paper.pdf", "page-2") == dochash.NO_TEXT
    assert server.link_problem(["paper.pdf#page-2"], folder) == (
        "page 2 of paper.pdf has no text (a scanned page?): link the whole file (paper.pdf).")
    assert server.link_problem(["paper.pdf#page-4"], folder) == (
        "paper.pdf has 3 pages, so it has no page 4: link the whole file (paper.pdf) or a page in it.")
    assert "isn't a page" in server.link_problem(["paper.pdf#Intro"], folder)
    assert "isn't a page" in server.link_problem(["paper.pdf#page-0"], folder)
    assert server.link_problem(["paper.pdf#page-3"], folder) == ""


def test_pdf_pages_with_text_are_listed(folder):
    assert dochash.parts(folder / "paper.pdf") == ([{"name": "page-1", "kind": "page", "page": 1},
                                                    {"name": "page-3", "kind": "page", "page": 3}], "")


# ---------- files that can't be read ----------

@pytest.mark.parametrize("name,link", [("plan.docx", "plan.docx#Scope"), ("budget.xlsx", "budget.xlsx#Q1"),
                                       ("paper.pdf", "paper.pdf#page-1")])
def test_a_damaged_document_has_no_parts_and_they_are_refused(folder, name, link):
    data = (folder / name).read_bytes()
    (folder / name).write_bytes(data[: len(data) // 2])
    assert team._now(folder, link) == "missing"
    assert "can't be read as" in server.link_problem([link], folder)
    assert dochash.parts(folder / name)[1] == dochash.UNREADABLE


def test_an_oversized_document_has_no_parts(folder, monkeypatch):
    monkeypatch.setattr(dochash, "MAX_UNZIPPED", 100)
    assert dochash.part_state(folder / "plan.docx", "Scope") == dochash.UNREADABLE
    assert dochash.part_state(folder / "budget.xlsx", "Q1") == dochash.UNREADABLE
    monkeypatch.setattr(pdfpart, "MAX_BYTES", 100)
    assert dochash.part_state(folder / "paper.pdf", "page-1") == dochash.UNREADABLE


def settled(path: Path) -> Path:
    """Makes `path` old enough for server.stat_cached to keep its hashes (it re-hashes a file changed in the last
    few seconds)."""
    old = time.time() - 60
    os.utime(path, (old, old))
    return path


def test_a_pdf_that_hangs_pypdf_is_given_up_on_in_time_and_nothing_is_kept(folder, monkeypatch):
    path = settled(folder / "paper.pdf")
    monkeypatch.setattr(pdfpart, "WORKER", "import time\nwhile True: time.sleep(0.01)")
    monkeypatch.setattr(pdfpart, "SECONDS", 1.0)
    started = time.monotonic()
    with pytest.raises(pdfpart.Busy):  # couldn't tell: not "missing"
        dochash.part_state(path, "page-1")
    assert time.monotonic() - started < 5
    monkeypatch.undo()
    assert dochash.part_state(path, "page-1").startswith("c1-")  # not kept: the next read answers


@pytest.mark.parametrize("worker", ["import os\nos._exit(3)", "print('not json')", "print('[1, 2]')",
                                    "import json\nprint(json.dumps({'error': 'MemoryError', 'transient': True}))",
                                    "raise MemoryError"])
def test_a_pdf_child_that_crashes_or_runs_out_of_memory_means_couldnt_tell(folder, monkeypatch, worker):
    monkeypatch.setattr(pdfpart, "WORKER", worker)
    with pytest.raises(pdfpart.Busy):
        dochash.part_state(folder / "paper.pdf", "page-1")


def test_a_pdf_child_that_cant_start_means_couldnt_tell(folder, monkeypatch):
    def nope(*a, **k):
        raise OSError("no more processes")
    monkeypatch.setattr(pdfpart.subprocess, "Popen", nope)
    with pytest.raises(pdfpart.Busy):
        dochash.part_state(folder / "paper.pdf", "page-1")


def test_couldnt_tell_keeps_the_saved_hash_and_refuses_a_new_link_with_try_again(folder, mems, monkeypatch):
    path = settled(folder / "paper.pdf")
    mems["m1"] = {"status": "active", "text": "Prices go up in May.", "project": "notes",
                  "files": server.link_files(["paper.pdf#page-3", "paper.pdf#page-1"], folder)}
    monkeypatch.setattr(server, "_hashes", {})
    # Every read runs out of time. Raised where the child is asked, not by a tiny SECONDS: a child that finished
    # within one POLL (or while the poll loop's sleep overran on a busy machine) gave a real answer, so that flaked.
    reads, real_ask = [], pdfpart._ask

    def out_of_time(*a, **k):
        reads.append(a)
        raise pdfpart.Busy("reading the PDF took too long")
    monkeypatch.setattr(pdfpart, "_ask", out_of_time)
    assert server.check_staleness("notes", folder) == [] and mems["m1"]["status"] == "active"
    assert reads, "the check never read the PDF, so this proves nothing"
    team.init(folder)
    tried = len(reads)
    assert team._changed(team.Memory(name="x", path=folder / "x.md", text="t",
                                     files=[("paper.pdf#page-3", "c1-000000000000")]), folder) == []
    assert len(reads) > tried, "read again: a couldn't-tell answer is never kept"
    tried = len(reads)
    assert server.link_problem(["paper.pdf#page-3"], folder) == (
        "paper.pdf couldn't be read just now (it took too long, or the computer is busy); try again in a moment.")
    assert len(reads) > tried
    monkeypatch.setattr(pdfpart, "_ask", real_ask)
    assert server.check_staleness("notes", folder) == [] and mems["m1"]["status"] == "active"
    assert server.content_hashes(["paper.pdf#page-3"], folder)["paper.pdf#page-3"].startswith("c1-")
    assert path.exists()


def test_one_child_reads_every_page_link_of_a_pdf(folder, monkeypatch):
    started = []
    real = subprocess.Popen

    def counting(*a, **k):
        started.append(a[0][4])  # the pages asked for
        return real(*a, **k)
    monkeypatch.setattr(pdfpart.subprocess, "Popen", counting)
    links = ["paper.pdf#page-1", "paper.pdf#page-3", "paper.pdf#page-2", "plan.docx#Scope"]
    got = server.content_hashes(links, folder)
    assert started == ["1,2,3"]
    assert got["paper.pdf#page-1"].startswith("c1-") and got["paper.pdf#page-2"] == "missing"


def test_a_child_that_never_reads_its_input_cant_block_the_read(home, monkeypatch):
    path = home / "big.pdf"
    path.write_bytes(b"%PDF-1.4\n" + b"0" * 5_000_000)  # far more than a pipe holds
    monkeypatch.setattr(pdfpart, "WORKER", "import time\ntime.sleep(60)")
    monkeypatch.setattr(pdfpart, "SECONDS", 1.0)
    started = time.monotonic()
    with pytest.raises(pdfpart.Busy):
        dochash.part_state(path, "page-1")
    assert time.monotonic() - started < 5
    asked = []
    with pytest.raises(server.OutOfTime):  # stop is asked while the bytes are still being sent, too
        monkeypatch.setattr(pdfpart, "SECONDS", 30.0)
        dochash.part_state(path, "page-1", stop=lambda: asked.append(1) or len(asked) > 3)
    assert time.monotonic() - started < 10


def test_the_child_is_killed_on_the_way_out_and_stop_is_asked_while_waiting(folder, monkeypatch):
    children = []
    real = subprocess.Popen

    def keep(*a, **k):
        children.append(real(*a, **k))
        return children[-1]
    monkeypatch.setattr(pdfpart.subprocess, "Popen", keep)
    # reads all its input, then never answers: only the wait is left to stop
    monkeypatch.setattr(pdfpart, "WORKER", "import sys, time\nsys.stdin.buffer.read()\ntime.sleep(60)")
    started, asked = time.monotonic(), []
    with pytest.raises(server.OutOfTime):
        dochash.part_state(folder / "paper.pdf", "page-1", stop=lambda: asked.append(1) or len(asked) > 10)
    assert time.monotonic() - started < 5
    assert children and children[0].poll() is not None  # killed, not left running


def test_a_page_whose_extraction_fails_is_unreadable_not_empty(folder, monkeypatch):
    path = pdf(folder / "odd.pdf", PAPER)
    raising = pdfpart.WORKER.replace("reader.pages[n - 1].extract_text()", "(1 / 0)")
    assert raising != pdfpart.WORKER
    monkeypatch.setattr(pdfpart, "WORKER", raising)
    assert dochash.part_state(path, "page-1") == dochash.PAGE_ERROR
    assert dochash.part_hash(path, "page-1") == "missing"
    assert server.link_problem(["odd.pdf#page-1"], folder) == (
        "page 1 of odd.pdf can't be read (its text couldn't be extracted): link the whole file (odd.pdf).")
    assert dochash.parts(path) == ([], dochash.UNREADABLE)  # every page failed: not "no pages with text"
    monkeypatch.setattr(ui, "repo_for", lambda project: folder)
    assert ui.api_parts({"project": "notes", "path": "odd.pdf"}, {})["message"].startswith("odd.pdf can't be read")


def test_reading_a_part_asks_stop_and_charges_a_search(folder):
    with pytest.raises(server.OutOfTime):
        dochash.part_state(folder / "plan.docx", "Scope", stop=lambda: True)
    with pytest.raises(server.OutOfTime):
        dochash.part_state(folder / "paper.pdf", "page-1", stop=lambda: True)
    for name, part in (("plan.docx", "Scope"), ("paper.pdf", "page-1")):
        with pytest.raises(server.FileChanging):  # no room for even the file's size: a search skips it
            dochash.part_state(folder / name, part, stop=server.ReadLimit(lambda: False, lambda n: False))
    budget = team.SearchBudget()
    budget.big_bytes = 0
    with pytest.raises(server.FileChanging):  # a Word file is charged every unzipped byte, as digest is
        dochash.part_state(folder / "plan.docx", "Scope", stop=budget.read_limit((folder / "plan.docx").stat().st_size))
    size = (folder / "paper.pdf").stat().st_size  # a PDF is charged its size, which a small file gets free
    assert dochash.part_state(folder / "paper.pdf", "page-1", stop=budget.read_limit(size)).startswith("c1-")


def test_a_pdf_caught_mid_write_is_read_again_then_given_up_on(folder, monkeypatch):
    path = folder / "paper.pdf"
    expected = dochash.part_state(path, "page-1")
    real_open = builtins.open
    opens, times = [], [1]

    class Growing:  # a writer appends to the file once its size was taken, during the first read
        def __init__(self, f):
            self.f, self.grew = f, False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def __getattr__(self, name):
            return getattr(self.f, name)

        def read(self, n=-1):
            if not self.grew and len(opens) <= times[0]:
                self.grew = True
                with real_open(path, "ab") as w:
                    w.write(b"\n% half-written\n")
            return self.f.read(n)

    def fake_open(file, mode="r", *args, **kwargs):
        f = real_open(file, mode, *args, **kwargs)
        if Path(file) != path:
            return f
        opens.append(1)
        return Growing(f)
    monkeypatch.setattr(pdfpart, "open", fake_open, raising=False)
    assert dochash.part_state(path, "page-1") == expected and len(opens) == 2  # what's appended isn't a page
    opens.clear()
    times[0] = 99
    with pytest.raises(server.FileChanging):
        dochash.part_state(path, "page-1")
    assert server.content_hashes(["paper.pdf#page-1"], folder, changing=True)["paper.pdf#page-1"] == server.CHANGING


# ---------- saving, checking, the old links ----------

def test_remember_saves_a_section_a_sheet_and_a_page_and_a_resave_flags_nothing(folder, mems, monkeypatch):
    monkeypatch.chdir(folder)
    files = ["plan.docx#Pricing", "budget.xlsx#Q1", "paper.pdf#page-3"]
    assert server.remember("Prices start at 10 and go up in May.", files=files).startswith("Saved as m1.")
    saved = mems["m1"]["files"].split(",")
    assert [s.rsplit("@", 1)[0] for s in saved] == files
    assert all(s.rsplit("@", 1)[1].startswith("c1-") and len(s.rsplit("@", 1)[1]) == 15 for s in saved)
    docx(folder / "plan.docx", word=True)
    xlsx(folder / "budget.xlsx", excel=True)
    assert server.check_staleness("notes", folder) == [] and mems["m1"]["status"] == "active"
    docx(folder / "plan.docx", edited(PLAN, "We sell widgets.", "We sell gadgets."), word=True)  # another section
    assert server.check_staleness("notes", folder) == []
    docx(folder / "plan.docx", edited(PLAN, "Prices start at 10.", "Prices start at 12."), word=True)
    went = server.check_staleness("notes", folder)
    assert mems["m1"]["status"] == "stale" and "`Pricing` in plan.docx changed" in went[0]


def test_a_renamed_heading_reads_as_no_longer_in_the_file(folder, mems):
    mems["m1"] = {"status": "active", "text": "Prices start at 10.", "project": "notes",
                  "files": server.link_files(["plan.docx#Pricing"], folder)}
    docx(folder / "plan.docx", [item for item in PLAN if item[-1] not in ("Pricing", "pricing")])
    server.check_staleness("notes", folder)
    assert mems["m1"]["status"] == "stale" and mems["m1"]["reason"].startswith("`Pricing` is no longer in plan.docx")


def test_old_document_part_links_are_read_exactly_as_before(folder, mems):
    # Saved before parts of documents could be linked: the part was looked for in the decoded bytes, so "missing".
    # The file now has that heading, sheet and page, but the links are still read the old way: nothing flags.
    links = ["plan.docx#Pricing", "budget.xlsx#Q1", "paper.pdf#page-3"]
    for link in links:
        path, name = team.split_link(folder, link)
        old_way = team._section_print((folder / path).read_bytes().decode("utf-8", errors="replace"), name)
        assert old_way == "missing" == server.content_hashes([link], folder, like={link: "missing"})[link]
        assert server.content_hashes([link], folder)[link].startswith("c1-")  # a new link gets the part hash
    mems["m1"] = {"status": "active", "text": "Old links.", "project": "notes",
                  "files": ",".join(f"{link}@missing" for link in links)}
    assert server.check_staleness("notes", folder) == [] and mems["m1"]["status"] == "active"
    docx(folder / "plan.docx", edited(PLAN, "Prices start at 10.", "Prices start at 12."))
    assert server.check_staleness("notes", folder) == [] and mems["m1"]["status"] == "active"
    mem = team.Memory(name="old", path=folder / "old.md", meta={}, files=[(link, "missing") for link in links],
                      text="Old links.")
    assert team._changed(mem, folder) == []
    server.confirm("m1", folder)  # confirming gives them part hashes
    assert all(f.rsplit("@", 1)[1].startswith("c1-") for f in mems["m1"]["files"].split(","))


def test_team_add_and_mender_propose_refuse_the_same_way(repo, mems, monkeypatch):
    team.init(repo)
    for link, said in (("paper.pdf#page-2", "has no text (a scanned page?)"),
                       ("paper.pdf#page-9", "so it has no page 9"),
                       ("plan.docx#Nowhere", "has no heading \"Nowhere\""),
                       ("budget.xlsx#Q9", "has no sheet \"Q9\"")):
        with pytest.raises(team.TeamError) as e:
            team.add(repo, "A fact.", [link])
        assert said in str(e.value), link
        monkeypatch.chdir(repo)
        mems["m1"] = {"status": "stale", "text": "A fact.", "project": "shop",
                      "files": server.link_files(["plan.docx"], repo), "reason": f"plan.docx changed {server.FILE_CHANGE}"}
        reply = mender.propose("m1", "A new fact.", "edited", False, "test", [link], repo)
        assert reply.startswith("Not saved:") and said in reply, link
    mem = team.add(repo, "Prices start at 10.", ["plan.docx#Pricing", "budget.xlsx#Q1", "paper.pdf#page-1"])
    assert [link for link, _ in mem.files] == ["plan.docx#Pricing", "budget.xlsx#Q1", "paper.pdf#page-1"]
    assert all(fp.startswith("c1-") for _, fp in mem.files)
    docx(repo / "plan.docx", word=True)
    assert team.changed(team.find(repo, mem.name), repo) == []
    xlsx(repo / "budget.xlsx", [("Q1", "visible", {"A1": "Revenue", "B1": 99})])
    assert team.changed(team.find(repo, mem.name), repo) == ["`Q1` in budget.xlsx changed"]


def test_a_moved_document_part_is_found_by_its_hash(folder, mems):
    saved = team._now(folder, "plan.docx#Pricing")
    (folder / "docs").mkdir()
    os.replace(folder / "plan.docx", folder / "docs" / "plan-final.docx")
    assert team.moved_to(folder, "plan.docx#Pricing", saved) == "docs/plan-final.docx#Pricing"
    page = team._now(folder, "paper.pdf#page-3")
    os.replace(folder / "paper.pdf", folder / "docs" / "paper-v2.pdf")
    assert team.moved_to(folder, "paper.pdf#page-3", page) == "docs/paper-v2.pdf#page-3"


def test_a_pdf_that_couldnt_be_read_just_now_isnt_remembered_as_not_moved(folder, monkeypatch):
    monkeypatch.setattr(team, "_PART_MOVES", {})
    page = team._now(folder, "paper.pdf#page-3")
    os.replace(folder / "paper.pdf", folder / "paper-v2.pdf")
    monkeypatch.setattr(server, "_hashes", {})
    monkeypatch.setattr(pdfpart, "SECONDS", 0.01)  # every read runs out of time (pdfpart.Busy)
    assert team.moved_to(folder, "paper.pdf#page-3", page) is None
    monkeypatch.setattr(pdfpart, "SECONDS", 10.0)  # no file changed since: the search wasn't kept as a miss
    assert team.moved_to(folder, "paper.pdf#page-3", page) == "paper-v2.pdf#page-3"
    monkeypatch.setattr(server, "_hashes", {})
    monkeypatch.setattr(pdfpart, "SECONDS", 0.01)  # a kept hit that can't be read just now isn't found...
    assert team.moved_to(folder, "paper.pdf#page-3", page) is None
    monkeypatch.setattr(pdfpart, "SECONDS", 10.0)  # ...nor forgotten
    assert team.moved_to(folder, "paper.pdf#page-3", page) == "paper-v2.pdf#page-3"


def _edit_part(repo, kind):
    if kind == "section":
        docx(repo / "plan.docx", edited(PLAN, "Prices start at 10.", "Prices start at 12."))
    elif kind == "sheet":
        xlsx(repo / "budget.xlsx", [("Q1", "visible", {"A1": "Revenue", "B1": 150, "B2": ("f", "B1*Rate", 110)}),
                                    ("Q2", "visible", {"A1": "Revenue", "B1": 120}),
                                    ("Notes", "hidden", {"A1": "Draft numbers"})])
    else:
        pdf(repo / "paper.pdf", [text_page("Introduction to widgets"), IMAGE_PAGE, text_page("Prices go up in June")])


DOCUMENT_PART_CASES = pytest.mark.parametrize("link, kind, label", [
    ("plan.docx#Pricing", "section", "section “Pricing” in plan.docx changed (Word document, not compared)"),
    ("budget.xlsx#Q1", "sheet", "sheet “Q1” in budget.xlsx changed (Excel workbook, not compared)"),
    ("paper.pdf#page-3", "page", "page 3 in paper.pdf changed (PDF, not compared)"),
], ids=["word-section", "excel-sheet", "pdf-page"])


@DOCUMENT_PART_CASES
def test_mender_rules_dont_compare_a_document_part(repo, mems, link, kind, label):
    # The evidence names the part and the kind of document, not "binary file" (2026-12-07)
    memory = {"id": "m1", "status": "stale", "text": "Prices start at 10.",
              "files": server.link_files([link], repo)}
    _edit_part(repo, kind)
    git(repo, "commit", "-qam", "two")
    assert mender.draft_with_rules(mender.personal_as_memory(repo, memory), repo) is None
    assert mender.change_evidence(mender.personal_as_memory(repo, memory), repo) == [
        {"kind": "file", "label": label, "detail": ""}]


@DOCUMENT_PART_CASES
def test_list_stale_names_a_changed_document_part(repo, mems, monkeypatch, link, kind, label):
    monkeypatch.setattr(mender, "enabled", lambda: True)
    mems["m1"] = {"status": "stale", "text": "Prices start at 10.", "project": "notes",
                  "files": server.link_files([link], repo), "reason": f"{link} changed {server.FILE_CHANGE}"}
    _edit_part(repo, kind)
    git(repo, "commit", "-qam", "two")
    out = mender.describe_stale("notes", repo)
    assert f"  {label}: read it as it is now." in out
    assert "binary" not in out


def test_a_whole_document_still_reads_as_a_binary_file(repo, mems):
    memory = {"id": "m1", "status": "stale", "text": "Prices start at 10.",
              "files": server.link_files(["plan.docx"], repo)}
    _edit_part(repo, "section")
    git(repo, "commit", "-qam", "two")
    assert mender.change_evidence(memory, repo) == [
        {"kind": "file", "label": "plan.docx changed (binary file, not compared)", "detail": ""}]


@DOCUMENT_PART_CASES
def test_list_stale_names_a_changed_document_part_of_a_team_memory(repo, link, kind, label):
    team.init(repo)
    mem = team.add(repo, "Prices start at 10.", [link])
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "memory")
    _edit_part(repo, kind)
    git(repo, "commit", "-qam", "two")
    out = mender.describe_team_stale("notes", repo)
    assert mem.id in out and f"  {label}: read it as it is now." in out
    assert "binary" not in out


def test_the_evidence_names_the_part_of_a_moved_document(repo, mems):
    memory = mender.personal_as_memory(repo, {"id": "m1", "status": "stale", "text": "Prices start at 10.",
                                              "files": server.link_files(["plan.docx#Pricing"], repo)})
    (repo / "docs").mkdir()
    git(repo, "mv", "plan.docx", "docs/offer.docx")  # staged, so git's rename detection finds it
    assert mender.change_evidence(memory, repo) == [
        {"kind": "file", "label": "plan.docx moved to docs/offer.docx", "detail": ""},
        {"kind": "file", "label": "section “Pricing” in docs/offer.docx changed (Word document, not compared)",
         "detail": ""}]


def test_the_stale_reason_names_a_pdf_page_like_the_evidence(folder):
    # "page 3 in paper.pdf", as Mender's evidence says it; other parts keep their name in backticks
    assert team.describe("paper.pdf#page-3", folder) == "page 3 in paper.pdf"
    assert team.describe("paper.pdf#Intro", folder) == "`Intro` in paper.pdf"
    assert team.describe("plan.docx#Pricing", folder) == "`Pricing` in plan.docx"
    assert team.describe("README.md#Intro", folder) == "`Intro` in README.md"
    assert server.what_happened("paper.pdf#page-3", "c1-x", "c1-y", folder) == "page 3 in paper.pdf changed"
    assert server.shown_link("paper.pdf#page-3", folder) == "page 3 in paper.pdf"


def test_a_gone_pdf_page_reads_page_n_everywhere(folder, repo):
    # server.what_happened (personal), team._changed (team) and mender._refuse_gone_parts all say "page N"
    assert server.what_happened("paper.pdf#page-9", "c1-x", "missing", folder) == "page 9 is no longer in paper.pdf"
    assert server.what_happened("plan.docx#Gone", "c1-x", "missing", folder) == "`Gone` is no longer in plan.docx"
    with pytest.raises(mender.Refused) as refused:
        mender._refuse_gone_parts(["paper.pdf#page-9", "plan.docx#Gone"], folder)
    assert str(refused.value).startswith(
        "page 9 is no longer in paper.pdf and `Gone` is no longer in plan.docx, so this can't be confirmed")
    team.init(repo)
    mem = team.add(repo, "Prices go up in May.", ["paper.pdf#page-3"])
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "memory")
    pdf(repo / "paper.pdf", [text_page("Introduction to widgets")])  # page 3 is gone
    assert "page 3 is no longer in paper.pdf" in team.changed(mem, repo)


def test_the_pull_request_check_compares_document_parts(repo):
    team.init(repo)
    team.add(repo, "Prices start at 10.", ["plan.docx#Pricing"])
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "memory")
    git(repo, "checkout", "-qb", "work")
    docx(repo / "plan.docx", edited(PLAN, "We sell widgets.", "We sell gadgets."), word=True)
    assert team.pr_check(repo, "main" if _has(repo, "main") else "master") == []
    docx(repo / "plan.docx", edited(PLAN, "Prices start at 10.", "Prices start at 12."), word=True)
    found = team.pr_check(repo, "main" if _has(repo, "main") else "master")
    assert [f["why"] for f in found] == [["`Pricing` in `plan.docx` changed"]]


def _has(repo, branch) -> bool:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", branch],
                          capture_output=True).returncode == 0


# ---------- the dashboard ----------

def test_the_dashboard_lists_document_parts_and_labels_them(folder, monkeypatch):
    monkeypatch.setattr(ui, "repo_for", lambda project: folder if project == "notes" else None)
    word = ui.api_parts({"project": "notes", "path": "plan.docx"}, {})
    assert word["has_parts"] and word["message"] == ""
    assert [(p["name"], p["level"]) for p in word["parts"]] == [("Scope", 1), ("Pricing", 1), ("Discounts", 2),
                                                                ("Support", 1)]
    excel = ui.api_parts({"project": "notes", "path": "budget.xlsx"}, {})
    assert [p["name"] for p in excel["parts"]] == ["Q1", "Q2", "Notes"]
    paper = ui.api_parts({"project": "notes", "path": "paper.pdf"}, {})
    assert [p["name"] for p in paper["parts"]] == ["page-1", "page-3"]
    shown = ui._files("plan.docx#Pricing@c1-aaaaaaaaaaaa,budget.xlsx#Q1@c1-bbbbbbbbbbbb,paper.pdf#page-3@c1-c"
                      ",paper.pdf#Intro@missing", folder)
    assert [(f["name"], f["kind"], f["part"], f["part_kind"]) for f in shown] == [
        ("plan.docx", "Word document", "Pricing", "section"), ("budget.xlsx", "Excel workbook", "Q1", "sheet"),
        ("paper.pdf", "PDF", "page-3", "page"), ("paper.pdf", "PDF", "Intro", "part")]


def test_the_dashboard_says_why_a_document_has_no_parts(folder, monkeypatch):
    monkeypatch.setattr(ui, "repo_for", lambda project: folder if project == "notes" else None)
    docx(folder / "flat.docx", [("p", "No headings here.")])
    pdf(folder / "scan.pdf", [IMAGE_PAGE])
    xlsx(folder / "odd.xlsx", [("A#B", "visible", {})])
    assert ui.api_parts({"project": "notes", "path": "flat.docx"}, {})["message"].startswith(
        "flat.docx has no headings, so it's linked as a whole file.")
    assert ui.api_parts({"project": "notes", "path": "scan.pdf"}, {})["message"] == (
        "scan.pdf has no pages with text (a scanned page has none), so it's linked as a whole file.")
    assert ui.api_parts({"project": "notes", "path": "odd.xlsx"}, {})["message"].startswith("odd.xlsx has no sheets")


def test_a_dashboard_note_links_a_section_and_refuses_a_scanned_page(folder, monkeypatch, mems):
    monkeypatch.setattr(ui, "repo_for", lambda project: folder if project == "notes" else None)
    assert ui._note_links(folder, ["plan.docx#Pricing", "paper.pdf#page-1"]) == ["plan.docx#Pricing",
                                                                                  "paper.pdf#page-1"]
    with pytest.raises(ui.ApiError) as e:
        ui._note_links(folder, ["paper.pdf#page-2"])
    assert str(e.value) == "Not saved: page 2 of paper.pdf has no text (a scanned page?): link the whole file (paper.pdf)."


def test_part_kinds_of_documents_take_no_reading(folder, monkeypatch):
    monkeypatch.setattr(dochash, "part_state", lambda *a, **k: pytest.fail("read a document to label a link"))
    shown = ui.describe_link("plan.docx#Pricing", folder)
    assert shown["part_kind"] == "section"


def test_what_ai_tools_and_people_are_told_says_documents_have_parts():
    told = server.remember.__doc__
    assert "aren't supported" not in told and "plan.docx#Pricing" in told and "paper.pdf#page-3" in told
    page = (Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")
    assert "For a text file you can link only one part" not in page and "an Excel sheet or a PDF page" in page
    pyproject = (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert "pdfpart.PYPDF" not in pyproject and not hasattr(pdfpart, "PYPDF")
