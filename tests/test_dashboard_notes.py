"""The dashboard's Add a note, rewording your own memories, and links shown in plain words (ui.api_note,
ui.api_memory_edit, ui.api_files, ui.api_parts, ui._files, team.parts_of).

A note is saved into the project the dashboard names, linked from that project's folder, never into the project of
the folder the dashboard runs in. A reworded memory is a new memory that replaces the old one (MEM.ADD ... REPLACES),
with the old links and their saved hashes, so a file change isn't hidden by rewording.

These need no engine, no Java and no network: the engine is an in-memory stand-in, the projects are tmp folders, and
config.HOME is a tmp folder. Run with `python -m pytest tests`.
"""
import os
import subprocess

import pytest
import redis

from mnemolith import config, repos, server, team, ui

README = """# Budget tools

What this folder is for.

```bash
# Inside a fence
## Setup
```

## Setup

Open the workbook.

## Closing the books

Q3 totals come from the Actuals sheet.

~~~
### Not a heading either
~~~

## Q&A for C# people

Questions.

### Reports ###

Monthly.

## Setup

A second section with the same name.
"""

APP = """import os

TAX_RATE = 0.2


def total(items):
    x = sum(items)
    return x * (1 + TAX_RATE)


class Report:
    def render(self):
        return "report"


if __name__ == "__main__":
    print(total([1]))
"""


class Engine:
    """An in-memory stand-in for the engine's memory commands, as Main.java answers them: MEM.ADD (with FILES and
    REPLACES), MEM.GET, MEM.WHY, MEM.STATUS, MEM.SEARCH, MEM.CONFLICTS, MEM.RESOLVE ... KEEP. A text already stored
    (active) in the project is a duplicate; one listed in `conflicts` is saved as a possible conflict with the memory
    named there, and the pair stays open (`pending`, newer first) until resolved. `fail` holds commands that fail
    from now on, as a connection lost mid-way would."""

    def __init__(self):
        self.mems, self.calls, self.conflicts, self.hits = {}, [], {}, []
        self.pending, self.fail = [], set()
        self.replaces_supported = True

    def add(self, project, text, files="", status="active", history=None):
        mid = f"m{len(self.mems) + 1}"
        self.mems[mid] = {"id": mid, "project": project, "text": text, "status": status, "source": "test",
                          "session": "s", "files": files, "created_at": "1", "history": list(history or [])}
        return mid

    def set_status(self, mid, status, reason):
        m = self.mems[mid]
        if m["status"] == status and not reason:
            return
        m["history"].append(["2", f"{m['status']} -> {status}", reason])
        m["status"] = status

    def __call__(self, *args):
        self.calls.append(args)
        cmd = args[0]
        if cmd in self.fail:
            raise redis.ConnectionError("Connection closed by server.")
        if cmd == "MEM.ADD":
            project, text = args[1], args[2]
            opts = dict(zip(args[3:args.index("VECTOR"):2], args[4:args.index("VECTOR"):2]))
            replaces = opts.get("REPLACES", "")
            if replaces:
                if not self.replaces_supported:
                    raise redis.ResponseError("unknown MEM.ADD option 'REPLACES'")
                old = self.mems.get(replaces)
                if old is None or old["project"] != project or old["status"] == "superseded":
                    raise redis.ResponseError(f"REPLACES: memory '{replaces}' can't be replaced")
            else:
                same = next((m for m in self.mems.values() if m["project"] == project and m["text"] == text
                             and m["status"] == "active"), None)
                if same:
                    return [same["id"], "duplicate", same["id"]]
            mid = self.add(project, text, opts.get("FILES", ""))
            if replaces:
                self.set_status(replaces, "superseded", f'replaced by {mid}: "{text}"')
            related = self.conflicts.get(text, "")
            if related:
                self.pending.append((mid, related))
            return [mid, "possible_conflict" if related else "created", related]
        if cmd in ("MEM.GET", "MEM.WHY"):
            m = self.mems.get(args[1])
            if m is None:
                return None
            fields = [x for k, v in m.items() if k != "history" for x in (k, v)]
            return fields + (["history", m["history"]] if cmd == "MEM.WHY" else [])
        if cmd == "MEM.STATUS":
            self.set_status(args[1], args[2], args[4] if len(args) > 4 else "")
            return "OK"
        if cmd == "MEM.SEARCH":
            return self.hits
        if cmd == "MEM.CONFLICTS":
            return [[n, self.mems[n]["text"], o, self.mems[o]["text"], "0.9"] for n, o in self.pending
                    if self.mems[n]["project"] == args[1]]
        if cmd == "MEM.RESOLVE":
            if (args[1], args[2]) not in self.pending:
                raise redis.ResponseError("ERR no pending conflict between them")
            assert args[3] == "KEEP", args
            self.pending.remove((args[1], args[2]))
            self.mems[args[1]]["history"].append(["3", "resolved", f"kept both {args[1]} and {args[2]}"])
            return "OK"
        raise AssertionError(args)

    def sent(self, command):
        return [c for c in self.calls if c[0] == command]


@pytest.fixture
def engine(monkeypatch):
    e = Engine()
    monkeypatch.setattr(server, "run", e)
    monkeypatch.setattr(server, "embed", lambda text: ["0.1"])
    return e


