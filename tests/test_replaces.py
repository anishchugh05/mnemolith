"""remember(fact, replaces="mX") always stores the fact and retires mX, however close the two texts are, or does
neither. The engine's MEM.ADD takes REPLACES <id> and does both in one command: it skips the near-identical merge
(similarity >= 0.97), records no conflict with <id> (a conflict with any other close memory is still recorded), and
marks <id> superseded. It refuses, storing nothing, an <id> that doesn't exist, is in another project or is already
superseded. The append-only log never carries REPLACES: the replace is logged as ONE MEM.ADD line with ID, CREATED and
RETIRES <id>, so a replay (or a log cut off mid-line) keeps both changes or neither.

The first tests need no engine: it's stood in for. The ones marked `engine` start a real engine from this repo's jar,
in a scratch folder on a free port, and stop it afterwards. Run them with `python -m pytest tests -m engine`.
"""
import socket
import subprocess
import time
import warnings

import pytest
import redis

from mnemolith import engine, hints, server


# ---------- the engine stood in for ----------

class StandIn:
    """Answers MEM.GET / MEM.WHY / MEM.STATUS for a few memories and records every command."""

    def __init__(self, memories):
        self.memories = memories  # id -> {"project", "status", "text", "why"}
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        m = self.memories.get(args[1]) if len(args) > 1 else None
        if args[0] == "MEM.GET":
            return None if m is None else ["project", m["project"], "status", m["status"], "text", m["text"]]
        if args[0] == "MEM.WHY":
            return ["history", [["1", m["why"][0], m["why"][1]]] if m.get("why") else []]
        if args[0] == "MEM.STATUS":
            m["status"] = args[2]
            return "OK"
        return []

    def sent(self, command):
        return [c for c in self.calls if c[0] == command]


@pytest.fixture
def standin(monkeypatch):
    engine_ = StandIn({
        "m12": {"project": "shop", "status": "active", "text": "X uses a 2 s budget"},
        "m13": {"project": "shop", "status": "stale", "text": "Y reads config.toml"},
        "m14": {"project": "shop", "status": "superseded", "text": "the database is Postgres",
                "why": ("active -> superseded", 'replaced by m50: "we migrated to MySQL"')},
        "m30": {"project": "billing", "status": "active", "text": "invoices are PDFs"},
    })
    monkeypatch.setattr(server, "run", engine_)
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "root_for_save", lambda: None)
    monkeypatch.setattr(server, "embed", lambda text: ["0.1"])
    return engine_


@pytest.fixture
def added(standin, monkeypatch):
    """What remember asked add_memory to store, with its keyword arguments. It's stored as m60."""
    calls = []

    def add(*a, **k):
        calls.append((a, k))
        standin.memories["m60"] = {"project": "shop", "status": "active", "text": a[1]}
        return "m60", "created", ""
    monkeypatch.setattr(server, "add_memory", add)
    return calls


def _nothing_saved(monkeypatch):
    monkeypatch.setattr(server, "embed", lambda text: pytest.fail("a refused fact shouldn't be embedded"))
    monkeypatch.setattr(server, "add_memory", lambda *a, **k: pytest.fail("a refused fact shouldn't be stored"))


def test_add_memory_sends_replaces_only_when_given(monkeypatch):
    sent = []
    monkeypatch.setattr(server, "run", lambda *args: sent.append(args) or ["m60", "created", ""])
    server.add_memory("shop", "a fact", vector=["0.1"], replaces="m12")
    server.add_memory("shop", "a fact", vector=["0.1"])
    with_it, without = sent
    assert with_it[with_it.index("REPLACES") + 1] == "m12"
    assert with_it.index("REPLACES") < with_it.index("VECTOR")
    assert "REPLACES" not in without


def test_remember_with_replaces_sends_one_add_with_replaces_and_no_separate_retire(standin, added):
    reply = server.remember("X uses a 2 s budget.", replaces="m12")
    assert reply == "Saved as m60. m12 retired; m60 replaces it."
    assert added[0][1] == {"vector": ["0.1"], "replaces": "m12"}
    assert standin.sent("MEM.STATUS") == []  # the engine retires it inside MEM.ADD


