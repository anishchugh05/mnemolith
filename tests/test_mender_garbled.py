"""Mender's rules never bring code into a memory (2026-12-07).

Each case below is a real draft the old rules garbled: the real old and new lines, from git history (this repo's,
or the crew folder's that uses Mnemolith), and the real memory text. The old rules took a line that only added
something for a replacement ("Path" -> "Path, stop=None"), swapped a word that was still in the line for an added
one ("adapters" -> "roles"), and applied a code rename to plain English ("inside pytest").
"""
import subprocess
import sys

import pytest

from mnemolith import mender as m, server, team

xfail_on_windows = pytest.mark.xfail(
    sys.platform == "win32", strict=False,
    reason="Windows: personal blob hashes use raw CRLF bytes but git stores LF (autocrlf); product bug, separate task")


def compare(old, new, memory):
    return m._compare(old, new, memory, m._key_words(memory), "file")


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def new_repo(root):
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    return root


def commit(root, rel, text, message="change"):
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", message)


def whole_file_draft(tmp_path, rel, old, new, text):
    root = new_repo(tmp_path)
    commit(root, rel, old, "old")
    memory = {"id": "m1", "status": "stale", "files": f"{rel}@{server.blob_hash(root / rel)}", "text": text}
    commit(root, rel, new, "new")
    return m.draft_with_rules(memory, root)


# ---------- the real examples ----------

# mnemolith/server.py, blob_hash, at 6690ec8 and 9143bd6; memory m1693 (garbled into m1720 and m1723)
BLOB_HASH_OLD = '''def blob_hash(path: Path) -> str:
    """The same hash `git hash-object` gives for a file's contents, computed directly, so it works without git."""
'''
BLOB_HASH_NEW = '''def blob_hash(path: Path, stop=None) -> str:
    """The same hash `git hash-object` gives for a file's contents, computed directly, so it works without git.
    `stop`, if given, is asked between chunks; when it says so, OutOfTime is raised (a moved-file search's
    deadline)."""
'''
M1693 = ("Personal memory links are `path@<git blob hash>` for a whole file (unchanged since before 0.4.4) and "
         "`path#symbol@<12-hex part hash>` for a part of a file, the same part hash team memories use "
         "(team._section_print). server.content_hashes handles both. A symbol containing `,` or `@` is refused by "
         "server.link_problem, because the link list is split on `,` and each link on its last `@` "
         "(server.check_staleness, server._split).")


def test_added_parameter_is_no_swap():
    assert m.swaps_for("def blob_hash(path: Path) -> str:", "def blob_hash(path: Path, stop=None) -> str:") == []
    v = compare(BLOB_HASH_OLD, BLOB_HASH_NEW, M1693)
    assert v["text"] == M1693 and not v["swaps"]
    assert "Path, stop=None" not in v["text"]


# mnemolith/ui.py, api_confirm, at 60fdfc7; memory m1677 (garbled into m1721)
M1677 = ("Confirming a memory whose linked file or part is still gone (after the move search) is refused and changes "
         "nothing: personal server.confirm raises server.LinkGone (the confirm_memory tool returns its message, the "
         "dashboard api_confirm gives a 409), team._relink raises TeamError. Every personal Mender approval (still "
         "true or reworded) raises Refused 409 when a draft keeps a part whose file exists but whose part is gone; "
         "gone whole files are still dropped from the draft's files.")


def test_added_exception_is_no_swap():
    old, new = "    except server.LinkGone as e:\n", "    except (server.LinkGone, server.FileBusy) as e:\n"
    assert m.swaps_for(old, new) == []
    v = compare(old, new, M1677)
    assert v["text"] == M1677
    assert "raises (server.LinkGone" not in v["text"]


# crew RULES.md at 943ed6d and 013559a; memory m1698 (garbled into m1702)
RULES_OLD = ("| 5 | Lead writes `plan.md` and waits for Anish's OK. The guard asks Anish before any change to the "
             "crew's own rules and checks. | Lead, `checks/guard.py` |\n")