def need_symlinks(folder):
    """Skip the test where this system can't make symlinks (Windows without the right to)."""
    try:
        (folder / "probe-target").mkdir(exist_ok=True)
        os.symlink(folder / "probe-target", folder / "probe-link", target_is_directory=True)
    except OSError:
        pytest.skip("this system can't make symlinks")
    finally:
        (folder / "probe-link").unlink(missing_ok=True)
        (folder / "probe-target").rmdir()


@pytest.fixture
def budget(tmp_path, monkeypatch):
    """A plain folder (no git) added as project "budget", next to a folder outside it. The dashboard process runs in
    another folder, whose project must never get anything."""
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    root = tmp_path / "budget"
    (root / "docs").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "README.md").write_text(README, encoding="utf-8")
    (root / "src" / "app.py").write_text(APP, encoding="utf-8")
    (root / "docs" / "Plan 2027.docx").write_bytes(b"PK\x03\x04 not really a document")
    (root / "Budget 2027.xlsx").write_bytes(b"PK\x03\x04 not really a workbook")
    (root / "notes.pdf").write_bytes(b"%PDF-1.4 not really a pdf")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("def leaked():\n    pass\n", encoding="utf-8")
    try:
        os.symlink(outside / "secret.txt", root / "leak.txt")
        os.symlink(outside, root / "out")
    except OSError:  # Windows without the right to make symlinks: the listing has nothing to leave out
        pass
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(ui, "repo_for", lambda project: root if project == "budget" else None)

    def nope(*a, **k):
        raise AssertionError("the dashboard must save into the project it names, not the current folder's")
    monkeypatch.setattr(server, "project_name", nope)
    monkeypatch.setattr(server, "repo_root", nope)
    return root


def error_of(fn, *args):
    with pytest.raises(ui.ApiError) as e:
        fn(*args)
    return e.value.status, str(e.value)


# ---------- Add a note ----------

def test_a_note_is_saved_into_the_chosen_project_with_whole_file_and_part_links(budget, engine):
    files = ["Budget 2027.xlsx", "README.md#Closing the books", "src/app.py#total", "notes.pdf"]
    out = ui.api_note({}, {"project": "budget", "text": " Q3 totals come from the Actuals sheet. ", "files": files})
    assert out["ok"] and out["outcome"] == "created" and out["id"] == "m1" and out["message"] == "Saved as m1."
    (add,) = engine.sent("MEM.ADD")
    assert add[1] == "budget" and add[2] == "Q3 totals come from the Actuals sheet."
    assert add[add.index("SOURCE") + 1] == "dashboard"
    saved = add[add.index("FILES") + 1]
    assert saved == server.link_files(files, budget)  # the same links and hashes remember would save
    assert "missing" not in saved
    shown = ui._files(saved, budget)
    assert [(f["name"], f["kind"], f["part"], f["part_kind"]) for f in shown] == [
        ("Budget 2027.xlsx", "Excel workbook", "", ""),
        ("README.md", "Markdown", "Closing the books", "section"),
        ("app.py", "Python", "total", "function"),
        ("notes.pdf", "PDF", "", "")]


def test_a_part_of_a_document_is_refused_with_the_servers_own_sentence(budget, engine):
    link = "docs/Plan 2027.docx#Intro"
    status, message = error_of(ui.api_note, {}, {"project": "budget", "text": "a note", "files": [link]})
    assert status == 400 and message == "Not saved: " + server.link_problem([link], budget)
    assert "Plan 2027.docx can't be read as a Word document" in message  # not a real one (see the fixture)
    assert engine.sent("MEM.ADD") == []


def test_a_part_the_file_doesnt_have_is_refused_and_nothing_is_saved(budget, engine):
    status, message = error_of(ui.api_note, {}, {"project": "budget", "text": "a note",
                                                 "files": ["README.md#Nowhere"]})
    assert status == 400 and message == ('Not saved: README.md has no part called "Nowhere". Pick one from its list '
                                         'of parts, or link the whole file.')
    assert engine.sent("MEM.ADD") == []


def test_a_note_too_long_or_empty_is_refused(budget, engine):
    status, message = error_of(ui.api_note, {}, {"project": "budget", "text": "word " * 500})
    assert status == 400 and "too long for one memory (the limit is 2,000)" in message
    assert error_of(ui.api_note, {}, {"project": "budget", "text": "   "}) == (400, "Write the note first.")
    assert engine.sent("MEM.ADD") == []


def test_a_note_for_a_project_whose_folder_isnt_known_is_refused(budget, engine):
    status, message = error_of(ui.api_note, {}, {"project": "other", "text": "a note"})
    assert status == 409 and "doesn't know where the other folder is" in message
    assert engine.sent("MEM.ADD") == []


def test_a_note_already_known_is_not_stored_again(budget, engine):
    engine.add("budget", "Totals come from Actuals.")
    out = ui.api_note({}, {"project": "budget", "text": "Totals come from Actuals."})
    assert out["outcome"] == "duplicate" and out["id"] == "m1"
    assert out["message"] == "You already have this as m1, so nothing new was saved."
    assert len(engine.mems) == 1


