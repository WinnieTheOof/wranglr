# Wranglr

Run a team of CLI agents from one conversation per project. Choose Codex,
Claude Code, Agy or a custom CLI to lead. Ask for the outcome in plain language,
or name the workers and divide the work yourself.

![Wranglr with the Atlas project checklist, one conversation and three completed assignments](docs/preview.png)

## Install

### Omarchy and Arch Linux

The Linux interface is written in C17 with ncursesw and talks to the Python
3.11+ orchestration engine over private pipes. Only the Python standard library
is required on Linux.

```sh
git clone https://github.com/WinnieTheOof/wranglr.git
cd wranglr
sudo pacman -S --needed base-devel pkgconf python ncurses json-c glib2
makepkg -si
```

After pulling updates, rebuild and reinstall with `makepkg -si`.

On other Linux distributions (with `gcc`/`clang`, `make`, `pkg-config`,
`ncursesw`, `json-c`, `glib-2.0` and Python 3.11+):

```sh
make && sudo make install
```

Use a UTF-8 terminal with 256 colors.

### macOS

The macOS interface uses Python 3.11+ and Textual. Install the `wranglr`
command with `pipx`:

```sh
pipx install git+https://github.com/WinnieTheOof/wranglr.git
```

Or from a local clone:

```sh
git clone https://github.com/WinnieTheOof/wranglr.git
cd wranglr
pipx install .
```

## Quick start

Install and sign in to at least one provider CLI (`codex`, `claude`, or `agy`).
Verify what Wranglr finds on your `PATH`:

```sh
wranglr --doctor
```

To check Agy end to end with one short diagnostic prompt in a temporary
directory, run `wranglr --doctor agy`.

Launch Wranglr into a project by path or by fuzzy name (matching saved projects
or repositories under `~` and common project directories like `~/Projects`,
`~/src`, `~/code`, and `~/dev`):

```sh
wranglr                     # reopen the most recent project (or current directory)
wranglr ~/Projects/my-app   # open by path
wranglr my-app              # fuzzy-jump to a saved or nearby project
wranglr -l                  # list saved projects
```

A terminal at least 108 columns wide shows both sidebars. An offline preview
with scripted responses is also available via `wranglr --demo`.

## Projects, Today and to-dos

- **Fuzzy project switching**: Press **Ctrl+N** to open a project with live
  fuzzy filtering across `~` and common project roots (**Tab** browses
  subfolders). Press **Ctrl+O** to fuzzy-switch between saved projects. In the
  Projects sidebar, press **d** to remove a saved project.
- **Global `TODAY` checklist**: The top of the left sidebar holds a personal
  `TODAY` list shared across all projects. Focus it with **Shift+Tab**, move
  with **j/k** or arrow keys, toggle with **Space**, edit with **e**, delete
  with **d**, or add with **+** / **Ctrl+T g**. Press **a** (or **Ctrl+T h**,
  or click **Helper**) to draft a personal-helper planning prompt in the chat
  composer.
- **Project to-do drawer**: Each project has its own to-do list in a bottom
  drawer toggled with **F6** or **Ctrl+T t** (**Ctrl+T a** adds an item
  directly). Wranglr shares up to 12 open items (up to 160 characters each)
  with the orchestrator, and the orchestrator can also add, edit, complete or
  remove project to-dos as work progresses.

**F2** hides or reveals the left sidebar.

## Keep working across SSH disconnects

