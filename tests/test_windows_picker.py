"""The folder picker on Windows, and what the dashboard says while it's open (repos.pick_folder, ui.api_pick, the
page's pickFolder).

On Windows the picker opened behind the browser, and the dashboard waited with nothing said until it was found. Now
it has an always-on-top owner window, the page says where to look while it's open, and a picker that's closed, fails
or times out leaves a plain line and the cursor in the typed-path box.

Nothing here opens a real picker: subprocess.run is a stand-in, and Windows is platform.system mocked. Windows paths
are added through the API with repos.Path standing in as a Windows path. The page's own functions run in node.
"""
import json
import shutil
import subprocess
import threading
from pathlib import Path, PureWindowsPath

import pytest

from mnemolith import repos, server, ui

PAGE = (Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")

WINDOWS_PATHS = ["C:\\Users\\Ana\\Documents\\Budget 2027", "\\\\server\\share\\x",
                 "C:\\Users\\Zoë\\Документы\\Café 2027"]


def picker(monkeypatch, system="Windows", rc=0, out=b"", error=None, err=""):
    """platform.system set to `system`, and a stand-in picker that writes `out` (bytes, decoded as the caller asks)
    and `err` on stderr, and exits `rc`, or raises `error`. Returns the calls made."""
    calls = []
    monkeypatch.setattr(repos.platform, "system", lambda: system)

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if error is not None:
            raise error
        return subprocess.CompletedProcess(cmd, rc, out.decode(kwargs["encoding"], kwargs["errors"]), err)
    monkeypatch.setattr(repos.subprocess, "run", run)
    return calls


# ---------- the Windows command ----------

def test_the_windows_picker_has_an_always_on_top_owner_that_is_shown_activated_and_disposed(monkeypatch):
    calls = picker(monkeypatch, out=b"C:\\x\r\n")
    repos.pick_folder()
    (cmd, kwargs), = calls
    assert cmd[:4] == ["powershell", "-NoProfile", "-STA", "-Command"] and len(cmd) == 5
    script = cmd[4]
    assert script.startswith("try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}; ")
    for part in ("$o = New-Object System.Windows.Forms.Form", "$o.TopMost = $true", "$o.ShowInTaskbar = $true",
                 "$o.Opacity = 0"):
        assert part in script
    # shown and activated before the dialog, passed to it as its owner, and disposed however the dialog ends
    assert script.index("$o.Show(); $o.Activate();") < script.index("$d.ShowDialog($o)")
    assert "$d.ShowDialog()" not in script
    assert script.rstrip().endswith("finally { $o.Dispose(); $d.Dispose() }")
    # the chosen path is the only thing written, read back as UTF-8
    assert script.count("$d.SelectedPath") == 1 and "Write-" not in script
    assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace" and kwargs["timeout"] == 600
    # no console window flashes up (CREATE_NO_WINDOW only exists on Windows, so it's the number here)
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) == 0x08000000


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_only_windows_is_given_creation_flags(monkeypatch, system):
    calls = picker(monkeypatch, system=system, out=b"/x\n")
    repos.pick_folder()
    assert "creationflags" not in calls[0][1]


def test_the_mac_picker_is_brought_to_the_front_before_it_asks(monkeypatch):
    calls = picker(monkeypatch, system="Darwin", out=b"/Volumes/Shared/Budget 2027/\n")
    assert repos.pick_folder() == "/Volumes/Shared/Budget 2027"
    cmd = calls[0][0]
    assert cmd[:2] == ["osascript", "-e"]
    assert cmd[2].startswith("tell me to activate\n") and "choose folder" in cmd[2]


# ---------- closed, missing, timed out ----------

@pytest.mark.parametrize("system, rc, out, err", [
    ("Windows", 0, b"", ""), ("Windows", 0, b"\r\n", ""), ("Windows", 1, b"", ""), ("Windows", 1, b"C:\\half\r\n", ""),
    ("Darwin", 1, b"", "0:89: execution error: User canceled. (-128)\n"),  # what osascript says on Cancel
    ("Linux", 1, b"", "Gtk-Message: GtkDialog mapped without a transient parent. This is discouraged.\n")])
def test_a_closed_picker_is_no_folder(monkeypatch, system, rc, out, err):
    picker(monkeypatch, system=system, rc=rc, out=out, err=err)
    assert repos.pick_folder() is None
    assert ui.api_pick({}, {}) == {"path": None}


@pytest.mark.parametrize("system, rc, err", [
    ("Windows", 1, "Add-Type : Cannot add type. The assembly 'System.Windows.Forms' could not be found.\r\n"),
    ("Windows", 1, "File cannot be loaded because running scripts is disabled on this system.\r\n"),
    ("Darwin", 1, "0:12: execution error: Not authorized to send Apple events to System Events. (-1743)\n"),
    ("Linux", 255, "zenity: cannot open display\n")])
