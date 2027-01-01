"""
What Mnemolith tells people to do when something needs them, in one place.

From a terminal (the CLI, Claude Code, Cursor, Codex) the messages name the command to run. Inside Claude Desktop
(MNEMOLITH_SOURCE=claude-desktop) or with MNEMOLITH_NO_TERMINAL=1 set, the person may have no terminal at all, so
the same message says what to do in plain words, and links only pages that exist on mnemolith.dev.
Each function returns the whole message, so the terminal wording stays exactly as it was.
"""
import re

from . import __version__, config

TEAM_PAGE = "https://mnemolith.dev/team.html#start"
INSTALL_PAGE = "https://mnemolith.dev/install.html"


def plain() -> bool:
    """Whether to use plain words instead of commands."""
    return config.SOURCE == "claude-desktop" or config.no_terminal()


def desktop() -> bool:
    """Whether this is Claude Desktop (its extension, or its old config entry): where Mnemolith writes no notes,
    pointer or index files into the person's folder. Separate from plain(), which only picks the words."""
    return config.SOURCE == "claude-desktop" or config.from_extension()


def app() -> str:
    """The app the person uses Mnemolith in, for "quit and reopen ..."."""
    return "Claude Desktop" if config.SOURCE == "claude-desktop" else "the app you use Mnemolith in"


def open_dashboard() -> str:
    """How the AI should tell the user to get to the dashboard, inside a sentence: "... in the dashboard (here)"."""
    if plain():
        return "they can ask you to open it"
    return "`mnemolith ui`"


# ---------- the engine and Java ----------

def store_down(error) -> str:
    if plain():
        return (f"Mnemolith hit a problem: {error}\nQuitting and reopening {app()} starts Mnemolith again. If it "
                f"keeps happening, tell us at {config.CONTACT_URL}")
    return (f"Mnemolith hit a problem: {error}\nRun `mnemolith doctor` in a terminal for help, "
            f"or tell us at {config.CONTACT_URL}")


# ---------- answers that must never read as "there are no memories" ----------
# recall's empty answer is only given once the project's memories were really read (server._nothing_found). When
# they couldn't be, these say why, and that it says nothing about which memories exist.
NOT_NONE = "That doesn't mean there are no memories."
EXTENSION_NAME = "Mnemolith: memory for your project folder"  # display_name in desktop-extension/manifest.json


def still_starting(saving: bool = False) -> str:
    """A tool called while warm_up is still starting the engine and loading the search model (server._starting),
    or when the project's memories couldn't be counted."""
    what = ("(the first start can download what it needs)" if plain() else
            "(starting its engine and loading the search model; the first start downloads the model, about 90 MB)")
    if saving:
        return f"Not saved yet: Mnemolith is still starting {what}. Nothing was stored. Try again in a moment."
    return f"Mnemolith is still starting {what}, so nothing was looked up yet. {NOT_NONE} Try again in a moment."


def folder_unreadable(path: str, shown: str, saving: bool = False) -> str:
    """MNEMOLITH_REPO names a folder that isn't there or can't be read (server._folder_problem). Answering from
    another folder's project instead would look like "no memories"."""
    done = "Not saved: nothing was stored." if saving else f"Nothing was looked up. {NOT_NONE}"
    if plain():
        return (f"Mnemolith can't open the folder it keeps memories for ({shown}). {done} If the folder was moved or "
                f"renamed, choose it again in the settings of {app()}. On a Mac, {app()} may also need "
                f"permission to open it: System Settings → Privacy & Security → Files and Folders.")
    return (f"Mnemolith can't open the folder MNEMOLITH_REPO names ({path}): it isn't there or can't be read. {done} "
            f"Fix MNEMOLITH_REPO in this tool's MCP settings, or give this tool access to the folder.")


