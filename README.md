# Wranglr

Run a team of CLI agents from one conversation per project. Choose Codex,
Claude Code, Agy or a custom CLI to lead. Ask for the outcome in plain language,
or name the workers and divide the work yourself.

![Wranglr's offline demo with three projects, one conversation and three completed assignments](docs/preview.png)

## Omarchy and Arch Linux

The Linux interface is written in C17 with ncursesw. It shares the Python
3.11+ orchestration engine with macOS over private pipes. Only the Python
standard library is needed on Linux.

Build and launch the offline demo from the checkout.

```sh
sudo pacman -S --needed base-devel pkgconf python ncurses json-c glib2
./bin/wranglr --demo
```

The launcher runs Make when needed, including after a pull. To install
a system command tracked by pacman, run `makepkg -si` in the checkout
as a regular user with `base-devel` installed. Then use `wranglr --demo`
or `wranglr ~/Projects/my-app` from anywhere. Rebuild the package after
updating the checkout. Use a UTF-8 terminal with 256 colors.

## macOS

Use Python 3.11+ and Textual. From a fresh checkout, create an isolated
environment and install the project.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
./bin/wranglr --demo
```

## First run

The demo uses scripted responses and in-memory projects. Press **Tab**, **↓**,
then **Enter** to inspect the indexing lead. Ask a question there, or press
**Esc** twice to get back to the main chat. Press **F5** once to simulate
low Codex quota, then send `@codex: Check the index` and approve a handoff to
Agy with **Ctrl+Y**. In the demo F5 cycles between 4%, 0% and 18% remaining.

For real work, install and sign in to at least one provider CLI separately.
`--doctor` lists the executables Wranglr found. To check Agy end to end,
run `./bin/wranglr --doctor agy`. This sends one short diagnostic prompt
in a temporary directory through the same adapter the chat uses.

```sh
./bin/wranglr --doctor
./bin/wranglr ~/Projects/my-app
```

With no path, Wranglr opens the most recent project, or the current directory
on first launch. A terminal at least 108 columns wide shows both sidebars.

## Give the lead a task

> Have @claude lead the indexing review. Use @agy for coverage and @codex
> for queries. Keep this read-only and tell me the most useful fix.

The [preset skill](wranglr/skills/brief-replies/SKILL.md) asks the orchestrator
to answer simple requests directly. For larger tasks it can appoint domain
leads to coordinate their own workers. Each domain lead summarizes its branch
for the main orchestrator. Only the final answer goes into the project chat.

**Choose available providers** in the lower right with a click or **Ctrl+R**.
Use Space to toggle a provider, then + or − to adjust how many of its workers
can run at once. Slots are limits, so enabling a provider never starts a call.
Selections persist per project. The lead is selected separately with **Ctrl+P**.

By default the lead has two slots for its own provider and asks before using
another. **An @mention enables a provider for the entire turn**, including in
pasted text. Once you customize the roster, only enabled or mentioned providers
can receive delegated work. Set every count to zero to use the lead alone.

**Skip the planning call** by giving one to four explicit assignments, one
per line. Each worker receives just its line. The lead combines their reports.
For sequential tasks or shared instructions, use normal chat.

```text
@claude: Review the index rebuild without making edits.
@agy: Check coverage for row deletions. Report gaps only.
```

**Inspect a branch** by clicking its arrow or using the sidebar keys. Enter
opens activity with status, instructions, tool events and reports. Press Tab
in activity to step through the agents. A domain lead has its own question
field. Each question starts a fresh call to that provider with the branch
snapshot and recent follow-ups. The answer stays in that branch. These calls
do not modify an in-flight prompt. Esc closes the view and cancels any pending
question. Click a past task count to reopen that turn.

| Shortcut | Action |
| --- | --- |
| Tab / Shift+Tab | Cycle columns, revealing hidden panels temporarily. |
| Esc | Close a dialog or return from a sidebar to chat. |
| ↑ ↓ or k j | Move through the focused sidebar. |
| ← → or h l | Collapse or expand the selected branch. |
| Space | Toggle a branch or provider. |
| F2 / F3 | Show or hide projects / swarm independently. |
| F4 | Set quota handoffs or toggle optional XP. Each successful delegated turn earns 10 XP, with 50 XP per level. |
| F5 | Refresh usage. In the offline demo, simulate low or exhausted quota. |
| Ctrl+N / Ctrl+O | Open a directory / switch project. Active runs continue in the background. |
| Ctrl+P / Ctrl+R | Choose orchestrator / adjust provider slots. |
| Ctrl+G / Ctrl+B | Inspect the latest swarm / toggle both sidebars. |
| Enter / Ctrl+J | Select or send / insert a new line. |
| PgUp / PgDn | Scroll conversation history or activity. |
| Ctrl+X / Ctrl+Q | Stop this project run / stop all and quit. |
| F1 | Show keyboard help. |

## Remaining usage and handoffs

The provider list shows **remaining** percentages for the rolling five-hour
and seven-day windows. Running providers move to the top, then the configured
lead and enabled workers. A dash means no current reading. On macOS, hover a row to see
the source. Wranglr refreshes in the background every three minutes and drops
readings after ten minutes or when their window resets. No model calls are
needed to poll usage.

1. Press **Ctrl+R** and enable a backup with Space. A one-turn mention alone
   does not put a provider in the backup pool.
2. Open **F4 → Quota handoffs**. The default asks once per route per turn.
   **Ctrl+Y** permits that route, and **Esc** declines. To allow automatic
   switches for this project, select **Automatic → Agy** or let Wranglr
   choose among enabled providers. **Off** disables transfers.
3. At 5% or less in either window, Wranglr can move the main orchestrator,
   domain leads, high-priority assignments and explicit `@provider:` jobs.
   Other work stays put until quota is exhausted. An explicit quota rejection
   can trigger one retry on another provider. Ordinary errors stay on the
   original provider. Running calls are never killed to force a transfer.

Automatic selection prefers providers with measured capacity above 5% and
favors Agy for Codex work. A provider with unknown capacity is a last resort.
The backup inherits the project directory, original assignment, bounded
reports and recent tool labels. For a lead switch the history is reduced
to the preceding exchange, up to 500 characters per field. A handoff starts
a fresh call, so the backup must check for partial work before continuing.
The swarm records the route. The configured project lead stays unchanged.

### Quota sources

- Codex uses [the app server's account rate-limit read](https://developers.openai.com/codex/app-server/).
  Only 300- and 10,080-minute counters populate the two columns.
- Agy uses the Gemini model group's remaining fractions from `agy usage --json`.
  Third-party model pools are separate.
- Claude uses supported rate-limit events when provided. An existing
  [Claude Code status line](https://code.claude.com/docs/en/statusline) can
  also pipe its input JSON to `/absolute/path/to/wranglr/bin/wranglr --claude-status`
  before rendering its usual output. The helper keeps only usage figures
  and reset times in the local state directory. Wranglr does not change
  Claude's configuration.
- Custom provider commands have no built-in quota feed. A failed call with
  an explicit quota error can still trigger a handoff.

## Execution and storage

- Use trusted directories and CLIs. Providers inherit your shell environment
  and run in the same project directory. The lead is instructed to split edits
  across files, but there is no isolation between workers. Stopping a process
  does not revert edits or guarantee cancellation of remote work.
- Codex uses ephemeral `exec` with workspace write access. Claude uses print
  mode. Agy runs sandboxed with streaming JSON over stdin and stdout.
  Update Agy if it doesn't support `--input-format stream-json`.
  Each CLI's own permissions and billing
  apply. Interactive permission prompts are not relayed.
- A turn can run six assignments total across three top-level batches, with
  up to four concurrent delegated calls. Each domain lead may launch one
  batch of workers. A lead releases its slot while its workers run.
- A CLI call times out after 15 minutes. Wranglr limits plain output, stderr
  and individual streamed events to 2 MiB each. Built-in adapters extract
  supported tool names and selected file or command names. Activity depends
  on what the CLI emits. Only Wranglr-managed agents appear in the tree.
- The SQLite database at `~/.local/state/wranglr/chat.sqlite3` (or under
  `$XDG_STATE_HOME`) stores chats, branch questions, worker reports, recent
  activity and settings as plaintext. Drafts stay in memory while switching
  projects. The main orchestrator gets up to 8,000 characters of recent chat
  and up to 1,600 characters per direct report. Switching the orchestrator
  shares this context with the next provider. Providers may keep their own logs.

Earlier Rookery installations keep their existing state and configuration
under `rookery/` until the corresponding files exist under `wranglr/`.

## Add a CLI

Define a provider in `~/.config/wranglr/providers.toml` (or under
`$XDG_CONFIG_HOME`). Restart Wranglr to load changes. Reusing an existing
provider ID replaces its command.

```toml
[providers.local]
label = "Local"
command = ["my-agent", "--print"]
```

Commands run directly without a shell. The CLI should read a prompt from
stdin, print its final answer to stdout, and return a nonzero exit code on
failure. For CLIs that need a positional prompt, add `"{prompt}"` as a
separate argument. Enable the provider in the roster or choose it as lead.

An orchestrator must follow the supplied prompt and return either plain text
or a JSON object like this when delegating. Wranglr validates the whole
batch before starting it. Append `"lead"` as a fourth value to give a
domain lead permission to coordinate workers. Object-form assignments
with `provider`, `title`, `task` and optional `role` and `priority` are also
accepted. Mark critical work with a fifth value of `"high"` after the role.

```json
{"tasks":[["local","Review tests","Check deletion coverage without editing files."]]}
```

## Test

On Linux, `make test` runs the shared engine tests and drives the compiled
interface through a pseudo-terminal. On macOS, run the Textual suite with

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Tests use headless terminal sessions and local subprocesses. No provider
accounts or network access are required.
