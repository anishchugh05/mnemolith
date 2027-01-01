[![Mnemolith: memory that stays true to your code](https://mnemolith.dev/assets/og-image.png)](https://mnemolith.dev/)

# Mnemolith

**Shared memory for AI coding tools that stays true to your code.**

![Mnemolith demo: a memory goes stale when docker-compose.yml changes, and the user records what is true now](docs/assets/mnemolith-demo.gif)

*Mnemolith (NEE-mo-lith): "memory stone." What your AI learns, carved where every tool can read it. ([Why the name](https://mnemolith.dev/about.html#name))*

> **Formerly Aether Cache.** If you installed `aether-cache`, see [Moving from Aether Cache](#moving-from-aether-cache): your memories come with you.

<!-- mcp-name: io.github.anishchugh05/mnemolith -->

**[Website](https://mnemolith.dev/)** · **[PyPI](https://pypi.org/project/mnemolith/)**

Claude Code, Cursor, and other AI tools each forget your project between sessions, and when they do remember things,
nothing checks whether those memories are still correct. Mnemolith gives every tool one shared, local memory, and keeps
it honest:

- **Memories go stale when the code changes.** Each memory is linked to the files it's about, with a snapshot of their
  git content hash. When `docker-compose.yml` changes, the memory about it is set aside automatically and flagged for
  you to confirm or fix, instead of being fed to your AI forever.
- **Contradictions get replaced, not hoarded.** "We migrated to MySQL" retires "we use Postgres" instead of sitting
  next to it and confusing the model. Near-identical repeats are merged.
- **Every memory can explain itself.** Which tool and session saved it, which file versions it was based on, and every
  change since: created, seen again, went stale, confirmed, replaced.
- **Your team can share it.** Share a memory and it becomes a small file in the repo, reviewed in a pull request
  like code. From the next pull, every teammate's AI knows it, and when the code it depends on changes, it's flagged
  for everyone. See [Team memory](#team-memory).
- **It works with the files you already use.** Current memories sync into a managed section of `AGENTS.md` and
  `CLAUDE.md`, and team memories are listed in `mnemolith.md`, so teammates who don't run Mnemolith see them too.

It runs entirely on your machine, on top of a database engine I wrote from scratch.

## Not a Redis clone

Mnemolith started as a from-scratch rebuild of Redis in Java, then kept going. Every layer here is written from
scratch, and each one does something the layer beneath it can't:

| Layer | What it adds |
|---|---|
| **MCP server** | Claude Code, Cursor, and any MCP tool share one memory |
| **Git awareness** | Memories retire themselves when the code they describe changes |
| **Memory layer** | Status, provenance, full history, duplicate merging, and review of possible duplicates and contradictions, inside the engine |
| **HNSW vector index** | Semantic search: 99.4% recall at 0.84 ms on 100K vectors, 22× faster than exact search |
| **Redis-compatible engine** | RESP protocol, 50+ commands, replication, transactions, and crash-safe persistence (0 acknowledged writes lost across 1,039,890 writes and 8 `kill -9` crashes), at 88–93% of real Redis's throughput |

The bottom layer alone is a working Redis: `redis-cli`, `redis-benchmark`, and `redis-py` talk to it unchanged. The
memory layer, git awareness, and MCP server are things Redis doesn't do at all.

```
Claude Code ─┐                       ┌─────────────────────────────────────────────┐
Cursor ──────┼─ MCP ─► mnemolith ─┼─ RESP ─► Java engine (Main.java)            │
other tools ─┘   (Python: embeddings,│          memories, HNSW vector index,       │
                  git hashing, sync) │          history, append-only file on disk  │
                                     └─────────────────────────────────────────────┘
```

## Does it help?

We tested it. Claude Code did 7 tasks in a sample codebase, 3 times each, in three setups. Every task needs
something only a teammate would know: a past decision, who owns which code, a promise to a partner, a business
rule. Two need a fact mentioned in an earlier session. An automatic check grades every run.

| Setup | Tasks done right | Across sessions | Avg cost per task |
| --- | --- | --- | --- |
| No memory | 43% (9 of 21) | 3 of 6 | $0.125 |
| CLAUDE.md notes, same facts | 86% (18 of 21) | 3 of 6 | $0.121 |
| Mnemolith, same facts | **100% (21 of 21)** | **6 of 6** | $0.125 |

Without memory, Claude edited another team's code, changed a frozen partner API and skipped refund approval, every
time. A CLAUDE.md file held the same facts but missed a database address mentioned in an earlier session every time;
Mnemolith saved it on its own and used it next session. It costs about the same per task as a notes file, and the
same as no memory at all (API prices). 63 runs of Mnemolith 0.3.5 on Claude Opus 5.5, November 2026.
In an earlier round where every fact could also be found in the code, all three setups tied.

Run it yourself (uses your own Claude Code plan; see [eval/](eval) for what each task checks):

```sh
cd eval && python3 run.py --repeat 3 && python3 report.py
```

**With teammates.** In a third round, teammate A told their AI something and asked for the team to know it; teammate
B, in their own clone and a fresh session, got a task that needed it. Team memory got 4 of 4 tasks right, a shared
CLAUDE.md 3, and personal memory or no memory 2. One run per task, so it's a direction, not a final score. In three
more tasks the code changed after sharing, and every setup coped: in a small repo, Claude reads the code and notices.
A team memory session cost about $0.15 per task, a little more than a notes file. The
[full write-up](eval/results/2026-11-10-round3-team.md) includes what we changed in the evaluation along the way.

## What it looks like

The dashboard (`mnemolith ui`): memories whose files changed wait for a decision, with each linked file and whether it
changed.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://mnemolith.dev/assets/dashboard-dark.png">
  <img alt="The Mnemolith dashboard for the checkout-service project, listing two stale memories and one pair of memories that may be duplicates or contradict each other" src="https://mnemolith.dev/assets/dashboard-light.png">
</picture>

And from your AI tool's side, a memory linked to a file, the file changes, and the next lookup catches it:

```
> remember("The database runs Postgres via docker compose", files=["docker-compose.yml"])
Saved as m1.

        ... someone edits docker-compose.yml ...

> recall("database setup")
Project demo (folder ~/demo)
        ... the current memories that match ...

These memories were just marked outdated because files they depend on changed. If one is still true,
call confirm_memory; if it's wrong, save the corrected fact with remember (explain_memory <id> shows
one whole):
[m1] "The database runs Postgres via docker compose" is now marked outdated: docker-compose.yml changed.

> confirm_memory("m1")        # still true, so re-link it to the new version of the file
Confirmed m1; it's active again and linked to the current file versions.

> explain_memory("m1")
m1: "The database runs Postgres via docker compose"
status: active, project: demo
saved by: claude-code (session eea54b5c)
linked files: docker-compose.yml@02ea346...
history:
  19:16  created: by claude-code (session eea54b5c), linked to docker-compose.yml@87da641...
  19:16  active -> stale: docker-compose.yml changed since this was saved
  19:16  re-linked: to docker-compose.yml@02ea346... (confirmed still true)
  19:16  stale -> active: confirmed still true
```

A newer fact replacing an older one:

```
> remember("The API timeout was raised to 60 seconds")
Saved as m3.
Related existing memories:
[m1] (similarity 0.58) The API timeout is 30 seconds
If m3 makes any of these no longer true, call replace_memory(old_id, "m3"). Otherwise do nothing.

> replace_memory("m1", "m3")
m1 retired; m3 replaces it.
```

## Quick start

One line installs everything and runs setup. On macOS or Linux:

```sh
curl -fsSL https://mnemolith.dev/install.sh | sh
```

On Windows (PowerShell):

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://mnemolith.dev/install.ps1 | iex"
```

The installer ([install.sh](install.sh), [install.ps1](install.ps1)) gets [uv](https://docs.astral.sh/uv/) if you
don't have it (uv brings Python), installs Mnemolith, and runs `mnemolith setup`. Prefer your own tools? Any of
these works, followed by `mnemolith setup`:

```sh
uv tool install mnemolith
pipx install mnemolith
pip install mnemolith        # Python 3.11+
```

Those, and the installer, give you the latest stable release. To try the 0.5.0rc2 release candidate (a
pre-release) instead, ask for that exact version, then run `mnemolith setup`:

```sh
pip install mnemolith==0.5.0rc2
uv tool install mnemolith==0.5.0rc2
pipx install mnemolith==0.5.0rc2
```

Plain `pip install mnemolith` and `uv tool install mnemolith` don't pick a pre-release, and neither does the installer.
The exact version is better than `pip install --pre`, which also lets in pre-releases of the libraries Mnemolith uses.
Your memories stay in `~/.mnemolith` either way. When 0.5.0 is out, `uv tool install mnemolith@latest` moves a
uv install off the pre-release pin.

`setup` starts the engine in the background, downloads the embedding model once (about 90 MB), and connects every
supported AI tool it finds on your machine: **Claude Code, Claude Desktop, Cursor, and Codex**. That's it. Open your
AI tool in any project folder, a git repo or not, and try:

> Remember that our tests need DOCKER_HOST set. It depends on docker-compose.yml.

Then start a new session and ask how to run the tests.

Only use Claude Code? You can install Mnemolith as a plugin instead, with no setup step (needs
[uv](https://docs.astral.sh/uv/)):

```
/plugin marketplace add anishchugh05/mnemolith
/plugin install mnemolith@mnemolith
```

The plugin ([plugin/](plugin)) runs the same server and adds a `/mnemolith:dashboard` command. The plugin follows stable releases, so during the 0.5 beta it runs 0.4.5. Use the plugin or
`setup`, not both, or Claude sees the tools twice.

The engine runs on Java 11+. If you have it, it's used. If you don't, Mnemolith downloads a private copy (about
50 MB) into `~/.mnemolith/java`, checks it against its published checksum, and uses it only for Mnemolith;
nothing is installed system-wide, and `mnemolith uninstall` removes it.

Already keep notes for your AI in `CLAUDE.md`, `AGENTS.md`, or Cursor rules? Run `mnemolith import` in the repo
(or use **Import notes** in the dashboard) to turn them into memories, linked to the files they mention.

You don't need an AI tool to manage memories. In the dashboard you can:
- add a project folder with **Add project**: choose it, or paste its location;
- write a memory yourself with **Add a note**. Link it to files in the project's folder, or to one part of a file: a
  Markdown section, a function, class or setting in code, a section of a Word (`.docx`) file, a sheet of an Excel
  (`.xlsx`) file, or a page of a PDF that has text. Other files that aren't text are linked as a whole file.
- reword one of your own memories with **Edit…** in its details. The new wording is saved as a new memory that
  replaces the old one, linked to the same file versions, so a memory waiting for a decision still waits.

In the memory lists and a memory's details, each link is shown by file name, type, part and folder.

Memories are kept per project, named after the project's folder, so different projects don't mix. In a git repo
that's the repo's top folder. Any other folder works too: there it's the nearest folder you added to Mnemolith
(`mnemolith add`, the dashboard, or Claude Desktop's `--folder`), else the folder your AI tool was opened in. The
dashboard also learns where a plain folder is once a memory with linked files is saved there, but a folder recorded
that way doesn't take in the folders below it until you add it. For now, two projects with the same folder name
(say, two called `backend`) share one memory. Everything stays on your machine: the engine only accepts
connections from it, and your memories live in `~/.mnemolith`.

Claude Desktop isn't opened in a folder, so `setup` and `mnemolith connect claude-desktop`, run in a terminal, ask
which folder its memories belong to (or take `--folder <path>`). That folder is added like `mnemolith add`, and links
are relative to it. Press Enter instead and its memories share one project, `claude-desktop`, linked to files in your
home folder. `mnemolith doctor` shows the folder it uses.

The engine has no password, so any program running on your computer can read or change memories. Your AI tools treat
memories as project instructions, so review new ones in `mnemolith ui` the way you'd review a change to `CLAUDE.md`.

| Command | What it does |
|---|---|
| `mnemolith setup` | One-time setup: engine, model, and AI tools |
| `mnemolith add` | Adds the project folder you're in (or a path: a git repo or any folder) so the dashboard can check its files; the dashboard can also find git repos and add them for you |
| `mnemolith ui` | Opens the dashboard: see what your AI remembers, add notes, reword your own memories, and confirm, fix or retire memories whose files changed |
| `mnemolith import` | Turns the notes in `CLAUDE.md`, `AGENTS.md`, and Cursor rules into memories; shows them first and asks |
| `mnemolith remove` | Removes a project (default: the one you're in), like **Remove project** in the dashboard: its memories are retired, not deleted |
| `mnemolith export` | Saves memories, with their linked files and history, to a JSON file (`-p` for one project) |
| `mnemolith status` | Is it running, and what's in this project's memory |
| `mnemolith doctor` | Checks everything and tells you how to fix what's wrong |
| `mnemolith list` / `recall "query"` / `explain m1` | Look at memories from the terminal |
| `mnemolith sync` | Writes current memories into `AGENTS.md` / `CLAUDE.md` |
| `mnemolith check` | Retires memories whose linked files changed (the same check as the `check_stale` tool) |
| `mnemolith promote m42` | Shares one of your memories with your team: it moves to the repo's [team memory](#team-memory) |
| `mnemolith mender on` / `off` | Turns [Mender](#mender-drafted-fixes-for-stale-memories) on or off; `mnemolith mend` drafts fixes for this project now |
| `mnemolith connect cursor` | Connects one tool: `claude-code`, `claude-desktop`, `cursor` or `codex` (`--print` shows config for any other MCP tool; `--folder <path>` picks Claude Desktop's project folder) |
| `mnemolith start` / `stop` | Runs or stops the engine (it also starts on its own when a tool needs it) |
| `mnemolith uninstall` | Disconnects your AI tools, stops the engine, and asks before deleting memories |

If `mnemolith` isn't found after installing, run `uv tool update-shell` and open a new terminal. Port 7380 taken?
Set `MNEMOLITH_PORT` and run `setup` again. To uninstall: `mnemolith uninstall`, then `uv tool uninstall mnemolith`.

### Claude Desktop extension, release candidate (beta)

If you only use Claude Desktop, you can install Mnemolith as a Claude Desktop extension instead, without a terminal.
Download `mnemolith-0.5.0rc1.mcpb` from the [GitHub release](https://github.com/anishchugh05/mnemolith/releases)
and install it in Claude Desktop. You need to be signed in to Claude.

- **On a Mac:** double-click the downloaded file, or in Claude Desktop go to Settings › Extensions › Advanced
  settings › Install Extension….
- **On Windows:** double-clicking a `.mcpb` file doesn't open Claude, so in Claude Desktop go to Settings › Desktop
  app › Extensions › Advanced settings › Install Extension… and pick the downloaded file.

The menu may be named differently in newer versions. Claude Desktop asks which folder Mnemolith should remember
things for. Pick the one you usually work in.

The first run needs an internet connection: on a Mac we measured about 250 MB of downloads and about 700 MB of disk
space (Windows hasn't been measured yet). The extension is for Apple Silicon Macs (macOS 14 or newer) and 64-bit Windows.

If you use Claude's own memory, add this to your Claude preferences so it checks Mnemolith first: "When I ask what you remember about my files, folder or project, check Mnemolith first."

## Mender: drafted fixes for stale memories

Flagging a stale memory is half the job: someone still has to work out what's true now and type it in. Mender, an
optional part of Mnemolith, drafts that for you. `mnemolith setup` asks whether to turn it on; `mnemolith mender on`
(or **Settings** in the dashboard) changes it later. It needs no API key and installs nothing extra.

- **Simple changes are drafted by plain rules, on your machine.** Mender compares the version of each file the memory
  was saved against (from git) with the file now. `image: postgres:16` became `image: mysql:8`, so "The database is
  Postgres (postgres:16 image)" becomes "The database is MySQL (mysql:8 image)". It handles version bumps, moved files
  (the path is updated, not treated as a deletion), and changes that don't touch the memory at all (only a comment, or
  lines it doesn't mention), which it suggests confirming as still true.
- **Everything else is drafted by the AI tool you already use.** With Mender on, Claude Code, Cursor, and Codex get two
  more tools: `list_stale` shows each stale memory with what changed in its files, and `propose_fix` submits a
  draft. Drafts are checked against the code: quotes in the reason and new numbers or versions must actually be in
  the files, or the draft is marked **Unverified**.
- **You approve every change** in the dashboard, where each draft sits under the diff it came from, with what it's
  based on. Approve it, edit it, or dismiss it. Approving is refused if the files changed again after the draft was
  made (it would be based on old code), and if the memory was already settled some other way.

The rules need git history, because they compare the saved version of each file with now. In a folder that isn't a
git repo they draft nothing, and `mnemolith mend` says so; your AI tool still drafts fixes there with `propose_fix`.
The rules also never compare files that aren't text (PDFs, Office files, images, anything with a NUL byte in its
first 8 KB): such a memory waits for you or your AI tool, and the evidence says "report.pdf changed (binary file, not
compared)".

Changed your mind? Approving shows an Undo, and any fix can be reverted later from the memory's details in the
dashboard (**Revert this fix**) or with `mnemolith mender revert m7`: the old memory comes back for you to decide,
and Mender won't suggest the same fix again unless the files change. `mnemolith status` and your AI tool tell you
when fixes are waiting.

**Team memories too.** When a [team memory](#team-memory) is flagged, Mender drafts its fix the same way: the rules
find the version of each linked file the memory was confirmed against in git history and compare it with now, and
your AI tool sees flagged team memories in `list_stale` and drafts with `propose_fix("team:<name>", ...)`. Drafts stay
on your computer. Approving one in the dashboard's Team memory section rewords or confirms the memory's file, which you
review and commit like any change; the file records that Mender suggested it.

`mnemolith mend` drafts fixes for the project you're in and lists them (rule drafts only in a git repo).

## Team memory

What one person teaches their AI, every teammate's AI knows. [Watch the 70-second video](https://mnemolith.dev/team.html#video)
(with sound).

Each person keeps their own memories, and each repo can have one shared team memory, kept as plain files in the repo.
Team memory needs a git repo, because your team gets it with the code; your own memories work in any folder.

```
.mnemolith/team/README.md               what this folder is, for reviewers
.mnemolith/team/memories/<name>.md      one memory per file
mnemolith.md                            one line per memory, for teammates without Mnemolith
.gitattributes                          one line, so mnemolith.md never causes a merge conflict
```

A memory file is a short header, then the fact:

```
---
mnemolith: 1
status: active
author: Priya Shah
created: 2026-11-10
files:
  - shop/catalog.py@3f2a9c1b04de
---
Never cache prices: they change during sales, and a cache served stale prices in March. Batch with get_prices.
```

**Setting it up**

```sh
mnemolith team init          # in the repo: starts one, or joins the one that's there
mnemolith promote m42        # share one of your memories (ids are in `mnemolith list`)
mnemolith team               # what the team knows, what's new, and what needs a look
mnemolith team edit <name> "new wording"
mnemolith team confirm <name>     # still true         mnemolith team retire <name>    # no longer true
```

So a new team memory doesn't start empty, `team init` offers three things, each only if you say yes:

- turn the notes your repo already has in `CLAUDE.md`, `AGENTS.md` and Cursor rules into team memories (at most 30
  at a time);
- have your AI tool (Claude Code or Cursor, whichever you have) read the repo and draft up to 30 starter
  memories: how to build and test it, its conventions, what not to change. Mnemolith has no AI of its own, so this
  runs that tool once, under your own plan, kept to reading files and adding team memories: Claude Code by a list of
  allowed tools, Codex by its read-only sandbox, Cursor by its sandbox. If a tool changes any other file
  anyway, Mnemolith tells you which. Claude Code and Cursor are tested; Codex is experimental and only used when
  asked for. `mnemolith team draft --with cursor` (or `claude`, `codex`) does it later. With
  any other AI tool, run `mnemolith team ai on` and ask it to "draft starter team memories for this repo";
- add one line to `CLAUDE.md` / `AGENTS.md` pointing at `mnemolith.md`, since AI tools don't read that file on
  their own.

Review what was written, then commit `.mnemolith/team/`, `mnemolith.md` and `.gitattributes` like any other change;
each teammate runs `mnemolith team init` in their copy to use it (joining never touches the repo).
`mnemolith team pr` prints a description for that pull request: what the files are, what to review, and how teammates
start using it. The dashboard (`mnemolith ui`) has a Team memory section and a
**Share with team** button on each of your memories.

**How it behaves**

- **Reviewed like code.** Mnemolith writes and edits the files but never commits. Every new memory, edit and
  retirement goes through your normal review, and git keeps the history.
- **Recall reads both.** Your AI gets the team's memories first, labelled `team:<name>`, then your own. A personal
  memory that says nearly the same as a team one is pointed out, so it can be retired or the disagreement raised.
- **Flagged for everyone.** Each team memory stores fingerprints of what it depends on: a file, a folder (up to 500
  files), or one part of a file. `shop/api/v1.py#product` follows the function `product`, `README.md#Releasing` a
  section (in a Markdown file, a `#` line inside a fenced code block doesn't end it), `config.yml#timeout` a
  setting, so the memory is flagged when that part changes and not on every edit to a big file. Line endings don't
  matter, so Windows and Mac agree. A file that was renamed or moved is followed: `confirm` relinks it. When one
  changes, every teammate's AI sees the memory as possibly outdated until someone runs `mnemolith team confirm
  <name>` (still true) or `mnemolith team retire <name>`, and commits it.
  Undo the change exactly and the flag goes away on its own, since a team memory is checked against its fingerprints
  each time. Your own memories are different: once one is flagged, it stays flagged until you confirm it. They can
  link a part of a file too (`a.py#product`), and `confirm` follows a file that moved. A part link follows its file
  when it's renamed or moved, as long as the part itself didn't change in the same edit. `confirm` is refused, and
  nothing changes, when a linked file or part is gone. For one of your own memories, retire it or save it again with
  the right files; for a team memory, fix the `files:` line in its file and confirm again, or retire it. Mender won't
  approve a fix that keeps a gone part either.
- **Sharing moves, it doesn't copy.** A shared memory leaves your own memories, so nobody sees the same fact twice.
  Sharing something the team already has is refused, and `mnemolith team` points out two team memories that say
  nearly the same thing. `mnemolith team unshare <name>` takes one back.
- **One fact per memory.** A team memory holds at most 2,000 characters, the same as a personal one; longer ones
  are refused with a hint to split them.
- **A record of who and when.** Each file carries who wrote it, and who last confirmed or reworded it and when.
  `mnemolith team` marks what arrived since you last looked.
- **Caught in review.** `mnemolith team action` adds a GitHub workflow that comments on a pull request when it
  changes something a team memory depends on, unless the memory was updated in the same pull request. It keeps one
  comment per pull request up to date as you push. `mnemolith team check --base origin/main` runs the same check locally. New in 0.4 and lightly tested.
- **No merge conflicts from sharing.** Each memory is its own file, and the `.gitattributes` line tells git to keep
  both sides' lines in `mnemolith.md`, so two people sharing on different branches merge cleanly.
- **Conflicts are held back.** If two people change the same memory and git can't merge them, `mnemolith team` and
  the dashboard show both versions, and recall leaves that memory out until it's settled:
  `mnemolith team keep <name> mine` (or `theirs`), then commit. A file that a hand edit broke is held back the same
  way, with what's wrong.
- **Follows branches.** A memory added on a branch exists only there until it merges.

**Safety**

- **Secrets are refused.** Every memory is scanned before it reaches the repo. Anything that looks like a key, token,
  password (`DB_PASSWORD=...`, or "the admin password is ..."), card number or an address with a password in it is
  refused; something that only might be one (a long commit id, a
  path with your user name in it) is left for you to decide in the terminal or dashboard, and refused for AI tools.
- **A heads-up before every share**: "This memory will be visible to everyone with access to this repo." Answer `a`
  to stop asking; turn it back on in the dashboard's Settings.
- **Each person opts in.** Cloning a repo doesn't feed its team memory to your AI until you run `mnemolith team init`.
  `mnemolith team remove` stops it for you alone; the repo's files aren't touched.
- **AI tools share only with permission.** After `mnemolith team ai on`, you can ask your AI to share something (or
  to draft starter memories for the repo) and it calls `share_with_team`. Your AI tool may also ask you to approve
  that first call itself.

The secret check is a set of patterns, not a guarantee: it catches the common shapes, and review in the pull request
is the second line of defence. [Team memory security](https://mnemolith.dev/team-security.html) explains what is and
isn't shared; report a way past the check privately (see [SECURITY.md](SECURITY.md)).

Other commands: `mnemolith team sync` rebuilds `mnemolith.md` after hand edits, `mnemolith team import` brings in
notes later, and `mnemolith team ai off` takes the AI permission back.

## Moving from Aether Cache

Mnemolith used to be called Aether Cache. If you installed `aether-cache`, run the installer above. It installs
Mnemolith, removes `aether-cache`, moves your memories from `~/.aether-cache` to `~/.mnemolith`, and reconnects your AI
tools. Nothing is lost, and memories synced into `CLAUDE.md` / `AGENTS.md` are picked up where they are.

Installed some other way? Install `mnemolith` the same way, run `mnemolith setup`, then remove `aether-cache`
(`uv tool uninstall aether-cache`, `pipx uninstall aether-cache`, or `pip uninstall aether-cache`).

## Tools the AI can call

| Tool | What it does |
|---|---|
| `remember(fact, files?, replaces?, new?)` | Saves a durable fact, optionally linked to files. Never refuses a fact for being similar to another: if an existing memory (yours or the team's) is close, the reply names it as a possible duplicate, with the call that keeps one copy if it says the same thing (`mark_outdated` on the new copy, or `resolve_conflict` for a very close match the engine flagged). Near-identical text is merged instead of stored twice. `replaces="m42"` saves it and retires m42 in one call. `new` is accepted for older callers and changes nothing. |
| `recall(query, limit?)` | Searches the project's memories by meaning. Checks linked files first, so it never returns a memory whose code changed underneath it. |
| `explain_memory(id)` | Where a memory came from and its full history. |
| `replace_memory(old, new)` | Retires an older memory that a newer one makes untrue. |
| `mark_outdated(id, reason)` | Retires a memory that turned out to be wrong. |
| `confirm_memory(id)` | Brings back a memory that's still true after its files changed, re-linked to the current versions. |
| `check_stale()` | Runs the file check on demand. |
| `list_conflicts()` / `resolve_conflict(...)` | Reviews pairs of very similar memories, each a possible duplicate or contradiction. `replaces_old=True` for a duplicate or an outdated fact (the old one is retired), `False` if both are true. |
| `sync_to_files()` | Writes current memories into `AGENTS.md` / `CLAUDE.md` (also: `mnemolith sync`). |
| `list_stale()` | With Mender on: the stale memories, what changed in their files, and which already have a draft. |
| `propose_fix(id, new_text?, reason?, still_true?, files?)` | With Mender on: drafts a fix for the user to approve in the dashboard. Checked against the code before it's shown. Works for team memories too (`team:<name>`). |
| `open_dashboard()` | Opens the dashboard in the user's browser, where they can see and fix their memories and approve Mender's drafts. Starts it on the first call and reuses it after; every call opens a new tab. The address it returns only works on this computer, and the dashboard stops when the AI tool closes. |
| `share_with_team(memory_id? \| fact?, files?)` | In a repo whose team memory you use, after `mnemolith team ai on`: shares a memory with the team as a file in the repo, for you to review and commit. Secret-checked. |

## Design decisions, and what the measurements said

### Similarity can't detect contradictions, so the AI judges

The first version flagged a new memory as a possible contradiction when it was similar to an existing one. Calibrating
with real `all-MiniLM-L6-v2` embeddings showed that can't work:

| Pair | Kind | Similarity |
|---|---|---|
| "we use Postgres" / "the database is Postgres" | duplicate | 0.73 |
| "tests need DOCKER_HOST set" / "you have to set DOCKER_HOST before running tests" | duplicate | 0.92 |
| "we use Postgres" / "we migrated to MySQL" | **contradiction** | **0.30** |
| "API timeout is 30 seconds" / "API timeout is 60 seconds" | **contradiction** | **0.94** |
| "tests need DOCKER_HOST set" / "integration tests need a running Redis" | related, both true | 0.34 |

Duplicates scored 0.73 to 0.92 and contradictions 0.30 to 0.94, so no threshold separates them. A threshold low enough
to merge real duplicates would silently merge "timeout is 30s" with "timeout is 60s", the worst bug this product could
have. So the engine only auto-merges near-identical text (similarity ≥ 0.97). For everything else, embeddings *find*
the related memories and the AI, which already understands the sentences, *decides* whether one replaces another.

### Staleness compares file contents, not commits

Each linked file is stored as `path@<git blob hash>`, computed with `git hash-object`. Comparing contents rather than
commit ids catches uncommitted edits, ignores commits that didn't touch the file, and needs no git hooks: `recall`
re-hashes the handful of linked files before every search.

That is for a whole file. Your AI can also link a part of one, as `path#symbol` (a function, say). It is stored as
`path#symbol@<hash of the part>`, a 12-character hash of that part only, so an edit elsewhere in the file doesn't
flag the memory, and one that removes the part says `` `symbol` is no longer in path``. A symbol that contains `#`,
`,` or `@` is refused, for team memories too (`README.md#Using C# today` would be read as part `today` of a file
`README.md#Using C`). Parts work in text files and in three kinds of document (a Word section, an Excel sheet, a PDF
page; see "Parts of Word, Excel and PDF files" below). In any other file that isn't text, such as a `.pptx`, a
`.doc` or an image, a part is refused, with a note to link the whole file.

Any file type can be linked as a whole file (a PDF, a `.docx`, an `.xlsx`, an image), and an edit to it flags the
memory, because the fingerprint is of its bytes.

A `.docx` or `.xlsx` is the exception: Word and Excel rewrite the whole file on every save, so it is hashed by what it
says, and opening and saving it again without changing anything doesn't flag its memories. Its link is stored as
`path@c1-<hash>`, where `c1-` names how the hash was made. What counts:
- **Word:** the text of the body, headers, footers, footnotes, endnotes and comments, tables included, with
  paragraph breaks and line breaks told apart. A field counts by its instruction (`DATE \@ "yyyy-MM-dd"`), not by
  the date it shows, which Word refreshes on save. What someone entered in a legacy form field counts: a text
  field's text, whether a checkbox is ticked, which dropdown entry is chosen. Hyperlink targets and the pictures
  count too.
- **Excel:** each sheet's name, whether it's hidden, and, in order, each cell's value; the workbook's defined
  names (name, scope, value) and its date system (1900 or 1904). A cell with a formula counts by its formula, not
  by its last result, which Excel recalculates on save (`NOW()`).
- **Left out:** document properties, settings, styles, themes and zip details.

So these edits flag nothing:
- **Both:** formatting (bold, colours, number formats, hidden columns).
- **Word:** the text a field shows (a date, a page number, a cross-reference, a custom document property); charts,
  embedded objects and SmartArt; spaces at the start or end of a paragraph; and which picture sits where, as long
  as the same pictures are in the document.
- **Excel:** notes, charts, images, pivot tables and table definitions, and the values cached from a linked
  workbook.

A file that can't be read this way is hashed by its bytes as before, the same way every time, so a re-save of it
does flag:
- an encrypted file, or a damaged one, such as a workbook that names a sheet it doesn't hold;
- one that unzips to over 200 MB or has over 5,000 parts;
- one compressed other than the way Word and Excel do it (deflate), or in the ZIP64 format, which Office uses only
  for files far over these limits;
- one whose parts read for content hold over 20 MB of XML between them, nest it over 200 levels deep, or have a
  DTD, which Word and Excel never write. Those parts are Word's body, headers, footers, footnotes, endnotes,
  comments and relationship lists, and Excel's workbook, its relationship list, shared strings and sheets; other
  parts, such as settings, aren't checked for these.

A linked folder still counts the documents in it by their bytes.

Links saved before this keep their byte hash, and upgrading flags nothing. Two cases flag once:
- **Your own memories:** the first `recall` after the upgrade re-saves an unchanged document's link with its
  content hash, and the memory's history says so ("plan.docx is now hashed by its content; unchanged"). If the
  document is saved again before that first check, its bytes no longer match the old hash, so it's flagged once.
  Confirming it stores the content hash.
- **Team memories:** the memory files aren't rewritten for this. An old fingerprint is compared by bytes until
  someone confirms or edits the memory, which records the content fingerprint. A document saved again before then
  flags the memory once.

Teammates should upgrade together. A Mnemolith from before this reads a `c1-` link as a file it can't find: it
doesn't flag that link even when the document changes, and its `team confirm` of that memory is refused.

#### Parts of Word, Excel and PDF files

A memory can follow one part of a document instead of the whole file. Its link is stored as
`path#part@c1-<12-character hash>`, hashed by what the part says under the same rules as a whole document above, so
saving the file again without edits flags nothing, and an edit flags only the part it's in. In the dashboard's
**Add a note**, **Link only one part…** lists a document's parts.
- **Word section, `report.docx#Pricing`:** from the heading `Pricing` through its subsections, up to the next
  heading of the same or a higher level. A heading is a paragraph with an outline level, set on the paragraph or on
  its style (Word's Heading styles have one); a style's name doesn't count. The name is matched with case ignored
  and runs of spaces read as one, and if two headings have the same name, the first one is linked. The section
  counts its text (tables included, fields by their instruction), and the hyperlink targets and pictures inside it.
  Headers, footers, footnotes, endnotes and comments belong to no section, so editing them flags no section (they
  do flag a link to the whole file).
- **Excel sheet, `budget.xlsx#Q1`:** the sheet named `Q1`, matched with case ignored, as Excel itself does. It
  counts the sheet's name, whether it's hidden, and its cells, plus the workbook's date system and all its defined
  names, since a formula on the sheet can read any of them: changing a defined name flags every sheet. A name that
  belongs to one sheet (an AutoFilter or a print area, say) counts by that sheet's name, not its position, so
  reordering sheets, or adding text on another sheet, flags nothing.
- **PDF page, `paper.pdf#page-3`:** pages count from 1. A page counts by its text as
  [pypdf](https://pypi.org/project/pypdf/) extracts it, with runs of white space read as one space; pictures,
  annotations and form fields don't count. A page with no text (a scanned page) can't be linked: every such page
  would look the same. Page numbers are positions, so a page added or removed before page 3 makes `page-3` another
  page, and the memory is flagged as changed (or, past the last page, as missing).

These are refused, with a note saying why: a heading or sheet the file doesn't have, a page past the last one, with
no text, or whose text pypdf fails to extract, a page named any other way than `page-N`, and a file that can't be read
(damaged, needing a password to open, or past the limits below). A sheet whose name holds `#`, `,` or `@` (Excel
allows them) can't be linked and isn't listed. An empty heading paragraph can't be linked either, but it still ends
the section above it, by its level.
A heading or sheet that was renamed, or a page that's gone, reads as `` `Pricing` is no longer in report.docx``;
the moved-file search finds the same part, unchanged, in a file that was renamed or moved.

Three more things to know:
- **A sheet follows its own cells and formulas.** A formula counts by its text, not its result, so a result that
  changes only because a cell on another sheet changed doesn't flag the sheet.
- **A workbook not made by Excel** (written by another program or a script) may show as changed once, the first time
  Excel saves it, even with no edits: its sheets and its whole-file link. After that, saving it again without edits
  flags nothing.
- **A heading's text is part of its section.** Changing it, even only its capitals, counts as a change to that
  section. The link still finds the section, since names match with case ignored.

A Word or Excel part is read with the same limits as a whole document, but with no byte fallback: a file that can't be
read has no parts, so its part links read as missing. A PDF is read by pypdf in a separate, short-lived Python
process. A check of your personal memories starts one per PDF for all the page links it checks, and a check of team
memories one per page link (either kind of check also starts one per candidate PDF when it looks for a moved one).
Sending it the file and waiting for its answer share one 10-second limit, after which the process is stopped, so a
malformed file can't crash Mnemolith or keep it waiting longer than that. A file over 200 MB or 5,000 pages, one that
needs a password to open, or one that pypdf can't parse can't be read, and that is kept until the file changes. An
encrypted PDF that opens without a password (its owner only limited printing or copying) is read like any other. When
the process doesn't finish in time, can't start or runs out of memory, Mnemolith can't tell: a check keeps the memory
as it was and tries again next time, and a new link is refused with "try again in a moment". pypdf's text can change
between its versions, so Mnemolith pins pypdf to one minor version (7.3) and mixes that version into each page's hash:
a release that moves the pin changes every page hash, so each page link is flagged once.

Mender's rules still don't compare documents: a memory linked to a part of one waits for you or your AI tool, as
for a whole document, and the evidence names the part: "section “Pricing” in plan.docx changed (Word document, not
compared)", "sheet “Q1” in budget.xlsx …", "page 3 in paper.pdf …". Part links to these files saved before they
could be linked (stored as `...@missing`) are read exactly as before, so upgrading flags nothing; confirming such
a memory gives the link a part hash.

The pull-request check (`mnemolith team check`) still lists a memory whose document was saved again in the branch,
because it looks at which files the branch changed, not at their contents.

If a linked file is gone, Mnemolith looks for where it went: a file with the same contents, or the only file with the
same name. A part link is also matched by an identical part. `confirm` then relinks the memory. Files over 512 KB are
compared by contents only if they aren't text. In a git repo the search covers the files git lists; in any other
folder it walks the folder, at most 4,000 files, skipping hidden and build folders such as `node_modules`. However
many linked files are missing, one check spends at most 2 seconds and 200 MB of big files comparing contents, and a
walk of a folder stops after 2 seconds. In a git repo, two steps aren't counted in those 2 seconds: asking git for its
list of files, which can take up to 10 seconds, and checking that each listed file still exists before the first
4,000 are kept.

Mender can draft a fix for a part link only when the version the memory was saved against was committed and is within
the file's last 200 commits, because it finds the old part in git history.

### Memories never mutate silently

Every change is a logged event with a timestamp and a reason. The engine logs each memory *with* the id and timestamp
it assigned, so replaying the log after a restart rebuilds the exact same memories and histories, down to the
millisecond, instead of minting new ones.

## The engine underneath

A Redis-compatible server written from scratch in Java. It speaks RESP, so `redis-cli`, `redis-benchmark`, and
`redis-py` work with it unchanged. The core was built by completing every stage and extension of the
[CodeCrafters "Build Your Own Redis"](https://codecrafters.io/challenges/redis) challenge; the vector index,
persistence hardening, and the memory layer are my own additions.

[![progress-banner](https://backend.codecrafters.io/progress/redis/f43a7cd3-11e6-45dc-a8ba-9d6690c73ac0)](https://app.codecrafters.io/users/anishchugh05?r=2qF)

### Throughput vs. official Redis

`redis-benchmark -t set,get`, 100K requests, 50 parallel clients, 3-byte values, same machine:

| | Mnemolith | Redis 8.10.2 | Mnemolith as % of Redis |
|---|---|---|---|
| SET | 205.8K ops/sec | 233.6K ops/sec | 88% |
| GET | 225.7K ops/sec | 242.7K ops/sec | 93% |
| p50 latency | 0.119 ms | 0.111 ms | |
| p99 latency (SET / GET) | 0.375 / 0.231 ms | 0.359 / 0.159 ms | |
| max latency (SET) | 19.7 ms | 1.3 ms | JVM GC / JIT pauses |

Typical latency is on par with Redis. The gap is in worst-case latency, from JVM garbage collection and JIT warm-up,
which Redis (written in C) doesn't have.

### HNSW vector search vs. exact search

100,000 AG News headlines embedded with `all-MiniLM-L6-v2` (384 dimensions, cosine similarity), 500 held-out queries,
k = 10. Recall is measured against exact brute-force search on the same data.

| Mode | Recall@10 | p50 latency | p99 latency |
|---|---|---|---|
| Exact (brute force) | 1.000 | 18.58 ms | 20.52 ms |
| HNSW, ef=10 | 0.905 | 0.49 ms | 1.38 ms |
| HNSW, ef=20 | 0.951 | 0.52 ms | 0.73 ms |
| HNSW, ef=50 | 0.985 | 0.66 ms | 0.89 ms |
| **HNSW, ef=100** | **0.994** | **0.84 ms** | **1.41 ms** |
| HNSW, ef=200 | 0.998 | 1.24 ms | 2.19 ms |

At ef=100, HNSW returns 99.4% of the true top-10 about **22× faster** than exact search. Building the index for 100K
vectors took 136 seconds (M=16, M0=32, efConstruction=200). Latencies are measured from the Python client, so they
include network and client overhead. Full setup and raw numbers: `results.json`.

**How it works:** each vector links to its nearest neighbors in a layered graph. A search starts on a sparse top layer
of long-range links, hops greedily toward the query, drops down a layer at a time, and finishes with a best-first search
on the bottom layer that keeps the `ef` best candidates. Neighbor selection uses the diversity heuristic from the HNSW
paper (prefer neighbors in different directions over near-duplicates), which is what keeps recall high.

**Filtered search:** HNSW doesn't know about memory status, so searches over-fetch candidates, drop the ones that don't
match (stale or superseded), widen the search if too few survive, and fall back to an exact scan if needed. In a test
with 2,000 memories where only 2% were active, filtered searches returned exactly the correct top 10 on 30/30 queries.
The catch: at that selectivity, the exact fallback runs most of the time, which is the known weak spot of
post-filtering on graph indexes.

### Crash safety

Every write goes to an append-only file (AOF) that is replayed on startup.

**`kill -9` crash test** (`crash_test.py`): a client writes as fast as it can, the server is killed at a random moment,
restarted, and every write the server acknowledged is checked.

| fsync policy | Crashes | Acknowledged writes | Lost |
|---|---|---|---|
| `everysec` | 5 | 757,295 | **0** |
| `always` | 3 | 282,595 | **0** |

Recovery took 0.6 seconds per restart, replaying up to ~185K writes.

**Torn writes:** a machine crash can cut the last write off halfway. The first version refused to start on such a file;
now replay stops at the last complete command, trims the partial one, and starts normally with all earlier data intact.

**Cost of each fsync policy** (SET throughput, 50 clients):

| Policy | Throughput | p50 latency |
|---|---|---|
| `always` (sync every write) | 42.9K/sec | 1.159 ms |
| `everysec` (sync once a second) | 113.9K/sec | 0.103 ms |
| `no` (let the OS decide) | 118.8K/sec | 0.103 ms |

`everysec` is 2.7× faster than `always` and within 4% of `no`, which is why it's the sensible default. On macOS, `fsync`
doesn't force the SSD's own cache to flush, so `always` looks cheaper here than it would on a Linux server.

### Full command list

- **Memory:**
  - `MEM.ADD`, `MEM.GET`, `MEM.SEARCH` (with `STATUS` filter), `MEM.STATUS`, `MEM.WHY`, `MEM.LIST`
  - `MEM.FILES`, `MEM.SEEN`, `MEM.CONFLICTS`, `MEM.RESOLVE`
- **Vectors:** `VADD`, `VSEARCH` (HNSW, tunable `EF`, `EXACT` mode)
- **Strings:** `GET`, `SET` (`EX` / `PX`), `INCR`, `STRLEN`, `TYPE`, `KEYS *`
- **Lists:** `RPUSH`, `LPUSH`, `LRANGE`, `LLEN`, `LPOP`, blocking `BLPOP`
- **Streams:** `XADD` (explicit, partial, and auto IDs), `XRANGE`, `XREAD` (with `BLOCK` and `$`)
- **Sorted sets:** `ZADD`, `ZRANK`, `ZRANGE`, `ZCARD`, `ZSCORE`, `ZREM`
- **Bitmaps:** `SETBIT`, `GETBIT`, `BITCOUNT`, `BITOP AND` / `OR` (binary-safe strings)
- **Geospatial:** `GEOADD`, `GEOPOS`, `GEODIST`, `GEOSEARCH ... FROMLONLAT ... BYRADIUS`
- **Transactions:** `MULTI`, `EXEC`, `DISCARD`, `WATCH`, `UNWATCH` (optimistic locking via per-key write versions)
- **Pub/Sub:** `SUBSCRIBE`, `UNSUBSCRIBE`, `PUBLISH`
- **Replication:**
  - Master–replica handshake (`PING`, `REPLCONF`, `PSYNC`) and command propagation
  - `REPLCONF GETACK` offset tracking and `WAIT`
- **Persistence:** RDB loading; AOF with a manifest, `appendfsync always` / `everysec` / `no`, and torn-write recovery
- **Auth:** `AUTH`, `ACL WHOAMI` / `GETUSER` / `SETUSER` (SHA-256 password hashes)

### Running the engine on its own

```sh
java src/main/java/Main.java                                   # port 6379
java src/main/java/Main.java --bind 127.0.0.1                  # accept connections from this machine only
java src/main/java/Main.java --port 6380 --replicaof "localhost 6379"
java src/main/java/Main.java --dir /tmp/data --appendonly yes --appendfsync everysec
```

### Reproducing the benchmarks

Each benchmark runs against the engine you've started:

```sh
redis-benchmark -p 6379 -t set,get                 # throughput; also run against redis-server to compare
python vector_bench.py                             # HNSW recall and latency (start the engine with -Xmx4g)
python crash_test.py everysec 5                    # kill -9 crash test
python memory_mcp/calibrate.py                     # embedding similarity calibration
```

## Related work

Mnemolith is an early, open-source project. These are the production systems in the same space:

- **Vector search in Redis-style stores:**
  - [Redis 8 vector sets](https://redis.io/docs/latest/develop/data-types/vector-sets/) and
    [valkey-search](https://github.com/valkey-io/valkey-search) add HNSW vector search to Redis and Valkey.
  - [hnswlib](https://github.com/nmslib/hnswlib) is the reference HNSW implementation.
  - [Malkov & Yashunin (2016)](https://arxiv.org/abs/1603.09320) is the paper this index follows.
- **Memory for AI agents:** [Mem0](https://github.com/mem0ai/mem0), [Zep](https://www.getzep.com/),
  [Letta](https://github.com/letta-ai/letta), and the
  [MCP reference memory server](https://github.com/modelcontextprotocol/servers).
- **Instruction files:** [AGENTS.md](https://agents.md/) and `CLAUDE.md`. Mnemolith syncs into these rather than
  replacing them.

## Roadmap

What's coming next, roughly in order. Ideas and pushback are welcome in
[GitHub issues](https://github.com/anishchugh05/mnemolith/issues).

**Now: memory for any folder (0.5, in beta).** Your own memories work in folders that aren't git repos, tied to PDFs,
Word files and spreadsheets and flagged when those change, so people who aren't developers can use it too. See
[Parts of Word, Excel and PDF files](#parts-of-word-excel-and-pdf-files). Team memory (0.4), one shared memory per repo
kept as plain files and reviewed like code, is out: see [Team memory](#team-memory).

**Next: more help in review (December)**
- **The pull request check, hardened.** A first version is in 0.4 (`mnemolith team action`); it needs use on real
  repos.
- **`mnemolith.md` kept up to date** after each merge, so nobody runs `mnemolith team sync` by hand.

**Later: a desktop app** that installs like any other app, with no terminal needed.

**Always:** the local version stays free and open source.

## Status and limitations

Mnemolith is v1 and early. It works end to end in automated tests and is now being tried in real Claude Code sessions.

**Not done yet:**
- **An evaluation on real-world repos.** The [evaluations above](#does-it-help) use a small sample codebase built for
  them; real projects are bigger and messier. In that small repo, the outdated flag didn't change outcomes: Claude
  noticed code changes on its own.
- **AOF compaction:** the log only grows, and every status change adds a line.

**Limits of the 0.5 beta:**
- **Windows hasn't been tried by hand on a Windows PC yet.** The tests pass on GitHub's Windows machines. On
  Windows, a file is hashed the way git stores it, following `core.autocrlf` and `.gitattributes`, so a checkout with CRLF line endings doesn't make memories look stale. A
  file that OneDrive (or another cloud folder) keeps online only is never opened, so it isn't downloaded: it keeps
  its saved hash, counts as unchanged and shows as "not downloaded", and so does one whose state Windows won't say.
  The cache for big files' hashes uses NTFS's change time, and skips a file where Windows can't give it (FAT, some
  network shares). This code only runs on Windows. Please report problems.
- **Online-only files on a Mac are read.** There is no "not downloaded" protection outside Windows, so checking a
  file that iCloud or OneDrive keeps online only reads it, which can download it.
- **Two installs of different versions share one engine, and the newer version wins.** 0.5 leaves a newer engine
  running and restarts an older one, never to go back to an older one. Versions up to 0.4.5 restart any engine that
  isn't their own, newer or not, so a 0.4.5 install (the Claude Code plugin, say) next to a 0.5 one can take turns
  restarting it. 0.5 notices an older install taking the engine back within 30 minutes of replacing it, and has
  your AI tell you, once per session, that every copy should be the same version; for a pre-release it names the
  exact version to install (like `mnemolith==0.5.0rc2`). While you test a 0.5 pre-release the Claude Code plugin
  stays on 0.4.5: don't use it, or remove it.

**Engine limitations:**
- **Threading:** one OS thread per connection, not an event loop. That's fine for a local tool, but it won't scale to
  thousands of clients like Redis.
- **Transactions:** `EXEC` isn't isolated, so other clients' commands can interleave with a transaction's commands.
- **Vector index:** re-adding a vector updates it without rewiring its graph links, and there's no delete. Retired
  memories are filtered out, not removed.
- **Replication:** full resync only, and a new replica assumes the master's dataset is empty.
- **Smaller gaps:**
  - `KEYS *` lists only string keys.
  - `GEOSEARCH` scans every member.
  - ACL supports only the `default` user.
  - `HELLO` (RESP3) isn't supported, so clients must use RESP2.

## Project layout

```
src/main/java/Main.java      the engine (single file, from the CodeCrafters setup)
mnemolith/                   the Python package behind the `mnemolith` command
  server.py                  MCP server: embeddings, git staleness, AGENTS.md/CLAUDE.md sync
  engine.py                  finds Java, starts and stops the engine in the background
  javart.py                  downloads a private copy of Java when the computer has none
  connect.py                 registers Mnemolith with Claude Code, Claude Desktop, Cursor, and Codex
  cli.py                     the `mnemolith` command
  ui.py, ui/index.html       the dashboard (`mnemolith ui`): a local server, its API, and the page
  mender.py                  Mender: rule-drafted fixes, drafts from AI tools, and the guarded approve
  team.py                    team memory: the files in .mnemolith/team/, sharing, the secret check, mnemolith.md
  portability.py             import from notes files, export to JSON
  engine/mnemolith-engine.jar the prebuilt engine (rebuild with `python scripts/build_engine.py`)
tests/                       Mender's rules and team memory (`python -m pytest tests`)
eval/                        with-vs-without memory evaluation on a sample codebase (`python3 eval/run.py`)
plugin/                      the Claude Code plugin (listed through .claude-plugin/marketplace.json)
memory_mcp/calibrate.py      similarity calibration for duplicate/contradiction thresholds
vector_bench.py              HNSW benchmark (writes results.json)
crash_test.py                kill -9 crash-safety test
```

## Releasing

Bump every version number (`pyproject.toml`, `mnemolith/__init__.py`, `server.json`, the tag line below, and, for a
stable version, the website) with `python3 scripts/bump_version.py 0.5.0rc2`, run `uv lock` (the script doesn't touch
the root `uv.lock`), check `git diff`, commit, then:

```sh
git tag v0.5.0rc2 && git push --tags
```

Once the release is on PyPI, point the Claude Code plugin at it: `python3 scripts/bump_version.py 0.4.0 --plugin`,
run `uv lock` in `plugin/`, then commit and push.
The plugin can't move first, because its lockfile needs the new release to exist.

The Claude Desktop extension (`desktop-extension/`) moves the same way, once the release is on PyPI, and it takes
pre-releases too: `python3 scripts/bump_version.py 0.5.0b2 --extension` sets its pin and its manifest version (in
semver, `0.5.0-beta.2`). Then run `uv lock` in `desktop-extension/`, and `python3 scripts/build_mcpb.py` to build
`dist/mnemolith-0.5.0b2.mcpb` (it needs Node.js for `npx`). A plain bump leaves the extension alone.

The [release workflow](.github/workflows/release.yml) checks the versions match, builds and smoke-tests the package,
publishes it to PyPI and the MCP Registry, and creates the GitHub Release.

A pre-release (`0.5.0b2`, or `aN` / `rcN`) goes the same way, with these differences. `bump_version.py` accepts it but
leaves `docs/` alone, so the website keeps showing the last stable version, and it refuses `--plugin` for it. The
workflow works out from the tag that it's a pre-release, skips the MCP Registry, and marks the GitHub Release as a
pre-release. pip and uv don't pick a pre-release unless asked.

## License

MIT. See [LICENSE](LICENSE).
