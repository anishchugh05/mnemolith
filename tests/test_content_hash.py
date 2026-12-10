"""Whole .docx and .xlsx files hashed by what they say (dochash), so saving one again without edits doesn't flag
its memories, for personal and team memories and the moved-file search; old byte hashes keep working.

The documents are made up here with zipfile, in the shapes Word and Excel write (a "re-save" changes what the
research saw Word and Excel change: properties, settings, theme, styles, member order, rsids, run splits, a DATE
field turned from fldSimple into fldChar with a new result, Excel's shared strings, calcChain and NOW()'s cached
value). No engine, no Java, no network: the engine is an in-memory stand-in and config.HOME is a tmp folder.
Run with `python -m pytest tests`.
"""
import builtins
import os
import struct
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from mnemolith import config, dochash, mender, server, team, ui

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
PR = "http://schemas.openxmlformats.org/package/2006/relationships"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))


def zipit(path: Path, members: dict, order=None, method=zipfile.ZIP_DEFLATED) -> Path:
    with zipfile.ZipFile(path, "w", method) as z:
        for name in order or members:
            data = members[name]
            z.writestr(name, data.encode() if isinstance(data, str) else data)
    return path


def rels(*items) -> str:
    external = ' TargetMode="External"'
    return f'<Relationships xmlns="{PR}">' + "".join(
        f'<Relationship Id="{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{t}" '
        f'Target="{target}"' + (external if t == "hyperlink" else "") + "/>"
        for i, t, target in items) + "</Relationships>"


def para(*runs, rsid="") -> str:
    attr = f' w:rsidR="{rsid}"' if rsid else ""
    return f"<w:p{attr}>" + "".join(runs) + "</w:p>"


def run(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def docx(path: Path, saved_by_word: bool = False, text: str = "Hello world", image: bytes = PNG,
         link: str = "https://example.com/a", comment: str = "Check the numbers", date_format: str = "yyyy-MM-dd",
         extra_body: str = "", header: str = "Draft") -> Path:
    """A made-up Word file as a library writes it, or (saved_by_word) as Word writes the same document back
    after a save with no edits."""
    if saved_by_word:  # the text split into other runs, rsids and proofing marks, the field as fldChar
        body_text = para(run(text[:3]), "<w:proofErr w:type=\"spellStart\"/>", run(text[3:]), rsid="00AB12CD")
        field = para(run("Printed on: "), '<w:r><w:fldChar w:fldCharType="begin"/></w:r>',
                     f'<w:r><w:instrText xml:space="preserve"> DATE  \\@ "{date_format}"</w:instrText></w:r>',
                     '<w:r><w:instrText xml:space="preserve">  </w:instrText></w:r>',
                     '<w:r><w:fldChar w:fldCharType="separate"/></w:r>', run("2026-12-05"),
                     '<w:r><w:fldChar w:fldCharType="end"/></w:r>', rsid="00AB12CD")
        ids = {"link": "rId9", "img": "rId12", "head": "rId4"}
        names = {"img": "media/image2.png", "head": "header2.xml"}
        tail = "<w:p/>"  # Word adds an empty paragraph here
    else:
        body_text = para(run(text))
        field = para(run("Printed on: "), f'<w:fldSimple w:instr=" DATE \\@ &quot;{date_format}&quot; ">'
                     + run("2001-01-01") + "</w:fldSimple>")
        ids = {"link": "rIdLink", "img": "rIdImg", "head": "rIdH"}
        names = {"img": "media/image1.png", "head": "header1.xml"}
        tail = ""
    box = ('<w:p><w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><w:txbxContent>'
           + para(run("BOX")) + '</w:txbxContent></w:drawing></mc:Choice><mc:Fallback><w:pict><w:txbxContent>'
           + para(run("BOX")) + "</w:txbxContent></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>")
    document = (f'<w:document xmlns:w="{W}" xmlns:r="{R}" xmlns:mc="{MC}"><w:body>'
                + para(run("Scope")) + body_text + field
                + "<w:tbl><w:tr><w:tc>" + para(run("cell 1")) + "</w:tc><w:tc>" + para(run("42"))
                + "</w:tc></w:tr></w:tbl>"
                + f'<w:p><w:hyperlink r:id="{ids["link"]}">' + run("site") + "</w:hyperlink></w:p>"
                + box + f'<w:p><w:r><w:drawing><blip r:embed="{ids["img"]}"/></w:drawing></w:r></w:p>'
                + extra_body + tail + "<w:sectPr/></w:body></w:document>")
    members = {
        "[Content_Types].xml": "<Types>" + ("<Default Extension='png'/>" * (2 if saved_by_word else 1)) + "</Types>",
        "_rels/.rels": rels(("rId1", "officeDocument", "word/document.xml")),
        "docProps/core.xml": f"<cp>{'2026-12-05T17:47:35Z Anish' if saved_by_word else '2001-01-01T00:00:00Z'}</cp>",
        "docProps/app.xml": f"<Properties>{'Microsoft Office Word' if saved_by_word else 'python-docx'}</Properties>",
        "word/document.xml": document,
        "word/styles.xml": f'<w:styles xmlns:w="{W}">{"<w:docDefaults/>" if saved_by_word else ""}</w:styles>',
        "word/settings.xml": f'<w:settings xmlns:w="{W}">{"<w:rsids/>" if saved_by_word else ""}</w:settings>',
        "word/theme/theme1.xml": f"<theme>{'Office 2026' if saved_by_word else 'Office'}</theme>",
        "word/_rels/document.xml.rels": rels((ids["link"], "hyperlink", link), (ids["img"], "image", names["img"]),
                                             (ids["head"], "header", names["head"])),
        "word/" + names["img"]: image,
        "word/" + names["head"]: f'<w:hdr xmlns:w="{W}">' + para(run(header)) + "</w:hdr>",
        "word/comments.xml": f'<w:comments xmlns:w="{W}"><w:comment w:id="0">' + para(run(comment))
                             + "</w:comment></w:comments>",
    }
    if saved_by_word:  # a footnotes part with only Word's separators, and a thumbnail
        members["word/footnotes.xml"] = (f'<w:footnotes xmlns:w="{W}"><w:footnote w:type="separator" w:id="-1">'
                                         "<w:p><w:r><w:separator/></w:r></w:p></w:footnote></w:footnotes>")
        members["docProps/thumbnail.jpeg"] = b"\xff\xd8thumb"
    order = list(reversed(list(members))) if saved_by_word else None
    return zipit(path, members, order)


def xlsx(path: Path, saved_by_excel: bool = False, b1: str = "20", data_name: str = "Data",
         now_value: str = "46361.742714467589", formula: str = "B1*2") -> Path:
    """A made-up Excel file as a library writes it (inline strings, no cached formula results), or (saved_by_excel)
    as Excel writes it back: shared strings, cached results, calcChain, other part names and ids."""
    wb = (f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets>'
          f'<sheet name="{data_name}" sheetId="{3 if saved_by_excel else 1}" r:id="{"rId3" if saved_by_excel else "rId1"}"/>'
          f'<sheet name="Clock" sheetId="{4 if saved_by_excel else 2}" r:id="{"rId4" if saved_by_excel else "rId2"}"/>'
          "</sheets></workbook>")
    if saved_by_excel:
        data = (f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c>'
                f'<c r="B1"><v>{b1}.0</v></c><c r="C1" s="3"/></row>'
                f'<row r="2"><c r="A2" t="s"><v>1</v></c><c r="B2"><f>{formula}</f><v>40</v></c></row>'
                "</sheetData></worksheet>")
        members = {
            "xl/workbook.xml": wb,
            "xl/_rels/workbook.xml.rels": rels(("rId3", "worksheet", "/xl/worksheets/sheet2.xml"),
                                               ("rId4", "worksheet", "worksheets/sheet1.xml"),
                                               ("rId5", "sharedStrings", "sharedStrings.xml")),
            "xl/worksheets/sheet2.xml": data,
            "xl/worksheets/sheet1.xml": (f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1">'
                                         f'<f ca="1">NOW()</f><v>{now_value}</v></c></row></sheetData></worksheet>'),
            "xl/sharedStrings.xml": (f'<sst xmlns="{S}"><si><t>Name</t><rPh sb="0" eb="1"><t>ネーム</t></rPh></si>'
                                     "<si><r><t>To</t></r><r><t>tal</t></r></si></sst>"),
            "xl/calcChain.xml": f'<calcChain xmlns="{S}"><c r="B2" i="3"/></calcChain>',
            "xl/styles.xml": "<styleSheet>excel</styleSheet>",
            "docProps/core.xml": "<cp>2026-12-05T22:49:31Z</cp>",
        }
        return zipit(path, members, list(reversed(list(members))))
    data = (f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Name</t></is></c>'
            f'<c r="B1" t="n"><v>{b1}</v></c></row>'
            f'<row r="2"><c r="A2" t="inlineStr"><is><t>Total</t></is></c><c r="B2"><f>{formula}</f><v></v></c></row>'
            "</sheetData></worksheet>")
    return zipit(path, {
        "xl/workbook.xml": wb,
        "xl/_rels/workbook.xml.rels": rels(("rId1", "worksheet", "worksheets/sheet1.xml"),
                                           ("rId2", "worksheet", "worksheets/sheet2.xml")),
        "xl/worksheets/sheet1.xml": data,
        "xl/worksheets/sheet2.xml": (f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1">'
                                     f'<f ca="1">NOW()</f><v>{now_value}</v></c></row></sheetData></worksheet>'),
        "xl/styles.xml": "<styleSheet>openpyxl</styleSheet>",
        "docProps/core.xml": "<cp>2026-12-05T22:44:07Z</cp>",
    })


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    monkeypatch.setattr(team, "_vectors", None)
    root = tmp_path / "work"
    root.mkdir()
    return root


@pytest.fixture
def engine(monkeypatch):
    """An in-memory stand-in for the engine's memory commands, with each memory's history."""
    mems = {}

    def run_(*args):
        cmd = args[0]
        if cmd == "MEM.LIST":
            want = args[args.index("STATUS") + 1] if "STATUS" in args else "active"
            return [(m, d["status"], d["files"], d["text"]) for m, d in mems.items() if want in ("any", d["status"])]
        if cmd == "MEM.GET":
            d = mems.get(args[1])
            return None if d is None else [x for k, v in dict(d, id=args[1]).items() if k != "history"
                                           for x in (k, v)]
        if cmd == "MEM.STATUS":
            mems[args[1]].update(status=args[2], reason=args[4])
            mems[args[1]].setdefault("history", []).append(("status", args[2], args[4]))
            return "OK"
        if cmd == "MEM.FILES":
            mems[args[1]]["files"] = args[2]
            mems[args[1]].setdefault("history", []).append(("re-linked", args[2], args[4] if len(args) > 4 else ""))
            return "OK"
        raise AssertionError(args)

    monkeypatch.setattr(server, "run", run_)
    return mems


def saved_by_head(path: Path) -> str:
    """The hash this file's link was saved with before content hashes: its git blob hash, as HEAD's link_files."""
    return server.blob_hash(path)


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True, encoding="utf-8").stdout


