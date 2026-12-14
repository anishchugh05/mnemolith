"""Mender's rules never swap a name out of a reworded sentence, a number for a word, a piece of a word, or one side
of an example pair (b4, 2026-12-13).

Each case is a real draft the old rules made and Anish dismissed: the memory's text when it went stale, and the line
that changed in its linked file, from git history (the saved version against the file as it is now).
"""
from mnemolith import mender as m


def compare(old, new, memory, path):
    return m._compare(old, new, memory, m._key_words(memory), path)


# m1801, linked to desktop-extension/manifest.json (saved blob 6d00900)
M1801 = ("Claude Desktop extension (feat/desktop-extension, 2026-12-09): desktop-extension/ holds a uv-type .mcpb "
         "(manifest 0.4; command `uv run --directory ${__dirname} python -m mnemolith serve`; user_config.folder → "
         "MNEMOLITH_REPO plus MNEMOLITH_SOURCE=claude-desktop and MNEMOLITH_NO_TERMINAL=1; pins mnemolith==<version> "
         "with Python ==3.12.*; manifest version is the semver form, 0.5.0b1 → 0.5.0-beta.1). Build with `python3 "
         "scripts/build_mcpb.py` (stages an allowlist, pinned npx @anthropic-ai/mcpb@2.1.2 validate+pack → dist/, "
         "needs Node). Bump it with `bump_version.py X --extension` (accepts pre-releases, only after X is on PyPI, "
         "then `uv lock` in desktop-extension/); a plain bump leaves it alone. Desktop (18.57950.1, read from "
         "app.asar) runs uv sync at install, adds --frozen at launch, and uses a system uv from PATH or "
         "/opt/homebrew/bin, /usr/local/bin, ~/.local/bin before downloading its own 0.9.7, so a new user account on "
         "a Mac with Homebrew uv/Xcode/a JDK doesn't test the uv, git or Java paths. First run on a clean Apple "
         "Silicon Mac: about 235 MB downloaded, about 700 MB on disk (uv's archive-v0 holds unpacked wheels, not "
         "downloads).")
MANIFEST_DESCRIPTION_OLD = ('      "description": "The folder Mnemolith keeps memories for, usually the one you work in. '
                            'Memories can be linked to the files in it.",\n')
MANIFEST_DESCRIPTION_NEW = ('      "description": "The folder Claude keeps memories for, usually the one you work in. '
                            'Each memory can be linked to files in it.",\n')
MANIFEST_VERSION_OLD = '  "version": "0.5.0-beta.1",\n'
MANIFEST_VERSION_NEW = '  "version": "0.5.0-beta.3",\n'


def test_a_name_is_never_taken_out_of_a_reworded_sentence():
    # "Mnemolith" -> "Claude" came from a sentence rewritten around it; it turned "python -m mnemolith serve" into
    # "python -m claude serve"
    v = compare(MANIFEST_DESCRIPTION_OLD, MANIFEST_DESCRIPTION_NEW, M1801, "desktop-extension/manifest.json")
    assert ("Mnemolith", "Claude") not in v["swaps"]
    assert v["text"] == M1801
    assert v["undecided"]  # the line is about the memory and nothing explains it: left for a decision


# m1816, linked to tests/conftest.py (saved blob 035c591)
M1816 = ("Scratch-run guard (fix/b2, 2026-12-09): engine.check_scratch() / check_scratch_home() refuse with EngineError, "
         "only in scratch/test runs (MNEMOLITH_SCRATCH 1/on/true/yes, or MNEMOLITH_EMBEDDER=fake), port 7380 and any "
         "config path (HOME, DATA_DIR, LOG/PID/STAMP files, MODELS_DIR, SETTINGS_FILE, javart.JAVA_DIR) inside the real "
         "~/.mnemolith, ~/.aether-cache or ~/.memstore. The real home comes from the OS (pwd / SHGetKnownFolderPath), "
         "never $HOME, and the check fails closed. It is called in engine.client/probe/start/ensure_running/stop, "
         "legacy.migrate_home, team.restore_cursor_config (cli.main swallows that refusal), and before the writes that "
         "skip the engine (team._save_settings, mender.set_enabled, CursorServer, server.embedder, javart.download, "
         "team-vectors.json). tests/conftest.py forces port 17380 in every test. Windows-branch tests swap engine.os "
         "for a proxy and stub ctypes, so they never use the real windll. Known gap: "
         "test_restore_cursor_config_refused_in_scratch_run breaks on a machine with ~/.aether-cache (fix: "
         "monkeypatch legacy.migrate_home).")


