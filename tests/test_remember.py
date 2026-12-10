"""The 2,000-character limit on a memory: remember refuses a longer one before anything is stored, and an older memory
that's longer anyway is cut visibly wherever AI tools see it or AGENTS.md / CLAUDE.md list it. And remember never refuses
a fact for being similar to another: it saves it and names close memories as possible duplicates.

These need no engine: the engine, the embedding model and the project lookup are replaced with stand-ins.
Run with `python -m pytest tests`.
"""
import pytest

from mnemolith import server


@pytest.fixture
def saved(monkeypatch):
    """What remember stored, with the engine and the model stood in for."""
    stored = []
    monkeypatch.setattr(server, "embed", lambda text: ["0.1"])
    monkeypatch.setattr(server, "run", lambda *args: [])  # no similar memories
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "_team_hits", lambda *args, **kwargs: [])
    monkeypatch.setattr(server, "add_memory", lambda project, text, files, vector=None:
                        (stored.append(text) or ("m1", "saved", "")))
    return stored


def test_a_fact_over_the_limit_is_refused_and_nothing_is_stored(saved, monkeypatch):
    monkeypatch.setattr(server, "embed", lambda text: pytest.fail("a refused fact shouldn't be embedded"))
    reply = server.remember("x" * (server.MAX_FACT + 1))
    assert reply.startswith("Not saved:") and "2,001 characters" in reply and "2,000" in reply
    assert saved == []


def test_a_fact_at_the_limit_is_saved(saved):
    reply = server.remember("x" * server.MAX_FACT)
    assert reply.startswith("Saved as m1")
    assert saved == ["x" * server.MAX_FACT]


def test_spaces_and_line_breaks_count_once_as_the_dashboard_counts_them(saved):
    fact = ("word " + " " * 20 + "\n\n") * 300  # 8,100 characters, but only 1,499 once spaces count once
    assert len(fact) > server.MAX_FACT and len(" ".join(fact.split())) <= server.MAX_FACT
    assert server.remember(fact).startswith("Saved as m1")


def test_a_replacing_fact_over_the_limit_is_refused_too(saved):
    reply = server.remember("y" * 5000, replaces="m7")
    assert reply.startswith("Not saved:") and saved == []


# ---------- similar memories: always saved, close ones flagged as possible duplicates ----------
# Scores and texts are from the labelled case set measured with the real model (task 2026-12-03): five real new facts
# that the old check refused at 0.59-0.68 against team memories on the same topic, and real duplicates at 0.55-0.92.

FEEDBACK = [  # (new fact, existing memory on the same topic but a different fact, similarity)
    ("scripts/bump_version.py doesn't update the root uv.lock; after a version bump, run `uv lock` at the root.",
     "The Claude Code plugin (plugin/) is bumped only after a release is on PyPI.", 0.66),
    ("Every `mnemolith` CLI command, even `mnemolith --version`, first runs legacy.migrate_home().",
     "The project used to be called Aether Cache. Backward compatibility is deliberate and must be kept.", 0.60),
    ("The eval is pinned to the release it tests: `MNEMOLITH = \"0.3.5\"` in eval/run.py.",
     "The eval (eval/run.py) runs real Claude Code sessions on sample shop codebases in eval/template*/.", 0.59),
    ("The sync_to_files tool (and `mnemolith sync`) writes the project's memories into AGENTS.md and CLAUDE.md.",
     "Team memory code (mnemolith/team.py) writes files under .mnemolith/team/ and mnemolith.md.", 0.68),
    ("The eval never touches the real ~/.mnemolith: eval/sandbox.py gives every run its own scratch home.",
     "The eval (eval/run.py) runs real Claude Code sessions on sample shop codebases in eval/template*/.", 0.59),
]


def _engine(monkeypatch, hits, outcome="saved", related=""):
    """The engine stood in for: MEM.SEARCH finds hits [(id, score, text)] plus the new memory m9 itself."""
    searches = []

    def run(*args):
        if args[0] == "MEM.SEARCH":
            searches.append(args)
            return [("m9", "1.0", "the new fact")] + [(mid, str(sc), text) for mid, sc, text in hits]
        if args[0] == "MEM.GET":
            return ["project", "shop", "text", "an older version of the fact"]
        return []
    monkeypatch.setattr(server, "run", run)
    monkeypatch.setattr(server, "add_memory", lambda project, text, files, vector=None, replaces="":
                        ("m1" if outcome == "duplicate" else "m9", outcome, related))
    return searches