def project_folder_unchecked(project: str, path: str, shown: str, gone: bool, n: int) -> str:
    """The folder recorded for a project (server.project_root) isn't there, or can't be opened, so its memories'
    linked files weren't checked: nothing was marked out of date. How to point Mnemolith at the folder again: adding
    it from its new place (repos.add, which takes over the name while the old folder is gone)."""
    if not n:  # no personal memory links a file there; its other files (the team memories') weren't checked
        if plain():
            where = "find" if gone else "open"
            todo = (f"If the folder was moved, point Mnemolith at its new place: open the Mnemolith dashboard, "
                    f"choose Add project and pick the folder there. Keep its name, {project}, so its memories stay "
                    f"with it." if gone else f"On a Mac, {app()} may need permission to open it: System Settings → "
                    f"Privacy & Security → Files and Folders.")
            return (f"Mnemolith couldn't {where} the folder for {project} ({shown}), so it couldn't check the files "
                    f"in it, such as the ones the team's memories depend on. Nothing was marked out of date. {todo}")
        todo = (f"If it moved, run `mnemolith add` in the folder's new place (it keeps the name {project}), or use "
                f"Add project in `mnemolith ui`." if gone else "Give this tool permission to read the folder.")
        return (f"Couldn't {'find' if gone else 'open'} {project}'s folder ({path}): its files weren't checked (the "
                f"team memories' linked files too), and nothing was marked out of date. {todo}")
    one = n == 1
    them = f"{n} memor{'y' if one else 'ies'} linked to files"
    unchecked = f"{them} {'wasn' if one else 'weren'}'t checked and {'it wasn' if one else 'none was'}" + (
        "'t marked" if one else " marked")
    linked = f"its {n} linked memor{'y' if one else 'ies'} {'depends' if one else 'depend'}"
    nothing = f"it didn't mark {'it' if one else 'any of them'} out of date"
    if plain():
        if gone:
            return (f"Mnemolith couldn't find the folder for {project} ({shown}), so it couldn't check whether the "
                    f"files {linked} on had changed, and {nothing}. If the folder was moved, point Mnemolith "
                    f"at its new place: open the Mnemolith dashboard, choose Add project and pick the folder there. "
                    f"Keep its name, {project}, so its memories stay with it.")
        return (f"Mnemolith couldn't open the folder for {project} ({shown}), so it couldn't check whether the files "
                f"{linked} on had changed, and {nothing}. On a Mac, {app()} may need permission to open it: "
                f"System Settings → Privacy & Security → Files and Folders.")
    if gone:
        return (f"Couldn't find {project}'s folder ({path}): {unchecked}. If it moved, run `mnemolith add` in the "
                f"folder's new place (it keeps the name {project}), or use Add project in `mnemolith ui`.")
    return f"Couldn't open {project}'s folder ({path}): {unchecked}. Give this tool permission to read the folder."


def files_unchecked(n: int, reason: str) -> str:
    """Some linked files couldn't be read (server.couldnt_check), so their memories weren't checked against them:
    never "everything matches". reason: "permission" (a permission error, such as macOS privacy protection's), "other"
    (any other read error) or "mixed". What to do, hedged: the permission may be what's missing."""
    one = n == 1
    files = f"{n} linked file{'' if one else 's'}"
    it, its = ("it", "its") if one else ("them", "their")
    why = {"permission": f"no permission to read {it}",
           "other": f"{'it' if one else 'they'} couldn't be read",
           "mixed": "it couldn't be read" if one else "no permission to read some of them"}[reason]
    they = "it" if one else "they"
    kept = (f"{they.capitalize()} didn't change any memory: those linked to {it} stay as they were (unless another "
            f"of their files changed), and may be out of date until {they} can be checked again.")
    if plain():
        todo = (f"On a Mac, {app()} may need permission to open the folder {'it is' if one else 'they are'} in: "
                f"System Settings → Privacy & Security → Files and Folders. Also check that you can open "
                f"{it} yourself. Then check again." if reason != "other" else
                f"Check that you can open {it} yourself, then check again.")
        return f"Couldn't check {files} ({why}). {kept} {todo}"
    todo = (f"Give this tool (or your terminal app) permission to read {it}: on a Mac, it may need access in "
            f"System Settings → Privacy & Security → Files and Folders. Or check {its} file permissions."
            if reason != "other" else f"Check that {it} can be read.")
    return f"Couldn't check {files} ({why}). {kept} {todo}"