def test_a_very_close_note_is_saved_and_names_the_memory_it_may_duplicate(budget, engine):
    engine.add("budget", "Q3 totals come from Actuals.")
    engine.conflicts["Q3 totals are from the Actuals sheet."] = "m1"
    engine.hits = [("m2", "1.0", "Q3 totals are from the Actuals sheet."), ("m1", "0.95", "Q3 totals come from Actuals.")]
    out = ui.api_note({}, {"project": "budget", "text": "Q3 totals are from the Actuals sheet."})
    assert out["outcome"] == "possible_conflict" and out["id"] == "m2"
    assert out["related"] == {"id": "m1", "text": "Q3 totals come from Actuals.", "similarity": 0.95}
    assert "m1" in out["message"]


# ---------- rewording a personal memory ----------

def test_an_edit_keeps_the_links_and_their_saved_hashes_and_replaces_the_old_memory(budget, engine):
    saved = server.link_files(["README.md#Closing the books", "Budget 2027.xlsx"], budget)
    old = engine.add("budget", "Q3 totals come from Actuals.", saved)
    (budget / "Budget 2027.xlsx").write_bytes(b"PK changed since")  # a change the edit mustn't paper over
    out = ui.api_memory_edit({}, {"id": old, "text": "Q3 totals come from the Actuals sheet, never Forecast."})
    new = out["id"]
    assert out["ok"] and out["old_id"] == old and new != old and out["status"] == "active"
    (add,) = engine.sent("MEM.ADD")
    assert add[1] == "budget" and add[add.index("REPLACES") + 1] == old
    assert engine.mems[new]["files"] == saved  # copied as saved, hashes and all
    assert engine.mems[old]["status"] == "superseded"
    assert engine.mems[old]["history"][-1][2].startswith(f"replaced by {new}")
    assert engine.mems[new]["history"][-1][2] == f"reworded in the dashboard (was {old})"
    assert [f["hash"] for f in ui._files(engine.mems[new]["files"], budget)] == [f["hash"] for f in ui._files(saved)]


def test_a_stale_memory_stays_stale_after_an_edit(budget, engine):
    saved = server.link_files(["src/app.py#total"], budget)
    reason = f"`total` in src/app.py changed {server.FILE_CHANGE}"
    old = engine.add("budget", "total adds the tax.", saved, status="stale",
                     history=[["1", "active -> stale", reason]])
    out = ui.api_memory_edit({}, {"id": old, "text": "total adds TAX_RATE on top."})
    new = out["id"]
    assert out["status"] == "stale"
    assert engine.mems[new]["status"] == "stale" and engine.mems[new]["files"] == saved
    # one status call, whose reason names the rewording and still ends with the file-change reason
    assert [c[1:] for c in engine.sent("MEM.STATUS")] == [
        (new, "stale", "REASON", f"reworded in the dashboard (was {old}); {reason}")]
    assert engine.mems[new]["history"][-1][1:] == ["active -> stale", f"reworded in the dashboard (was {old}); {reason}"]
    assert ui.last_reason(new).endswith(server.FILE_CHANGE)
    assert engine.mems[old]["status"] == "superseded"


def test_a_reworded_stale_memory_is_classed_as_waiting_for_a_decision_not_retired(budget, engine, monkeypatch):
    saved = server.link_files(["src/app.py#total"], budget)
    reason = f"`total` in src/app.py changed {server.FILE_CHANGE}"
    old = engine.add("budget", "total adds the tax.", saved, status="stale", history=[["1", "active -> stale", reason]])
    new = ui.api_memory_edit({}, {"id": old, "text": "total adds TAX_RATE on top."})["id"]
    assert ui.memory_summary(engine.mems[new], budget)["retired"] is False
    monkeypatch.setattr(ui, "all_memories", lambda: list(engine.mems.values()))
    monkeypatch.setattr(ui, "removed_projects", lambda: {})
    monkeypatch.setattr(ui, "repo_locations", lambda: {})
    monkeypatch.setattr(ui.mender, "enabled", lambda: False)
    (project,) = ui.api_projects({}, {})["projects"]
    assert project["counts"]["stale"] == 1 and project["counts"]["retired"] == 0
    again = ui.api_memory_edit({}, {"id": new, "text": "total adds TAX_RATE."})  # still editable: not retired
    assert again["status"] == "stale" and ui.last_reason(again["id"]).endswith(server.FILE_CHANGE)


def test_only_active_or_stale_personal_memories_can_be_edited(budget, engine):
    retired = engine.add("budget", "a", status="stale", history=[["1", "active -> stale", "retired from the dashboard"]])
    replaced = engine.add("budget", "b", status="superseded")
    active = engine.add("budget", "c")
    assert error_of(ui.api_memory_edit, {}, {"id": retired, "text": "x"}) == (409, f"{retired} was retired, so it can't be changed.")
    assert error_of(ui.api_memory_edit, {}, {"id": replaced, "text": "x"})[0] == 409
    assert error_of(ui.api_memory_edit, {}, {"id": "team:totals", "text": "x"}) == (
        409, "That's a team memory. Change its wording on the Team memory page, so your team gets it too.")
    assert error_of(ui.api_memory_edit, {}, {"id": active, "text": " c "}) == (
        400, "That's the same wording as before. Nothing changed.")
    assert error_of(ui.api_memory_edit, {}, {"id": "m99", "text": "x"})[0] == 404
    assert engine.sent("MEM.ADD") == []