With [Herdr Core](https://herdr.dev/core/) installed on the machine that runs
Wranglr, launch a persistent terminal session:

```sh
wranglr --herdr ~/Projects/my-app
```

Detach with **Ctrl+\\**. Reconnect with `wranglr --herdr` or
`hc attach wranglr`. A live session always reopens where you left it. The
directory argument is used on first launch only; use **Ctrl+O** to change
projects once connected. **Ctrl+Q** ends Wranglr and stops active calls.

Herdr owns the terminal and keeps work running while its server is alive.
Wranglr reports idle, working, blocked, done and error states through OSC 7501.
A pending approval in any project marks the session blocked. Use
`hc get wranglr` to see its state. Status records contain no prompts or file
paths.

## Give the lead a task

> Have @claude lead the indexing review. Use @agy for coverage and @codex
> for queries. Keep this read-only and tell me the most useful fix.

The [preset skill](wranglr/skills/brief-replies/SKILL.md) asks the orchestrator
to answer simple requests directly. For larger tasks it can appoint domain
leads to coordinate their own workers. Each domain lead summarizes its branch
for the main orchestrator. Only the final answer goes into the project chat.

**Growing composer and message queue**: The input box grows automatically as
you write multi-line prompts (**Ctrl+J** inserts a newline, **↑/↓** move across
lines). Sending a message while a turn is active queues it for that project and
shows a compact queue bar above the composer. Queued messages run automatically
when the active turn finishes; cancelling a turn with **Ctrl+X** pauses
auto-run. Click the queue bar or press **Ctrl+T q** to inspect, run, delete or
clear queued messages.

**Choose available providers** in the lower right with a click or **Ctrl+R**.
Use Space to toggle a provider, then **+** or **−** to adjust how many of its
workers can run at once. Slots are limits, so enabling a provider never starts
a call. Selections persist per project. The lead is selected separately with
**Ctrl+P**. The swarm sidebar, lead picker and activity view display each
agent's `provider · model`.

By default the lead has two slots for its own provider and asks before using
another. **An @mention enables a provider for the entire turn**, including in
pasted text. Once you customize the roster, only enabled or mentioned providers
can receive delegated work. Set every count to zero to use the lead alone.

**Skip the planning call** by giving one to four explicit assignments, one per
line. Each worker receives just its line. The lead combines their reports. For
sequential tasks or shared instructions, use normal chat.

```text
@claude: Review the index rebuild without making edits.
@agy: Check coverage for row deletions. Report gaps only.
```

**Inspect a branch** by clicking its arrow or using the sidebar keys. **Enter**
opens activity with status, model, instructions, tool events and reports. Press
**Tab** in activity to step through the agents. A domain lead has its own
question field. Each question starts a fresh call to that provider with the
branch snapshot and recent follow-ups. The answer stays in that branch. These
calls do not modify an in-flight prompt. **Esc** closes the view and cancels
any pending question. Click a past task count to reopen that turn.

| Shortcut | Action |
| --- | --- |
| Tab / Shift+Tab | Cycle panels, revealing hidden panels temporarily. |
| Esc | Close a dialog or return from a sidebar or drawer to chat. |
| Enter / Ctrl+J | Send or queue message / insert a new line. |
| ↑ ↓ (in chat) | Move across wrapped or multi-line drafts. |
| ↑ ↓ or k j | Move through the focused sidebar or drawer. |
| ← → or h l | Collapse or expand the selected branch. |
| Ctrl+N / Ctrl+O | Fuzzy-open a directory (**Tab** browses subfolders) / fuzzy-switch saved project. |
| d (in Projects) | Remove the selected project from the saved list. |
| F6 | Toggle the bottom project to-do drawer. |
| Ctrl+T | Chord menu: **t** project to-dos, **a** add project to-do, **g** add Today item, **h** Today helper, **q** message queue. |
| Space / e / d / a | Toggle, edit, delete a to-do or trigger Today helper. |
| Space / + − | Toggle a branch or provider, or adjust worker slots in Swarm. |
| F2 / F3 / Ctrl+B | Show or hide projects, swarm, or both sidebars. |
| F4 | Configure handoffs, isolate workers or toggle XP (10 XP per delegated turn, 50 XP per level). |
| F5 | Refresh usage (in `--demo`, cycle simulated low/exhausted quota). |
| Ctrl+P / Ctrl+R | Choose orchestrator / adjust provider slots. |
| Ctrl+G | Inspect the latest swarm. |
| PgUp / PgDn | Scroll conversation history or activity. |
| Ctrl+Y / Esc | Allow or decline a permission/handoff request. |
| Ctrl+X / Ctrl+Q | Stop this project run / stop all and quit. |
| F1 | Show keyboard help. |

## Remaining usage and handoffs

The provider list shows **remaining** percentages for the rolling five-hour
and seven-day windows. Running providers move to the top, then the configured
lead and enabled workers. A dash means no current reading. On macOS, hover a
row to see the source. Wranglr refreshes in the background every three minutes
and drops readings after ten minutes or when their window resets. No model
calls are needed to poll usage.

1. Press **Ctrl+R** and enable a backup with Space. A one-turn mention alone
   does not put a provider in the backup pool.
2. Open **F4 → Quota handoffs**. The default asks once per route per turn.
   **Ctrl+Y** permits that route, and **Esc** declines. To allow automatic
   switches for this project, select **Automatic → Agy** or let Wranglr choose
   among enabled providers. **Off** disables transfers.
3. At 5% or less in either window, Wranglr can move the main orchestrator,
   domain leads, high-priority assignments and explicit `@provider:` jobs.
   Other work stays put until quota is exhausted. An explicit quota rejection
   can trigger one retry on another provider. Ordinary errors stay on the
   original provider. Running calls are never killed to force a transfer.

Automatic selection prefers providers with measured capacity above 5% and
favors Agy for Codex work. A provider with unknown capacity is a last resort.
The backup inherits the project directory, original assignment, bounded reports
and recent tool labels. For a lead switch the history is reduced to the
preceding exchange, up to 500 characters per field. A handoff starts a fresh
call, so the backup must check for partial work before continuing. The swarm
records the route. The configured project lead stays unchanged.

### Quota sources

- Codex uses [the app server's account rate-limit read](https://developers.openai.com/codex/app-server/).
  Only 300- and 10,080-minute counters populate the two columns.
- Agy uses the Gemini model group's remaining fractions from `agy usage --json`.
  Third-party model pools are separate.
- Claude uses supported rate-limit events when provided. An existing
  [Claude Code status line](https://code.claude.com/docs/en/statusline) can
  also pipe its input JSON to `wranglr --claude-status` before rendering its
  usual output. The helper keeps only usage figures and reset times in the
  local state directory. Wranglr does not change Claude's configuration.
- Custom provider commands have no built-in quota feed. A failed call with an
  explicit quota error can still trigger a handoff.

## Review worker edits in Git worktrees

By default, agents work directly in the project directory. Turn on
**F4 → Isolate workers** for a project to give each delegated worker a
separate detached Git worktree. This requires a clean repository with at least
one commit. The project lead and domain leads still run in the original folder
and are instructed to delegate edits. This setting separates working files and
does not sandbox a CLI.

Each worker starts from HEAD and keeps its working directory during a provider
handoff. Wranglr removes unchanged checkouts. It retains edits, commits and
untracked or ignored output for review, including after a cancellation. Press
**Ctrl+G** to see the paths. The worker's report includes Git commands for
inspection. You can also run `git worktree list` from the original project.

Review changes in the worker directory, commit what you want to keep, and
cherry-pick the reviewed commit into your project. Wranglr leaves merging and
removal of retained worktrees to you.

## Execution and storage

- Use trusted directories and CLIs. Providers inherit your shell environment.
  Stopping a process does not revert edits or guarantee cancellation of remote
  work.
- Codex uses ephemeral `exec` with workspace write access. Claude uses print
  mode. Agy runs sandboxed with streaming JSON over stdin and stdout. Update
  Agy if it doesn't support `--input-format stream-json`. Each CLI's own
  permissions and billing apply. Interactive permission prompts are not
  relayed.
- A turn can run six assignments total across three top-level batches, with up
  to four concurrent delegated calls. Each domain lead may launch one batch of
  workers. A lead releases its slot while its workers run.
- A CLI call times out after 15 minutes. Wranglr limits plain output, stderr and
  individual streamed events to 2 MiB each. Built-in adapters extract supported
  tool names and selected file or command names. Activity depends on what the
  CLI emits. Only Wranglr-managed agents appear in the tree.
- The SQLite database at `~/.local/state/wranglr/chat.sqlite3` (or under
  `$XDG_STATE_HOME`) stores chats, global Today items, project to-dos, branch
  questions, worker reports, recent activity and settings as plaintext. Drafts
  and queued messages stay in memory while switching projects. The main
  orchestrator gets up to 8,000 characters of recent chat and up to 1,600
  characters per direct report. Switching the orchestrator shares this context
  with the next provider. Providers may keep their own logs.

Earlier Rookery installations keep their existing state and configuration under
`rookery/` until the corresponding files exist under `wranglr/`.

## Add a CLI

Define a provider in `~/.config/wranglr/providers.toml` (or under
`$XDG_CONFIG_HOME`). Restart Wranglr to load changes. Reusing an existing
provider ID replaces its command.

```toml
[providers.local]
label = "Local"
command = ["my-agent", "--print"]
```

Commands run directly without a shell. The CLI should read a prompt from stdin,
print its final answer to stdout, and return a nonzero exit code on failure.
For CLIs that need a positional prompt, add `"{prompt}"` as a separate argument.
Enable the provider in the roster or choose it as lead.

An orchestrator must follow the supplied prompt and return either plain text or
a JSON object like this when delegating. Wranglr validates the whole batch
before starting it. Append `"lead"` as a fourth value to give a domain lead
permission to coordinate workers. Object-form assignments with `provider`,
`title`, `task` and optional `role` and `priority` are also accepted. Mark
critical work with a fifth value of `"high"` after the role.

```json
{"tasks":[["local","Review tests","Check deletion coverage without editing files."]]}
```

## Development

On Linux, `make test` builds `./build/wranglr`, runs the shared engine tests
and drives the compiled interface through a pseudo-terminal. On macOS, install
in editable mode (`python3 -m pip install -e .`) and run the Textual suite with:

```sh
python3 -m unittest discover -s tests -v
```

Tests use headless terminal sessions and local subprocesses. No provider
accounts or network access are required.
