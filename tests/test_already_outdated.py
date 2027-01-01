"""No false all-clear for a memory that is already outdated.

The scenario these tests reproduce: a memory is linked to one sheet of an Excel workbook and the dashboard is open in
the browser. The sheet changes. The dashboard's tab asks /api/attention whenever it gets focus, and that runs
check_staleness, which marks the memory outdated. When Claude asks next, the check only looks at current memories and
only reports the ones that went outdated in that call, so before this change check_stale answered "All memories
linked to files are still up to date." and recall said nothing about it. This is consistent with a report from
Windows 11 with 0.5.0b4 in Claude Desktop (a memory linked to an Excel sheet; the dashboard showed it outdated while
Claude said every memory was up to date); the sequence on that machine was not observed directly.

Now check_stale never says everything is up to date while a memory of the project is outdated because a linked file
changed and is waiting for a decision: it lists those in full, apart from the ones that went outdated just now. recall
names them in one short line (how many, their ids, what to do) on every recall while they wait: in Claude Desktop the
server lives as long as the app, so "once a session" would have left every later chat silent.

No engine, no Java, no network: the in-memory engine of tests/test_desktop_prep.py, folders in tmp_path.
"""
import pytest
import redis

from mnemolith import server, ui
from test_couldnt_check import refuse_files
from test_document_parts import xlsx
from test_false_deleted import e  # noqa: F401  (fixture: the in-memory engine, config.HOME in tmp)

PROJECT = "shop"
TEXT = "The base price is 120."
SHEET = [("Q1", "visible", {"A1": "Base price", "B1": 120})]
CHANGED = [("Q1", "visible", {"A1": "Base price", "B1": 150})]
ALL_CLEAR = ("still up to date", "still match", "every memory", "Every linked", "Nothing to fix")
NOTICE = "marked outdated and waiting for a decision"  # recall's short line


@pytest.fixture(params=["terminal", "plain"])
def mode(request, monkeypatch):
    if request.param == "plain":
        monkeypatch.setenv("MNEMOLITH_NO_TERMINAL", "1")
    return request.param


def add(e, mid, text, files):
    e.mems[mid] = {"id": mid, "project": PROJECT, "text": text, "status": "active", "source": "test",
                   "session": "s", "files": files, "created_at": "1", "history": []}


@pytest.fixture
def shop(tmp_path, e, monkeypatch):
    """Project "shop", recorded at its folder, with a workbook and one memory linked to its sheet Q1."""
    root = tmp_path / "user" / PROJECT
    root.mkdir(parents=True)
    xlsx(root / "prices.xlsx", SHEET)
    assert server.git_top_of(root) is None, "tmp_path must not be inside a git repo for these tests"
    e.values[server.REPO_KEY + PROJECT] = str(root)
    e.values[server.AUTO_KEY + PROJECT] = ""
    add(e, "m1", TEXT, server.link_files(["prices.xlsx#Q1"], root))
    monkeypatch.chdir(root)
    monkeypatch.setenv("MNEMOLITH_REPO", str(root))
    return root


def marked_earlier(e, mid="m1", reason=None):
    """As an earlier check (the dashboard's, another session's) leaves it: stale, its reason the file change in the
    words check_staleness stores ("`Q1` in prices.xlsx changed since this was saved")."""
    if reason is None:
        root = server.project_root(PROJECT)[0]
        reason = f"{server.what_happened('prices.xlsx#Q1', 'x', 'y', root)} {server.FILE_CHANGE}"
    e.mems[mid]["status"] = "stale"
    e.mems[mid]["history"].append(["2", "active -> stale", reason])


def says_waiting(reply: str, mid: str = "m1") -> bool:
    """check_stale's list of the ones marked earlier (each in full)."""
    return f"[{mid}]" in reply and "marked outdated earlier" in reply and "waiting for a decision" in reply


def notice(reply: str) -> str:
    """recall's line about the memories marked outdated earlier, or ""."""
    return next((line for line in reply.splitlines() if NOTICE in line), "")


def names(reply: str, *mids: str) -> bool:
    """recall's notice is there and names exactly these ids."""
    line = notice(reply)
    ids = line.split("changed: ", 1)[1].split(".", 1)[0].split(" and ")[0].split(", ") if line else []
    return set(ids) == set(mids)


def no_all_clear(reply: str) -> bool:
    return not any(words in reply for words in ALL_CLEAR)