RULES_NEW = ("| 5 | Lead writes `plan.md` and waits for Anish's OK. The guard asks Anish before any change to the "
             "crew's own rules, checks and adapters. | Lead, `checks/guard.py` |\n")
M1698 = ("Standing rule, in RULES.md under \"Working in the Mnemolith repo\" since 2026-12-04: before any builder "
         "step, Lead checks the Mnemolith repo's current branch (`git -C ../codecrafters-redis-java branch "
         "--show-current`). If it's main, stop and ask Anish to create a branch first. The crew never creates, "
         "switches or merges branches itself; it builds only on the branch Anish made.")


def test_kept_word_is_no_swap():
    assert ("checks", "adapters") not in m.swaps_for(RULES_OLD, RULES_NEW)
    v = compare(RULES_OLD, RULES_NEW, M1698)
    assert "Lead checks the Mnemolith repo's current branch" in v["text"]
    assert "Lead adapters" not in v["text"]


# mnemolith/server.py, check_staleness, at 75d3bdc and 6dbdf76; memories m1729 and m1737 (pending "saved -> saved,
# now")
SAVED_OLD = "                changed.append((link, saved))\n"
SAVED_NEW = "                changed.append((link, saved, now))\n"
M1729 = ("check_staleness lazily upgrades a personal document link from its old byte hash to `c1-` "
         "(server._hash_by_content): only when the bytes still match exactly and the memory isn't going stale; it "
         "re-reads the memory with MEM.GET and skips if its files changed during the check, then writes MEM.FILES "
         "with REASON \"<file> is now hashed by its content; unchanged\". Failures are swallowed on purpose and "
         "retried next check (Codex flagged this twice; Lead kept it, 2026-12-06). Team memory files are never "
         "rewritten for it; an old team fingerprint switches on its next confirm. One-time flag: a document re-saved "
         "before that first check/confirm.")
M1737 = ("Personal memory links are `path@<git blob hash>` for a whole file, `path@c1-<40 hex>` for a whole "
         ".docx/.xlsx (its content hash, server.file_hash; a saved hash without the marker is still compared by "
         "bytes), and `path#symbol@<12-hex part hash>` for a part of a file, the same part hash team memories use "
         "(team._section_print). server.content_hashes handles all three. A symbol containing `,` or `@` is refused "
         "by server.link_problem, because the link list is split on `,` and each link on its last `@` "
         "(server.check_staleness, server._split).")


@pytest.mark.parametrize("memory", [M1729, M1737], ids=["m1729", "m1737"])
def test_a_tuple_that_gained_an_item_is_not_swapped_into_prose(memory):
    assert m.swaps_for(SAVED_OLD, SAVED_NEW) == []
    v = compare(SAVED_OLD, SAVED_NEW, memory)
    assert v["text"] == memory and "saved, now" not in v["text"]


# mnemolith/ui/index.html at cc7ad02 (blob) and 6dbdf76; memory m1744 (pending "part -> sheet: ..., part")
PART_WORD_OLD = ('const PART_WORD = { section: "section", function: "function", class: "class", setting: "setting", '
                 'part: "part" };\n')
PART_WORD_NEW = ('const PART_WORD = { section: "section", function: "function", class: "class", setting: "setting", '
                 'sheet: "sheet", page: "page", part: "part" };\n')
M1744 = ("How a link is shown: `mnemolith list` (cli.cmd_list) uses server.shown_link -> team.describe (\"`symbol` in "
         "path\"). The dashboard's links (ui._files / ui.describe_link) carry name, folder, kind (from the suffix, "
         "ui.KINDS: Word document, Excel workbook, PDF, Markdown, code languages, else \"file\"), part and part_kind "
         "next to the raw path and hash; the page (linkLabel in ui/index.html) shows only name · type · whole file "
         "or part · folder, never a hash, and Needs a decision says changed / unchanged / deleted or moved / part "
         "not found.")


def test_entries_added_to_a_dict_are_not_swapped_into_the_memory():
    assert m.swaps_for(PART_WORD_OLD, PART_WORD_NEW) == []
    v = compare(PART_WORD_OLD, PART_WORD_NEW, M1744)
    assert v["text"] == M1744 and 'sheet: "sheet"' not in v["text"]