def git_repo(root: Path) -> None:
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")


# ---------- the hash itself ----------

def test_a_word_re_save_without_edits_keeps_the_hash(home):
    a, b = docx(home / "a.docx"), docx(home / "b.docx", saved_by_word=True)
    assert a.read_bytes() != b.read_bytes()
    assert dochash.digest(a) == dochash.digest(b) != ""
    assert server.file_hash(a) == server.file_hash(b) == dochash.MARK + dochash.digest(a)
    assert len(server.file_hash(a)) == 3 + 40 and len(team._file_print(a)) == 3 + 12
    assert team._file_print(a) == team._file_print(b) == server.file_hash(a)[:15]


def test_an_excel_re_save_without_edits_keeps_the_hash(home):
    a, b = xlsx(home / "a.xlsx"), xlsx(home / "b.xlsx", saved_by_excel=True, now_value="46362.01")
    assert dochash.digest(a) == dochash.digest(b) != ""


def test_only_a_volatile_cells_cached_value_changing_keeps_the_hash(home):
    a = xlsx(home / "a.xlsx", saved_by_excel=True, now_value="46361.742714467589")
    b = xlsx(home / "b.xlsx", saved_by_excel=True, now_value="46361.743637615742")
    assert a.read_bytes() != b.read_bytes() and dochash.digest(a) == dochash.digest(b)


@pytest.mark.parametrize("edit", [
    dict(text="Hello there"),                   # a text edit
    dict(image=PNG + b"other"),                 # a replaced picture
    dict(link="https://example.com/b"),         # a hyperlink's target
    dict(comment="Check the totals"),           # a comment
    dict(date_format="dd/MM/yyyy"),             # a field's instruction
    dict(extra_body=para(run("A new line"))),   # a new paragraph
    dict(header="Final"),                      # a header
])
def test_a_real_word_edit_changes_the_hash(home, edit):
    before = dochash.digest(docx(home / "a.docx"))
    assert dochash.digest(docx(home / "b.docx", **edit)) != before
    assert dochash.digest(docx(home / "c.docx", saved_by_word=True, **edit)) != before


@pytest.mark.parametrize("edit", [dict(b1="21"), dict(data_name="Data 2"), dict(formula="B1*3")])
def test_a_real_excel_edit_changes_the_hash(home, edit):  # a cell value, a sheet's name, a formula
    before = dochash.digest(xlsx(home / "a.xlsx"))
    assert dochash.digest(xlsx(home / "b.xlsx", **edit)) != before
    assert dochash.digest(xlsx(home / "c.xlsx", saved_by_excel=True, **edit)) != before


