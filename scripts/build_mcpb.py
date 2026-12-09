"""Builds the Claude Desktop extension, dist/mnemolith-<version>.mcpb, from desktop-extension/.

    python scripts/build_mcpb.py

It checks that the extension pins this release (pyproject.toml's pin, the manifest's version in semver, and
uv.lock), copies only the files the bundle needs into a temporary folder, validates and packs that with the
official mcpb tool (through npx, so Node is needed), then refuses the bundle if anything else got in.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bump_version import semver  # noqa: E402  (one mapping from PyPI versions to semver, shared with the bump)

ROOT = Path(__file__).resolve().parent.parent
EXTENSION = ROOT / "desktop-extension"
MCPB = "@anthropic-ai/mcpb@2.1.2"
# Everything the bundle holds. Claude Desktop runs `uv sync` on these, which installs Mnemolith from PyPI; the only
# code in the bundle is entry.py, the three-line entry point the manifest names.
ALLOWED = ["manifest.json", "pyproject.toml", "uv.lock", ".python-version", "icon.png", "entry.py"]


def field(pyproject: Path, pattern: str) -> str:
    """One value from a pyproject.toml (read with a pattern, so this runs on any Python 3)."""
    found = re.search(pattern, pyproject.read_text(encoding="utf-8"), re.M)
    return found.group(1) if found else ""


def version() -> str:
    return field(ROOT / "pyproject.toml", r'^version = "(.+?)"$')


def locked(lock_text: str) -> str:
    """The mnemolith version in the extension's uv.lock, or "" if it has none."""
    found = re.search(r'^\[\[package\]\]\nname = "mnemolith"\nversion = "(.+?)"$', lock_text, re.M)
    return found.group(1) if found else ""


def disagreements(release: str, folder: Path = EXTENSION) -> list:
    """What in the extension doesn't match this release. Empty when everything agrees."""
    pin = field(folder / "pyproject.toml", r'^dependencies = \["mnemolith==(.+?)"\]$')
    project_version = field(folder / "pyproject.toml", r'^version = "(.+?)"$')
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    lock = (folder / "uv.lock").read_text(encoding="utf-8") if (folder / "uv.lock").is_file() else ""
    found = []
    if pin != release:
        found.append(f"desktop-extension/pyproject.toml pins mnemolith {pin or '(nothing, or more than it)'}, "
                     f"not {release}")
    if project_version != release:
        found.append(f"desktop-extension/pyproject.toml's version is {project_version}, not {release}")
    if manifest.get("version") != semver(release):
        found.append(f"desktop-extension/manifest.json's version is {manifest.get('version')}, not {semver(release)}")
    if locked(lock) != release:
        found.append(f"desktop-extension/uv.lock has mnemolith {locked(lock) or '(none)'}, not {release}: "
                     "run `uv lock` in desktop-extension/")
    return found


def unexpected(names) -> list:
    """Files in the bundle that aren't on the allowlist."""
    return sorted(n for n in names if n not in ALLOWED)


def npx(*args: str) -> None:
    tool = shutil.which("npx")
    if not tool:
        sys.exit("npx isn't installed. Install Node.js (it comes with npx), then run this again.")
    subprocess.run([tool, "-y", MCPB, *args], check=True)


def main() -> int:
    release = version()
    problems = disagreements(release)
    if problems:
        print("The extension doesn't match this release, so nothing was built:")
        for p in problems:
            print(f"  {p}")
        print(f"Run `python scripts/bump_version.py {release} --extension`, then `uv lock` in desktop-extension/.")
        return 1
    missing = [n for n in ALLOWED if not (EXTENSION / n).is_file()]
    if missing:
        print(f"desktop-extension/ is missing {', '.join(missing)}, so nothing was built.")
        return 1
    out = ROOT / "dist" / f"mnemolith-{release}.mcpb"
    out.parent.mkdir(exist_ok=True)
    out.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp) / "mnemolith"
        staged.mkdir()
        for name in ALLOWED:
            shutil.copy2(EXTENSION / name, staged / name)
        npx("validate", str(staged / "manifest.json"))
        npx("pack", str(staged), str(out))
    with zipfile.ZipFile(out) as bundle:
        names = [i.filename for i in bundle.infolist() if not i.is_dir()]
    stray = unexpected(names)
    if stray or sorted(names) != sorted(ALLOWED):
        out.unlink()
        print(f"The bundle held {', '.join(stray) or 'too few files'} ({', '.join(sorted(names))}), "
              "so it was deleted.")
        return 1
    print(f"\n{out.relative_to(ROOT).as_posix()}: {out.stat().st_size:,} bytes, {len(names)} files:")
    for name in sorted(names):
        print(f"  {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