# crew checks/guard.py at f4a54d2 (blob) and 4beb1c2; memories m1701 and m1749 (pending "adapters -> roles")
GUARD_OLD = (
    "  ask    Anish is asked: changes to the crew's own rules, checks and adapters, the ask_before_touch paths in\n"
    'CREW_PROTECTED = ["RULES.md", "crew.toml", "CLAUDE.md", "checks/**", ".claude/**", "adapters/**"]\n')
GUARD_NEW = (
    "  ask    Anish is asked: changes to the crew's own rules, checks, adapters and roles, the ask_before_touch "
    "paths in\n"
    'CREW_PROTECTED = ["RULES.md", "crew.toml", "CLAUDE.md", "checks/**", ".claude/**", "adapters/**", "roles/**"]\n')
M1701 = ("How to change the crew's protected files (crew.toml, checks/**, adapters/**, RULES.md) through subagents. "
         "The builder writes drafts under tasks/<task>/drafts/ with the same relative paths, then tests them in a "
         "scratch copy of crew.toml + checks/ + an empty tasks/.")
M1749 = ("What Codex may be sent (Anish's standing OK, corrected wording of m1742): only three things, namely the "
         "Mnemolith diff (git diff plus untracked files), the task's plan.md, and the review prompt filled by "
         "adapters/codex/build_prompt.py. Codex runs only in the exact command form in adapters/codex/README.md, "
         "which checks/guard.py check_codex enforces.")


@pytest.mark.parametrize("memory", [M1701, M1749], ids=["m1701", "m1749"])
def test_an_item_added_to_a_list_does_not_replace_the_one_before_it(memory):
    for old, new in zip(GUARD_OLD.splitlines(), GUARD_NEW.splitlines()):
        assert ("adapters", "roles") not in m.swaps_for(old, new)
    v = compare(GUARD_OLD, GUARD_NEW, memory)
    assert v["text"] == memory and "roles/codex" not in v["text"] and "roles/**, RULES" not in v["text"]


# crew adapters/codex/README.md at 013559a and b48f9c6; memory m1699 (garbled into m1742, "diff -> own")
README_OLD = """      - `{{PLAN}}`: the task's `plan.md`.
      - `{{MEMORY}}`: `recall` facts about the Mnemolith code the diff touches (mnemolith-code project only; never
        crew lessons), or "none".
      - `{{DIFF}}`: `git -C ../codecrafters-redis-java diff`, plus each new file from `git status --porcelain`
        (`git -C ../codecrafters-redis-java diff --no-index /dev/null <file>`).
"""
README_NEW = """      1. Lead writes `tasks/<task>/NN-codex-memory.md` with the Write tool: `recall` facts about the Mnemolith code
         the diff touches (mnemolith-code project only; never crew lessons), or "none". This fills `{{MEMORY}}`.
      2. From the crew folder: `python3 -I adapters/codex/build_prompt.py <task> <NN>`. It writes
         `tasks/<task>/NN-codex-prompt.md` and nothing else, with:
         - `{{PLAN}}`: the task's `plan.md`;
         - `{{MEMORY}}`: `NN-codex-memory.md`;
         - `{{DIFF}}`: `git -C ../codecrafters-redis-java diff` without `.mnemolith/` (never-touch, so anything
           there is Anish's own), plus each new file from `git status --porcelain` as
           `git -C ../codecrafters-redis-java diff --no-index /dev/null <file>`.
      The script copies the diff exactly. A diff of 100 KB or more can't be retyped through the Write tool reliably.
"""
M1699 = ("Anish's standing OK: Codex may receive only the Mnemolith diff, plan.md and the review prompt, with local "
         "paths stripped and checks/sweep run on the diff first. Anything else private (other crew files, customer "
         "data, local paths) asks Anish first.")


def test_a_line_split_in_two_keeps_its_words_so_nothing_is_swapped():
    v = compare(README_OLD, README_NEW, M1699)
    assert v["text"] == M1699 and "Mnemolith own" not in v["text"] and ("diff", "own") not in v["swaps"]


