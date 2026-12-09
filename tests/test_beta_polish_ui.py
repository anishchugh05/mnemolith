"""Dashboard and command-line wording fixed after the 0.5.0b1 Mac test: Mender's text is about files, the search
placeholder is an everyday example, and a stale reason reads in plain words (no backticks or hashes)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from mnemolith import cli, server, team, ui

PAGE = (Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")


def test_mender_text_is_about_files_not_just_code():
    assert "When a file a memory depends on changes, Mender drafts a fix for you to approve." in PAGE
    assert "when a code change makes a memory stale" not in PAGE
    assert "when a file a memory depends on changes, Mender drafts the corrected memory" in cli.MENDER_PITCH
    assert "code change" not in cli.MENDER_PITCH


def test_the_mender_on_message_says_file_not_code():
    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert "When a file changes and makes a memory stale, you'll find a drafted fix" in source
    assert "When code changes make a memory stale" not in source


def test_the_search_placeholder_is_an_everyday_example():
    assert 'placeholder: "Search by meaning, like “what did we decide about pricing”"' in PAGE
    assert "how do we run tests" not in PAGE


# ---------- stale reasons, run through the page's own function with node ----------

node = shutil.which("node")


def plain_reason(text, files):
    """The page's plainReason, run in node on the same source the page ships."""
    start = PAGE.index("const PART_WORD = ")
    parts = [PAGE[start:PAGE.index("\n", start)]]
    for marker in ("const plainDetails = ", "const FILE_CHANGE = ", "const AFTER_PART = "):
        at = PAGE.index(marker)
        parts.append(PAGE[at:PAGE.index("\n", at)])
    at = PAGE.index("function plainReason(")
    parts.append(PAGE[at:PAGE.index("\n}\n", at) + 2])
    script = "\n".join(parts) + f"\nprocess.stdout.write(plainReason({json.dumps(text)}, {json.dumps(files)}));"
    return subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True, timeout=30).stdout


DOCX = [{"file": "plan.docx", "name": "plan.docx", "part": "Pricing", "part_kind": "section"}]
HASH = "a" * 40


@pytest.mark.skipif(node is None, reason="needs node")
def test_a_stale_reason_reads_in_plain_words():
    reason = f"`Pricing` in plan.docx changed {server.FILE_CHANGE}"
    assert plain_reason(reason, DOCX) == f"section “Pricing” in plan.docx changed {server.FILE_CHANGE}"


@pytest.mark.skipif(node is None, reason="needs node")
def test_a_reason_built_by_the_server_reads_cleanly(tmp_path):
    (tmp_path / "README.md").write_text("# Setup\nrun it\n", encoding="utf-8")
    files = [{"file": "README.md", "part": "Setup", "part_kind": "section"}]
    for link, saved, now in (("README.md#Setup", "x", "y"), ("README.md#Setup", "x", "missing")):
        what = server.what_happened(link, saved, now, tmp_path)
        shown = plain_reason(f"{what} {server.FILE_CHANGE}", files)
        assert "`" not in shown and "section “Setup”" in shown and "README.md" in shown, shown
    assert team.describe("README.md#Setup", tmp_path) == "`Setup` in README.md"


@pytest.mark.skipif(node is None, reason="needs node")
def test_old_reasons_with_backticks_and_hashes_read_cleanly():
    old = f"`Pricing` in plan.docx@{HASH} changed, `Notes` is no longer in plan.docx {server.FILE_CHANGE}"
    shown = plain_reason(old, DOCX)
    assert shown == (f"section “Pricing” in plan.docx changed, “Notes” is no longer in plan.docx "
                     f"{server.FILE_CHANGE}")
    assert "`" not in shown and "@" not in shown and "#" not in shown


@pytest.mark.skipif(node is None, reason="needs node")
def test_a_part_with_no_known_kind_is_just_quoted_and_other_words_are_kept():
    assert plain_reason("`Totals` in sales.xlsx changed since this was saved", []) == \
        "“Totals” in sales.xlsx changed since this was saved"
    assert plain_reason("page 3 in report.pdf changed since this was saved", []) == \
        "page 3 in report.pdf changed since this was saved"
    sheet = [{"file": "sales.xlsx", "part": "Totals", "part_kind": "sheet"}]
    assert plain_reason("`Totals` in sales.xlsx changed", sheet) == "sheet “Totals” in sales.xlsx changed"


def test_every_place_that_shows_a_reason_goes_through_plain_reason():
    assert "pathNodes(`Went stale: ${plainReason(m.reason, m.files)}.`)" in PAGE  # Needs a decision
    assert "plainReason(e.details, d.files)" in PAGE  # a memory's history
    assert "pathNodes(plainReason(e.label, m.files || []))" in PAGE  # what a suggested fix is based on
    assert "`Went stale: ${m.reason}.`" not in PAGE
    assert not re.search(r"pathNodes\(e\.label\)", PAGE)
    assert 'Possibly outdated for everyone: ${plainReason(m.changed.join(", "), m.files)} since' in PAGE  # team


@pytest.mark.skipif(node is None, reason="needs node")
def test_a_markdown_part_name_with_backticks_reads_cleanly(tmp_path):
    (tmp_path / "README.md").write_text("# T\n## Install `uv`\nx\n", encoding="utf-8")
    link = "README.md#Install `uv`"
    files = [{"file": "README.md", "part": "Install `uv`", "part_kind": "section"}]
    reason = f"{team.describe(link, tmp_path)} changed {server.FILE_CHANGE}"
    assert plain_reason(reason, files) == f"section \u201cInstall `uv`\u201d in README.md changed {server.FILE_CHANGE}"


@pytest.mark.skipif(node is None, reason="needs node")
def test_two_links_sharing_a_part_name_get_their_own_kind():
    files = [{"file": "b.md", "part": "Setup", "part_kind": "setting"}, {"file": "a.md", "part": "Setup", "part_kind": "section"}]
    assert plain_reason("`Setup` in a.md changed, `Setup` in b.md changed", files) == \
        "section \u201cSetup\u201d in a.md changed, setting \u201cSetup\u201d in b.md changed"
    assert plain_reason("`Setup` wasn't in the saved version of a.md", files) == \
        "section \u201cSetup\u201d wasn't in the saved version of a.md"


@pytest.mark.skipif(node is None, reason="needs node")
def test_a_memorys_own_text_quoted_in_a_reason_keeps_its_backticks():
    reason = f"reworded in the dashboard (was Run `npm test` first); `Pricing` in plan.docx changed {server.FILE_CHANGE}"
    assert plain_reason(reason, DOCX) == (f"reworded in the dashboard (was Run `npm test` first); "
                                          f"section \u201cPricing\u201d in plan.docx changed {server.FILE_CHANGE}")


@pytest.mark.skipif(node is None, reason="needs node")
def test_a_file_name_that_is_a_prefix_of_another_is_not_matched():
    files = [{"file": "a.md", "part": "Setup", "part_kind": "section"},
             {"file": "a.md.bak", "part": "Setup", "part_kind": "setting"}]
    assert plain_reason("`Setup` in a.md.bak changed", files) == "setting “Setup” in a.md.bak changed"
    assert plain_reason("`Setup` in a.md changed, `Setup` in a.md.bak changed", files) == \
        "section “Setup” in a.md changed, setting “Setup” in a.md.bak changed"
    assert plain_reason("`Setup` in a.md", files) == "section “Setup” in a.md"