def test_an_old_engine_without_replaces_is_a_plain_refusal(budget, engine):
    old = engine.add("budget", "a fact")
    engine.replaces_supported = False
    status, message = error_of(ui.api_memory_edit, {}, {"id": old, "text": "a better fact"})
    assert status == 409 and "Run `mnemolith start`" in message
    assert engine.mems[old]["status"] == "active"


# ---------- parts of a file ----------

def assert_each_part_is_what_section_text_finds(text, markdown):
    lines = text.split("\n")
    parts = team.parts_of(text, markdown)
    for p in parts:
        found = team.section_text(text, p["name"], markdown)
        assert found is not None and found.split("\n", 1)[0] == lines[p["line"] - 1].strip(), p
    return parts


def test_parts_of_markdown_lists_its_headings_but_nothing_in_a_fence(budget):
    parts = assert_each_part_is_what_section_text_finds(README, True)
    assert [(p["name"], p["kind"]) for p in parts] == [
        ("Budget tools", "section"), ("Setup", "section"), ("Closing the books", "section"), ("Reports", "section")]
    setup = next(p for p in parts if p["name"] == "Setup")
    assert README.split("\n")[setup["line"] - 1] == "## Setup" and setup["line"] == 10  # not the one in the fence
    names = {p["name"] for p in parts}
    assert not names & {"Inside a fence", "Not a heading either", "Q&A for C# people"}  # fenced, or holds "#"


def test_parts_of_code_lists_functions_classes_and_top_level_settings(budget):
    parts = assert_each_part_is_what_section_text_finds(APP, False)
    assert [(p["name"], p["kind"]) for p in parts] == [
        ("TAX_RATE", "setting"), ("total", "function"), ("Report", "class"), ("render", "function")]


def test_a_name_that_would_link_an_earlier_part_isnt_listed():
    text = "# total\n\ndef total(items):\n    return sum(items)\n"  # section_text finds the comment first
    assert [p["name"] for p in assert_each_part_is_what_section_text_finds(text, False)] == []
    java = ("class Store {\n  private static final Map<String, String> cache = new HashMap<>();\n"
            "  public int size() {\n    return cache.size();\n  }\n}\n")
    assert [(p["name"], p["kind"]) for p in assert_each_part_is_what_section_text_finds(java, False)] == [
        ("Store", "class"), ("size", "function")]  # cache: section_text can't find a field with a generic type
    js = "const LIMIT = 5;\nconst total = (items) => items.length;\ntry:\n  x = 1\n"
    assert [(p["name"], p["kind"]) for p in assert_each_part_is_what_section_text_finds(js, False)] == [
        ("LIMIT", "setting"), ("total", "function")]  # not "try"
    json = '{\n  "timeout": 30,\n  "retries": {\n    "count": 3\n  }\n}\n'
    assert [(p["name"], p["kind"]) for p in assert_each_part_is_what_section_text_finds(json, False)] == [
        ("timeout", "setting"), ("retries", "setting")]


def test_api_parts_lists_a_text_files_parts_and_none_for_a_document(budget, engine):
    out = ui.api_parts({"project": "budget", "path": "src/app.py"}, {})
    assert out["path"] == "src/app.py" and out["kind"] == "Python" and out["text"] is True
    assert [p["name"] for p in out["parts"]] == ["TAX_RATE", "total", "Report", "render"]
    assert out["has_parts"] is True
    doc = ui.api_parts({"project": "budget", "path": "docs/Plan 2027.docx"}, {})
    assert doc["parts"] == [] and doc["text"] is False and doc["kind"] == "Word document" and doc["has_parts"]
    assert doc["message"] == ("Plan 2027.docx can't be read as a Word document (it may be damaged, protected or too "
                              "big), so it's linked as a whole file.")  # not a real one (see the fixture)


# ---------- links shown in plain words ----------

def test_files_describes_documents_sections_and_code_parts(budget):
    links = ("docs/Plan 2027.docx@c1-" + "a" * 40 + ",Budget 2027.xlsx@c1-" + "b" * 40 + ",notes.pdf@" + "c" * 40
             + ",README.md#Closing the books@" + "d" * 12 + ",src/app.py#total@" + "e" * 12
             + ",src/app.py#Report@" + "f" * 12 + ",src/app.py#TAX_RATE@" + "0" * 12 + ",data.bin@missing")
    shown = ui._files(links, budget)
    assert [{k: f[k] for k in ("path", "name", "folder", "kind", "part", "part_kind")} for f in shown] == [
        {"path": "docs/Plan 2027.docx", "name": "Plan 2027.docx", "folder": "docs", "kind": "Word document",
         "part": "", "part_kind": ""},
        {"path": "Budget 2027.xlsx", "name": "Budget 2027.xlsx", "folder": "", "kind": "Excel workbook",
         "part": "", "part_kind": ""},
        {"path": "notes.pdf", "name": "notes.pdf", "folder": "", "kind": "PDF", "part": "", "part_kind": ""},
        {"path": "README.md#Closing the books", "name": "README.md", "folder": "", "kind": "Markdown",
         "part": "Closing the books", "part_kind": "section"},
        {"path": "src/app.py#total", "name": "app.py", "folder": "src", "kind": "Python", "part": "total",
         "part_kind": "function"},
        {"path": "src/app.py#Report", "name": "app.py", "folder": "src", "kind": "Python", "part": "Report",
         "part_kind": "class"},
        {"path": "src/app.py#TAX_RATE", "name": "app.py", "folder": "src", "kind": "Python", "part": "TAX_RATE",
         "part_kind": "setting"},
        {"path": "data.bin", "name": "data.bin", "folder": "", "kind": "File", "part": "", "part_kind": ""}]
    assert shown[0]["hash"] == "c1-" + "a" * 40  # the stored link is still there for the page (undo uses it)
    without_folder = ui._files("src/app.py#total@" + "e" * 12)  # the folder isn't known: the kind isn't guessed
    assert (without_folder[0]["part"], without_folder[0]["part_kind"]) == ("total", "part")


