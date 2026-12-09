"""Command-line behavior that doesn't need the engine. Run with `python -m pytest tests`."""
import pytest

from mnemolith import cli, engine, ui


def run(*argv):
    with pytest.raises(SystemExit) as e:
        cli.main(list(argv))
    return e.value.code


def fake_projects(monkeypatch, names):
    removed = []
    monkeypatch.setattr(engine, "ensure_running", lambda *a, **k: None)
    monkeypatch.setattr(ui, "api_projects", lambda *a: {"projects": [
        {"name": n, "counts": {"active": 2, "stale": 0}} for n in names]})
    monkeypatch.setattr(ui, "api_remove", lambda _, body: removed.append(body["name"]) or {"retired": 2})
    return removed


def test_remove_takes_a_folder_path_as_well_as_a_name(monkeypatch, tmp_path, capsys):
    folder = tmp_path / "mn-mender-test"
    folder.mkdir()
    removed = fake_projects(monkeypatch, ["mn-mender-test", "shop"])
    assert run("remove", str(folder), "--yes") == 0
    assert removed == ["mn-mender-test"]


def test_remove_by_name_still_works_and_unknown_names_list_the_projects(monkeypatch, capsys):
    removed = fake_projects(monkeypatch, ["shop"])
    assert run("remove", "shop", "--yes") == 0 and removed == ["shop"]
    assert run("remove", "nope", "--yes") == 1
    assert "Projects: shop." in capsys.readouterr().out


def test_the_pull_request_check_passes_quietly_without_a_team_memory(tmp_path, monkeypatch, capsys):
    import subprocess
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    assert run("team", "check", "--base", "HEAD", "--markdown") == 0
    assert capsys.readouterr().out == ""


def test_claude_codes_command_line_never_gets_the_terminal(monkeypatch):
    # From the one-line installer, stdin is the reopened terminal, which crashes Claude Code's runtime.
    import subprocess
    from mnemolith import connect
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.update(kw) or subprocess.CompletedProcess(cmd, 0, "", ""))
    connect._claude("mcp", "list")
    assert seen.get("stdin") is subprocess.DEVNULL


def test_import_names_pairs_that_may_be_duplicates_or_contradictions(monkeypatch, tmp_path, capsys):
    from mnemolith import portability, repos
    note = {"selected": True, "known": False, "text": "Timeouts are 60 seconds", "files": [], "similar": None, "missing": []}
    monkeypatch.setattr(engine, "ensure_running", lambda *a, **k: None)
    monkeypatch.setattr(portability, "scan", lambda *a: {"files": [{"path": "CLAUDE.md"}], "notes": [note]})
    monkeypatch.setattr(portability, "apply", lambda *a: {"saved": ["m1"], "duplicates": 0, "conflicts": 2})
    monkeypatch.setattr(repos, "add", lambda *a: None)
    assert run("import", str(tmp_path), "--yes") == 0
    out = capsys.readouterr().out
    assert "2 may duplicate or contradict an existing memory: decide in `mnemolith ui`." in out
    assert "may contradict" not in out


def test_the_dashboard_never_says_a_pair_may_contradict_without_saying_duplicate():
    from pathlib import Path
    page = (Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")
    assert "may contradict" not in page