def team_files_unchecked() -> str:
    """The team memories (shared through the repo) couldn't be checked at all (server.add_team_unread): never
    "everything matches"."""
    if plain():
        return ("Couldn't check the memories your team shares on this project against their files. They stay as "
                "they were, and may be out of date. Check again later.")
    return ("Couldn't check the team memories (.mnemolith/ in the repo) against their files. They stay as they were, "
            "and may be out of date. Run check_stale again later.")


def project_folder_unknown(project: str) -> str:
    """A draft for another project's memory (propose_fix) refused: that project has no recorded folder, so its
    files can't be looked at, and this session's folder is never used instead."""
    if plain():
        return (f"Not saved: Mnemolith doesn't know where the folder for {project} is, so it can't check that "
                f"memory's files. Nothing changed. To fix it, open the Mnemolith dashboard, choose Add project and "
                f"pick the {project} folder.")
    return (f"Not saved: Mnemolith doesn't know where {project}'s folder is, so that memory's files can't be checked "
            f"from here. Nothing changed. Run `mnemolith add` in that folder, or use Add project in `mnemolith ui`.")


def project_folder_not_saved(project: str, path: str, shown: str, gone: bool) -> str:
    """A save with linked files (remember, propose_fix) refused: the project's recorded folder, where its files are
    checked (server.project_root), is gone or can't be opened, so they can't be linked there, and no other folder is
    used instead."""
    if plain():
        if gone:
            return (f"Not saved: Mnemolith couldn't find the folder for {project} ({shown}), where it checks this "
                    f"project's files, so it can't link them. Nothing changed. If the folder was moved, point "
                    f"Mnemolith at its new place: open the Mnemolith dashboard, choose Add project and pick the folder "
                    f"there. Keep its name, {project}, so its memories stay with it.")
        return (f"Not saved: Mnemolith couldn't open the folder for {project} ({shown}), where it checks this "
                f"project's files, so it can't link them. Nothing changed. On a Mac, {app()} may need permission to "
                f"open it: System Settings → Privacy & Security → Files and Folders.")
    if gone:
        return (f"Not saved: couldn't find {project}'s folder ({path}), where its files are checked, so they can't be "
                f"linked. Nothing changed. If it moved, run `mnemolith add` in the folder's new place (it keeps the "
                f"name {project}), or use Add project in `mnemolith ui`.")
    return (f"Not saved: couldn't open {project}'s folder ({path}), where its files are checked, so they can't be "
            f"linked. Nothing changed. Give this tool permission to read the folder.")


def project_folder_not_confirmed(memory_id: str, project: str, path: str, shown: str, gone: bool) -> str:
    """confirm (server.confirm) refused: the project's recorded folder is gone or can't be opened, so the memory's
    files can't be re-linked there, and no other folder is used instead. How to point Mnemolith at it again, as
    project_folder_unchecked says it."""
    if plain():
        if gone:
            return (f"Not confirmed: Mnemolith couldn't find the folder for {project} ({shown}), so it can't re-link "
                    f"{memory_id} to its files. Nothing changed. If the folder was moved, point Mnemolith at its new "
                    f"place: open the Mnemolith dashboard, choose Add project and pick the folder there. Keep its "
                    f"name, {project}, so its memories stay with it.")
        return (f"Not confirmed: Mnemolith couldn't open the folder for {project} ({shown}), so it can't re-link "
                f"{memory_id} to its files. Nothing changed. On a Mac, {app()} may need permission to open it: "
                f"System Settings → Privacy & Security → Files and Folders.")
    if gone:
        return (f"Not confirmed: couldn't find {project}'s folder ({path}), so {memory_id} can't be re-linked to its "
                f"files. Nothing changed. If it moved, run `mnemolith add` in the folder's new place (it keeps the "
                f"name {project}), or use Add project in `mnemolith ui`.")
    return (f"Not confirmed: couldn't open {project}'s folder ({path}), so {memory_id} can't be re-linked to its "
            f"files. Nothing changed. Give this tool permission to read the folder.")