def test_a_picker_that_exits_with_an_error_says_it_couldnt_open(monkeypatch, system, rc, err):
    picker(monkeypatch, system=system, rc=rc, err=err)
    with pytest.raises(ui.ApiError) as e:
        ui.api_pick({}, {})
    assert e.value.status == 501
    assert str(e.value) == "This computer couldn't open a folder window. Paste the folder's location instead."
    assert err.strip() not in str(e.value)  # the program's own words aren't passed on


def test_a_second_pick_while_one_is_open_is_refused_and_the_first_still_works(monkeypatch):
    monkeypatch.setattr(repos.platform, "system", lambda: "Windows")
    opened, close = threading.Event(), threading.Event()
    runs = []

    def run(cmd, **kwargs):
        runs.append(cmd)
        opened.set()
        assert close.wait(10)
        return subprocess.CompletedProcess(cmd, 0, "C:\\Users\\Ana\\Budget 2027\r\n", "")
    monkeypatch.setattr(repos.subprocess, "run", run)
    got = {}
    first = threading.Thread(target=lambda: got.update(path=ui.api_pick({}, {})["path"]))
    first.start()
    try:
        assert opened.wait(10)
        for _ in range(2):  # the dashboard's retry too: still refused while the first is blocked
            with pytest.raises(ui.ApiError) as e:
                ui.api_pick({}, {})
            assert e.value.status == 501
            assert str(e.value) == ("A folder window is already open. Finish with it first, or paste the folder's "
                                    "location.")
        assert len(runs) == 1  # no second window opened
    finally:
        close.set()
        first.join(10)
    assert got == {"path": "C:\\Users\\Ana\\Budget 2027"}
    # closed, so the next pick opens a window again
    assert ui.api_pick({}, {})["path"] == "C:\\Users\\Ana\\Budget 2027" and len(runs) == 2


def test_a_pick_that_fails_lets_the_next_one_open(monkeypatch):
    picker(monkeypatch, error=FileNotFoundError("powershell"))
    for _ in range(2):
        with pytest.raises(repos.RepoError, match="can't open a folder chooser"):
            repos.pick_folder()


def test_no_powershell_says_to_paste_the_location(monkeypatch):
    picker(monkeypatch, error=FileNotFoundError("powershell"))
    with pytest.raises(repos.RepoError, match="Paste the folder's location instead"):
        repos.pick_folder()
    with pytest.raises(ui.ApiError) as e:
        ui.api_pick({}, {})
    assert e.value.status == 501 and "Paste the folder's location instead" in str(e.value)


def test_a_picker_left_open_ten_minutes_is_closed_and_said_so(monkeypatch):
    calls = picker(monkeypatch, error=subprocess.TimeoutExpired("powershell", 600))
    with pytest.raises(ui.ApiError) as e:
        ui.api_pick({}, {})
    assert e.value.status == 501
    assert str(e.value) == ("The folder window was open for 10 minutes with no folder chosen, so it was closed. "
                            "Paste the folder's location instead.")
    assert calls[0][1]["timeout"] == 600


# ---------- Windows paths, chosen and added ----------

@pytest.fixture
def windows_add(monkeypatch):
    """repos.add with Windows paths: repos.Path is a Windows path whose folders are the ones listed, no git, and a
    stand-in engine. Returns (folders, values saved)."""
    folders, values = set(), {}

    class WinPath(PureWindowsPath):
        def expanduser(self):
            return self

        def is_dir(self):
            return str(self) in folders

        def resolve(self):
            return self

    class Db:
        def get(self, k):
            return values.get(k)

        def set(self, k, v):
            values[k] = v
    monkeypatch.setattr(repos, "Path", WinPath)
    monkeypatch.setattr(repos, "git_top", lambda path: None)
    monkeypatch.setattr(repos, "github_remote", lambda path: None)
    monkeypatch.setattr(server, "db", lambda: Db())
    return folders, values


@pytest.mark.parametrize("path", WINDOWS_PATHS)
def test_a_windows_path_from_the_picker_comes_back_and_is_added(monkeypatch, windows_add, path):
    folders, values = windows_add
    folders.add(path)
    picker(monkeypatch, out=b"\xef\xbb\xbf" + path.encode("utf-8") + b"\\\r\n")  # a byte-order mark, a trailing \
    chosen = ui.api_pick({}, {})["path"]
    assert chosen == path
    project = ui.api_add({}, {"path": chosen})["project"]
    name = PureWindowsPath(path).name
    assert project == {"name": name, "path": path, "github": None}
    assert values[server.REPO_KEY + name] == path