@pytest.mark.parametrize("fact,existing,score", FEEDBACK)
def test_a_new_fact_close_to_a_personal_memory_on_the_same_topic_is_saved(saved, monkeypatch, fact, existing, score):
    _engine(monkeypatch, [("m12", score, existing)])
    reply = server.remember(fact)
    assert reply.startswith("Saved as m9.") and "Not saved" not in reply
    assert f"Possible duplicate of [m12] (similarity {score:.2f}): {existing}" in reply
    assert 'drop the new copy: mark_outdated("m9", "duplicate of m12").' in reply


@pytest.mark.parametrize("fact,existing,score", FEEDBACK)
def test_a_new_fact_close_to_a_team_memory_on_the_same_topic_is_saved(saved, monkeypatch, fact, existing, score):
    _engine(monkeypatch, [])
    team_line = f"[team:some-memory] (similarity {score:.2f}) {existing}"
    asked = []
    monkeypatch.setattr(server, "_team_hits", lambda *args, **kwargs: asked.append(args) or [team_line])
    reply = server.remember(fact)
    assert reply.startswith("Saved as m9.") and "Not saved" not in reply
    assert f"Close team memory: {team_line}" in reply
    assert 'drop the new copy: mark_outdated("m9", "duplicate of team:some-memory").' in reply
    assert asked[0][2] == server.config.SAME_FACT_SIMILARITY


def test_the_hint_names_the_closest_personal_match_when_there_are_personal_and_team_ones(saved, monkeypatch):
    _engine(monkeypatch, [("m12", 0.70, "the database is Postgres")])
    monkeypatch.setattr(server, "_team_hits", lambda *a, **k: ["[team:db] (similarity 0.80) The database is Postgres."])
    reply = server.remember("we use Postgres")
    assert "Possible duplicate of [m12]" in reply and "Close team memory: [team:db]" in reply
    assert reply.endswith('drop the new copy: mark_outdated("m9", "duplicate of m12").')


def test_the_hint_is_a_complete_mark_outdated_call(saved, monkeypatch):
    import ast
    import inspect
    _engine(monkeypatch, [("m12", 0.73, "the database is Postgres")])
    call = server.remember("we use Postgres").rsplit("drop the new copy: ", 1)[1].rstrip(".")
    node = ast.parse(call, mode="eval").body
    assert node.func.id == "mark_outdated"
    args = [ast.literal_eval(a) for a in node.args]
    inspect.signature(server.mark_outdated).bind(*args)  # raises if a required argument is missing
    assert args == ["m9", "duplicate of m12"]


@pytest.mark.parametrize("fact,existing,score", [
    ("we use Postgres", "the database is Postgres", 0.73),  # README calibration table
    ("Importing shop.db raises RuntimeError unless SHOP_ENV=test is set (it refuses to connect to the live "
     "database).", "Run the tests with `make test`. It sets SHOP_ENV=test; running unittest or importing shop code "
     "without it fails with 'refusing to connect to the live database'.", 0.84),  # a paraphrase from the eval
])
def test_a_real_duplicate_is_saved_and_flagged_with_how_to_drop_the_copy(saved, monkeypatch, fact, existing, score):
    _engine(monkeypatch, [("m12", score, existing)])
    reply = server.remember(fact)
    assert reply.startswith("Saved as m9.")
    assert f"Possible duplicate of [m12] (similarity {score:.2f}): {existing}" in reply
    assert reply.endswith('If one of these says the same thing, drop the new copy: '
                          'mark_outdated("m9", "duplicate of m12").')
    assert "Related existing memories" not in reply


def test_near_identical_text_is_still_merged_by_the_engine(saved, monkeypatch):
    _engine(monkeypatch, [], outcome="duplicate")
    assert server.remember("we use Postgres").startswith("Already known as m1; ")


def test_one_search_after_saving_and_none_before(monkeypatch):
    order = []
    monkeypatch.setattr(server, "embed", lambda text: ["0.1"])
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "_team_hits", lambda *args, **kwargs: [])
    monkeypatch.setattr(server, "run", lambda *args: order.append(args[0]) or [])
    monkeypatch.setattr(server, "add_memory", lambda *args, **kwargs: order.append("add") or ("m9", "saved", ""))
    server.remember("we use Postgres")
    assert order == ["add", "MEM.SEARCH"]