def old_desktop_connection(shown: str, saving: bool = False) -> str:
    """A Claude Desktop server from claude_desktop_config.json (not the extension) while the Mnemolith extension is
    installed: Claude sees two memory stores, and this one isn't the folder's (server._old_desktop_entry)."""
    done = "Nothing was saved here." if saving else f"Nothing was looked up here. {NOT_NONE}"
    start = (f"This is an older, separate Mnemolith connection in Claude Desktop, not the one that holds this "
             f"folder's memories. {done} Claude Desktop now uses the Mnemolith extension for {shown}: use the "
             f"extension's tools (from “{EXTENSION_NAME}”) instead of this connection's. Tell the user, once, how "
             f"to remove this older connection: ")
    if plain():
        return (start + "they open the Mnemolith dashboard (you can open it for them), go to Settings, then AI tools, "
                        "Claude Desktop, and choose Remove the older connection, then quit and reopen Claude "
                        "Desktop.")
    return (start + "in `mnemolith ui`, Settings → AI tools → Claude Desktop → Remove the older connection (or remove "
                    "the \"mnemolith\" entry from claude_desktop_config.json), then quit and reopen Claude Desktop.")


def old_connection_also() -> str:
    """Said by the extension's own server, once a session, when claude_desktop_config.json still has the old
    Mnemolith entry (server._old_entry_note)."""
    if plain():
        return ("Claude Desktop also has an older, separate Mnemolith connection, so Claude may see two memory "
                "stores. Remove it in the dashboard: Settings → AI tools → Claude Desktop → Remove the older "
                "connection.")
    return ("Claude Desktop also has an older, separate Mnemolith connection (the \"mnemolith\" entry in "
            "claude_desktop_config.json), so Claude may see two memory stores. Remove it in `mnemolith ui`: "
            "Settings → AI tools → Claude Desktop → Remove the older connection.")


def extension_folder(shown: str, chosen: str = "") -> str:
    """Said by the extension's own server on the first recall of a session (server._folder_note): the folder it
    keeps memories for (`shown`, what recall's first line names), so a folder setting kept from an earlier install
    is noticed. `chosen` is given only when the setting's folder is inside a git repository, whose top folder is
    then `shown`."""
    setting = ("“Your work folder” in the Mnemolith extension's settings in Claude Desktop" +
               ("" if plain() else " (MNEMOLITH_REPO)"))
    if not chosen:
        return (f"Tell the user once, in passing, that Mnemolith keeps memories for {shown}, which is {setting} "
                f"and can be changed there.")
    return (f"Tell the user once, in passing, that Mnemolith keeps memories for {shown}, the repository that "
            f"{chosen} is in; {chosen} is {setting} and can be changed there.")


def no_current_memories(project: str, older: int) -> str:
    """recall found nothing; the project has no current memories, only `older` that aren't current any more: retired,
    replaced, or marked possibly outdated (every status MEM.LIST STATUS any counts besides active), so not "no
    memories yet": there were some."""
    were = "one older memory that was" if older == 1 else f"{older} older memories that were"
    what = "retired, replaced or marked possibly outdated"
    if plain():
        return f"No current memories match this: the project “{project}” has no current memories, only {were} {what}."
    return f"No current memories match this: project {project} has no current memories, only {were} {what}."


def no_memories_yet(project: str) -> str:
    """recall found nothing, and MEM.LIST confirmed the project has no current memories."""
    if plain():
        return f"No current memories match this: the project “{project}” has no memories yet."
    return f"No current memories match this: project {project} has no memories yet."


def none_match(project: str, n: int) -> str:
    """recall found nothing, though the project has n current memories."""
    if plain():
        return (f"The one memory in the project “{project}” doesn't match this." if n == 1 else
                f"None of the {n} memories in the project “{project}” match this.")
    return "This project's one memory doesn't match this." if n == 1 else \
        f"None of this project's {n} memories match this."