def test_the_dashboard_is_told_which_system_it_runs_on(monkeypatch):
    monkeypatch.setattr(ui, "repo_locations", lambda: {})
    monkeypatch.setattr(ui, "removed_projects", lambda: {})
    monkeypatch.setattr(ui, "all_memories", lambda: [])
    monkeypatch.setattr(ui.mender, "enabled", lambda: False)
    for system in ("Windows", "Darwin", "Linux"):
        monkeypatch.setattr(ui.platform, "system", lambda: system)
        assert ui.api_projects({}, {})["platform"] == system


# ---------- the page ----------

node = shutil.which("node")


def run_picker(platform, answer) -> dict:
    """Runs the page's own pickFolder in node. `answer` is what /api/pick-folder gives ({"path": ...}) or, as a
    string, the error it fails with. Returns what was shown while it was open and after."""
    start = PAGE.index("const pickerOpenText = ")
    source = PAGE[start:PAGE.index("async function chooseFolder(", start)]
    script = f"""
const state = {{platform: {json.dumps(platform)}}};
const answer = {json.dumps(answer)};
function put(el, ...kids) {{ el.text = kids.flat(Infinity).filter((k) => k != null && k !== false).join(""); }}
const button = {{disabled: false}}, line = {{text: "old words"}};
const input = {{focused: false, focus() {{ this.focused = true; }} }};
let open = null;
async function api(path, body) {{
  open = {{path, disabled: button.disabled, text: line.text, focused: input.focused}};
  if (typeof answer === "string") throw new Error(answer);
  return answer;
}}
{source}
pickFolder(button, line, input).then((got) => process.stdout.write(JSON.stringify(
  {{got, open, after: {{disabled: button.disabled, text: line.text, focused: input.focused}}}})));
"""
    out = subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True, timeout=30).stdout
    return json.loads(out)


@pytest.mark.skipif(node is None, reason="needs node")
@pytest.mark.parametrize("platform, where", [("Windows", "check the taskbar or press Alt+Tab."),
                                             ("Darwin", "look for a new window, or press Command-Tab."),
                                             ("Linux", "look for a new window."), (None, "look for a new window.")])
def test_while_the_picker_is_open_the_page_says_where_to_look(platform, where):
    shown = run_picker(platform, {"path": None})["open"]
    assert shown == {"path": "/api/pick-folder", "disabled": True, "focused": False,
                     "text": f"A folder window opened. If you don’t see it, {where}"}


@pytest.mark.skipif(node is None, reason="needs node")
def test_a_closed_picker_stops_waiting_and_offers_the_typed_path():
    shown = run_picker("Windows", {"path": None})
    assert shown["got"] is None
    assert shown["after"] == {"disabled": False, "focused": True,
                              "text": "No folder was chosen. You can type or paste the folder’s location instead."}


@pytest.mark.skipif(node is None, reason="needs node")
@pytest.mark.parametrize("error", [
    "This computer can't open a folder chooser here. Paste the folder's location instead.",
    "This computer couldn't open a folder window. Paste the folder's location instead.",
    "A folder window is already open. Finish with it first, or paste the folder's location.",
    "The folder window was open for 10 minutes with no folder chosen, so it was closed. Paste the folder's location "
    "instead."])
def test_a_picker_that_fails_or_times_out_says_so_and_offers_the_typed_path(error):
    shown = run_picker("Windows", error)
    assert shown["got"] is None
    assert shown["after"] == {"disabled": False, "focused": True, "text": error}


@pytest.mark.skipif(node is None, reason="needs node")
@pytest.mark.parametrize("path", WINDOWS_PATHS)
def test_a_chosen_folder_clears_the_line_and_is_returned(path):
    shown = run_picker("Windows", {"path": path})
    assert shown["got"] == path
    assert shown["after"] == {"disabled": False, "focused": False, "text": ""}


def test_both_pickers_on_the_page_use_the_spoken_line():
    start = PAGE.index("function renderAdd(")
    add = PAGE[start:PAGE.index("\n}\n", start)]
    assert 'h("p", { id: "pick-status", class: "pick-status", role: "status", "aria-live": "polite" })' in add
    start = PAGE.index("async function chooseFolder(")
    choose = PAGE[start:PAGE.index("\n}\n", start)]
    assert 'pickFolder(button, document.getElementById("pick-status"), document.getElementById("path-input"))' in choose
    start = PAGE.index("function desktopFolderForm(")
    desktop = PAGE[start:PAGE.index("\n}\n", start)]
    assert 'const line = h("p", { class: "pick-status", role: "status", "aria-live": "polite" });' in desktop
    assert "pickFolder(pick, line, input)" in desktop
    assert PAGE.count('api("/api/pick-folder"') == 1  # only through pickFolder
    assert "state.platform = data.platform;" in PAGE