def test_a_field_inside_a_table_of_contents_result_doesnt_count(home):
    def toc(bookmark):
        return para('<w:r><w:fldChar w:fldCharType="begin"/></w:r>', '<w:r><w:instrText> TOC \\o "1-3" </w:instrText></w:r>',
                    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>', run("Scope"),
                    '<w:r><w:fldChar w:fldCharType="begin"/></w:r>',
                    f'<w:r><w:instrText> PAGEREF {bookmark} \\h </w:instrText></w:r>',
                    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>', run("1"),
                    '<w:r><w:fldChar w:fldCharType="end"/></w:r>', '<w:r><w:fldChar w:fldCharType="end"/></w:r>')
    a = dochash.digest(docx(home / "a.docx", extra_body=toc("_Toc111")))
    assert a == dochash.digest(docx(home / "b.docx", extra_body=toc("_Toc999")))  # Word renumbers these
    assert a != dochash.digest(docx(home / "c.docx"))  # the TOC field itself counts


def book(path: Path, cells: str, before: str = "", extra: dict = None) -> Path:
    """A one-sheet Excel file with these cells (`before`: what comes before sheetData, such as <cols>)."""
    return zipit(path, dict({
        "xl/workbook.xml": f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets><sheet name="A" r:id="r1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": rels(("r1", "worksheet", "worksheets/s.xml")),
        "xl/worksheets/s.xml": f'<worksheet xmlns="{S}">{before}<sheetData><row r="1">{cells}</row></sheetData></worksheet>',
    }, **(extra or {})))


def test_what_the_readme_says_flags_nothing_flags_nothing(home):
    """README, "So these edits flag nothing": formatting, number formats, hidden columns, Excel notes and a formula's
    last result; and a Word field's shown text (the re-save tests: 2001-01-01 against 2026-12-05)."""
    plain = dochash.digest(docx(home / "a.docx", extra_body=para(run("x"))))
    bold = '<w:r><w:rPr><w:b/><w:color w:val="FF0000"/></w:rPr><w:t>x</w:t></w:r>'
    assert dochash.digest(docx(home / "b.docx", extra_body=para(bold))) == plain
    cells = '<c r="A1"><v>0.5</v></c><c r="B1"><f>A1*2</f><v>1</v></c>'
    base = dochash.digest(book(home / "a.xlsx", cells))
    assert base and dochash.digest(book(home / "b.xlsx", cells.replace('r="A1"', 'r="A1" s="7"'))) == base  # 50%
    assert dochash.digest(book(home / "c.xlsx", cells, before='<cols><col min="1" max="1" hidden="1"/></cols>')) == base
    assert dochash.digest(book(home / "d.xlsx", cells, extra={"xl/comments1.xml": "<comments>a note</comments>"})) == base
    assert dochash.digest(book(home / "e.xlsx", cells.replace("<v>1</v>", "<v>99</v>"))) == base
    assert dochash.digest(book(home / "f.xlsx", cells.replace("0.5", "0.6"))) != base


# ---------- when it can't be read: the byte hash, the same way every time ----------

def fallback(path: Path) -> None:
    assert dochash.digest(path) == dochash.digest(path) == ""
    assert server.file_hash(path) == server.blob_hash(path) == saved_by_head(path)
    assert team._file_print(path) == team.fingerprint(path)


def test_an_encrypted_office_file_or_not_a_zip_is_byte_hashed(home):
    (home / "locked.docx").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + os.urandom(3000))  # an OLE file
    fallback(home / "locked.docx")
    (home / "empty.xlsx").write_bytes(b"")
    fallback(home / "empty.xlsx")