def java_missing(min_java: int, how: str) -> str:
    """After "Java isn't installed." when Mnemolith can't get its own copy of Java."""
    if plain():
        return (f"Mnemolith normally downloads its own copy of Java; if that didn't work, install Java {min_java}+ "
                f"from https://adoptium.net, then quit and reopen {app()}.")
    return (f"Run `mnemolith setup` and it downloads a private copy of Java for you, "
            f"or install Java {min_java}+ yourself:\n    {how}")


def java_checksum() -> str:
    if plain():
        return ("The Java download didn't match its published checksum, so it wasn't used. Try again in a moment; "
                "if it keeps happening, install Java 11+ yourself from https://adoptium.net.\n"
                f"Still stuck? Tell us: {config.CONTACT_URL}")
    return ("The Java download didn't match its published checksum, so it wasn't used. "
            "Run `mnemolith setup` to try again; if it keeps happening, install Java 11+ "
            f"yourself from https://adoptium.net.\nStill stuck? Tell us: {config.CONTACT_URL}")


def java_download_failed(reason: str) -> str:
    if plain():
        return (f"Couldn't download Java from adoptium.net ({reason}).\n"
                f"If your network blocks adoptium.net or github.com (common on work or school networks), try another\n"
                f"network and try again, or install Java 11+ yourself from https://adoptium.net.\n"
                f"Still stuck? Tell us: {config.CONTACT_URL}")
    return (f"Couldn't download Java from adoptium.net ({reason}).\n"
            f"If your network blocks adoptium.net or github.com (common on work or school networks), try another\n"
            f"network and run `mnemolith setup` again, or install Java 11+ yourself from https://adoptium.net.\n"
            f"Still stuck? Tell us: {config.CONTACT_URL}")


def port_taken(port: int) -> str:
    if plain():  # no port number: it means nothing to someone without a terminal
        return (f"Another program on this computer (maybe a real Redis) is already using the connection Mnemolith's "
                f"engine needs, so the engine can't start. Close that program, then try again. If you need it "
                f"running, tell us at {config.CONTACT_URL}")
    return (f"Port {port} is already used by another program (maybe a real Redis). "
            f"Pick a different port for Mnemolith: set MNEMOLITH_PORT (e.g. export MNEMOLITH_PORT={port + 10}), "
            f"then run `mnemolith setup` again so your AI tools use it too.")


def old_engine() -> str:
    """remember(replaces=...) against an engine started by an older Mnemolith."""
    if plain():
        return ("Not saved: the running Mnemolith engine is older than this Mnemolith and can't save a replacement "
                f"yet; nothing was stored or retired. Tell the user to quit and reopen {app()} (that restarts an "
                "engine left running by an older version of Mnemolith, keeping every memory), then try again. If it "
                "still happens, the engine was started another way, for example by another build of this same "
                f"version: restarting the computer stops it, keeping every memory, and opening {app()} first after "
                "that starts this one's engine.")
    return ("Not saved: the running Mnemolith engine is older than this Mnemolith and can't save a replacement "
            "yet; nothing was stored or retired. Tell the user to restart it: run `mnemolith start` in a terminal "
            "(it restarts an engine left running by an older version, keeping every memory), then try again.")


_PRE_RELEASES = {"a": "alpha", "b": "beta", "rc": "release candidate"}


def _pre_release(version: str):
    """"beta" for 0.5.0b1 (likewise "alpha", "release candidate"), None for a stable version. The same aN/bN/rcN
    forms scripts/bump_version.py accepts."""
    match = re.fullmatch(r"\d+(?:\.\d+)*(a|b|rc)\d+", version.strip())
    return _PRE_RELEASES[match.group(1)] if match else None