def engine_fails(e, monkeypatch, when, error=None):
    """The engine raises `error` (EngineDown by default) for the commands `when(args)` picks; everything else is
    answered."""
    def run(*args):
        if when(args):
            raise error or server.EngineDown("its engine isn't running")
        return e(*args)
    monkeypatch.setattr(server, "run", run)


# ---------- a memory already marked outdated ----------

def test_check_stale_names_a_memory_already_outdated_and_never_says_all_clear(e, shop, mode):
    marked_earlier(e)
    reply = server.check_stale()
    assert no_all_clear(reply), reply
    assert says_waiting(reply) and TEXT in reply, reply
    assert ("sheet “Q1” in prices.xlsx" if mode == "plain" else "`Q1` in prices.xlsx changed") in reply, reply
    assert "confirm_memory" in reply and 'remember(..., replaces="<id>")' in reply, reply


def test_recall_tells_claude_a_memory_is_already_outdated(e, shop, mode):
    marked_earlier(e)
    reply = server.recall("base price")
    assert names(reply, "m1"), reply
    line = notice(reply)
    assert line == ("1 memory of this project is marked outdated and waiting for a decision, because files it "
                    "depends on changed: m1. check_stale shows what changed. If one is still true, call "
                    "confirm_memory; if it's wrong, save the corrected fact with remember(..., replaces=\"<id>\")."), line
    assert TEXT not in line and "prices.xlsx" not in line  # the detail is check_stale's and list_stale's


def test_the_real_order_the_dashboard_checks_first_then_claude_asks(e, shop, mode):
    xlsx(shop / "prices.xlsx", CHANGED)  # the sheet changes (B1 from 120 to 150)
    got = ui.api_attention({"project": PROJECT}, None)  # the dashboard's tab gets focus
    assert [m["id"] for m in got["stale"]] == ["m1"] and e.mems["m1"]["status"] == "stale"
    reply = server.check_stale()
    assert no_all_clear(reply) and says_waiting(reply), reply
    assert server.check_staleness() == []  # nothing is marked twice: it went outdated once, in the dashboard
    assert names(server.recall("base price"), "m1")  # check_stale named it, and recall still does
    assert says_waiting(server.check_stale())  # and check_stale every time too


def test_recall_after_the_dashboard_check_is_not_silent(e, shop):
    xlsx(shop / "prices.xlsx", CHANGED)
    ui.api_attention({"project": PROJECT}, None)
    reply = server.recall("base price")
    assert names(reply, "m1"), reply


# ---------- named on every recall while it waits ----------

def test_two_recalls_in_a_row_both_name_it(e, shop):
    marked_earlier(e)
    assert names(server.recall("base price"), "m1")
    assert names(server.recall("base price"), "m1")  # a later chat in the same Claude Desktop run
    add(e, "m2", "Shipping is free over 50.", server.link_files(["prices.xlsx#Q1"], shop))
    marked_earlier(e, "m2")
    again = server.recall("base price")
    assert names(again, "m1", "m2") and notice(again).startswith("2 memories of this project are marked"), again


def test_a_memory_marked_again_after_it_was_confirmed_is_still_named(e, shop):
    marked_earlier(e)
    assert names(server.recall("base price"), "m1")
    e.mems["m1"]["status"] = "active"
    e.mems["m1"]["history"].append(["3", "stale -> active", "confirmed still true"])
    assert notice(server.recall("base price")) == ""  # confirmed: nothing waits
    e.mems["m1"]["status"] = "stale"
    e.mems["m1"]["history"].append(["4", "active -> stale", f"prices.xlsx#Q1 changed {server.FILE_CHANGE}"])
    assert names(server.recall("base price"), "m1")


def test_more_than_ten_waiting_gives_ten_ids_and_a_count(e, shop):
    for n in range(2, 14):  # m1 to m13
        add(e, f"m{n}", f"Fact number {n}.", server.link_files(["prices.xlsx#Q1"], shop))
    for n in range(1, 14):
        marked_earlier(e, f"m{n}")
    line = notice(server.recall("base price"))
    assert line.startswith("13 memories of this project are marked outdated"), line
    ids = line.split("changed: ", 1)[1].split(" and ", 1)[0].split(", ")
    assert len(ids) == 10 and set(ids) <= {f"m{n}" for n in range(1, 14)}, line
    assert " and 3 more." in line, line
    reply = server.check_stale()
    assert reply.count("was marked outdated earlier") == 10 and "(and 3 more)" in reply, reply