def test_export_keeps_only_the_stored_link_fields(monkeypatch):
    from mnemolith import portability
    mem = {"id": "m1", "project": "budget", "text": "a fact", "status": "active", "source": "test",
           "created_at": "1796700000000", "files": "README.md#Setup@" + "a" * 12 + ",Plan.docx@c1-" + "b" * 40}

    class Pipe:
        def __init__(self):
            self.n = 0

        def execute_command(self, *args):
            self.n += 1

        def execute(self):
            return [["session", "s", "history", []]] * self.n

    class Db:
        def pipeline(self, transaction=False):
            return Pipe()
    monkeypatch.setattr(ui, "all_memories", lambda: [mem])
    monkeypatch.setattr(ui, "repo_locations", lambda: {})
    monkeypatch.setattr(server, "db", lambda: Db())
    (project,) = portability.export(["budget"])["projects"]
    assert project["memories"][0]["files"] == [{"path": "README.md#Setup", "hash": "a" * 12},
                                               {"path": "Plan.docx", "hash": "c1-" + "b" * 40}]


def test_a_time_windows_cannot_make_local_falls_back_to_utc(monkeypatch):
    from datetime import datetime as real
    from mnemolith import portability

    class Clock(real):
        @classmethod
        def fromtimestamp(cls, seconds, tz=None):
            if tz is None:
                raise OSError(22, "Invalid argument")  # what Windows raises for times it can't make local
            return real.fromtimestamp(seconds, tz)
    monkeypatch.setattr(portability, "datetime", Clock)
    assert portability._iso("1796700000000") == "2026-12-08T03:20:00+00:00"
    assert portability._iso("1") == "1970-01-01T00:00:00+00:00"


# ---------- path safety ----------

@pytest.mark.parametrize("path", ["../outside/secret.txt", "src/../../outside/secret.txt", "leak.txt",
                                  "out/secret.txt", "/etc/hosts", "README.md\0x"])
def test_a_path_outside_the_project_folder_is_refused(budget, engine, path, tmp_path):
    status, message = error_of(ui.api_parts, {"project": "budget", "path": path}, {})
    assert status == 400 and message.endswith("isn't in this project's folder.")
    status, _message = error_of(ui.api_note, {}, {"project": "budget", "text": "a note", "files": [path]})
    assert status == 400
    absolute = str(budget / "README.md")  # even inside the folder, an absolute path isn't taken
    assert error_of(ui.api_parts, {"project": "budget", "path": absolute}, {})[0] == 400
    assert engine.sent("MEM.ADD") == []


def test_api_files_lists_only_files_inside_the_project_folder(budget, engine):
    listed = [f["path"] for f in ui.api_files({"project": "budget"}, {})["files"]]
    assert sorted(listed) == ["Budget 2027.xlsx", "README.md", "docs/Plan 2027.docx", "notes.pdf", "src/app.py"]
    found = ui.api_files({"project": "budget", "q": "PLAN"}, {})["files"]
    assert [(f["path"], f["kind"], f["text"]) for f in found] == [("docs/Plan 2027.docx", "Word document", False)]