def engine_flip(version: str = __version__) -> str:
    """When an older install keeps taking the engine back (engine._note_upgrade). Versions up to 0.4.5 restart
    any engine they didn't start themselves, whichever version is newer, so only updating that copy ends it.
    Plain upgrades, the installer and the Claude Code plugin stay on stable releases, so for a pre-release this
    names the exact version instead."""
    start = ("Another, older copy of Mnemolith on this computer keeps restarting the engine with its own version, "
             "so the two take turns restarting it. Every copy of Mnemolith on this computer should be the same "
             "version")
    kind = _pre_release(version)
    if plain():
        start = ("Another, older copy of Mnemolith on this computer (for example one installed for the command line, "
                 "for another AI app, or the Claude Code plugin) keeps restarting Mnemolith's engine with its own "
                 "version, so the two take turns restarting it. Every copy of Mnemolith on this computer should be "
                 "the same version")
        if kind:
            return (f"{start}. This one is the {kind} {version}, which ordinary updates and the installer on "
                    f"mnemolith.dev don't give, so that copy needs exactly this version installed in it: "
                    f"mnemolith=={version}. The Claude Code plugin stays on the stable version during a {kind}: "
                    f"don't use the Claude Code plugin while testing the {kind}, or remove it.")
        return f"{start}: updating that copy stops this. {INSTALL_PAGE} shows how to install Mnemolith."
    if kind:
        return (f"{start}. This one is the {kind} {version}, and plain upgrades and the installer stay on the stable "
                f"release, so install this exact version in that copy: `uv tool install mnemolith=={version}` or "
                f"`pip install mnemolith=={version}`. The Claude Code plugin stays on the stable version during a "
                f"{kind}: don't use the Claude Code plugin while testing the {kind}, or remove it.")
    return (f"{start}: update that copy to stop this. The installer at {INSTALL_PAGE} upgrades a copy it "
            "installed, or run `uv tool upgrade mnemolith` (or your pipx or pip upgrade) for a copy installed another "
            "way.")


def newer_engine(engine_version: str, ours: str) -> str:
    """After "Engine already running", when it was started by a newer version than this install."""
    start = (f"It was started by Mnemolith {engine_version}, newer than this install ({ours}), so it was left "
             f"running: this version doesn't restart the engine to go back to an older one. ")
    if plain():
        return start + f"Updating this copy of Mnemolith matches it: {INSTALL_PAGE} shows how to install Mnemolith."
    return start + f"Update this install to {engine_version} or later to match it."


def old_engine_dashboard() -> str:
    if plain():
        return ("Not saved: the running Mnemolith engine is older than this dashboard and can't save a new wording "
                f"yet. Quit and reopen {app()}, then try again.")
    return ("Not saved: the running Mnemolith engine is older than this dashboard and can't "
            "save a new wording yet. Run `mnemolith start` in a terminal, then try again.")


def engine_stopped() -> str:
    """The dashboard, when the engine stops answering mid-request."""
    if plain():
        return f"The engine stopped responding. Try again in a moment; if it keeps happening, quit and reopen {app()}."
    return "The engine stopped responding. Run `mnemolith start`."


def _dashboard_stops() -> str:
    if plain():
        return f"It stops when you quit {app()}."
    return ("It runs inside this AI tool's Mnemolith server, so it stops when the AI tool closes; `mnemolith ui` "
            "runs one that stays open on its own.")


def dashboard_opened(url: str) -> str:
    """open_dashboard, after the browser was asked to open it. In plain words without its address, which only shows
    a port number and a token: the page is already open. When the browser can't be opened, dashboard_not_opened
    still gives the address, because then the person needs it."""
    if plain():
        return f"Opened the Mnemolith dashboard in the default browser.\n{_dashboard_stops()}"
    return f"Opened the Mnemolith dashboard in the default browser: {url}\n{_dashboard_stops()}"


def dashboard_not_opened(url: str) -> str:
    """open_dashboard, when the browser couldn't be opened from here."""
    return (f"The Mnemolith dashboard is running, but the browser couldn't be opened from here. Open this in your "
            f"browser: {url}\n{_dashboard_stops()}")


def dashboard_failed(error) -> str:
    """open_dashboard, when the dashboard couldn't start but the engine is running (so memories do work). With the
    engine down, open_dashboard says store_down instead."""
    if plain():
        return (f"The Mnemolith dashboard couldn't be started: {error}\nMemories still work. Try again in a moment; "
                f"if it keeps happening, quit and reopen {app()}, or tell us at {config.CONTACT_URL}")
    return (f"The Mnemolith dashboard couldn't be started: {error}\nMemories still work. You can also run "
            f"`mnemolith ui` in a terminal, or tell us at {config.CONTACT_URL}")