def test_a_damaged_zip_is_byte_hashed(home):
    good = docx(home / "good.docx").read_bytes()
    (home / "cut.docx").write_bytes(good[: len(good) // 2])
    fallback(home / "cut.docx")
    data = bytearray(good)
    at = data.find(b"word/document.xml") + 40  # damage the compressed data of one member
    data[at:at + 20] = b"\0" * 20
    (home / "bad.docx").write_bytes(bytes(data))
    fallback(home / "bad.docx")


def test_a_zip_that_isnt_word_or_excel_inside_is_byte_hashed(home):
    zipit(home / "other.docx", {"hello.txt": "hi"})
    fallback(home / "other.docx")


def test_a_zip_bomb_is_byte_hashed_without_unzipping_it_all(home, monkeypatch):
    monkeypatch.setattr(dochash, "MAX_UNZIPPED", 200_000)  # 200 MB in real use; the bomb is built small
    zipit(home / "bomb.docx", {"word/document.xml": f'<w:document xmlns:w="{W}"/>', "word/media/x.bin": b"\0" * 300_000})
    assert (home / "bomb.docx").stat().st_size < 5_000
    fallback(home / "bomb.docx")
    read = []
    real = dochash._Unzip.chunks

    def counted(self, name):
        for chunk in real(self, name):
            read.append(len(chunk))
            yield chunk
    monkeypatch.setattr(dochash._Unzip, "chunks", counted)
    # a zip whose directory under-states its size is stopped by counting what's unzipped
    monkeypatch.setattr(zipfile.ZipFile, "infolist", lambda self: [
        type("I", (), {"file_size": 1, "filename": i.filename, "compress_type": i.compress_type})() for i in self.filelist])
    assert dochash.digest(home / "bomb.docx") == ""
    assert sum(read) <= 200_000  # the read that went over the cap was the last


def test_too_much_xml_or_too_many_members_is_byte_hashed(home, monkeypatch):
    path = docx(home / "a.docx")
    assert dochash.digest(path)
    with monkeypatch.context() as m:
        m.setattr(dochash, "MAX_XML", 500)
        fallback(path)
    with monkeypatch.context() as m:
        m.setattr(dochash, "MAX_MEMBERS", 3)
        fallback(path)


def billion_laughs() -> str:
    lol = "".join(f'<!ENTITY lol{i} "' + f"&lol{i - 1};" * 10 + '">' for i in range(1, 10))
    return f'<?xml version="1.0"?><!DOCTYPE w:document [<!ENTITY lol0 "lol">{lol}]><w:document xmlns:w="{W}"><w:body>' \
           + para(run("&lol9;")) + "</w:body></w:document>"


@pytest.mark.parametrize("chunk", [1 << 16, 5])  # 5: "<!DOCTYPE" is cut across reads
def test_xml_with_a_dtd_is_refused_before_any_entity_is_expanded(home, monkeypatch, chunk):
    monkeypatch.setattr(dochash, "CHUNK", chunk)
    zipit(home / "lol.docx", {"word/document.xml": billion_laughs()})
    started = time.monotonic()
    fallback(home / "lol.docx")
    assert time.monotonic() - started < 2
    fed = []
    real = dochash.ET.XMLPullParser.feed
    monkeypatch.setattr(dochash.ET.XMLPullParser, "feed", lambda self, data: (fed.append(data), real(self, data))[1])
    dochash.digest(home / "lol.docx")
    assert b"<!ENTITY" not in b"".join(fed)  # the parser never saw a declaration


def test_utf16_xml_is_refused(home):
    xml = f'<w:document xmlns:w="{W}"><w:body>{para(run("hi"))}</w:body></w:document>'
    zipit(home / "u16.docx", {"word/document.xml": xml.encode("utf-16")})
    fallback(home / "u16.docx")


def test_elements_are_cleared_as_they_end(home, monkeypatch):
    monkeypatch.setattr(dochash, "CHUNK", 256)
    rows = "".join(f'<row r="{r}"><c r="A{r}"><v>{r}</v></c></row>' for r in range(1, 3000))
    zipit(home / "big.xlsx", {"xl/workbook.xml": f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets><sheet name="A" r:id="r1"/></sheets></workbook>',
                              "xl/_rels/workbook.xml.rels": rels(("r1", "worksheet", "worksheets/s.xml")),
                              "xl/worksheets/s.xml": f'<worksheet xmlns="{S}"><sheetData>{rows}</sheetData></worksheet>'})
    widest = []
    real = dochash._cleared

    def watch(events, open_):
        for event, elem in real(events, open_):
            widest.append(max((len(e) for e in open_), default=0))
            yield event, elem
    monkeypatch.setattr(dochash, "_cleared", watch)
    assert dochash.digest(home / "big.xlsx")
    # an open element holds at most the children one 256-byte read parsed (a row is 40+ bytes), not 3,000 rows
    assert max(widest) <= 8


# ---------- contracts: stop, ReadLimit, FileChanging, stat_cached ----------

def test_stop_is_asked_between_chunks(home, monkeypatch):
    monkeypatch.setattr(dochash, "CHUNK", 64)
    path = docx(home / "a.docx")
    asked = []
    with pytest.raises(server.OutOfTime):
        dochash.digest(path, stop=lambda: asked.append(1) or len(asked) > 3)
    assert len(asked) == 4


def test_a_search_is_charged_every_unzipped_byte(home):
    path = docx(home / "a.docx")
    unzipped = sum(i.file_size for i in zipfile.ZipFile(path).infolist()
                   if i.filename.startswith("word/") and not i.filename.startswith(("word/theme", "word/styles", "word/settings")))
    budget = team.SearchBudget()
    before = budget.big_bytes
    dochash.digest(path, stop=budget.read_limit(path.stat().st_size))  # the file's own size is free, as for blob_hash
    assert before - budget.big_bytes == unzipped
    budget.big_bytes = 10
    with pytest.raises(server.FileChanging):  # no room: a search skips it, as it skips a file being written
        dochash.digest(path, stop=budget.read_limit(path.stat().st_size))
    assert team.same_contents(home, ["a.docx"], "c1-x", server.file_hash, budget) is None


def writing(monkeypatch, path: Path, times: int) -> list:
    """Stands in a writer for `path` during its first `times` reads by dochash: each read appends to it after
    the zip's directory was read. Returns the list of opens."""
    opens = []
    real_open = builtins.open

    class Growing:
        def __init__(self, f):
            self.f, self.reads = f, 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def __getattr__(self, name):
            return getattr(self.f, name)

        def read(self, n=-1):
            self.reads += 1
            if self.reads == 3 and len(opens) <= times:
                with real_open(path, "ab") as w:
                    w.write(b"half-written")
            return self.f.read(n)

    def fake_open(file, mode="r", *args, **kwargs):
        f = real_open(file, mode, *args, **kwargs)
        if Path(file) != path:
            return f
        opens.append(file)
        return Growing(f)

    monkeypatch.setattr(dochash, "open", fake_open, raising=False)
    return opens


def test_a_zip_caught_mid_write_is_read_again(home, monkeypatch):
    path = docx(home / "a.docx")
    expected = dochash.digest(path)
    opens = writing(monkeypatch, path, times=1)
    assert dochash.digest(path) == expected and len(opens) == 2  # trailing bytes after a zip don't change it


def test_a_zip_that_keeps_changing_raises_file_changing_and_isnt_cached(home, monkeypatch):
    path = docx(home / "a.docx")
    old = time.time() - 60
    os.utime(path, (old, old))
    monkeypatch.setattr(server, "CACHE_SETTLE_SECONDS", -1e9)
    monkeypatch.setattr(server, "_hashes", {})
    opens = writing(monkeypatch, path, times=99)
    with pytest.raises(server.FileChanging):
        dochash.digest(path)
    assert len(opens) == server.HASH_ATTEMPTS and server._hashes == {}
    assert server.content_hashes(["a.docx"], home, changing=True) == {"a.docx": server.CHANGING}


def test_a_document_hash_is_cached_whatever_its_size(home, monkeypatch):
    path = docx(home / "a.docx")
    assert path.stat().st_size < server.CACHE_MIN_SIZE
    old = time.time() - 60
    os.utime(path, (old, old))
    monkeypatch.setattr(server, "CACHE_SETTLE_SECONDS", -1e9)
    monkeypatch.setattr(server, "_hashes", {})
    calls = []
    real = dochash._settled
    monkeypatch.setattr(dochash, "_settled", lambda p, stop=None: calls.append(p) or real(p, stop))
    assert dochash.digest(path) == dochash.digest(path) and len(calls) == 1


# ---------- personal memories ----------

def test_new_links_get_the_content_hash_and_a_re_save_doesnt_flag(home, engine):
    docx(home / "plan.docx")
    xlsx(home / "budget.xlsx")
    engine["m1"] = {"status": "active", "text": "The plan is in plan.docx", "files": server.link_files(["plan.docx", "budget.xlsx"], home)}
    assert all(f.split("@")[1].startswith("c1-") for f in engine["m1"]["files"].split(","))
    docx(home / "plan.docx", saved_by_word=True)
    xlsx(home / "budget.xlsx", saved_by_excel=True)
    assert server.check_staleness("p", home) == [] and engine["m1"]["status"] == "active"
    docx(home / "plan.docx", saved_by_word=True, text="Hello there")
    assert server.check_staleness("p", home) and engine["m1"]["reason"].startswith("plan.docx changed")


def test_an_old_byte_hash_link_isnt_flagged_by_the_upgrade_and_is_re_saved_with_its_content_hash(home, engine):
    docx(home / "plan.docx")
    (home / "notes.md").write_text("notes\n", encoding="utf-8")
    files = f"plan.docx@{saved_by_head(home / 'plan.docx')},notes.md@{saved_by_head(home / 'notes.md')},loose.txt"
    engine["m1"] = {"status": "active", "text": "The plan is in plan.docx", "files": files}
    assert server.check_staleness("p", home) == [] and engine["m1"]["status"] == "active"
    content = server.file_hash(home / "plan.docx")
    assert engine["m1"]["files"] == files.replace(saved_by_head(home / "plan.docx"), content)  # the rest exactly
    assert engine["m1"]["history"] == [("re-linked", engine["m1"]["files"],
                                        "plan.docx is now hashed by its content; unchanged")]
    assert server.check_staleness("p", home) == [] and len(engine["m1"]["history"]) == 1  # once
    docx(home / "plan.docx", saved_by_word=True)  # then a re-save doesn't flag
    assert server.check_staleness("p", home) == [] and engine["m1"]["status"] == "active"


def test_two_old_links_of_one_memory_are_upgraded_in_one_go(home, engine):
    docx(home / "plan.docx")
    xlsx(home / "budget.xlsx")
    engine["m1"] = {"status": "active", "text": "t", "files": f"plan.docx@{saved_by_head(home / 'plan.docx')},"
                                                              f"budget.xlsx@{saved_by_head(home / 'budget.xlsx')}"}
    server.check_staleness("p", home)
    (event,) = engine["m1"]["history"]
    assert event[2] == "plan.docx and budget.xlsx are now hashed by their content; unchanged"


def test_no_upgrade_for_a_memory_going_stale_and_the_unchanged_document_isnt_blamed(home, engine):
    docx(home / "plan.docx")
    (home / "notes.md").write_text("notes\n", encoding="utf-8")
    files = f"plan.docx@{saved_by_head(home / 'plan.docx')},notes.md@{saved_by_head(home / 'notes.md')}"
    engine["m1"] = {"status": "active", "text": "t", "files": files}
    (home / "notes.md").write_text("other notes\n", encoding="utf-8")
    assert server.check_staleness("p", home)
    assert engine["m1"]["reason"] == f"notes.md changed {server.FILE_CHANGE}" and engine["m1"]["files"] == files


def test_an_upgrade_that_fails_changes_nothing_and_the_check_still_works(home, engine, monkeypatch):
    docx(home / "plan.docx")
    files = f"plan.docx@{saved_by_head(home / 'plan.docx')}"
    engine["m1"] = {"status": "active", "text": "t", "files": files}
    real = server.run

    def broken(*args):
        if args[0] == "MEM.FILES":
            raise server.EngineDown("down")
        return real(*args)
    monkeypatch.setattr(server, "run", broken)
    assert server.check_staleness("p", home) == [] and engine["m1"]["files"] == files
    monkeypatch.setattr(server, "run", real)
    assert server.check_staleness("p", home) == [] and engine["m1"]["files"].split("@")[1].startswith("c1-")


def test_an_old_link_whose_document_was_edited_is_flagged(home, engine):
    docx(home / "plan.docx")
    engine["m1"] = {"status": "active", "text": "t", "files": f"plan.docx@{saved_by_head(home / 'plan.docx')}"}
    docx(home / "plan.docx", text="Hello there")
    assert server.check_staleness("p", home) and engine["m1"]["reason"].startswith("plan.docx changed")


def test_the_one_time_case_a_re_save_before_any_check_flags_once(home, engine):
    """Documented in the README: the bytes no longer match the old hash, and nothing says whether the content did."""
    docx(home / "plan.docx")
    engine["m1"] = {"status": "active", "text": "t", "files": f"plan.docx@{saved_by_head(home / 'plan.docx')}"}
    docx(home / "plan.docx", saved_by_word=True)
    assert server.check_staleness("p", home) and engine["m1"]["status"] == "stale"
    assert server.confirm("m1", home)
    assert engine["m1"]["files"].split("@")[1].startswith("c1-")
    docx(home / "plan.docx")  # saved again, back and forth
    assert server.check_staleness("p", home) == [] and engine["m1"]["status"] == "active"


def test_a_document_that_cant_be_read_keeps_its_byte_hash(home, engine):
    (home / "locked.docx").write_bytes(b"\xd0\xcf\x11\xe0" + os.urandom(500))
    engine["m1"] = {"status": "active", "text": "t", "files": server.link_files(["locked.docx"], home)}
    assert engine["m1"]["files"] == f"locked.docx@{saved_by_head(home / 'locked.docx')}"
    assert server.check_staleness("p", home) == [] and "history" not in engine["m1"]


def test_a_moved_and_re_saved_document_is_found(home, engine):
    docx(home / "plan.docx")
    docx(home / "other.docx", text="Something else")
    saved = server.file_hash(home / "plan.docx")
    engine["m1"] = {"status": "active", "text": "t", "files": f"plan.docx@{saved}"}
    (home / "sub").mkdir()
    (home / "plan.docx").unlink()
    docx(home / "sub" / "final.docx", saved_by_word=True)  # renamed too, so only the contents can match
    assert server.moved_to("plan.docx", saved, home) == "sub/final.docx"
    server.check_staleness("p", home)
    assert engine["m1"]["reason"].startswith("plan.docx moved to sub/final.docx")
    assert server.confirm("m1", home) and engine["m1"]["files"] == f"sub/final.docx@{saved}"


def test_a_moved_document_with_an_old_byte_hash_is_still_found_by_its_bytes(home):
    docx(home / "plan.docx")
    saved = saved_by_head(home / "plan.docx")
    (home / "sub").mkdir()
    (home / "plan.docx").rename(home / "sub" / "final.docx")
    docx(home / "decoy.docx", saved_by_word=True)  # the same content, other bytes: not the moved file
    assert server.moved_to("plan.docx", saved, home) == "sub/final.docx"


def test_the_dashboard_compares_in_the_kind_that_was_saved(home):
    docx(home / "plan.docx")
    old = saved_by_head(home / "plan.docx")
    assert server.content_hashes(["plan.docx"], home, like={"plan.docx": old}) == {"plan.docx": old}
    assert server.content_hashes(["plan.docx"], home)["plan.docx"].startswith("c1-")


# ---------- team memories ----------

def team_repo(root: Path) -> None:
    (team.folder(root) / "memories").mkdir(parents=True)


def test_team_links_get_the_content_fingerprint_and_a_re_save_doesnt_flag(home):
    team_repo(home)
    docx(home / "plan.docx")
    mem = team.add(home, "The plan is in plan.docx.", files=["plan.docx"], index=False)
    ((path, fp),) = mem.files
    assert path == "plan.docx" and team.FINGERPRINT.match(fp) and fp.startswith("c1-") and len(fp) == 15
    assert f"  - plan.docx@{fp}" in mem.path.read_text(encoding="utf-8")
    assert team.find(home, mem.name).files == [("plan.docx", fp)]  # read back from the file
    docx(home / "plan.docx", saved_by_word=True)
    assert team.changed(team.find(home, mem.name), home) == []
    docx(home / "plan.docx", saved_by_word=True, text="Hello there")
    assert team.changed(team.find(home, mem.name), home) == ["plan.docx changed"]


def test_an_old_team_fingerprint_is_compared_by_bytes_and_the_file_is_never_rewritten(home):
    team_repo(home)
    docx(home / "plan.docx")
    old = team.fingerprint(home / "plan.docx")
    path = team.folder(home) / "memories" / "plan.md"
    path.write_text(f"---\nmnemolith: 1\nstatus: active\nfiles:\n  - plan.docx@{old}\n---\nThe plan is in plan.docx.\n", encoding="utf-8")
    raw = path.read_bytes()
    assert team.changed(team.find(home, "plan"), home) == []  # the upgrade alone flags nothing
    assert path.read_bytes() == raw
    # the one-time case (README): saved again before anyone confirms it
    docx(home / "plan.docx", saved_by_word=True)
    assert team.changed(team.find(home, "plan"), home) == ["plan.docx changed"]
    team.confirm(home, "plan")
    assert team.find(home, "plan").files == [("plan.docx", team._file_print(home / "plan.docx"))]
    docx(home / "plan.docx")
    assert team.changed(team.find(home, "plan"), home) == []


def test_a_team_memorys_moved_and_re_saved_document_is_followed(home):
    team_repo(home)
    docx(home / "plan.docx")
    docx(home / "other.docx", text="Something else")
    mem = team.add(home, "The plan is in plan.docx.", files=["plan.docx"], index=False)
    (home / "sub").mkdir()
    (home / "plan.docx").unlink()
    docx(home / "sub" / "final.docx", saved_by_word=True)
    assert team.changed(team.find(home, mem.name), home) == ["plan.docx moved to sub/final.docx"]
    team.confirm(home, mem.name)
    assert team.find(home, mem.name).files == [("sub/final.docx", mem.files[0][1])]


def test_a_folder_fingerprint_is_still_by_bytes(home):
    (home / "docs").mkdir()
    docx(home / "docs" / "plan.docx")
    before = team._now(home, "docs")
    docx(home / "docs" / "plan.docx", saved_by_word=True)
    assert team._now(home, "docs") != before  # unchanged from before: a folder's files count by their bytes


# ---------- Mender ----------

def test_a_content_hash_never_reaches_git_as_a_blob(home, monkeypatch):
    git_repo(home)
    docx(home / "plan.docx")
    git(home, "add", "plan.docx")
    git(home, "commit", "-qm", "plan")
    saved = server.file_hash(home / "plan.docx")
    assert mender.old_version(home, saved) is None
    asked = []
    real = mender._git
    monkeypatch.setattr(mender, "_git", lambda root, *args, **kw: asked.append(args) or real(root, *args, **kw))
    (home / "plan.docx").unlink()
    docx(home / "final.docx", saved_by_word=True)
    assert mender.find_move(home, "plan.docx", saved) == "final.docx"
    assert not any("c1-" in a for args in asked for a in args)


def test_mender_compares_a_document_in_the_kind_that_was_saved(home):
    docx(home / "plan.docx")
    old = saved_by_head(home / "plan.docx")
    assert not mender._binary_changed(home, "plan.docx", old)
    new = server.file_hash(home / "plan.docx")
    docx(home / "plan.docx", saved_by_word=True)
    assert not mender._binary_changed(home, "plan.docx", new) and mender._binary_changed(home, "plan.docx", old)
    draft = {"file_hashes": {"plan.docx": new}}
    assert not mender.drifted(draft, home)
    docx(home / "plan.docx", text="Hello there")
    assert mender._binary_changed(home, "plan.docx", new) and mender.drifted(draft, home)


def test_mender_finds_the_committed_version_of_a_team_document_by_its_content_fingerprint(home):
    git_repo(home)
    docx(home / "plan.docx")
    git(home, "add", "plan.docx")
    git(home, "commit", "-qm", "plan")
    committed = git(home, "rev-parse", "HEAD:plan.docx").strip()
    saved = team._file_print(home / "plan.docx")
    docx(home / "plan.docx", saved_by_word=True)  # saved again, not committed
    assert mender.team_old_blob(home, "plan.docx", saved) == committed
    assert mender.team_old_blob(home, "plan.docx", team.fingerprint(home / "plan.docx")) is None


def test_mender_drafts_for_a_team_memory_whose_document_was_only_saved_again(home):
    git_repo(home)
    team_repo(home)
    docx(home / "plan.docx")
    (home / "notes.md").write_text("owner: sam\nfoo\n", encoding="utf-8")
    mem = team.add(home, "The plan is in plan.docx, owned by sam.", files=["plan.docx", "notes.md"], index=False)
    git(home, "add", ".")
    git(home, "commit", "-qm", "plan")
    docx(home / "plan.docx", saved_by_word=True)  # saved again, not committed: the rules must see it unchanged
    (home / "notes.md").write_text("owner: sam\nbar\n", encoding="utf-8")
    mem = team.find(home, mem.name)
    assert team.changed(mem, home) == ["notes.md changed"]
    draft = mender.draft_with_rules(mender.team_as_memory(home, mem), home)
    assert draft and draft["kind"] == "confirm"


# ---------- fix round 1 (03-reviewer.md findings 1-7) ----------

def test_deep_nesting_is_byte_hashed_and_never_held_open(home, monkeypatch):  # finding 1
    def deep(n):
        return (f'<w:document xmlns:w="{W}"><w:body>' + "<w:p>" * n + run("x") + "</w:p>" * n
                + "</w:body></w:document>")
    zipit(home / "ok.docx", {"word/document.xml": deep(100)})
    assert dochash.digest(home / "ok.docx")
    zipit(home / "deep.docx", {"word/document.xml": deep(300)})
    fallback(home / "deep.docx")
    held = []
    real = dochash._cleared

    def watch(events, open_):
        for item in real(events, open_):
            held.append(len(open_))
            yield item
    monkeypatch.setattr(dochash, "_cleared", watch)
    zipit(home / "unclosed.docx", {"word/document.xml": f'<w:document xmlns:w="{W}"><w:body>' + "<w:p>" * 200_000})
    fallback(home / "unclosed.docx")
    assert max(held) <= dochash.MAX_DEPTH  # refused at the first element past the cap, not after 200,000


def test_running_out_of_memory_falls_back_to_bytes(home, monkeypatch):  # finding 1
    path = docx(home / "a.docx")

    def no_memory(*a, **k):
        raise MemoryError()
    monkeypatch.setattr(dochash, "_word_text", no_memory)
    fallback(path)
    assert server.content_hashes(["a.docx"], home) == {"a.docx": server.blob_hash(path)}


@pytest.mark.parametrize("method", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2])
def test_only_stored_and_deflate_members_are_read(home, method):  # finding 2
    text = " ".join(f"word{i}" for i in range(3000))
    good = zipit(home / "good.docx", {"word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{para(run(text))}'
                                                          "</w:body></w:document>"}, method=method)
    fallback(good)
    data = bytearray(good.read_bytes())
    at = 30 + len("word/document.xml") + 40  # inside the compressed data of the only member
    data[at:at + 30] = bytes(30)
    bad = home / "bad.docx"
    bad.write_bytes(bytes(data))
    fallback(bad)  # neither an exception nor "missing"
    assert server.content_hashes(["bad.docx"], home) == {"bad.docx": server.blob_hash(bad)}


def with_zip64_records(data: bytes) -> bytes:
    """The same zip with a ZIP64 end record and locator before its end record, which zipfile then reads instead,
    and a plain end record that under-states it: one member, a 50-byte directory."""
    end = data.rfind(b"PK\x05\x06")
    _sig, _d, _s, _here, total, size, offset, _c = struct.unpack("<4s4H2LH", data[end:end + 22])
    z64 = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, total, total, size, offset)
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, end, 1)
    plain = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, 50, offset, 0)
    return data[:end] + z64 + locator + plain