def test_a_number_used_as_a_value_never_becomes_a_word():
    # the port literal became a variable: "forces port 17380" must not become "forces port port"
    v = compare('    monkeypatch.setattr(config, "PORT", 17380)\n', '    monkeypatch.setattr(config, "PORT", port)\n',
                M1816, "tests/conftest.py")
    assert ("17380", "port") not in v["swaps"]
    assert v["text"] == M1816
    assert v["undecided"]


# m1827, linked to mnemolith/server.py (saved blob f96cf3f): couldnt_check_note's loop, the changed block as the
# rules pair it (the old block's third line with the new block's fifth)
M1827 = ("content_hashes returns UNREADABLE (shown \"couldn't check\") for any read error other than a certain "
         "not-found with a readable parent folder: permission errors, folders that can't be opened, an unreadable "
         "subfolder of a linked folder (team._folder_files walks with os.walk and raises). UNREADABLE keeps the saved "
         "hash; approve/confirm/saves refuse rather than store it. Links may still be saved as `@missing` on purpose "
         "(folder links, files not created yet); the dashboard tells them apart with file_gone, not by comparing "
         "hashes.")
SERVER_OLD = '''    for mid, links in couldnt_read.items():
        one = len(links) == 1
        out.append(f"[{mid}] couldn't be checked against {', '.join(named.get(link, link) for link in links)}: "
                   f"{'it' if one else 'they'} couldn't be read (no permission to open {'it' if one else 'them'} or a "
                   f"folder on the way), so it counts as unchanged until {'it' if one else 'they'} can be read.")
'''
SERVER_NEW = '''    out = [hints.files_unchecked(what["files"], what["reason"])] if what["files"] else []
    if what.get("team_failed"):
        out.append(hints.team_files_unchecked())
    for mid, links in {**snap.get("read", {}), **snap.get("team", {})}.items():
        line = f"[{mid}] wasn't checked against {', '.join(named.get(link, link) for link in links)}."
        far = [link for link in links if link in outside]
        if far:
            one = len(far) == 1
            line += (f" {' and '.join(far)} {'is' if one else 'are'} outside the project's folder "
                     f"({shown_folder(root)}), so Mnemolith never reads {'it' if one else 'them'}: save the memory "
                     f"again with files inside the folder.")
        out.append(line)
'''


def test_a_swap_never_takes_or_changes_a_piece_of_a_word():
    # "couldn't" -> "wasn't" was read as "couldn" + "t", which made "couldn" -> "wasn" and "shown \"wasn't check\""
    v = compare(SERVER_OLD, SERVER_NEW, M1827, "mnemolith/server.py")
    assert not any(a.lower() == "couldn" for a, _ in v["swaps"])
    assert v["text"] == M1827
    # on the memory's side too: a contraction is one word, with either apostrophe
    assert m.apply_swaps(M1827, [("couldn", "wasn")]) == (M1827, [])
    assert m.apply_swaps("It wasn’t read.", [("wasn", "isn")]) == ("It wasn’t read.", [])
    # and on the file's side, the changed part of a line is widened over a contraction's apostrophe
    assert m._changed_span("it couldn't be read", "it wasn't be read") == ("couldn't", "wasn't")