# crew checks/guard.py at f4a54d2 (blob) and 4beb1c2; memory m1747 (pending "inside -> rel_inside")
INSIDE_OLD = "    if inside(path, REPO):\n        rel = path.relative_to(REPO).as_posix()\n"
INSIDE_NEW = "    rel = rel_inside(path, REPO)\n    if rel is not None:\n"
M1747 = ("The guard refuses `git init`/`git remote` even in scratch folders and any Bash command that names `.git` "
         "(even `rsync --exclude .git`): build git fixtures inside pytest (tmp_path), and for a HEAD scratch copy use "
         "`cp -R mnemolith tests pyproject.toml uv.lock README.md LICENSE <copy>`.")


def test_a_code_rename_never_changes_the_plain_word_in_prose():
    assert m.swaps_for("    if inside(path, REPO):", "    rel = rel_inside(path, REPO)") == []
    v = compare(INSIDE_OLD, INSIDE_NEW, M1747)
    assert "fixtures inside pytest" in v["text"] and "rel_inside pytest" not in v["text"]
    assert v["unsure"]  # renamed and changed more: no rules draft


# mnemolith/team.py, _has_part, at e3c8498; memory m1676 (garbled into m1725)
HAS_PART_OLD = "    return name.lower() in text.lower() and _section_print(text, name) == saved\n"
HAS_PART_NEW = "    return name.lower() in text.lower() and _section_print(text, name, is_markdown(file)) == saved\n"
M1676 = ("team.moved_to(root, link, saved, same=) is the one moved-file finder for team and personal memories "
         "(personal links pass same=server.blob_hash). A whole file is matched by same contents, then by being the "
         "only file with that name. A part link (path#symbol) is matched by an identical part (same _section_print "
         "hash) in same-name then same-suffix files, then by a unique name; a rename plus an edit to the part isn't "
         "followed.")


def test_an_argument_added_to_a_call_is_not_swapped_into_the_memory():
    assert m.swaps_for(HAS_PART_OLD, HAS_PART_NEW) == []
    v = compare(HAS_PART_OLD, HAS_PART_NEW, M1676)
    assert v["text"] == M1676 and "is_markdown(file)" not in v["text"]


# ---------- Anish's two additions ----------

def test_swaps_never_touch_link_or_fingerprint_text():
    blob = "ab" * 20  # a whole-file link's 40-hex git blob hash
    text = ("Links are `path@<git blob hash>`, `a.py#product@1a2b3c4d5e6f` and `path@c1-<40 hex>`; the path is "
            f"relative. Or src/a.py@{blob}, a path too.")
    new, used = m.apply_swaps(text, [("path", "link"), ("a.py", "b.py"), ("product", "catalog")])
    # backticked links stay and the rest of their sentence swaps; a sentence with a bare link isn't touched
    assert new == ("Links are `path@<git blob hash>`, `a.py#product@1a2b3c4d5e6f` and `path@c1-<40 hex>`; the link "
                   f"is relative. Or src/a.py@{blob}, a path too.")
    assert used == [("path", "link")]


@pytest.mark.parametrize("link, prose, swap, swapped", [
    ("`docs/My Guide.md@{h40}`", "Our docs are here.", ("docs", "manuals"), "Our manuals are here."),
    ("docs/My Big Guide.md@{h40}", "Our docs are here.", ("docs", "manuals"), "Our manuals are here."),
    ("`plan.docx#Pricing details@c1-{h12}`", "Pricing is per seat.", ("Pricing", "Costs"), "Costs is per seat."),
    ("plan.docx#Pricing details@c1-{h12}", "Pricing is per seat.", ("Pricing", "Costs"), "Costs is per seat."),
], ids=["path-with-spaces-backticked", "path-with-spaces", "part-with-spaces-backticked", "part-with-spaces"])
def test_link_text_with_spaces_is_never_changed(link, prose, swap, swapped):
    link = link.format(h40="ab" * 20, h12="cd" * 6)  # a 40-hex git blob hash, a 12-hex content hash
    new, used = m.apply_swaps(f"See {link} for it. {prose}", [swap])
    assert new == f"See {link} for it. {swapped}" and used == [swap]