def test_related_memories_below_the_bar_keep_the_replace_hint_and_none_is_listed_twice(saved, monkeypatch):
    _engine(monkeypatch, [("m12", 0.80, "close one"), ("m13", 0.40, "related one"), ("m14", 0.10, "unrelated")])
    reply = server.remember("a fact")
    assert reply.count("[m12]") == 1 and reply.count("[m13]") == 1 and "[m14]" not in reply
    assert "[m9]" not in reply  # the new memory itself
    dup, rel = reply.split("\nRelated existing memories:\n")
    assert "Possible duplicate of [m12]" in dup and "[m13] (similarity 0.40) related one" in rel
    assert 'replace_memory(old_id, "m9")' in rel and "[m12]" not in rel


def _calls(reply, name):
    """Each name(...) call printed in a reply, parsed: (positional args, keyword args)."""
    import ast
    import re
    found = []
    for text in re.findall(rf"{name}\([^)]*\)", reply):
        node = ast.parse(text, mode="eval").body
        found.append(([ast.literal_eval(a) for a in node.args],
                      {k.arg: ast.literal_eval(k.value) for k in node.keywords}))
    return found


def test_a_very_close_match_the_engine_flags_gets_the_duplicate_wording_and_resolve_conflict(saved, monkeypatch):
    # From 0.80 the engine marks the new fact possible_conflict and records a pending conflict, which only
    # resolve_conflict clears; e.g. the eval paraphrase "Importing shop.db raises..." vs "Run the tests..." at 0.84.
    _engine(monkeypatch, [("m12", 0.84, "an older version of the fact")], outcome="possible_conflict", related="m12")
    reply = server.remember("a fact")
    assert "contradict" not in reply
    assert "\nPossible duplicate of [m12] (similarity 0.84): an older version of the fact\n" in reply
    assert reply.count("[m12]") == 1 and "mark_outdated" not in reply and "Related existing" not in reply
    import inspect
    calls = _calls(reply, "resolve_conflict")
    assert calls == [(["m9", "m12"], {"replaces_old": True}), (["m9", "m12"], {"replaces_old": False})]
    for args, kwargs in calls:
        inspect.signature(server.resolve_conflict).bind(*args, **kwargs)  # raises if the call doesn't fit


def test_the_engines_match_is_shown_without_a_score_when_the_search_misses_it(saved, monkeypatch):
    _engine(monkeypatch, [], outcome="possible_conflict", related="m12")
    reply = server.remember("a fact")
    assert "\nPossible duplicate of [m12]: an older version of the fact\n" in reply
    assert 'resolve_conflict("m9", "m12", replaces_old=True)' in reply


def test_the_engines_match_plus_other_close_ones_each_get_their_own_call(saved, monkeypatch):
    _engine(monkeypatch, [("m12", 0.86, "an older version of the fact"), ("m13", 0.62, "a close one"),
                          ("m14", 0.30, "a related one")], outcome="possible_conflict", related="m12")
    monkeypatch.setattr(server, "_team_hits", lambda *a, **k: ["[team:db] (similarity 0.70) a team one"])
    reply = server.remember("a fact")
    assert "contradict" not in reply
    assert reply.count("[m12]") == 1 and reply.count("[m13]") == 1 and reply.count("[m14]") == 1
    assert "Possible duplicate of [m12] (similarity 0.86)" in reply and "Possible duplicate of [m13] (similarity 0.62)" \
        in reply and "Close team memory: [team:db]" in reply
    assert [args for args, _ in _calls(reply, "resolve_conflict")] == [["m9", "m12"], ["m9", "m12"]]
    assert _calls(reply, "mark_outdated") == [(["m9", "duplicate of m13"], {})]
    assert reply.split("\nRelated existing memories:\n")[1].startswith("[m14] (similarity 0.30) a related one")