def test_a_memory_retired_on_purpose_is_not_waiting(e, shop):
    marked_earlier(e, reason="wrong: prices moved to the website")  # mark_outdated / the dashboard's Retire
    assert server.check_stale() == "All memories linked to files are still up to date."
    assert notice(server.recall("base price")) == ""


def test_another_projects_outdated_memory_is_not_named(e, shop):
    e.mems["m9"] = {"id": "m9", "project": "elsewhere", "text": "Other fact.", "status": "stale", "source": "test",
                    "session": "s", "files": "", "created_at": "1",
                    "history": [["2", "active -> stale", f"a.py changed {server.FILE_CHANGE}"]]}
    assert server.check_stale() == "All memories linked to files are still up to date."
    assert notice(server.recall("base price")) == ""


def test_check_stale_keeps_just_now_and_earlier_apart(e, shop):
    add(e, "m2", "Shipping is free over 50.", server.link_files(["prices.xlsx#Q1"], shop))
    marked_earlier(e)  # m1 by the dashboard; m2 goes outdated in this check
    xlsx(shop / "prices.xlsx", CHANGED)
    reply = server.check_stale()
    now, _, earlier = reply.partition("marked outdated earlier")
    assert '[m2] "Shipping is free over 50." is now marked outdated' in now and "[m1]" not in now, reply
    assert "[m1]" in earlier and "[m2]" not in earlier, reply


def test_with_mender_on_both_point_to_list_stale(e, shop, monkeypatch):
    monkeypatch.setattr(server, "MENDER_ON", True)
    monkeypatch.setattr(server, "_refresh_drafts", lambda: None)
    monkeypatch.setattr(server, "_waiting_fixes", lambda: 0)
    marked_earlier(e)
    reply = server.check_stale()
    assert says_waiting(reply) and "call list_stale, then propose_fix" in reply, reply
    line = notice(server.recall("base price"))
    assert line.endswith("Mender drafts fixes for the user to approve: call list_stale to see what changed, and "
                         "propose_fix for any without a draft."), line
    assert "confirm_memory" not in line


def test_one_marked_in_this_recall_keeps_its_header_and_is_not_listed_twice(e, shop):
    add(e, "m2", "Shipping is free over 50.", server.link_files(["prices.xlsx#Q1"], shop))
    marked_earlier(e, "m2")  # m2 by the dashboard; m1 goes outdated in this recall
    xlsx(shop / "prices.xlsx", CHANGED)
    e.mems["m2"]["files"] = ""  # so only m1 is marked by this recall's own check
    reply = server.recall("base price")
    assert "These memories were just marked outdated because files they depend on changed." in reply, reply
    assert reply.count("[m1]") == 1 and names(reply, "m2"), reply  # m1 under the header, m2 in the notice
    assert names(server.recall("base price"), "m1", "m2")  # the next recall: both wait


# ---------- with something else wrong too ----------

def test_a_waiting_memory_and_a_file_that_could_not_be_read_are_both_said(e, shop, monkeypatch):
    (shop / "notes.txt").write_text("Deploys go out on Fridays.\n", encoding="utf-8")
    add(e, "m2", "Deploys go out on Fridays.", server.link_files(["notes.txt"], shop))
    marked_earlier(e)
    refuse_files(monkeypatch, {"notes.txt"})
    reply = server.check_stale()
    assert says_waiting(reply) and "[m2] wasn't checked against notes.txt" in reply, reply
    assert no_all_clear(reply), reply
    reply = server.recall("deploys")
    assert names(reply, "m1") and "[m2] wasn't checked against notes.txt" in reply, reply


def test_check_stale_with_the_folder_gone_gives_only_the_folder_notice(e, shop, monkeypatch):
    marked_earlier(e)
    real_check = server.check_staleness

    def folder_gone(*a, report=None, **k):  # the folder went away between _folder_problem() and the check
        report.update({"root": shop, "folder": {"project": PROJECT, "folder": str(shop), "gone": True,
                                                "memories": ["m1"]}})
        return []
    monkeypatch.setattr(server, "check_staleness", folder_gone)
    reply = server.check_stale()
    assert reply == server.couldnt_check_note(snap={"folder": {"project": PROJECT, "folder": str(shop), "gone": True,
                                                               "memories": ["m1"]}})[0], reply
    assert no_all_clear(reply) and "[m1]" not in reply, reply
    monkeypatch.setattr(server, "check_staleness", real_check)
    assert names(server.recall("base price"), "m1")  # the next recall still names it


