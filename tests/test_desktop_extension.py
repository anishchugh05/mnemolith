"""The Claude Desktop extension (desktop-extension/, built by scripts/build_mcpb.py, bumped by
scripts/bump_version.py --extension): its manifest, its pins, its tool list and the bundle's allowlist.

No network, no Node and no engine: the real build (npx mcpb validate/pack) is run by hand, see the README's
Releasing section.
"""
import asyncio
import json
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

import mnemolith
from mnemolith import server

ROOT = Path(__file__).resolve().parent.parent
EXTENSION = ROOT / "desktop-extension"
sys.path.insert(0, str(ROOT / "scripts"))
import build_mcpb  # noqa: E402
import bump_version  # noqa: E402

# Tools serve registers only in some sessions: share_with_team where the folder has a team memory this person
# uses, list_stale and propose_fix with Mender on (off unless the person turns it on), sync_to_files everywhere
# but Claude Desktop (which writes no notes files into the folder). The manifest lists the
# others and says more can appear (tools_generated).
SOMETIMES = {"share_with_team", "list_stale", "propose_fix", "sync_to_files"}


def manifest() -> dict:
    return json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))


def test_the_manifest_parses_and_is_a_uv_extension():
    m = manifest()
    assert m["manifest_version"] == "0.4" and m["name"] == "mnemolith"
    assert m["server"]["type"] == "uv"
    assert (EXTENSION / m["server"]["entry_point"]).is_file()
    assert m["server"]["mcp_config"]["args"] == ["run", "--directory", "${__dirname}", "python", "-m", "mnemolith",
                                                 "serve"]
    assert m["compatibility"]["platforms"] == ["darwin", "win32"]
    assert m["icon"] == "icon.png"
    assert m["license"] == "MIT"
    assert "privacy_policies" not in m


def test_the_entry_point_is_a_real_python_file_that_runs_serve(monkeypatch):
    m = manifest()
    assert m["server"]["entry_point"] == "entry.py" and "entry.py" in build_mcpb.ALLOWED
    calls = []
    monkeypatch.setattr("mnemolith.cli.main", lambda argv=None: calls.append(argv))
    import runpy
    runpy.run_path(str(EXTENSION / "entry.py"), run_name="__main__")
    assert calls == [["serve"]]


@pytest.mark.parametrize("pypi, semver", [
    ("0.5.0b1", "0.5.0-beta.1"), ("0.5.0a2", "0.5.0-alpha.2"), ("0.5.0rc1", "0.5.0-rc.1"), ("0.5.0", "0.5.0"),
    ("1.12.3b10", "1.12.3-beta.10"),
])
def test_pypi_versions_map_to_semver(pypi, semver):
    assert bump_version.semver(pypi) == semver


@pytest.mark.parametrize("bad", ["0.5", "0.5.0.dev1", "0.5.0-beta.1", "0.5.0b", "v0.5.0"])
def test_semver_refuses_what_isnt_a_release_version(bad):
    with pytest.raises(ValueError):
        bump_version.semver(bad)


def test_the_pin_the_manifest_and_the_lock_agree_with_the_package():
    release = build_mcpb.version()
    assert release == mnemolith.__version__
    assert build_mcpb.disagreements(release) == []
    assert manifest()["version"] == bump_version.semver(release)
    assert (EXTENSION / ".python-version").read_text(encoding="utf-8").strip() == "3.12"
    assert 'requires-python = "==3.12.*"' in (EXTENSION / "pyproject.toml").read_text(encoding="utf-8")


def test_a_pin_that_drifted_is_reported(tmp_path):
    for name in ("pyproject.toml", "manifest.json", "uv.lock"):
        shutil.copy(EXTENSION / name, tmp_path / name)
    found = build_mcpb.disagreements("0.5.0b2", tmp_path)
    assert len(found) == 4  # the pin, the project's version, the manifest and the lock
    assert any("0.5.0-beta.2" in f for f in found) and any("uv lock" in f for f in found)


def test_the_folder_becomes_mnemolith_repo_and_desktop_mode_is_on():
    m = manifest()
    folder = m["user_config"]["folder"]
    assert folder["type"] == "directory" and folder["required"] is True and "multiple" not in folder
    assert folder["title"] and folder["description"]
    assert m["server"]["mcp_config"]["env"] == {"MNEMOLITH_REPO": "${user_config.folder}",
                                                "MNEMOLITH_SOURCE": "claude-desktop", "MNEMOLITH_NO_TERMINAL": "1",
                                                "MNEMOLITH_EXTENSION": "1"}


def test_the_tools_are_the_ones_the_server_registers():
    listed = [t["name"] for t in manifest()["tools"]]
    assert len(listed) == len(set(listed)) and all(t.get("description") for t in manifest()["tools"])
    registered = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert set(listed) == registered - SOMETIMES
    assert "open_dashboard" in listed
    assert manifest()["tools_generated"] is True
    # the tools registered only in some sessions are exactly SOMETIMES, so a new one has to be decided on here
    source = (ROOT / "mnemolith/server.py").read_text(encoding="utf-8")
    assert set(re.findall(r"^\s+mcp\.tool\(\)\((\w+)\)", source, re.M)) == SOMETIMES