H40 = "ab" * 20  # a 40-hex git blob hash, built here so no long literal sits in the file


@pytest.mark.parametrize("text, swap", [
    ("See the Q3 Budget Report.md@{h} for the numbers.", ("Budget", "Cost")),
    ("See the Q3 Report.md@{h} for the numbers.", ("Q3", "Q4")),
    ("Prices are in Pricing Guide.md@{h} and Pricing is per seat.", ("Pricing", "Costs")),
    ("Read team/Alpha Two Three Four Five Six Seven Report.md@{h} first.", ("Alpha", "Beta")),
], ids=["budget-report", "q3-report", "pricing-guide", "path-longer-than-6-words"])
def test_no_swap_in_a_sentence_with_an_unquoted_link_whose_name_may_have_spaces(text, swap):
    # Where such a link starts can't be told, so nothing in its sentence changes (Anish, round 3)
    text = text.format(h=H40)
    assert m.apply_swaps(text, [swap]) == (text, [])


def test_a_swap_in_another_sentence_of_the_same_memory_still_applies():
    text = f"See the Q3 Budget Report.md@{H40} for numbers. The Budget is fixed."
    assert m.apply_swaps(text, [("Budget", "Cost")]) == (
        f"See the Q3 Budget Report.md@{H40} for numbers. The Cost is fixed.", [("Budget", "Cost")])


def test_no_value_swap_in_a_sentence_with_an_unclear_link():
    text = f"Debug is true, see Debug Notes.md@{H40}."
    assert m._apply_value_swap(text, "DEBUG = True", "DEBUG = False") == (text, [])


def test_a_backticked_link_lets_its_sentence_swap():
    text = f"Our docs: `My Guide.md@{H40}` and `docs/setup.md@{H40}` list the docs."
    assert m.apply_swaps(text, [("docs", "manuals")])[0] == (
        f"Our manuals: `My Guide.md@{H40}` and `docs/setup.md@{H40}` list the manuals.")


H12 = "cd" * 6  # a 12-hex content hash


@pytest.mark.parametrize("text, swap", [
    ("Read Q3 Reports/budget.xlsx#Q1@c1-{h12} now.", ("Q3", "Q4")),
    ("A Big Folder/x.md@{h40}.", ("Big", "Small")),
    ("Old Notes/My Docs/a.md@{h40} has the setup.", ("Old", "New")),
    ("Budget Q3 Plan/x.md@missing is gone.", ("Budget", "Cost")),
    ("Plan (draft).md@{h40} is the plan.", ("Plan", "Roadmap")),
    ("See Alpha Docs/setup.md@{h40} for setup.", ("Alpha", "Beta")),
], ids=["q3-reports-sheet", "big-folder", "two-spaced-folders", "missing", "brackets", "codex-alpha-docs"])
def test_no_swap_in_a_sentence_with_any_bare_link(text, swap):
    # Round 4 (Anish): a sentence holding a link outside backticks gets no swap of any kind
    text = text.format(h40=H40, h12=H12)
    assert m.apply_swaps(text, [swap]) == (text, [])


def test_a_bare_link_blocks_only_its_own_sentence():
    text = f"Read Q3 Reports/budget.xlsx#Q1@c1-{H12} now. Q3 numbers are final."
    assert m.apply_swaps(text, [("Q3", "Q4")]) == (
        f"Read Q3 Reports/budget.xlsx#Q1@c1-{H12} now. Q4 numbers are final.", [("Q3", "Q4")])


def test_a_type_renamed_in_a_def_line_changes_only_code_mentions():
    # Codex's case: Path -> Location is a type rename, so "the path" in prose stays
    v = compare("def read(p: Path):\n    pass\n", "def read(p: Location):\n    pass\n",
                "Use `Path`; the path is relative.")
    assert v["text"] == "Use `Location`; the path is relative."