def test_the_large_zip_format_is_refused_before_its_directory_is_read(home, monkeypatch):  # finding 3, ZIP64
    good = docx(home / "a.docx")
    (home / "z64.docx").write_bytes(with_zip64_records(good.read_bytes()))
    real = zipfile.ZipFile
    assert len(real(home / "z64.docx").infolist()) == len(real(good).infolist()) > 3  # zipfile follows the ZIP64 record
    monkeypatch.setattr(dochash, "MAX_MEMBERS", 3)
    opened = []
    monkeypatch.setattr(zipfile, "ZipFile", lambda *a, **k: opened.append(a) or real(*a, **k))
    fallback(home / "z64.docx")
    assert opened == []


def test_the_directory_cap_alone_refuses_before_zipfile_reads_it(home, monkeypatch):  # finding 6
    path = docx(home / "a.docx")
    monkeypatch.setattr(dochash, "MAX_MEMBERS", 3)
    real = zipfile.ZipFile
    opened = []
    monkeypatch.setattr(zipfile, "ZipFile", lambda *a, **k: opened.append(a) or real(*a, **k))
    assert dochash.digest(path) == "" and opened == []


def workbook(path: Path, defined: str = "", pr: str = "", state: str = "", extra: dict = None) -> Path:
    return zipit(path, dict({
        "xl/workbook.xml": f'<workbook xmlns="{S}" xmlns:r="{R}">{pr}<sheets><sheet name="A" sheetId="1" r:id="r1"{state}/>'
                           f'<sheet name="B" sheetId="2" r:id="r2"/></sheets>{defined}</workbook>',
        "xl/_rels/workbook.xml.rels": rels(("r1", "worksheet", "worksheets/a.xml"), ("r2", "worksheet", "worksheets/b.xml")),
        "xl/worksheets/a.xml": f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1"><f>A2*TaxRate</f></c>'
                               '<c r="A2"><v>100</v></c></row></sheetData></worksheet>',
        "xl/worksheets/b.xml": f'<worksheet xmlns="{S}"><sheetData/></worksheet>',
    }, **(extra or {})))