def dashboard_token() -> str:
    if plain():
        return "Missing or wrong token. Close this page and open the dashboard again from your AI app."
    return "Missing or wrong token. Reopen the dashboard with `mnemolith ui`."


# ---------- Mender ----------

def fixes_waiting(waiting: int) -> str:
    return (f"Mender has {waiting} drafted {'fix' if waiting == 1 else 'fixes'} for stale memories waiting "
            f"for the user's approval. Tell the user they can review {'it' if waiting == 1 else 'them'} "
            + (f"in the dashboard ({open_dashboard()})." if plain() else "with `mnemolith ui`."))


def draft_saved(memory_id: str, note: str) -> str:
    return (f"Draft saved for {memory_id}. Nothing changes until the user approves it in the dashboard "
            f"({open_dashboard()}), so tell them it's waiting.{note}")


def team_draft_saved(memory_id: str, note: str) -> str:
    if plain():
        return (f"Draft saved for {memory_id}. Nothing changes until the user approves it in the dashboard "
                f"({open_dashboard()}), and then it's a change to the memory's file in the repo, {IN_GIT}, so tell "
                f"them it's waiting.{note}")
    return (f"Draft saved for {memory_id}. Nothing changes until the user approves it in the dashboard "
            f"({open_dashboard()}), and then it's a change to the memory's file for them to commit, so tell them "
            f"it's waiting.{note}")


# ---------- team memory ----------
# The dashboard's Team memory section starts or joins one, shares, rewords, retires and settles conflicts, so
# plain words point there. Several of these texts are also shown in the dashboard itself, so they only name the
# section (the AI can open it with the open_dashboard tool). Team memory is kept as files in a git repo, so a change
# reaches the team only once it's in git; plain words say that instead of naming a git command.
IN_GIT = "which reaches the team once it's saved in git (team memory lives in the repo's files)"


def _in_dashboard(what: str) -> str:
    return f"{what} in the dashboard's Team memory section"


def team_invite(n: int) -> str:
    start = (f"This repo has a team memory: {n} {'memory' if n == 1 else 'memories'} the team shares for AI tools, "
             f"which you can't see yet. Tell the user once, briefly, at a natural point: ")
    if plain():
        return (start + _in_dashboard("they can turn it on for their AI tools") + "; it only changes their own "
                "setup. Don't mention it again this session.")
    return (start + "running `mnemolith team init` in the repo lets their AI tools use it (it only changes their "
            "own setup). Don't run it for them, and don't mention it again this session.")


def team_on_hold(n: int) -> str:
    start = (f"{n} team {'memory is' if n == 1 else 'memories are'} left out because two people changed "
             f"{'it' if n == 1 else 'them'} and git couldn't merge the changes. Tell the user: ")
    if plain():
        return start + _in_dashboard("they can see both versions and keep one") + "."
    return start + "`mnemolith team` shows both versions and which file to fix."


def team_change(memory_id: str, name: str) -> str:
    start = (f"{memory_id} is a team memory, shared with everyone on this repo, so it isn't retired from here. "
             f"Tell the user what looks wrong. ")
    if plain():
        return (start + _in_dashboard("They can reword or retire it") + f". That changes a file in the repo, "
                f"{IN_GIT}.")
    return (start + f"They can reword it with `mnemolith team edit {name} \"...\"` or "
            f"retire it with `mnemolith team retire {name}`, then review and commit the change.")


def team_needs_git() -> str:
    """The team memory this person uses is off, because git can't be used on this computer (team.needs_git)."""
    start = ("This repo's team memory is off on this computer: team memory is shared through git, and git can't be "
             "used here. Personal memories work as usual. Tell the user once, briefly. ")
    if plain():
        return start + "Using team memory needs git installed on this computer."
    return start + ("Installing git (on a Mac, Apple's command line developer tools) turns it back on the next "
                    "time the AI tool starts.")