def test_an_import_rename_changes_only_code_mentions():
    v = compare("from guard import inside\n", "from guard import check\n",
                "Call `inside` first; stay inside the repo.")
    assert v["text"] == "Call `check` first; stay inside the repo."


def test_a_return_type_rename_changes_only_code_mentions():
    v = compare("def load(path) -> Config:\n", "def load(path) -> Settings:\n",
                "load() gives a `Config`; the config is read once.")
    assert v["text"] == "load() gives a `Settings`; the config is read once."
    v = compare("loader: Callable[[], Config] = None\n", "loader: Callable[[], Settings] = None\n",
                "The loader returns a `Config`. Config lives in one place.")
    assert v["text"] == "The loader returns a `Settings`. Config lives in one place."
    assert m._annotated("Config", "def load() -> Config:") and m._annotated("Store", "cache: Optional[Store] = None")
    assert not m._annotated("postgres", "    image: postgres:16")


@pytest.mark.parametrize("old, new, text, expected", [
    ("    image: postgres:16\n", "    image: mysql:8\n", "The database is Postgres (postgres:16 image).",
     "The database is MySQL (mysql:8 image)."),
    ("DEBUG = True\n", "DEBUG = False\n", "Debug is true.", "Debug is false."),
    ('timeout: "30s"\n', 'timeout: "60s"\n', "The timeout is 30s", "The timeout is 60s"),
    ('DB_HOST = "localhost"\n', 'DB_HOST = "db.internal"\n', "The host is localhost.", "The host is db.internal."),
], ids=["postgres-mysql", "true-false", "30s-60s", "localhost-db.internal"])
def test_value_swaps_from_config_lines_still_reach_prose(old, new, text, expected):
    assert compare(old, new, text)["text"] == expected


@pytest.mark.parametrize("text, old, new", [
    ("Read Old. Notes/setup.md@{h} first. Old setup.", "name: Old\n", "name: New\n"),
    ("Notes v1. Final/x.md@{h} is old. The version is v1.", "version: v1\n", "version: v2\n"),
], ids=["codex-old-notes", "reviewer-notes-v1"])
def test_no_rules_draft_for_a_memory_with_a_bare_link(tmp_path, text, old, new):
    # ". " inside a link name splits the sentence, so the per-sentence rule can't see the link: Anish's fallback
    # (round 4) gives no rules draft at all for a memory with a link form outside backticks
    assert whole_file_draft(tmp_path, "settings.txt", old, new, text.format(h=H40)) is None


@xfail_on_windows
def test_a_memory_with_only_backticked_links_still_drafts(tmp_path):
    draft = whole_file_draft(tmp_path, "settings.txt", 'timeout: "30s"\n', 'timeout: "60s"\n',
                             f"See `docs/setup.md@{H40}`. The timeout is 30s")
    assert draft is not None and draft["text"] == f"See `docs/setup.md@{H40}`. The timeout is 60s"


@pytest.mark.parametrize("old, new, text, expected", [
    ("    image: postgres:16\n", "    image: mysql:8\n", "The database is Postgres (postgres:16 image).",
     "The database is MySQL (mysql:8 image)."),
    ("DEBUG = True\n", "DEBUG = False\n", "Debug is true.", "Debug is false."),
    ('timeout: "30s"\n', 'timeout: "60s"\n', "The timeout is 30s", "The timeout is 60s"),
    ('DB_HOST = "localhost"\n', 'DB_HOST = "db.internal"\n', "The host is localhost.", "The host is db.internal."),
], ids=["postgres-mysql", "true-false", "30s-60s", "localhost-db.internal"])
@xfail_on_windows
def test_value_swaps_still_draft_through_draft_with_rules(tmp_path, old, new, text, expected):
    draft = whole_file_draft(tmp_path, "settings.txt", old, new, text)
    assert draft is not None and draft["text"] == expected


def test_a_code_rename_reaches_a_name_followed_by_a_dot_but_not_a_full_stop():
    text = "Call guard.inside or inside.module; build fixtures inside. Then inside pytest."
    assert m.apply_swaps(text, [("inside", "rel_inside")]) == (
        "Call guard.rel_inside or rel_inside.module; build fixtures inside. Then inside pytest.",
        [("inside", "rel_inside")])