def test_one_side_of_an_example_pair_is_never_swapped():
    # "0.5.0b1 → 0.5.0-beta.1" is an example of the semver form, not the current version
    v = compare(MANIFEST_VERSION_OLD, MANIFEST_VERSION_NEW, M1801, "desktop-extension/manifest.json")
    assert ("0.5.0-beta.1", "0.5.0-beta.3") not in v["swaps"]
    assert v["text"] == M1801
    assert v["unsure"]  # left for a decision: no rules draft for this memory at all


# ---------- retry 1 (03-reviewer.md, 02-tester.md) ----------

def test_a_dropped_name_takes_the_rest_of_its_span_with_it():
    # dropping Postgres -> MySQL but keeping 16 -> 8 made "We use Postgres, version 8": half a product change
    memory = "We use Postgres, version 16, in prod."
    v = compare("| Postgres | 16 |\n", "| MySQL | 8 |\n", memory, "README.md")
    assert v["swaps"] == [] and v["text"] == memory
    assert v["undecided"]


def test_a_number_with_a_capital_unit_a_percent_or_hex_never_becomes_a_word():
    for old, new, memory in [("limit = 512MB\n", "limit = DEFAULT_LIMIT\n", "The limit is 512MB for uploads."),
                             ("mask = 0x1F\n", "mask = FLAG\n", "The mask is 0x1F."),
                             ("rate = 10%\n", "rate = RATE\n", "The rate is 10% now.")]:
        v = compare(old, new, memory, "settings.py")
        assert v["text"] == memory, (old, v["swaps"])


def test_a_contraction_is_prose_never_a_one_word_swap():
    # "doesn't" -> "never" from one sentence turned "It doesn't matter." into "It never matter."
    v = compare("The cache doesn't expire.\n", "The cache never expires.\n",
                "The cache doesn't expire. It doesn't matter.", "README.md")
    assert v["text"] == "The cache never expires. It doesn't matter."
    # the line offers a changed contraction only as one word (it is never applied alone: see the next test)
    assert m.swaps_for("it couldn't connect", "it wasn't connect") == [("couldn't", "wasn't")]


def test_a_quoted_string_is_not_a_contraction():
    # f'hello' is a prefix and a quoted word, not one word "f'hello"
    assert ("hello", "world") in m.swaps_for("x = f'hello'", "x = f'world'")
    assert m._changed_span("p = r'old/dir'", "p = r'new/dir'") == ("old", "new")