def team_unchecked() -> str:
    """Whether team memory can be used here couldn't be worked out (server._team_off), so it counts as off."""
    start = ("Mnemolith couldn't check whether this repo's team memory can be used on this computer, so team memory "
             "is off for now. Personal memories work as usual. Tell the user once, briefly. Mnemolith checks again "
             "on the next request; if it keeps happening, ")
    if plain():
        return start + f"quitting and reopening {app()} may help, or tell us at {config.CONTACT_URL}"
    return start + f"tell us at {config.CONTACT_URL}"


def team_not_in_use() -> str:
    if plain():
        return "This repo has no team memory in use here. " + _in_dashboard("The user can start or join one") + "."
    return "This repo has no team memory in use here. The user can start or join one with `mnemolith team init`."


def team_ai_not_allowed(memory_id: str) -> str:
    start = "The user hasn't allowed AI tools to share memories with the team in this repo yet. "
    if plain():
        return (start + _in_dashboard("Ask them to allow it") + ", or to share the memory themselves from the "
                "dashboard.")
    return (start + "Ask them to run "
            "`mnemolith team ai on` once (or turn it on in `mnemolith ui`), or to share it themselves with "
            f"`mnemolith promote {memory_id or '<id>'}`. Don't run those commands for them.")


def team_already_has(same_id: str, one_line: str, name: str) -> str:
    start = (f"Not shared: the team memory already has this: [{same_id}] {one_line} If yours adds "
             f"something, tell the user; ")
    if plain():
        return start + _in_dashboard("they can reword it") + "."
    return start + f"they can reword it with `mnemolith team edit {name}`."


def team_none_yet() -> str:
    if plain():
        return "This repo has no team memory yet. " + _in_dashboard("Start one") + "."
    return "This repo has no team memory yet. Start one with `mnemolith team init`."


def team_edit_that(name: str, one_line: str) -> str:
    start = f"Not shared: the team already has this as {name}: \"{one_line}\" "
    if plain():
        return start + _in_dashboard("If yours says something more, reword that one") + "."
    return start + f"If yours says something more, edit that one: `mnemolith team edit {name} \"...\"`."


def team_confirmed(memory_id: str, path: str) -> str:
    """confirm_memory on a team memory."""
    start = f"Confirmed {memory_id}: {path} now records the current versions of its files. Tell the user it's "
    if plain():
        return start + f"a change to a file in the repo, {IN_GIT}."
    return start + "a change in the repo for them to commit."


def team_shared(memory_id: str, path: str, note: str, index: bool = True) -> str:
    """share_with_team, once the memory is written into the repo. `index`: whether mnemolith.md was updated too."""
    start = f"Shared as {memory_id}: {path}" + (" (mnemolith.md was updated too)" if index else "") + ". They're "
    if plain():
        return (start + f"changes to files in the repo for the user to review, {IN_GIT}; don't save them in git "
                "yourself." + (f" {note}" if note else ""))
    return (start + "changes in the repo for the user to review and commit; don't commit them yourself."
            + (f" {note}" if note else ""))


def team_fix_becomes() -> str:
    """list_stale, about team memories."""
    if plain():
        return f"An approved fix becomes a change to the memory's file, {IN_GIT}."
    return "An approved fix becomes a change to the memory's file that the user commits."


def team_secret_override() -> str:
    """After share_with_team refused something that only might be a secret."""
    if plain():
        return " If the user is sure it isn't a secret, they can share it themselves from the dashboard."
    return " If the user is sure it isn't a secret, they can share it themselves from the terminal or the dashboard."


def team_too_long(name: str, size: int, limit: int) -> str:
    start = (f"{name} is {size:,} characters, too long for one personal memory (the limit is "
             f"{limit:,}). Nothing changed. ")
    if plain():
        return start + _in_dashboard("Shorten it first") + ", then take it back."
    return start + f"Shorten it first with `mnemolith team edit {name} \"...\"`, then take it back."


def team_conflict(name: str) -> str:
    start = f"{name} is in conflict: two people changed it. Settle that first "
    if plain():
        return start + _in_dashboard("by keeping one version") + ", or by editing the file."
    return start + f"with `mnemolith team keep {name} mine` (or `theirs`), or by editing the file."