@pytest.mark.parametrize("new", ["db.internal", "127.0.0.1"])
@xfail_on_windows
def test_a_plain_word_that_becomes_a_host_is_a_value_change(tmp_path, new):
    draft = whole_file_draft(tmp_path, "settings.py", 'DB_HOST = "localhost"\n', f'DB_HOST = "{new}"\n',
                             "The database host is localhost.")
    assert draft is not None and draft["text"] == f"The database host is {new}."


def test_a_code_rename_reaches_a_word_inside_a_longer_backtick_span():
    text = "Use `from guard import inside` in checks; build fixtures inside pytest."
    new, used = m.apply_swaps(text, [("inside", "rel_inside")])
    assert new == "Use `from guard import rel_inside` in checks; build fixtures inside pytest."
    assert used == [("inside", "rel_inside")]


def test_a_value_swap_in_a_sentence_never_touches_link_text():
    text = "Debug is true here (`settings.py#true@<12-hex part hash>`)."
    new, used = m._apply_value_swap(text, "DEBUG = True", "DEBUG = False")
    assert new == "Debug is false here (`settings.py#true@<12-hex part hash>`)." and used == [("true", "false")]


def test_code_renames_replace_only_exact_case_whole_identifiers():
    text = "Call `inside` or guard.inside(path), not insider; build fixtures inside pytest. Inside is fine."
    new, used = m.apply_swaps(text, [("inside", "rel_inside")])
    assert new == ("Call `rel_inside` or guard.rel_inside(path), not insider; build fixtures inside pytest. "
                   "Inside is fine.")
    assert used == [("inside", "rel_inside")]
    new, _ = m.apply_swaps("Use fileHash, not FileHash or filehash.", [("fileHash", "contentHash")])
    assert new == "Use contentHash, not FileHash or filehash."


@xfail_on_windows
def test_a_clean_rename_is_drafted_for_code_mentions_only(tmp_path):
    draft = whole_file_draft(tmp_path, "guard.py", "    if inside(path, REPO):\n", "    if rel_inside(path, REPO):\n",
                             "Use `inside` before writing; build fixtures inside pytest.")
    assert draft is not None and draft["kind"] == "replace"
    assert draft["text"] == "Use `rel_inside` before writing; build fixtures inside pytest."


def test_a_line_that_renames_and_adds_gives_no_draft_even_with_a_good_swap_elsewhere(tmp_path):
    old = 'TIMEOUT = "30s"\nif inside(path, folder):\n    pass\n'
    new = 'TIMEOUT = "60s"\nif rel_inside(path, folder, x):\n    pass\n'
    assert whole_file_draft(tmp_path, "app.py", old, new,
                            "Call `inside(path, folder)` first; the timeout is 30s.") is None


def test_real_swaps_still_work():
    text, _ = m.apply_swaps("The database is Postgres (postgres:16 image).",
                            m.swaps_for("    image: postgres:16", "    image: mysql:8"))
    assert text == "The database is MySQL (mysql:8 image)."
    assert compare('timeout: "30s"\n', 'timeout: "60s"\n', "The timeout is 30s")["text"] == "The timeout is 60s"
    assert compare("DEBUG = True\n", "DEBUG = False\n", "Debug is true.")["text"] == "Debug is false."


@xfail_on_windows
def test_a_moved_file_is_still_renamed_in_the_memory(tmp_path):
    root = new_repo(tmp_path)
    commit(root, "docs/setup.md", "Run make.\n", "old")
    memory = {"id": "m1", "status": "stale", "text": "Setup steps are in docs/setup.md.",
              "files": f"docs/setup.md@{server.blob_hash(root / 'docs/setup.md')}"}
    git(root, "mv", "docs/setup.md", "docs/install.md")
    git(root, "commit", "-qm", "move")
    draft = m.draft_with_rules(memory, root)
    assert draft is not None and draft["text"] == "Setup steps are in docs/install.md."