def test_a_moved_file_named_in_an_example_pair_waits_for_a_decision(tmp_path):
    import subprocess
    from mnemolith import server

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "setup.md").write_text("Run make.\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "old")
    # the old path is one side of an example pair, so the path swap is skipped and the text still names it
    memory = {"id": "m1", "status": "stale", "text": "Renamed docs/setup.md → docs/guide.md once; steps are there.",
              "files": f"docs/setup.md@{server.blob_hash(tmp_path / 'docs' / 'setup.md')}"}
    git("mv", "docs/setup.md", "docs/install.md")
    git("commit", "-qm", "move")
    assert m.draft_with_rules(memory, tmp_path) is None


# ---------- retry 2 (06-reviewer.md, 05-tester.md) ----------

def test_a_refused_number_takes_the_rest_of_its_span_with_it():
    # 16 -> latest is refused, and postgres -> mysql alone made "We use MySQL 16 in prod.": half a change
    for old, new, memory in [("    image: postgres:16\n", "    image: mysql:latest\n", "We use Postgres 16 in prod."),
                             ("    image: redis:17\n", "    image: valkey:latest\n", "Redis 17 is the cache.")]:
        v = compare(old, new, memory, "docker-compose.yml")
        assert v["text"] == memory, (old, v["swaps"])
        assert v["undecided"]
    # nor does the whole value (retry 3): a missed draft, accepted, since the name may be said elsewhere too
    v = compare("    image: postgres:16\n", "    image: mysql:latest\n", "The image is postgres:16.", "docker-compose.yml")
    assert v["text"] == "The image is postgres:16." and v["undecided"]


def test_a_signed_number_or_an_exponent_never_becomes_a_word():
    for old, new, memory in [("x = -5\n", "x = NEG\n", "The value is -5 here."),
                             ("x = +3\n", "x = POS\n", "The value is +3 here."),
                             ("x = 1e6\n", "x = BIG\n", "The value is 1e6 here."),
                             ("x = 2.5e-3\n", "x = EPS\n", "The value is 2.5e-3 here.")]:
        v = compare(old, new, memory, "settings.py")
        assert v["text"] == memory, (old, v["swaps"])
    # number to number still swaps
    assert compare("x = -5\n", "x = -6\n", "The value is -5 here.", "settings.py")["text"] == "The value is -6 here."
    assert compare("x = 1e6\n", "x = 2e6\n", "The value is 1e6 here.", "settings.py")["text"] == "The value is 2e6 here."


def test_a_contraction_alone_is_never_swapped():
    # "doesn't" -> "does" as the only changed word turned "thing doesn't matter" into "thing does matter"
    for old, new, memory in [("It doesn't retry.\n", "It does retry.\n", "It doesn't retry; thing doesn't matter."),
                             ("Note: don't use X\n", "Note: do use X\n", "Don't use X; also don't panic."),
                             ("It wasn’t read.\n", "It isn’t read.\n", "It wasn’t read; it wasn’t me.")]:
        v = compare(old, new, memory, "README.md")
        assert v["text"] == memory, (old, v["swaps"])
        assert v["undecided"]
    assert m.apply_swaps("It couldn't connect.", [("couldn't", "wasn't")]) == ("It couldn't connect.", [])


# ---------- retry 3 (15-reviewer.md, 14-tester.md) ----------

def test_a_refused_contraction_takes_the_rest_of_its_span_with_it():
    # (doesn't, never) was refused, but (retry, retries) beside it made "It doesn't retries"
    for old, new, memory in [("It doesn't retry.\n", "It never retries.\n", "It doesn't retry; it doesn't matter."),
                             ("We can't connect.\n", "We cannot reconnect.\n", "We can't connect; connect later.")]:
        v = compare(old, new, memory, "README.md")
        assert v["text"] == memory, (old, v["swaps"])
        assert v["undecided"]


def test_a_refused_number_drops_the_whole_value_too():
    # the whole value swapped while the name said elsewhere stayed: "mysql:latest. Postgres is our DB."
    for memory in ["The image is postgres:16. Postgres is our DB.", "The image is postgres:16; we run Postgres 16."]:
        v = compare("    image: postgres:16\n", "    image: mysql:latest\n", memory, "docker-compose.yml")
        assert v["text"] == memory, (memory, v["swaps"])
        assert v["undecided"]
    v = compare("    image: redis:17\n", "    image: valkey:latest\n", "Cache: redis:17. Redis holds sessions.",
                "docker-compose.yml")
    assert v["text"] == "Cache: redis:17. Redis holds sessions." and v["undecided"]
    # number to number still swaps, the whole value and the words
    v = compare("    image: postgres:16\n", "    image: mysql:8\n", "The image is postgres:16; we run Postgres 16.",
                "docker-compose.yml")
    assert v["text"] == "The image is mysql:8; we run MySQL 8."


def test_a_contraction_in_capitals_is_never_swapped_alone():
    for old, new, memory in [("DON'T retry\n", "NEVER retry\n", "DON'T retry; DON'T panic."),
                             ("it DOESN'T retry\n", "it DOES retry\n", "It DOESN'T retry; DOESN'T matter."),
                             ("DON’T retry\n", "NEVER retry\n", "DON’T retry; DON’T panic.")]:
        v = compare(old, new, memory, "README.md")
        assert v["text"] == memory, (old, v["swaps"])
        assert v["undecided"]
    # a prefixed quoted string in capitals is still not a contraction
    assert ("hello", "world") in m.swaps_for("x = F'hello'", "x = F'world'")
    assert m.swaps_for("p = R'T'", "p = R'D'") == [("T", "D")]