def names(*items) -> str:
    return "<definedNames>" + "".join(f'<definedName name="{n}"{scope}>{value}</definedName>'
                                      for n, scope, value in items) + "</definedNames>"


def test_workbook_state_counts(home):  # finding 4
    base = dochash.digest(workbook(home / "a.xlsx", defined=names(("TaxRate", "", "0.2"))))
    same = workbook(home / "b.xlsx", defined=names(("TaxRate", "", "0.2")), pr='<workbookPr date1904="0"/>')
    assert dochash.digest(same) == base
    for i, kw in enumerate([dict(defined=names(("TaxRate", "", "0.25"))),                       # a name's value
                            dict(defined=names(("TaxRate", ' localSheetId="0"', "0.2"))),       # its scope
                            dict(defined=names(("VatRate", "", "0.2"))),                         # its name
                            dict(defined=names(("TaxRate", "", "0.2")), pr='<workbookPr date1904="1"/>'),
                            dict(defined=names(("TaxRate", "", "0.2")), state=' state="hidden"'),
                            dict(defined=names(("TaxRate", "", "0.2")), state=' state="veryHidden"')]):
        assert dochash.digest(workbook(home / f"e{i}.xlsx", **kw)) != base, kw
    hidden = dochash.digest(workbook(home / "h.xlsx", defined=names(("TaxRate", "", "0.2")), state=' state="hidden"'))
    very = dochash.digest(workbook(home / "v.xlsx", defined=names(("TaxRate", "", "0.2")), state=' state="veryHidden"'))
    assert hidden != very
    two = names(("A", "", "1"), ("B", "", "2"))
    assert dochash.digest(workbook(home / "o1.xlsx", defined=two)) == \
        dochash.digest(workbook(home / "o2.xlsx", defined=names(("B", "", "2"), ("A", "", "1"))))  # order doesn't


