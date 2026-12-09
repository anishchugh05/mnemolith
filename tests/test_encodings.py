"""Every text read and write names its encoding, so Windows (whose default is the ANSI code page, cp1252) reads and
writes the same UTF-8 as Mac and Linux. The guard below reads the code of mnemolith/ and tests/ and fails on:
- open(), io.open(), os.fdopen(), Path.open() and tempfile's files in a text mode without encoding=;
- read_text() and write_text() without encoding=;
- subprocess calls with text=True or universal_newlines=True without encoding=;
- io.TextIOWrapper() and logging.FileHandler() without encoding=.
Binary modes ("rb", "wb", ...) and read_bytes/write_bytes need none. `.open(...)` on something that isn't a file
path (a zip member, a web browser) is told apart by what it's called on: see NOT_PATHS.
"""
import ast
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SUBPROCESS = {"run", "Popen", "check_output", "check_call", "call"}
TEMPFILES = {"NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile"}
# `.open` calls on these are not text files: zip and tar members, a URL in the browser, a socket's file
NOT_PATHS = {"zipfile", "z", "zf", "zip", "archive", "tarfile", "tar", "webbrowser", "browser"}


def _kw(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _has_kwargs(call: ast.Call) -> bool:
    return any(k.arg is None for k in call.keywords)  # **kwargs: can't tell, so it's trusted


def _mode(call: ast.Call, position: int):
    """The mode a call opens with: a str if it's written out, "" if left to the default (text), None if unknown."""
    node = _kw(call, "mode")
    if node is None and len(call.args) > position:
        node = call.args[position]
    if node is None:
        return ""
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _truthy(node) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _receiver(func: ast.Attribute) -> str:
    v = func.value
    if isinstance(v, ast.Name):
        return v.id
    if isinstance(v, ast.Attribute):
        return v.attr
    if isinstance(v, ast.Call):
        f = v.func
        return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
    return ""


def kind(node: ast.Call):
    """What text-mode file or process call `node` is ("read_text", "open", ...), or None for anything else (a binary
    mode, a mode that isn't written out, or a call that opens nothing). Doesn't look at encoding=."""
    func = node.func
    attr = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if attr in ("read_text", "write_text", "TextIOWrapper", "FileHandler"):
        return attr
    if attr == "open" and isinstance(func, ast.Name):  # open(path, mode)
        mode = _mode(node, 1)
    elif attr == "open" and isinstance(func, ast.Attribute):
        receiver = _receiver(func)
        mode = _mode(node, 1) if receiver == "io" else None if receiver in NOT_PATHS else _mode(node, 0)
        attr = f"{receiver}.open"
    elif attr == "fdopen":
        mode = _mode(node, 1)
    elif attr in TEMPFILES:
        mode = _mode(node, 0) or None  # its default mode is "w+b"
    elif attr in SUBPROCESS:
        on = _truthy(_kw(node, "text")) or _truthy(_kw(node, "universal_newlines"))
        return f"subprocess.{attr}(text=True)" if on else None
    else:
        return None
    return attr if mode is not None and "b" not in mode else None


def problems(source: str, name: str = "<code>") -> list:
    """Each text-mode call without encoding= in `source`, as "name:line: what"."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and _kw(node, "encoding") is None and not _has_kwargs(node):
            what = kind(node)
            if what:
                out.append(f"{name}:{node.lineno}: {what} without encoding=")
    return out


def test_every_text_read_and_write_names_its_encoding():
    found = []
    for folder in ("mnemolith", "tests"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            found += problems(path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix())
    assert found == []


def test_the_guard_catches_each_kind_of_call():
    caught = [
        'open(p)', 'open(p, "w")', 'open(p, mode="a")', 'io.open(p, "r")', 'p.open()', 'p.open("w")',
        'os.fdopen(fd, "w")', 'p.read_text()', 'p.write_text("x")', 'tempfile.NamedTemporaryFile("w")',
        'tempfile.NamedTemporaryFile(mode="w+")', 'subprocess.run(a, text=True)', 'subprocess.Popen(a, text=True)',
        'subprocess.check_output(a, universal_newlines=True)', 'io.TextIOWrapper(b)', 'logging.FileHandler(p)']
    for code in caught:
        assert problems(code), code
    fine = [
        'open(p, "rb")', 'open(p, "wb")', 'open(p, "r", encoding="utf-8")', 'p.open("rb")', 'p.read_bytes()',
        'p.read_text(encoding="utf-8")', 'p.write_text("x", encoding="utf-8")', 'tempfile.NamedTemporaryFile()',
        'subprocess.run(a, capture_output=True)', 'subprocess.run(a, text=True, encoding="utf-8")',
        'z.open("word/document.xml")', 'webbrowser.open(url)', 'open(p, mode)', 'open(p, **k)']
    for code in fine:
        assert not problems(code), code


# ---------- the dashboard page, which Windows checks out with CRLF ----------

def _get(path: str):
    """GET `path` from a real dashboard on a free port: (status, Content-Type, body)."""
    import http.client
    import threading
    from http.server import HTTPServer
    from mnemolith import ui
    httpd = HTTPServer(("127.0.0.1", 0), ui.make_handler("t", 0))
    httpd.RequestHandlerClass = ui.make_handler("t", httpd.server_port)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=10)
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{httpd.server_port}"})
        reply = conn.getresponse()
        return reply.status, reply.getheader("Content-Type"), reply.read()
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_the_page_has_bytes_windows_default_code_page_cant_read(tmp_path, ending):
    # why tests/test_cli.py failed on Windows: read_text() there decodes with cp1252, and the page has a byte
    # (0x9d, part of a UTF-8 character) that cp1252 has no character for. Checked on the page as an LF and as a
    # CRLF checkout (Windows CI's) has it; newline="" keeps the line endings, so the text is the bytes decoded.
    from mnemolith import ui
    page = tmp_path / "index.html"
    page.write_bytes(ui.PAGE.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", ending))
    data = page.read_bytes()
    try:
        data.decode("cp1252")
        raise AssertionError("the page decodes as cp1252: this test no longer shows anything")
    except UnicodeDecodeError:
        pass
    with open(page, encoding="utf-8", newline="") as f:
        assert f.read() == data.decode("utf-8")



@pytest.mark.parametrize("ending", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_the_page_is_served_as_its_bytes_with_the_mode_set_and_says_utf_eight(tmp_path, monkeypatch, ending):
    from mnemolith import ui
    page = ui.PAGE.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", ending)  # as a CRLF checkout has it
    (tmp_path / "index.html").write_bytes(page)
    monkeypatch.setattr(ui, "PAGE", tmp_path / "index.html")
    monkeypatch.setattr(ui, "page_mode", lambda embedded=False: "plain")
    status, content_type, body = _get("/")
    assert status == 200 and content_type == "text/html; charset=utf-8"
    assert ui.MODE_TAG in page
    assert body == page.replace(ui.MODE_TAG, b'<meta name="mnemolith-mode" content="plain">', 1)
    assert body.count(b'<meta name="mnemolith-mode" content="plain">') == 1


def test_the_api_says_its_json_is_utf_eight():
    status, content_type, body = _get("/api/nothing-here")
    assert status == 404 and content_type == "application/json; charset=utf-8"
    assert json.loads(body.decode("utf-8")) == {"error": "Not found."}


# ---------- Paths read from other programs' output (review findings 3 and 4) ----------

def answering(raw: bytes, calls=None):
    """A stand-in for subprocess.run (or gitutil.run) whose program writes `raw` and exits 0: it decodes the
    output as the real one would from the caller's encoding= and errors=, so a strict decode raises."""
    def run(*args, **kwargs):
        if calls is not None:
            calls.append((args, kwargs))
        out = raw
        if kwargs.get("text") or kwargs.get("encoding"):
            out = raw.decode(kwargs["encoding"], kwargs.get("errors", "strict"))
        return subprocess.CompletedProcess(args, 0, out, "" if isinstance(out, str) else b"")
    return run


ACCENTED = "D:\\Projets\\caf\u00e9"


def test_the_windows_folder_picker_reads_an_accented_path_after_a_byte_order_mark(monkeypatch):
    from mnemolith import repos
    calls = []
    monkeypatch.setattr(repos.platform, "system", lambda: "Windows")
    monkeypatch.setattr(repos.subprocess, "run", answering(b"\xef\xbb\xbf" + ACCENTED.encode("utf-8") + b"\r\n",
                                                           calls))
    assert repos.pick_folder() == ACCENTED
    script = calls[0][0][0][-1]
    assert script.startswith("try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}; ")


def test_a_folder_picker_path_that_isnt_unicode_is_refused_never_guessed(monkeypatch):
    # no console, so OutputEncoding couldn't be set and PowerShell wrote the old code page
    from mnemolith import repos
    monkeypatch.setattr(repos.platform, "system", lambda: "Windows")
    monkeypatch.setattr(repos.subprocess, "run", answering(ACCENTED.encode("cp1252") + b"\r\n"))
    with pytest.raises(repos.RepoError, match="Paste the folder's location"):
        repos.pick_folder()


def test_a_repo_top_that_isnt_unicode_is_no_repo_rather_than_a_garbled_path(monkeypatch, tmp_path):
    from mnemolith import gitutil
    monkeypatch.setattr(gitutil, "run", answering("C:/Projets/caf\u00e9\n".encode("cp1252")))
    assert gitutil.repo_top(tmp_path) is None


def test_a_git_listing_with_a_name_that_isnt_unicode_counts_as_git_failing(monkeypatch, tmp_path):
    from mnemolith import gitutil, team
    monkeypatch.setattr(gitutil, "run", answering(b"ok.txt\ncaf\xe9.txt\n"))
    assert team._git_list(tmp_path) == team.GIT_FAILED
    monkeypatch.setattr(gitutil, "run", answering("ok.txt\ncaf\u00e9.txt\n".encode("utf-8")))
    assert team._git_list(tmp_path) == ["ok.txt", "caf\u00e9.txt"]