def test_recall_with_the_history_lookup_down_still_answers_and_then_names_it(e, shop, monkeypatch):
    marked_earlier(e)
    engine_fails(e, monkeypatch, lambda args: args[0] == "MEM.SEARCH" and "STATUS" in args)  # past_versions
    reply = server.recall("base price")
    assert reply.startswith("Project shop") and "No current memories match this" in reply, reply  # best effort
    monkeypatch.setattr(server, "run", e)
    assert names(server.recall("base price"), "m1")  # the next good recall names it


@pytest.mark.parametrize("error", [server.EngineDown("its engine isn't running"),
                                   redis.ConnectionError("Error 61 connecting to localhost"),
                                   redis.TimeoutError("Timeout reading from socket")],
                         ids=["engine-down", "unreachable", "timeout"])
def test_recall_with_the_waiting_lookup_failing_says_so(e, shop, monkeypatch, error):
    marked_earlier(e)
    engine_fails(e, monkeypatch, lambda args: args[0] == "MEM.LIST" and "stale" in args, error)
    reply = server.recall("base price")
    assert reply.startswith("Project shop") and "No current memories match this" in reply, reply  # still answers
    assert "Couldn't look up which memories were marked outdated earlier and are waiting for a decision: call " \
           "check_stale." in reply, reply
    assert no_all_clear(reply), reply


def test_recall_with_a_bug_in_the_waiting_lookup_logs_it_and_still_answers(e, shop, monkeypatch, capsys):
    marked_earlier(e)

    def broken(_project):
        raise ValueError("a bug")
    monkeypatch.setattr(server, "outdated_waiting", broken)
    reply = server.recall("base price")
    assert reply.startswith("Project shop") and "No current memories match this" in reply, reply  # still answers
    assert NOTICE not in reply and "Couldn't look up" not in reply, reply  # no notice line at all
    out, err = capsys.readouterr()
    assert "Mnemolith couldn't list the memories already marked outdated: ValueError: a bug" in err, err
    assert "Traceback" in err, err
    assert out == "", out  # stdout carries the MCP protocol


def test_recall_with_a_current_hit_and_a_waiting_memory_names_it_after_the_hits(e, shop, monkeypatch):
    add(e, "m2", "Shipping is free over 50.", "")
    marked_earlier(e)

    def run(*args):  # the in-memory engine's search finds nothing; here it finds m2
        if args[0] == "MEM.SEARCH" and "STATUS" not in args:
            return [["m2", "0.9", "Shipping is free over 50."]]
        return e(*args)
    monkeypatch.setattr(server, "run", run)
    reply = server.recall("shipping")
    assert "[m2]" in reply and "Shipping is free over 50." in reply, reply
    assert "No current memories match this" not in reply, reply
    assert names(reply, "m1"), reply
    assert reply.index("[m2]") < reply.index(notice(reply)), reply


def test_recall_s_early_answers_carry_no_waiting_notice(e, shop, monkeypatch):
    marked_earlier(e)
    real_starting = server._starting
    monkeypatch.setattr(server, "_starting", lambda *a, **k: "Mnemolith is still starting.")
    assert server.recall("base price") == "Mnemolith is still starting."
    monkeypatch.setattr(server, "_starting", real_starting)
    monkeypatch.setenv("MNEMOLITH_REPO", str(shop / "gone"))  # the folder setting names a folder that isn't there
    reply = server.recall("base price")
    assert reply == server._folder_problem() and NOTICE not in reply, reply


def test_check_stale_with_the_engine_down_in_the_waiting_lookup_says_store_down(e, shop, monkeypatch):
    marked_earlier(e)
    engine_fails(e, monkeypatch, lambda args: args[0] == "MEM.LIST" and "stale" in args)
    reply = server.check_stale()
    assert reply == server.store_down(server.EngineDown("its engine isn't running")), reply
    assert no_all_clear(reply), reply


def test_the_check_command_help_says_outdated(monkeypatch, capsys):
    from mnemolith import cli, legacy
    monkeypatch.setattr(legacy, "migrate_home", lambda: "")
    monkeypatch.setenv("COLUMNS", "200")  # argparse wraps at the terminal's width
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "check mark memories outdated when their linked files change" in out, out
    assert "retire memories whose linked files changed" not in out