def test_an_external_links_cached_values_flag_nothing(home):  # finding 4, README
    def ext(value):
        return {"xl/externalLinks/externalLink1.xml": f'<externalLink xmlns="{S}"><externalBook><sheetDataSet>'
                                                      f'<sheetData sheetId="0"><row r="1"><cell r="A1"><v>{value}</v>'
                                                      "</cell></row></sheetData></sheetDataSet></externalBook></externalLink>"}
    assert dochash.digest(workbook(home / "a.xlsx", extra=ext(1))) == dochash.digest(workbook(home / "b.xlsx", extra=ext(2)))


def sheets(path: Path, links: str, parts: dict) -> Path:
    """A workbook with a worksheet A (r1) and a chartsheet C (r2), and these relationships and parts."""
    return zipit(path, dict({
        "xl/workbook.xml": f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets><sheet name="A" sheetId="1" r:id="r1"/>'
                           '<sheet name="C" sheetId="2" r:id="r2"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": links,
    }, **parts))


A_SHEET = {"xl/worksheets/a.xml": f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1"><v>1</v></c></row>'
                                  "</sheetData></worksheet>"}
C_SHEET = {"xl/chartsheets/sheet1.xml": f'<chartsheet xmlns="{S}" xmlns:r="{R}"><drawing r:id="rId1"/></chartsheet>'}
BOTH = rels(("r1", "worksheet", "worksheets/a.xml"), ("r2", "chartsheet", "chartsheets/sheet1.xml"))


def test_a_sheet_whose_part_cant_be_found_is_byte_hashed(home):  # Codex finding 2
    assert dochash.digest(sheets(home / "ok.xlsx", BOTH, dict(A_SHEET, **C_SHEET)))  # a chartsheet is a sheet too
    fallback(sheets(home / "no-rel.xlsx", rels(("r1", "worksheet", "worksheets/a.xml")), dict(A_SHEET, **C_SHEET)))
    fallback(sheets(home / "no-part.xlsx", BOTH, A_SHEET))
    outside = rels(("r1", "worksheet", "worksheets/a.xml"), ("r2", "hyperlink", "https://example.com/c.xml"))
    fallback(sheets(home / "external.xlsx", outside, dict(A_SHEET, **C_SHEET)))