# ---------- call 1: rules drafts from older rules are redone once ----------

class FakeDB:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value):
        self.data[key] = value


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A repo with three stale memories on settings.txt (timeout 30s -> 60s), and the engine's memory commands."""
    from mnemolith import config
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    monkeypatch.setattr(team, "_vectors", None)
    monkeypatch.setattr(m, "enabled", lambda: True)
    db = FakeDB()
    monkeypatch.setattr(server, "db", lambda: db)
    (tmp_path / "shop").mkdir()
    root = new_repo(tmp_path / "shop")
    commit(root, "settings.txt", 'timeout: "30s"\n', "old")
    files = f"settings.txt@{server.blob_hash(root / 'settings.txt')}"
    commit(root, "settings.txt", 'timeout: "60s"\n', "new")
    mems = {mid: {"status": "stale", "files": files, "text": "The timeout is 30s"} for mid in ("m1", "m2", "m3")}

    def run(*args):
        if args[0] == "MEM.LIST":
            return [(mid, d["status"], d["files"], d["text"]) for mid, d in mems.items()]
        if args[0] == "MEM.WHY":
            return ["history", [("1", "active->stale", f"settings.txt changed {server.FILE_CHANGE}")]]
        raise AssertionError(args)

    monkeypatch.setattr(server, "run", run)
    return root


@xfail_on_windows
def test_a_rules_draft_from_older_rules_is_redone_once(engine):
    root = engine
    hashes = server.content_hashes(["settings.txt"], root)
    old = {"kind": "replace", "text": "The timeout is 30s, now", "reason": "garbled", "files": ["settings.txt"],
           "file_hashes": hashes, "evidence": [], "warnings": [], "created_at": 1}
    m.save_drafts("shop", {
        "m1": dict(old, memory_id="m1", by="rules"),            # older rules: no rules_version
        "m2": dict(old, memory_id="m2", by="claude-code"),      # an AI tool's draft: never redone for it
        "m3": {"memory_id": "m3", "dismissed": True, "file_hashes": hashes, "previous": dict(old, by="rules")}})
    drafts = m.refresh("shop", root)
    assert drafts["m1"]["text"] == "The timeout is 60s" and drafts["m1"]["rules_version"] == m.RULES_VERSION
    assert drafts["m2"]["text"] == "The timeout is 30s, now" and "rules_version" not in drafts["m2"]
    assert drafts["m3"]["dismissed"] is True and "text" not in drafts["m3"]
    redone = drafts["m1"]["created_at"]
    assert m.refresh("shop", root)["m1"]["created_at"] == redone  # once: now it's today's rules


def test_a_team_rules_draft_from_older_rules_is_redone_once(tmp_path, monkeypatch):
    from mnemolith import config
    monkeypatch.setattr(config, "FAKE_EMBEDDER", True)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "home" / "settings.json")
    monkeypatch.setattr(team, "_vectors", None)
    monkeypatch.setattr(m, "enabled", lambda: True)
    db = FakeDB()
    monkeypatch.setattr(server, "db", lambda: db)
    (tmp_path / "shop").mkdir()
    root = new_repo(tmp_path / "shop")
    commit(root, "settings.txt", 'timeout: "30s"\n', "start")
    team.init(root)
    mem = team.add(root, "The timeout is 30s", ["settings.txt"])
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "memory")
    commit(root, "settings.txt", 'timeout: "60s"\n', "edited")
    draft = m.refresh_team("shop", root)[mem.id]
    assert draft["text"] == "The timeout is 60s" and draft["rules_version"] == m.RULES_VERSION
    garbled = {k: v for k, v in draft.items() if k != "rules_version"}
    m.save_team_drafts("shop", {mem.id: dict(garbled, text="The timeout is 30s, now")})
    assert m.refresh_team("shop", root)[mem.id]["text"] == "The timeout is 60s"
    m.save_team_drafts("shop", {mem.id: dict(garbled, text="AI wording", by="claude-code")})
    assert m.refresh_team("shop", root)[mem.id]["text"] == "AI wording"