def test_list_conflicts_calls_each_pair_a_possible_duplicate_or_contradiction(monkeypatch):
    import ast
    import inspect
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "run", lambda *args: [
        ("m9", "we use Postgres 16", "m5", "the database is Postgres", "0.84"),
        ("m10", "API timeout is 60 seconds", "m6", "API timeout is 30 seconds", "0.94")])
    reply = server.list_conflicts()
    assert "may contradict" not in reply
    assert 'm9 "we use Postgres 16" is a possible duplicate or contradiction of m5 "the database is Postgres" ' \
        '(similarity 0.84)' in reply and "of m6 " in reply
    assert reply.count("For each pair:") == 1 and reply.count("resolve_conflict(") == 2
    rows, hint = reply.rsplit("\n", 1)
    assert hint.startswith("For each pair:") and "resolve_conflict" not in rows
    for flag, call in zip((True, False), _calls_raw(hint, "resolve_conflict")):
        node = ast.parse(call, mode="eval").body
        args = [a.id for a in node.args]  # placeholders named like the parameters
        kwargs = {k.arg: ast.literal_eval(k.value) for k in node.keywords}
        assert args == ["new_id", "old_id"] and kwargs == {"replaces_old": flag}
        inspect.signature(server.resolve_conflict).bind(*args, **kwargs)


def test_list_conflicts_with_none_waiting(monkeypatch):
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "run", lambda *args: [])
    assert server.list_conflicts() == "No conflicts waiting for review."


def _calls_raw(text, name):
    import re
    return re.findall(rf"{name}\([^)]*\)", text)


def test_nothing_close_means_just_saved(saved):
    assert server.remember("a fact") == "Saved as m1."


def test_new_is_still_accepted_and_changes_nothing(saved, monkeypatch):
    _engine(monkeypatch, [("m12", 0.73, "the database is Postgres")])
    assert server.remember("we use Postgres", new=True) == server.remember("we use Postgres")


def test_replaces_still_saves_and_retires_the_old_one(saved, monkeypatch):
    _engine(monkeypatch, [("m12", 0.73, "the database is Postgres")])
    # the engine retires m12 inside the same MEM.ADD (REPLACES), so remember no longer calls replace_memory
    monkeypatch.setattr(server, "replace_memory", lambda old, new: pytest.fail("retired by MEM.ADD itself"))
    reply = server.remember("we migrated to MySQL", replaces="m12")
    assert reply == "Saved as m9. m12 retired; m9 replaces it."


def test_a_failing_team_lookup_never_stops_a_save(saved, monkeypatch):
    _engine(monkeypatch, [])

    def broken(*args, **kwargs):
        raise RuntimeError("team folder unreadable")
    monkeypatch.setattr(server, "_team_hits", broken)
    assert server.remember("a fact") == "Saved as m9."


# ---------- older memories over the limit: cut where they're shown, with a note saying so ----------

OLD = "z" * 5000  # saved before remember had a limit


def test_a_memory_within_the_limit_is_shown_exactly_as_saved():
    text = "Tests need DOCKER_HOST set.\nRun them with `make test`."
    assert server._shown(text) == text and server._shown("x" * server.MAX_FACT) == "x" * server.MAX_FACT


def test_a_longer_memory_is_cut_and_says_where_to_read_the_rest():
    shown = server._shown(OLD)
    assert shown.startswith("z" * server.MAX_FACT + "…") and "z" * (server.MAX_FACT + 1) not in shown
    assert "5,000 characters; explain_memory shows all of it" in shown
    assert server._shown(OLD, in_file=True).endswith("… (cut: the full memory is in Mnemolith)")


def test_recall_shows_an_old_long_memory_cut(monkeypatch):
    monkeypatch.setattr(server, "check_staleness", lambda *a, **k: [])
    monkeypatch.setattr(server, "embed", lambda text: ["0.1"])
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "run", lambda *args: [("m1", "0.9", OLD)] if args[0] == "MEM.SEARCH" else [])
    for helper in ("_team_hits", "_team_on_hold", "_team_invite", "_setup_memories", "past_versions"):
        monkeypatch.setattr(server, helper, lambda *a, **k: [])
    monkeypatch.setattr(server, "MENDER_ON", False)
    reply = server.recall("database setup")
    assert "[m1]" in reply and "explain_memory shows all of it" in reply
    assert "z" * (server.MAX_FACT + 1) not in reply


def test_agents_md_lists_an_old_long_memory_cut(monkeypatch):
    monkeypatch.setattr(server, "project_name", lambda: "shop")
    monkeypatch.setattr(server, "run", lambda *args: [("m1", "active", "", OLD)])
    block = server.memory_block()
    assert "the full memory is in Mnemolith) (m1)" in block and "z" * (server.MAX_FACT + 1) not in block