FF_BEGIN = '<w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:name w:val="F1"/><w:enabled/>{data}</w:ffData></w:fldChar></w:r>'
SEP = '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
END = '<w:r><w:fldChar w:fldCharType="end"/></w:r>'


def form_text(answer: str) -> str:
    return para(run("Name: "), FF_BEGIN.format(data="<w:textInput/>"), "<w:r><w:instrText> FORMTEXT </w:instrText></w:r>",
                SEP, run(answer), END)


def checkbox(state: str) -> str:
    return para(FF_BEGIN.format(data=f'<w:checkBox><w:sizeAuto/>{state}</w:checkBox>'),
                "<w:r><w:instrText> FORMCHECKBOX </w:instrText></w:r>", END, run(" Approved"))


def dropdown(result: str) -> str:
    return para(FF_BEGIN.format(data=f'<w:ddList>{result}<w:listEntry w:val="Red"/><w:listEntry w:val="Blue"/></w:ddList>'),
                "<w:r><w:instrText> FORMDROPDOWN </w:instrText></w:r>", SEP, run("Red"), END)


def test_legacy_form_fields_count_by_what_was_entered(home):  # finding 5
    def h(name, body):
        return dochash.digest(docx(home / f"{name}.docx", extra_body=body))
    assert h("t1", form_text("Alice")) != h("t2", form_text("Bob"))
    assert h("t3", form_text("Alice")) == h("t4", form_text("Alice"))
    off, on = '<w:default w:val="0"/>', '<w:default w:val="0"/><w:checked/>'
    assert h("c1", checkbox(off)) != h("c2", checkbox(on))
    assert h("c3", checkbox(on)) == h("c4", checkbox('<w:default w:val="0"/><w:checked w:val="1"/>'))
    assert h("c5", checkbox('<w:default w:val="1"/>')) == h("c6", checkbox(on))  # its default, when never clicked
    assert h("c7", checkbox('<w:default w:val="1"/><w:checked w:val="0"/>')) == h("c8", checkbox(off))
    assert h("d1", dropdown("")) == h("d2", dropdown('<w:result w:val="0"/>'))
    assert h("d3", dropdown("")) != h("d4", dropdown('<w:result w:val="1"/>'))


def test_a_paragraph_break_and_a_line_break_hash_differently(home):  # finding 5
    soft = para(run("first"), "<w:r><w:br/></w:r>", run("second"))
    hard = para(run("first")) + para(run("second"))
    assert dochash.digest(docx(home / "a.docx", extra_body=soft)) != dochash.digest(docx(home / "b.docx", extra_body=hard))


def test_a_carriage_return_is_a_line_break_too(home):  # 05-reviewer low note: w:cr
    def h(name, between):
        return dochash.digest(docx(home / f"{name}.docx", extra_body=para(run("first"), between, run("second"))))
    assert h("cr", "<w:r><w:cr/></w:r>") == h("br", "<w:r><w:br/></w:r>") != h("none", "")


def test_renumbered_pictures_keep_the_hash(home):  # finding 6: the media list is sorted
    def pictures(path, first, second):
        return zipit(path, {"word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{para(run("x"))}</w:body></w:document>',
                            "word/media/image1.png": first, "word/media/image2.png": second})
    one, two = PNG + b"1", PNG + b"2"
    assert dochash.digest(pictures(home / "a.docx", one, two)) == dochash.digest(pictures(home / "b.docx", two, one))


def test_a_tracked_document_moved_and_saved_again_is_found_by_mender(home):  # finding 6: find_move's c1- branch
    git_repo(home)
    docx(home / "plan.docx")
    git(home, "add", "plan.docx")
    git(home, "commit", "-qm", "plan")
    saved = server.file_hash(home / "plan.docx")
    git(home, "mv", "plan.docx", "final.docx")
    docx(home / "final.docx", saved_by_word=True)
    git(home, "add", "final.docx")  # tracked: not in the untracked list, and git's rename detection can't pair it
    assert mender.find_move(home, "plan.docx", saved) == "final.docx"


def test_the_dashboard_shows_an_unchanged_old_hash_document_as_unchanged(home, monkeypatch):  # finding 6: ui like=
    docx(home / "plan.docx")
    (home / "notes.md").write_text("new\n", encoding="utf-8")
    old = server.blob_hash(home / "plan.docx")
    m = {"id": "m1", "text": "t", "status": "stale", "source": "x", "created_at": "1",
         "files": f"plan.docx@{old},notes.md@{'0' * 40}", "project": "p"}
    monkeypatch.setattr(ui, "repo_for", lambda project: home)
    monkeypatch.setattr(server, "check_staleness", lambda *a, **k: [])
    monkeypatch.setattr(ui, "all_memories", lambda: [m])
    monkeypatch.setattr(ui, "last_reason", lambda mid: f"notes.md changed {server.FILE_CHANGE}")
    monkeypatch.setattr(ui, "conflicts", lambda project: [])
    monkeypatch.setattr(mender, "enabled", lambda: False)
    (stale,) = ui.api_attention({"project": "p"}, None)["stale"]
    now = {f["path"]: (f["hash"], f["now"]) for f in stale["files"]}
    assert now["plan.docx"] == (old, old) and now["notes.md"][1] != "0" * 40


def test_the_lazy_upgrade_skips_a_memory_whose_links_changed_meanwhile(home, engine, monkeypatch):  # finding 7
    docx(home / "plan.docx")
    files = f"plan.docx@{saved_by_head(home / 'plan.docx')}"
    engine["m1"] = {"status": "active", "text": "t", "files": files}
    real = server.run
    elsewhere = f"plan.docx@{saved_by_head(home / 'plan.docx')},notes.md@{'1' * 40}"

    def another_client(*args):
        if args[0] == "MEM.GET":
            engine["m1"]["files"] = elsewhere  # re-linked by another tool during the check
        return real(*args)
    monkeypatch.setattr(server, "run", another_client)
    assert server.check_staleness("p", home) == []
    assert engine["m1"]["files"] == elsewhere and "history" not in engine["m1"]
    monkeypatch.setattr(server, "run", real)
    engine["m1"]["files"] = files
    server.check_staleness("p", home)  # nothing in the way: upgraded
    assert engine["m1"]["files"].split("@")[1].startswith("c1-")


def test_what_the_readme_says_word_edits_flag_nothing(home):  # README, "So these edits flag nothing: Word"
    def doc(name, text="x", other=""):
        return dochash.digest(zipit(home / f"{name}.docx", {
            "word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{para(run(text))}</w:body></w:document>',
            "word/charts/chart1.xml": f"<chart>{other}</chart>", "word/embeddings/book1.xlsx": other.encode(),
            "word/diagrams/data1.xml": f"<data>{other}</data>", "docProps/custom.xml": f"<Properties>{other}</Properties>"}))
    assert doc("a") == doc("b", text="  x  ") == doc("c", other="edited")