def test_a_stale_memory_is_replaced_as_usual(standin, added):
    assert server.remember("Y reads settings.toml", replaces="m13") == "Saved as m60. m13 retired; m60 replaces it."
    assert added[0][1]["replaces"] == "m13" and standin.sent("MEM.STATUS") == []


def test_a_memory_retired_between_the_check_and_the_add_is_a_clear_refusal(standin, monkeypatch):
    def raced(*a, **k):  # what the engine answers when m12 was retired by someone else in between
        raise redis.ResponseError("REPLACES: memory 'm12' is already superseded")
    monkeypatch.setattr(server, "add_memory", raced)
    reply = server.remember("X uses a 2 s budget.", replaces="m12")
    assert reply == ("Not saved: m12 changed while saving (memory 'm12' is already superseded), so nothing was "
                     "stored or retired. Check it with recall and try again.")


def test_a_replaces_id_that_doesnt_exist_is_refused_and_nothing_is_stored(standin, monkeypatch):
    _nothing_saved(monkeypatch)
    reply = server.remember("X uses a 3 s budget", replaces="m42")
    assert reply == ('Not saved: replaces="m42" doesn\'t exist, so nothing was retired or stored. '
                     'Check the id with recall.')
    assert standin.sent("MEM.STATUS") == []


def test_another_projects_memory_is_refused_and_nothing_is_stored(standin, monkeypatch):
    _nothing_saved(monkeypatch)
    reply = server.remember("invoices are HTML", replaces="m30")
    assert reply == ("Not saved: m30 belongs to another project (billing), so it can't be replaced from here; "
                     "nothing was stored.")
    assert standin.sent("MEM.STATUS") == [] and standin.memories["m30"]["status"] == "active"


def test_an_already_replaced_memory_is_refused_and_points_at_its_replacement(standin, monkeypatch):
    _nothing_saved(monkeypatch)
    reply = server.remember("we migrated to SQLite", replaces="m14")
    assert reply.startswith('Not saved: m14 is already retired (replaced by m50: "we migrated to MySQL"), '
                            'so nothing was stored.')
    assert 'pass replaces="m50"' in reply
    assert standin.sent("MEM.STATUS") == []


def test_an_engine_from_an_older_version_is_named_and_nothing_is_retired(standin, monkeypatch):
    def old_engine(*a, **k):
        raise redis.ResponseError("unknown MEM.ADD option 'REPLACES'")
    monkeypatch.setattr(server, "add_memory", old_engine)
    reply = server.remember("X uses a 2 s budget.", replaces="m12")
    assert reply == hints.old_engine()
    assert reply.startswith("Not saved: the running Mnemolith engine is older") and "`mnemolith start`" in reply
    assert standin.sent("MEM.STATUS") == [] and standin.memories["m12"]["status"] == "active"


def test_other_engine_errors_are_not_mistaken_for_an_old_engine(standin, monkeypatch):
    def broken(*a, **k):
        raise redis.ResponseError("vector has 3 dimensions, but project 'shop' uses 384")
    monkeypatch.setattr(server, "add_memory", broken)
    with pytest.raises(redis.ResponseError):
        server.remember("X uses a 2 s budget.", replaces="m12")


# ---------- a real engine, from this repo's jar ----------

def have_engine():
    """Skips only when Java or the jar is really missing (find_java raises EngineError for no usable Java).
    Anything else is a real problem, so it fails loudly instead of quietly skipping these tests."""
    if not engine.JAR.exists():
        return False
    try:
        engine.find_java()
    except engine.EngineError:
        return False
    return True


needs_engine = pytest.mark.skipif(not have_engine(), reason="needs Java and the engine jar")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_open(port):
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