def test_api_files_leaves_out_a_tracked_symlink_that_leads_outside(tmp_path, engine, monkeypatch):
    need_symlinks(tmp_path)
    root = tmp_path / "shop"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("outside", encoding="utf-8")
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    os.symlink(tmp_path / "secret.txt", root / "leak.txt")
    for args in (["init", "-q"], ["add", "."]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    monkeypatch.setattr(ui, "repo_for", lambda project: root)
    assert "leak.txt" in team.files_in(root)  # git lists it
    assert [f["path"] for f in ui.api_files({"project": "shop"}, {})["files"]] == ["a.py"]


def test_more_is_said_when_the_list_is_cut(budget, engine, monkeypatch):
    monkeypatch.setattr(ui, "MAX_LISTED", 2)
    out = ui.api_files({"project": "budget"}, {})
    assert len(out["files"]) == 2 and out["more"] is True


# ---------- plain words when adding a folder ----------

def test_adding_a_folder_speaks_of_folders_not_repos(tmp_path, monkeypatch):
    values = {}

    class Db:
        def get(self, k):
            return values.get(k)

        def set(self, k, v):
            values[k] = v
    monkeypatch.setattr(server, "db", lambda: Db())
    one, two = tmp_path / "a" / "budget", tmp_path / "b" / "budget"
    one.mkdir(parents=True)
    two.mkdir(parents=True)
    repos.add(str(one))
    messages = []
    for path in (str(two), str(tmp_path / "nope")):
        with pytest.raises(repos.RepoError) as e:
            repos.add(path)
        messages.append(str(e.value))
    assert messages[0].startswith("Another folder with the same name, budget, is already added")
    assert messages[1] == f"There's no folder at {tmp_path / 'nope'}."
    monkeypatch.setattr(repos.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(repos.RepoError) as e:
        repos.pick_folder()
    messages.append(str(e.value))
    for m in messages:
        words = m.replace(str(tmp_path), "<folder>").lower()  # the tmp folder's own name holds "repos"
        assert "repo" not in words and "git" not in words, m


# ---------- fix round 1 ----------

def test_a_file_with_a_hash_sign_in_its_name_is_listed_as_one_file(budget, engine):
    (budget / "Q1#2 review.md").write_text("# Review\n\nfine\n", encoding="utf-8")
    (found,) = ui.api_files({"project": "budget", "q": "review"}, {})["files"]
    assert (found["path"], found["name"], found["part"], found["kind"]) == ("Q1#2 review.md", "Q1#2 review.md", "",
                                                                            "Markdown")
    parts = ui.api_parts({"project": "budget", "path": "Q1#2 review.md"}, {})
    assert (parts["name"], parts["part"]) == ("Q1#2 review.md", "") and [p["name"] for p in parts["parts"]] == ["Review"]


@pytest.mark.parametrize("path", [".env", ".env.local", "src/.env.production", ".git/config", "src/.git/HEAD"])
def test_env_files_and_anything_in_git_are_never_read_or_linked(budget, engine, path):
    (budget / path).parent.mkdir(parents=True, exist_ok=True)
    (budget / path).write_text("DEBUG=1\n", encoding="utf-8")
    expected = (400, f"{path} can hold passwords or keys, so it can't be linked or read here.")
    assert error_of(ui.api_parts, {"project": "budget", "path": path}, {}) == expected
    assert error_of(ui.api_note, {}, {"project": "budget", "text": "a note", "files": [path]}) == (
        400, f"{path} can hold passwords or keys, so it can't be linked or read here.")
    assert error_of(ui.api_note, {}, {"project": "budget", "text": "a note", "files": [path + "#DEBUG"]})[0] == 400
    assert path not in [f["path"] for f in ui.api_files({"project": "budget"}, {})["files"]]
    assert engine.sent("MEM.ADD") == []


def test_a_file_named_like_env_but_not_one_can_still_be_linked(budget, engine):
    (budget / "env.md").write_text("# Env\n", encoding="utf-8")
    (budget / "environment.py").write_text("X = 1\n", encoding="utf-8")
    out = ui.api_note({}, {"project": "budget", "text": "a note", "files": ["env.md", "environment.py#X"]})
    assert out["ok"]


def test_parts_are_capped(budget, engine):
    many = "".join(f"## Part {i}\n\ntext\n\n" for i in range(team.MAX_PARTS + 50))
    assert len(team.parts_of(many, markdown=True)) == team.MAX_PARTS
    (budget / "long.md").write_text(many, encoding="utf-8")
    parts = ui.api_parts({"project": "budget", "path": "long.md"}, {})["parts"]
    assert len(parts) == team.MAX_PARTS and parts[-1]["name"] == f"Part {team.MAX_PARTS - 1}"


def test_a_busy_file_is_refused_and_nothing_is_saved(budget, engine, monkeypatch):
    def busy(paths, root):
        raise server.FileBusy("README.md kept changing while it was read. Try again in a moment.")
    monkeypatch.setattr(server, "link_files", busy)
    status, message = error_of(ui.api_note, {}, {"project": "budget", "text": "a note", "files": ["README.md"]})
    assert status == 409 and "kept changing" in message
    assert engine.sent("MEM.ADD") == []


def test_an_edit_close_to_another_memory_names_it(budget, engine):
    other = engine.add("budget", "Q3 totals are from Forecast.")
    old = engine.add("budget", "Q3 totals come from Actuals.")
    engine.conflicts["Q3 totals come from the Actuals sheet."] = other
    out = ui.api_memory_edit({}, {"id": old, "text": "Q3 totals come from the Actuals sheet."})
    assert out["related"] == {"id": other, "text": "Q3 totals are from Forecast."}
    assert "note" not in out


def test_an_edit_closes_only_the_pair_the_engine_re_paired_with_the_new_wording(budget, engine):
    """Two open pairs, A-B and C-B. B is reworded; the engine pairs the new wording with A only (its nearest). A-B
    is closed (the decision moved to A-newB); C-B stays open, still showing the replaced memory."""
    a = engine.add("budget", "Q3 totals are from Forecast.")
    c = engine.add("budget", "Q3 totals come from the board pack.")
    engine.conflicts["Q3 totals come from Actuals."] = a
    b = ui.api_note({}, {"project": "budget", "text": "Q3 totals come from Actuals."})["id"]
    engine.pending.append((b, c))
    assert engine.pending == [(b, a), (b, c)]
    engine.conflicts["Q3 totals come from the Actuals sheet."] = a  # the engine re-pairs the new wording with A
    new_b = ui.api_memory_edit({}, {"id": b, "text": "Q3 totals come from the Actuals sheet."})["id"]
    assert (b, a) not in engine.pending  # closed: the same decision is now A-newB
    assert (b, c) in engine.pending  # left open: nothing re-paired C
    assert (new_b, a) in engine.pending
    assert [x[1:] for x in engine.sent("MEM.RESOLVE")] == [(b, a, "KEEP")]


def test_a_pair_whose_neighbour_isnt_re_paired_stays_open(budget, engine):
    """The new wording isn't close to anything (or close to another memory): every old pair stays open, whichever
    side the replaced memory is on."""
    a = engine.add("budget", "Q3 totals are from Forecast.")
    engine.conflicts["Q3 totals come from Actuals."] = a
    b = ui.api_note({}, {"project": "budget", "text": "Q3 totals come from Actuals."})["id"]
    newer = engine.add("budget", "Totals: Actuals.")
    engine.pending.append((newer, b))  # B as the older one of a pair, too
    other = engine.add("budget", "Shipping is free over 50.")
    engine.conflicts["Shipping is free over 60."] = other  # re-paired with an unrelated memory
    new_b = ui.api_memory_edit({}, {"id": b, "text": "Shipping is free over 60."})["id"]
    assert engine.pending == [(b, a), (newer, b), (new_b, other)]
    assert engine.sent("MEM.RESOLVE") == []


def test_an_edit_of_a_stale_memory_whose_status_call_fails_is_active_with_the_old_hashes_and_said(budget, engine):
    """The one failure state left: the status call fails, so the new memory is active with the old file versions; the
    next check flags it again. The reply has the new id and says so."""
    saved = server.link_files(["src/app.py#total"], budget)
    reason = f"`total` in src/app.py changed {server.FILE_CHANGE}"
    old = engine.add("budget", "total adds the tax.", saved, status="stale", history=[["1", "active -> stale", reason]])
    engine.fail.add("MEM.STATUS")
    out = ui.api_memory_edit({}, {"id": old, "text": "total adds TAX_RATE on top."})
    new = out["id"]
    assert out["ok"] and new != old and engine.mems[old]["status"] == "superseded"
    assert engine.mems[new]["status"] == "active" and engine.mems[new]["files"] == saved  # the old hashes
    assert out["note"] == (f"The new wording is saved as {new}, but the dashboard couldn't finish recording the "
                           f"change: Connection closed by server.. For now {new} shows as active; it's flagged again "
                           f"when its files are next checked, because it still has the old file versions.")
    assert [c[1] for c in engine.calls if c[0] == "MEM.STATUS"] == [new]  # one try, no second call
    engine.fail.clear()
    assert error_of(ui.api_memory_edit, {}, {"id": old, "text": "again"})[0] == 409  # a retry is refused


def test_an_edit_whose_status_call_fails_still_returns_the_new_id(budget, engine):
    old = engine.add("budget", "a fact")
    engine.fail.add("MEM.STATUS")
    out = ui.api_memory_edit({}, {"id": old, "text": "a better fact"})
    assert out["ok"] and out["id"] in engine.mems and engine.mems[old]["status"] == "superseded"
    assert "couldn't finish recording" in out["note"] and "Connection closed" in out["note"]


def test_a_memory_retired_while_being_edited_is_refused_and_nothing_is_saved(budget, engine, monkeypatch):
    old = engine.add("budget", "a fact")

    def embed_then_retire(text):  # another tool retires it while the new wording is embedded
        engine.set_status(old, "stale", "retired from the CLI")
        return ["0.1"]
    monkeypatch.setattr(server, "embed", embed_then_retire)
    status, message = error_of(ui.api_memory_edit, {}, {"id": old, "text": "a better fact"})
    assert status == 409 and message.startswith(f"Not saved: {old} changed while you were editing it")
    assert engine.sent("MEM.ADD") == [] and engine.mems[old]["status"] == "stale"


def test_a_plain_folder_gets_no_github_link_and_a_github_repo_does(tmp_path, monkeypatch):
    plain, repo = tmp_path / "budget", tmp_path / "shop"
    plain.mkdir()
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:someone/shop.git"], cwd=repo, check=True)
    monkeypatch.setattr(ui, "_githubs", {})
    monkeypatch.setattr(ui, "repo_locations", lambda: {"budget": str(plain), "shop": str(repo)})
    monkeypatch.setattr(ui, "removed_projects", lambda: {})
    monkeypatch.setattr(ui, "all_memories", lambda: [])
    monkeypatch.setattr(ui.mender, "enabled", lambda: False)
    asked = []
    real = repos.github_remote
    monkeypatch.setattr(repos, "github_remote", lambda path: asked.append(path) or real(path))
    got = {p["name"]: p["github"] for p in ui.api_projects({}, {})["projects"]}
    assert got == {"budget": None, "shop": "someone/shop"}
    ui.api_projects({}, {})
    assert len(asked) == 2  # read once per folder, not on every page load


# ---------- fix round 2 ----------

@pytest.mark.parametrize("name", ["deadline", "kind", "text"])
def test_a_file_named_like_a_cache_key_doesnt_break_the_list(budget, name):
    (budget / name).write_text("def f():\n    pass\n\nclass C:\n    pass\n", encoding="utf-8")
    links = server.link_files([f"{name}#f", f"{name}#C", "src/app.py#total"], budget)
    texts = {}
    shown = ui._files(links, budget, texts)
    assert [(f["name"], f["part"], f["part_kind"]) for f in shown] == [
        (name, "f", "function"), (name, "C", "class"), ("app.py", "total", "function")]
    again = ui._files(links, budget, texts)  # the same request cache used twice
    assert [f["part_kind"] for f in again] == ["function", "class", "function"]


def test_a_failed_read_shows_part_and_isnt_kept(budget, monkeypatch):
    monkeypatch.setattr(ui, "_kinds", {})
    links = server.link_files(["src/app.py#total"], budget)
    real = type(budget).read_bytes

    def broken(self):
        if self.name == "app.py":
            raise PermissionError("not now")
        return real(self)
    monkeypatch.setattr(type(budget), "read_bytes", broken)
    assert ui._files(links, budget)[0]["part_kind"] == "part"  # the display fallback stays
    assert ui._kinds == {}  # a failure isn't kept as an answer
    monkeypatch.setattr(type(budget), "read_bytes", real)
    assert ui._files(links, budget)[0]["part_kind"] == "function"  # found once the file can be read
    assert list(ui._kinds.values()) == ["function"]


def test_a_failed_stat_isnt_kept(budget, monkeypatch):
    monkeypatch.setattr(ui, "_kinds", {})
    assert ui._part_kind(budget, "src/gone.py", "total", {}) == "part"
    assert ui._kinds == {}


@pytest.mark.parametrize("path", [".ENV", ".Env.local", "src/.ENV.production", ".GIT/config", "src/.Git/HEAD"])
def test_env_and_git_are_refused_whatever_the_case(budget, engine, path):
    (budget / path).parent.mkdir(parents=True, exist_ok=True)
    (budget / path).write_text("DEBUG=1\n", encoding="utf-8")
    assert error_of(ui.api_parts, {"project": "budget", "path": path}, {}) == (
        400, f"{path} can hold passwords or keys, so it can't be linked or read here.")
    assert error_of(ui.api_note, {}, {"project": "budget", "text": "a note", "files": [path]})[0] == 400
    assert engine.sent("MEM.ADD") == []


def test_a_symlink_to_an_env_file_or_into_git_is_refused(budget, engine):
    need_symlinks(budget)
    (budget / ".env").write_text("DEBUG=1\n", encoding="utf-8")
    (budget / ".git").mkdir()
    (budget / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    os.symlink(budget / ".env", budget / "notes.txt")
    os.symlink(budget / ".git" / "config", budget / "settings.ini")
    for link in ("notes.txt", "settings.ini"):
        assert error_of(ui.api_parts, {"project": "budget", "path": link}, {}) == (
            400, f"{link} can hold passwords or keys, so it can't be linked or read here.")
        assert error_of(ui.api_note, {}, {"project": "budget", "text": "a note", "files": [link]})[0] == 400
    listed = [f["path"] for f in ui.api_files({"project": "budget"}, {})["files"]]
    assert "notes.txt" not in listed and "settings.ini" not in listed
    assert engine.sent("MEM.ADD") == []


@pytest.mark.parametrize("url, slug", [
    ("https://github.com/someone/shop.git", "someone/shop"),
    ("https://github.com/someone/shop", "someone/shop"),
    ("https://GITHUB.com/someone/shop", "someone/shop"),
    ("https://user@github.com/someone/shop.git", "someone/shop"),
    ("git@github.com:someone/shop.git", "someone/shop"),
    ("ssh://git@github.com/someone/shop.git", "someone/shop"),
    ("ssh://git@github.com:22/someone/shop", "someone/shop"),
    ("https://evil.com/github.com/a/b", None),
    ("https://evilgithub.com/a/b", None),
    ("evilgithub.com/a/b", None),
    ("git@evilgithub.com:a/b.git", None),
    ("javascript:alert(1)//github.com/a/b", None),
    ("https://github.com.evil.com/a/b", None),
    ("https://github.com/../x", None),
    ("https://gitlab.com/a/b", None),
    ("", None),
])
def test_only_a_remote_on_github_com_itself_gives_a_link(url, slug):
    assert repos.github_slug(url) == slug


def test_a_file_whose_real_place_cant_be_worked_out_is_refused(budget, engine, monkeypatch):
    """When the check of where a link really leads fails, the file is refused, not taken as safe."""
    class Unknown:  # what _inside returns, whose place relative to the folder can't be worked out
        def relative_to(self, other):
            raise OSError("can't tell")
    real_inside = ui._inside
    monkeypatch.setattr(ui, "_inside", lambda root, rel: Unknown() if rel == "README.md" else real_inside(root, rel))
    assert ui._private_at(budget, "README.md") is True
    assert error_of(ui.api_parts, {"project": "budget", "path": "README.md"}, {}) == (
        400, "README.md can hold passwords or keys, so it can't be linked or read here.")
    assert error_of(ui.api_note, {}, {"project": "budget", "text": "a note", "files": ["README.md#Setup"]})[0] == 400
    assert engine.sent("MEM.ADD") == []