def test_the_bundle_allows_only_its_own_files():
    assert build_mcpb.unexpected(build_mcpb.ALLOWED) == []
    stray = [".venv/bin/python", "__pycache__/x.pyc", ".env", "make_icon.py", "dist/old.mcpb", "src/entry.py"]
    assert build_mcpb.unexpected(build_mcpb.ALLOWED + stray) == sorted(stray)
    # every file in the folder is either shipped or deliberately left out
    here = {p.relative_to(EXTENSION).as_posix() for p in EXTENSION.rglob("*")
            if p.is_file() and p.name != ".DS_Store"
            and not {".venv", "__pycache__"} & set(p.relative_to(EXTENSION).parts)}
    assert here - set(build_mcpb.ALLOWED) == {"make_icon.py", ".mcpbignore"}
    assert set(build_mcpb.ALLOWED) <= here


def test_the_icon_is_a_512_png():
    data = (EXTENSION / "icon.png").read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", data[16:24]) == (512, 512)


def scratch_repo(tmp_path: Path) -> Path:
    """The files bump_version.py reads and writes, copied, so the bump never runs in the repo."""
    for rel in ("scripts/bump_version.py", "pyproject.toml", "mnemolith/__init__.py", "server.json", "README.md",
                "docs/index.html", "desktop-extension/pyproject.toml", "desktop-extension/manifest.json",
                "desktop-extension/.python-version"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    return tmp_path


def bump(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(repo / "scripts/bump_version.py"), *args], capture_output=True,
                          text=True, encoding="utf-8", cwd=repo)


def test_the_extension_bump_moves_the_pin_and_the_manifest_and_takes_a_pre_release(tmp_path):
    repo = scratch_repo(tmp_path)
    old = mnemolith.__version__
    before = {p: (repo / p).read_text(encoding="utf-8") for p in ("pyproject.toml", "desktop-extension/.python-version")}
    done = bump(repo, "0.5.0rc1", "--extension")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "uv lock" in done.stdout and "desktop-extension/" in done.stdout
    ext = (repo / "desktop-extension/pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.5.0rc1"' in ext and '"mnemolith==0.5.0rc1"' in ext and old not in ext
    m = json.loads((repo / "desktop-extension/manifest.json").read_text(encoding="utf-8"))
    assert m["version"] == "0.5.0-rc.1"
    assert {p: (repo / p).read_text(encoding="utf-8") for p in before} == before  # the package and the Python pin stay
    # the same manifest otherwise: only the version line changed
    original = (EXTENSION / "manifest.json").read_text(encoding="utf-8").splitlines()
    changed = (repo / "desktop-extension/manifest.json").read_text(encoding="utf-8").splitlines()
    assert [i for i, (a, b) in enumerate(zip(original, changed)) if a != b] == [original.index(
        f'  "version": "{bump_version.semver(old)}",')]
    # and the build sees the new pin; only the lock, which needs PyPI, is still behind
    shutil.copy(EXTENSION / "uv.lock", repo / "desktop-extension/uv.lock")
    found = build_mcpb.disagreements("0.5.0rc1", repo / "desktop-extension")
    assert len(found) == 1 and "uv lock" in found[0]


def test_the_extension_bump_fixes_a_value_that_drifted_even_when_the_pin_is_right(tmp_path):
    repo = scratch_repo(tmp_path)
    release = mnemolith.__version__
    manifest_file = repo / "desktop-extension/manifest.json"
    right = manifest_file.read_text(encoding="utf-8")
    manifest_file.write_text(right.replace(f'"version": "{bump_version.semver(release)}"', '"version": "0.0.1"'),
                             encoding="utf-8")
    shutil.copy(EXTENSION / "uv.lock", repo / "desktop-extension/uv.lock")
    assert len(build_mcpb.disagreements(release, repo / "desktop-extension")) == 1  # the manifest only
    done = bump(repo, release, "--extension")
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"manifest version 0.0.1 -> {bump_version.semver(release)}" in done.stdout
    assert "pin" not in done.stdout.split("):", 1)[1].split("Now run")[0]  # only what changed is reported
    assert manifest_file.read_text(encoding="utf-8") == right
    assert build_mcpb.disagreements(release, repo / "desktop-extension") == []
    again = bump(repo, release, "--extension")
    assert again.returncode == 0 and "nothing to change" in again.stdout


@pytest.mark.parametrize("flags",[("--extension", "--plugin"), ("--extension", "--eval"), ("--plugin", "--eval"),
                                   ("--extension", "--plugin", "--eval")])
def test_the_bump_takes_one_of_plugin_extension_and_eval(tmp_path, flags):
    repo = scratch_repo(tmp_path)
    (repo / "plugin/.claude-plugin").mkdir(parents=True)
    (repo / "eval").mkdir()
    for rel in ("plugin/pyproject.toml", "plugin/.claude-plugin/plugin.json", "eval/run.py"):
        shutil.copy(ROOT / rel, repo / rel)
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    done = bump(repo, "0.5.0", *flags)
    assert done.returncode == 1
    assert "Use one of --plugin, --extension and --eval" in done.stdout
    assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == before


def test_a_plain_bump_leaves_the_extension_alone(tmp_path):
    repo = scratch_repo(tmp_path)
    before = {p.name: p.read_text(encoding="utf-8") for p in (repo / "desktop-extension").iterdir()}
    done = bump(repo, "0.5.0b2")
    assert done.returncode == 0, done.stdout + done.stderr
    assert 'version = "0.5.0b2"' in (repo / "pyproject.toml").read_text(encoding="utf-8")
    assert {p.name: p.read_text(encoding="utf-8") for p in (repo / "desktop-extension").iterdir()} == before