class Scratch:
    """An engine on its own data folder and a free port; never the real one. restart() keeps the data."""

    def __init__(self, data):
        self.data, self.port, self.process = data, free_port(), None

    def start(self):
        self.process = subprocess.Popen(
            [engine.find_java()[0], "-jar", str(engine.JAR), "--port", str(self.port), "--bind", "127.0.0.1",
             "--dir", str(self.data), "--appendonly", "yes", "--appendfsync", "always"],
            cwd=str(self.data), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with warnings.catch_warnings():  # as engine.client: no lib_name/lib_version, which newer redis-py warns about
            warnings.simplefilter("ignore")
            self.db = redis.Redis(host="127.0.0.1", port=self.port, protocol=2, decode_responses=True,
                                  lib_name=None, lib_version=None)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                self.db.ping()
                return
            except redis.ConnectionError:
                assert self.process.poll() is None, "the scratch engine stopped right after starting"
                time.sleep(0.1)
        raise AssertionError("the scratch engine didn't answer")

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.process.kill()  # never left running, even when it won't shut down
                self.process.wait(timeout=30)
        assert not port_open(self.port), "the scratch engine is still listening"

    def restart(self):
        self.stop()
        self.start()

    def crash(self):
        """kill -9: no shutdown code runs, so only what's already in the AOF survives."""
        self.process.kill()
        self.process.wait(timeout=30)
        assert not port_open(self.port)

    def add(self, text, vector, replaces=""):
        extra = ["REPLACES", replaces] if replaces else []
        return self.db.execute_command("MEM.ADD", "shop", text, "SOURCE", "test", *extra,
                                       "VECTOR", *[str(x) for x in vector])

    def why(self, memory_id):
        r = self.db.execute_command("MEM.WHY", memory_id)
        return dict(zip(r[0::2], r[1::2]))

    def aof_file(self):
        files = list(self.data.rglob("*.aof"))
        assert len(files) == 1, files
        return files[0]

    def aof_spans(self):
        """Every command in the AOF, in order, as (its parts, its first byte, the byte after it)."""
        data, i, found = self.aof_file().read_bytes(), 0, []
        while i < len(data):
            start = i
            end = data.index(b"\r\n", i)
            n, i, parts = int(data[i + 1:end]), end + 2, []
            for _ in range(n):
                end = data.index(b"\r\n", i)
                size = int(data[i + 1:end])
                parts.append(data[end + 2:end + 2 + size].decode("latin-1"))
                i = end + 2 + size + 2
            found.append((parts, start, i))
        return found

    def aof(self):
        """Every command in the AOF, in order, each as a list of strings."""
        return [parts for parts, _start, _end in self.aof_spans()]

    def histories(self):
        """MEM.WHY of every memory in the project: status, reason and every history row with its time."""
        return {mid: self.why(mid) for mid, _st, _f, _t in self.state()[0]}

    def state(self):
        """Every memory (id, status, text) and every pending conflict: what a replay must rebuild."""
        return (self.db.execute_command("MEM.LIST", "shop", "STATUS", "any"),
                self.db.execute_command("MEM.CONFLICTS", "shop"))


@pytest.fixture
def scratch(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    s = Scratch(data)
    try:  # stopped even when it starts but never answers
        s.start()
        yield s
    finally:
        s.stop()


SAME = [1.0, 0.0, 0.0, 0.0]
CLOSE = [0.9, 0.43589, 0.0, 0.0]  # similarity 0.90 with SAME: a possible conflict, not a duplicate


@pytest.mark.engine
@needs_engine
def test_without_replaces_an_identical_text_is_still_a_duplicate(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    assert scratch.add("X uses a 2 s budget.", SAME) == [old, "duplicate", old]


@pytest.mark.engine
@needs_engine
def test_one_add_with_replaces_stores_the_new_one_and_supersedes_the_old_one_with_the_reason(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    new, outcome, related = scratch.add("X uses a 2 s budget.", SAME, replaces=old)
    assert new != old and (outcome, related) == ("created", "")
    statuses = {mid: status for mid, status, _files, _text in scratch.state()[0]}
    assert statuses == {old: "superseded", new: "active"}
    assert scratch.db.execute_command("MEM.CONFLICTS", "shop") == []
    _t, event, details = scratch.why(old)["history"][-1]
    # the reason replace_memory writes: replaced by <new id>: "<text>" (_shown keeps texts up to 2,000 characters whole)
    assert (event, details) == ("active -> superseded", f'replaced by {new}: "X uses a 2 s budget."')


@pytest.mark.engine
@needs_engine
def test_remember_with_replaces_on_a_real_engine(scratch, monkeypatch):
    monkeypatch.setattr(server, "_db", scratch.db)
    monkeypatch.setattr(server.engine, "ensure_running", lambda: pytest.fail("never start the real engine"))
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "root_for_save", lambda: None)
    monkeypatch.setattr(server, "embed", lambda text: [str(x) for x in SAME])
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    reply = server.remember("X uses a 2 s budget.", replaces=old)
    new = reply.split()[2].rstrip(".")
    assert reply == f"Saved as {new}. {old} retired; {new} replaces it." and new != old
    assert {mid: st for mid, st, _f, _t in scratch.state()[0]} == {old: "superseded", new: "active"}
    assert server.remember("X uses a 9 s budget", replaces="m999").startswith('Not saved: replaces="m999"')
    assert len(scratch.state()[0]) == 2 and scratch.state()[1] == []


@pytest.mark.engine
@needs_engine
def test_with_replaces_a_conflict_is_recorded_with_another_close_memory_but_not_the_replaced_one(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    third, _, _ = scratch.add("X's budget comes from settings", CLOSE)
    new, outcome, related = scratch.add("X uses a 2 s budget.", SAME, replaces=old)
    assert (outcome, related) == ("possible_conflict", third)
    rows = [(r[0], r[2]) for r in scratch.db.execute_command("MEM.CONFLICTS", "shop") if r[0] == new]
    assert rows == [(new, third)]


@pytest.mark.engine
@needs_engine
def test_a_replay_rebuilds_the_same_ids_statuses_and_conflicts(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    third, _, _ = scratch.add("X's budget comes from settings", CLOSE)
    new, _, _ = scratch.add("X uses a 2 s budget.", SAME, replaces=old)
    scratch.db.execute_command("MEM.STATUS", old, "superseded", "REASON", f"replaced by {new}")
    assert scratch.add("X uses a 2 s budget!", SAME)[1] == "duplicate"  # of new, now the only active one
    before = scratch.state()

    scratch.restart()
    assert scratch.state() == before
    logged = b"".join(p.read_bytes() for p in scratch.data.rglob("*.aof"))
    assert b"MEM.ADD" in logged and b"REPLACES" not in logged
    assert b"RETIRES" in logged  # the replace is logged as one MEM.ADD ... RETIRES <id>
    # the counter carried on past the replayed ids
    assert scratch.add("something else entirely", [0.0, 0.0, 1.0, 0.0])[0] not in {old, third, new}


@pytest.mark.engine
@needs_engine
def test_the_engine_refuses_a_replaces_id_it_cant_retire_and_stores_nothing(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    elsewhere = scratch.db.execute_command("MEM.ADD", "billing", "invoices are PDFs", "SOURCE", "test",
                                           "VECTOR", *[str(x) for x in SAME])[0]
    gone, _, _ = scratch.add("Y reads config.toml", [0.0, 1.0, 0.0, 0.0])
    scratch.db.execute_command("MEM.STATUS", gone, "superseded", "REASON", "replaced by hand")
    before, aof_before = scratch.state(), scratch.aof()
    for bad, why in [("m999", "REPLACES: no memory with id 'm999'"),
                     (elsewhere, f"REPLACES: memory '{elsewhere}' is in another project"),
                     (gone, f"REPLACES: memory '{gone}' is already superseded")]:
        with pytest.raises(redis.ResponseError) as refused:
            scratch.add("X uses a 2 s budget.", SAME, replaces=bad)
        assert str(refused.value) == why
    assert scratch.state() == before and scratch.aof() == aof_before
    assert scratch.add("X uses a 2 s budget.", SAME) == [old, "duplicate", old]
    assert scratch.add("Z is new", [0.0, 0.0, 0.0, 1.0])[0] == f"m{int(gone[1:]) + 1}"  # no id was used up


@pytest.mark.engine
@needs_engine
def test_a_hard_kill_after_the_add_keeps_both_changes(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    new, _, _ = scratch.add("X uses a 2 s budget.", SAME, replaces=old)
    before = scratch.state()
    histories = scratch.histories()
    scratch.crash()
    scratch.start()
    assert scratch.state() == before and scratch.histories() == histories
    assert {mid: st for mid, st, _f, _t in before[0]} == {old: "superseded", new: "active"}
    assert scratch.why(old)["history"][-1][1:] == ["active -> superseded", f'replaced by {new}: "X uses a 2 s budget."']


@pytest.mark.engine
@needs_engine
def test_a_replace_is_exactly_one_command_in_the_aof(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    logged_before = scratch.aof()
    new, _, _ = scratch.add("X uses a 2 s budget.", SAME, replaces=old)
    log = scratch.aof()
    assert log[:len(logged_before)] == logged_before and len(log) == len(logged_before) + 1
    add = log[-1]
    assert add[0] == "MEM.ADD" and "REPLACES" not in add and "MEM.STATUS" not in [c[0] for c in log]
    assert add[add.index("ID") + 1] == new and add[add.index("RETIRES") + 1] == old
    assert add.index("RETIRES") < add.index("VECTOR")


@pytest.mark.engine
@needs_engine
def test_a_replace_in_the_log_replays_to_the_same_ids_statuses_reasons_and_history(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    third, _, _ = scratch.add("X's budget comes from settings", CLOSE)
    new, _, _ = scratch.add("X uses a 2 s budget.", SAME, replaces=old)
    before, histories = scratch.state(), scratch.histories()
    assert histories[old]["status"] == "superseded"
    assert histories[old]["history"][-1][1:] == ["active -> superseded", f'replaced by {new}: "X uses a 2 s budget."']
    assert histories[old]["history"][-1][0] == histories[new]["history"][0][0]  # retired at the new one's CREATED
    scratch.restart()
    assert scratch.state() == before and scratch.histories() == histories


@pytest.mark.engine
@needs_engine
def test_a_replace_cut_off_mid_write_is_dropped_whole_on_replay(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    before, histories = scratch.state(), scratch.histories()
    scratch.add("X uses a 2 s budget.", SAME, replaces=old)
    scratch.stop()
    path = scratch.aof_file()
    data = path.read_bytes()
    parts, start, end = scratch.aof_spans()[-1]
    assert parts[0] == "MEM.ADD" and "RETIRES" in parts and end == len(data)
    path.write_bytes(data[:start] + data[start:start + (end - start) // 2])  # as a crash mid-write leaves it
    scratch.start()
    assert scratch.state() == before and scratch.histories() == histories  # neither the add nor the retire
    assert path.read_bytes() == data[:start]  # replay cut the half-written command off


@pytest.mark.engine
@needs_engine
def test_a_client_cant_send_retires_itself(scratch):
    old, _, _ = scratch.add("X uses a 2 s budget", SAME)
    before, logged = scratch.state(), scratch.aof()
    with pytest.raises(redis.ResponseError) as refused:
        scratch.db.execute_command("MEM.ADD", "shop", "X uses a 3 s budget", "SOURCE", "test", "RETIRES", old,
                                   "VECTOR", *[str(x) for x in CLOSE])
    assert str(refused.value) == "MEM.ADD option 'RETIRES' is only for replaying the log; use REPLACES"
    assert scratch.state() == before and scratch.aof() == logged


@pytest.mark.engine
@needs_engine
def test_a_near_identical_neighbour_gets_a_conflict_not_a_merge(scratch):
    other_vec = [0.985, 0.172554, 0.0, 0.0]  # 0.985 with SAME: a duplicate of the new fact without REPLACES
    old_vec = [0.975, 0.0, 0.222205, 0.0]  # 0.975 with SAME, 0.960 with other_vec, so both are stored
    other, _, _ = scratch.add("X's budget is 2 s", other_vec)
    old, outcome, _ = scratch.add("X uses a 2 s budget", old_vec)
    assert outcome == "possible_conflict" and old != other
    new, outcome, related = scratch.add("X uses a 2 s budget.", SAME, replaces=old)
    assert new not in (old, other) and (outcome, related) == ("possible_conflict", other)
    rows = [(r[0], r[2]) for r in scratch.db.execute_command("MEM.CONFLICTS", "shop") if r[0] == new]
    assert rows == [(new, other)]
    statuses = {mid: st for mid, st, _f, _t in scratch.state()[0]}
    assert statuses == {other: "active", old: "superseded", new: "active"}


@pytest.mark.engine
@needs_engine
def test_a_dashboard_edit_closes_the_replaced_memorys_conflict_and_the_engine_flags_the_new_one(scratch, monkeypatch):
    """ui.api_memory_edit on a real engine: the old memory's open pair is closed (kept, as "Both are true"), and the
    engine itself flags the new wording against the same neighbour, so the decision isn't lost, only moved."""
    from mnemolith import ui
    monkeypatch.setattr(server, "_db", scratch.db)
    monkeypatch.setattr(server.engine, "ensure_running", lambda: pytest.fail("never start the real engine"))
    monkeypatch.setattr(server, "embed", lambda text: [str(x) for x in SAME])
    neighbour, _, _ = scratch.add("X's budget comes from settings", CLOSE)
    old, outcome, related = scratch.add("X uses a 2 s budget", SAME)
    assert (outcome, related) == ("possible_conflict", neighbour)
    assert [(r[0], r[2]) for r in scratch.db.execute_command("MEM.CONFLICTS", "shop")] == [(old, neighbour)]
    out = ui.api_memory_edit({}, {"id": old, "text": "X uses a 2 s budget, set in settings."})
    new = out["id"]
    assert out["related"] == {"id": neighbour, "text": "X's budget comes from settings"} and "note" not in out
    assert [(r[0], r[2]) for r in scratch.db.execute_command("MEM.CONFLICTS", "shop")] == [(new, neighbour)]
    events = [event for _t, event, _d in scratch.why(old)["history"]]
    assert events[-2:] == ["active -> superseded", "resolved"]  # closed by the dashboard, after the replace
    assert {mid: st for mid, st, _f, _t in scratch.state()[0]} == {neighbour: "active", old: "superseded",
                                                                   new: "active"}


@pytest.mark.engine
@needs_engine
def test_a_dashboard_edit_leaves_open_a_pair_the_engine_doesnt_re_pair(scratch, monkeypatch):
    """Two open pairs on a real engine: B-A (B's nearest is A) and C-B (C's nearest is B). B is reworded with the same
    vector; the engine pairs the new wording with A only. B-A is closed, C-B stays open, newB-A is open."""
    from mnemolith import ui
    monkeypatch.setattr(server, "_db", scratch.db)
    monkeypatch.setattr(server.engine, "ensure_running", lambda: pytest.fail("never start the real engine"))
    monkeypatch.setattr(server, "embed", lambda text: [str(x) for x in SAME])
    a, _, _ = scratch.add("X's budget comes from settings", CLOSE)
    b, outcome, related = scratch.add("X uses a 2 s budget", SAME)
    assert (outcome, related) == ("possible_conflict", a)
    c, outcome, related = scratch.add("X's budget is set per request", [0.85, 0.0, 0.52678, 0.0])  # 0.85 with B
    assert (outcome, related) == ("possible_conflict", b)

    def pairs():
        return sorted((r[0], r[2]) for r in scratch.db.execute_command("MEM.CONFLICTS", "shop"))
    assert pairs() == sorted([(b, a), (c, b)])
    new = ui.api_memory_edit({}, {"id": b, "text": "X uses a 2 s budget, set in settings."})["id"]
    assert pairs() == sorted([(c, b), (new, a)])  # C's decision isn't lost; A's moved to the new wording
