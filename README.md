# Wranglr

Run a team of CLI agents from one conversation per project. Choose Codex,
Claude Code, Agy or a custom CLI to lead. Ask for the outcome in plain language,
or name the workers and divide the work yourself.

![Wranglr with the Atlas project checklist, one conversation and three completed assignments](docs/preview.png)

## Install

### Omarchy and Arch Linux

The Linux build compiles the C17 ncursesw interface and embeds the Python 3.11+
orchestration engine into a single self-contained `wranglr` executable (no
external `/usr/lib/wranglr` directory, and only the Python standard library is
required at runtime).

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

Install and sign in to at least one provider CLI (`codex`, `claude`, `agy`,
or a [configured provider](#add-a-cli)).
Verify what Wranglr finds on your `PATH`:

```sh
wranglr --doctor
```

To check one provider end to end, run `wranglr --doctor PROVIDER`, for example
`wranglr --doctor agy`. This sends one short diagnostic prompt in a temporary
directory. A plain `--doctor` only lists executables.

Launch Wranglr into a project by path or by fuzzy name (matching saved projects
or repositories under `~` and common project directories like `~/Projects`,
`~/src`, `~/code`, and `~/dev`):

```sh
wranglr                     # reopen the most recent project (or current directory)
wranglr ~/Projects/my-app   # open by path
wranglr my-app              # fuzzy-jump to a saved or nearby project
wranglr --new ~/Projects/x  # create directory (with git init; --no-git skips git) and open
wranglr -l                  # list saved projects
```

A terminal at least 108 columns wide shows both sidebars.

## Projects, Today and to-dos

- **Fuzzy project switching & creation**: Press **Ctrl+N** to open a project
  with live fuzzy filtering across `~` and common project roots (**Tab** browses
  subfolders), or type a new project name/path to create it natively (with
  optional `git init`). Press **Ctrl+O** to fuzzy-switch between saved projects.
  In the Projects sidebar, press **d** to remove a saved project.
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

**Inspect a branch** by clicking its arrow or using the sidebar keys. While a
turn is active, the main orchestrator view streams live progress inline—showing
recent orchestrator milestones, phase updates (`Thinking`, `Drafting response`),
and a live per-agent status row (`▶`/`✓`/`?`/`×`, elapsed seconds, and current
tool call) for every delegated worker, even when the Swarm sidebar is hidden.
**Enter** opens activity with status, model, instructions, tool events and
reports. Press **Tab** in activity to step through the agents. A domain lead
has its own question field. A finished lead can answer in its own session.
While it's working, questions use a separate snapshot so they can't change the
active plan. The answer stays in that branch. **Esc** closes the view and
cancels any pending question. Click a past task count to reopen that turn.

### Agent sessions

**F4 → Agent sessions** cycles through three modes per project.

| Mode | What happens |
| --- | --- |
| Auto (default) | Keep ACP connections open, including Agy. Resume Claude and compatible CLIs by exact session ID. Built-in Codex stays ephemeral. |
| Off | Start every call fresh with the relevant bounded context. Each CLI still controls its own logs. |
| Disk | Use Auto and also let built-in Codex save transcripts for `exec resume`. Codex stores these files separately. Turning the option off doesn't delete them. |

The project lead can continue through planning, worker reports and follow-ups.
Each domain lead gets a private session for its own branch. A resumed lead
receives the current roster, checklist and new task or reports without another
copy of chat history. Look for **↻ Resumed** in activity.

For a worker you expect to need again, use the same name on separate turns.
For example, send `@agy/index: Review the indexing tests` and later
`@agy/index: Recheck deletion coverage in tests/index.py`. The orchestrator can
also name a top-level worker by adding `"session":"index"` to an object-form
assignment. Names are local to the project and provider. Use each name at most
once per batch. Unnamed workers, nested workers, isolated worktrees and quota
transfers start fresh. Keep assignments self-contained in case a session expires.

Wranglr retains up to eight idle sessions for ten minutes each. It drops them
when you change leads, isolation or session mode, remove the project, or quit.
It keeps handles in memory only. If a provider disconnects mid-task, Wranglr
reports the failure and avoids replaying potentially completed edits. Session
reuse can reduce startup and repeated input. Provider cache hits and billing
depend on the model, matching context and cache lifetime.

| Shortcut | Action |
| --- | --- |
| Tab / Shift+Tab | Cycle panels, revealing hidden panels temporarily. |
| Esc | Close a dialog or return from a sidebar or drawer to chat. |
| Enter / Ctrl+J | Send or queue message / insert a new line. |
| ↑ ↓ (in chat) | Move across wrapped or multi-line drafts. |
| ↑ ↓ or k j | Move through the focused sidebar or drawer. |
| ← → or h l | Collapse or expand the selected branch. |
| Ctrl+N / Ctrl+O | Open or create a project (**Tab** browses subfolders) / fuzzy-switch saved project. |
| d (in Projects) | Remove the selected project from the saved list. |
| F6 | Toggle the bottom project to-do drawer. |
| Ctrl+T | Chord menu: **t** project to-dos, **a** add project to-do, **g** add Today item, **h** Today helper, **q** message queue. |
| Space / e / d / a | Toggle, edit, delete a to-do or trigger Today helper. |
| Space / + − | Toggle a branch or provider, or adjust worker slots in Swarm. |
| F2 / F3 / Ctrl+B | Show or hide projects, swarm, or both sidebars. |
| F4 | Configure sessions, handoffs, worker isolation, peer review, tool permissions, allow key, quick diff or XP. |
| F5 | Refresh usage. |
| F7 | Inspect syntax-colored project Git diff. |
| Ctrl+K / Tab | Open the filterable slash-command palette / complete slash commands and arguments. |
| Ctrl+P / Ctrl+R | Choose orchestrator / adjust provider slots. |
| Ctrl+G | Inspect the focused swarm. |
| PgUp / PgDn | Scroll conversation history or activity. |
| Ctrl+C / Ctrl+V | Copy the active field or paste the system clipboard (Linux TUI). |
| Enter / ^A / Esc | Allow once (configurable via **F4 → Allow key** or `/allowkey`), allow tool kind for session, or decline a permission request. |
| Ctrl+X / Ctrl+Q | Stop the focused project run / stop all and quit. |
| F1 | Show keyboard help. |

## Live steering, memory, specialists and autonomy

Type `/help` in chat on either macOS or Linux for the full command list (use `//` to send a literal leading slash). Typing `/` shows an inline suggestion bar with **Tab** completion for commands, active run IDs, specialist names, providers and worktree targets, and **Ctrl+K** opens a filterable command palette.

- **Concurrent runs and live steering**: Start independent work alongside an active run with `/also task` (up to four active runs per project), switch the focused swarm with `/focus #id`, and check active runs or stall idle times with `/runs`. Wranglr also alerts you automatically if an active non-waiting run goes idle for 5 minutes. Send `/steer [#id] note` to redirect at the next lead checkpoint, or `/steer! [#id] note` to cancel active calls and replan immediately from saved progress.
- **Clarification questions**: The orchestrator can emit `{"question":"..."}` when it needs user input while other runs keep working. Plain chat answers the focused question, or target a specific run with `/answer #id text`.
- **Project memory, devlog, search, export and restart**: Pin architectural facts or decisions with `/remember note`, view them with `/memory`, remove pins with `/forget N`, read the bounded project timeline with `/devlog`, search past runs and memory with `/search query`, and export Markdown reports to `.wranglr/*.md` with `/export [devlog|memory|stats]`. Use `/restart` when idle to reset orchestrator chat context while retaining pinned memory, recent milestones, team hires and devlog.
- **Per-repository `.wranglr.toml` configuration**: Drop an optional read-only `.wranglr.toml` in a repository root to share `memory = [...]`, `review = true`, `permissions = "workspace"`, and `[team.<name>]` specialist definitions across teammates without overwriting local SQLite pins. Inspect active repository and provider settings with `/config`.
- **Persistent specialists**: Hire project domain orchestrators with `/hire name provider role` (or let the lead hire them via top-level `"hire"` entries), list them with `/team`, and remove them with `/fire name`. Specialists retain their own reusable sessions across turns when session reuse is enabled.
- **Agent economics and cost-aware routing**: Wranglr records per-call duration, failures, tokens and reported or estimated USD costs per provider (view with `/stats`). Optional `input_price` and `output_price` fields (USD per million tokens) in `providers.toml` estimate costs when a CLI does not report one, and built-in providers (`codex`, `claude`, `agy`) can override `model`, `label`, or rates without redefining `command`. Delegating with `"provider":"auto"` or performing automatic quota handoffs chooses the most economical healthy provider.
- **Peer review, recovery, diff viewer and worktree lifecycle**: Enable independent cross-provider review with `/review on|off` (or **F4 → Peer review**) or run one turn with `/review task`. Reloading after a crash marks unfinished turns as interrupted without auto-replaying; resume from saved progress with `/recover [#id]`. Inspect syntax-colored staged, unstaged and untracked changes with **F7**, `/diff [#id N]`, or a read-only `/nvim [#id N]` popup. Manage retained isolated worktrees directly with `/worktrees`, `/apply #id N`, and `/discard #id N`.
- **Autonomous `/goal` mode & tool permissions (`/permissions`)**: Start long-running, unattended work with `/goal <task>` (up to 12 rounds and 24 assignments with automatic completion audits until the lead verifies results and emits `<!-- GOAL_COMPLETE -->`; `/goal off` asks it to wrap up at the next checkpoint, and a Git safety checkpoint is saved automatically before launch). Control tool permission prompts per project via `/permissions ask|workspace|auto` or **F4 → Tool permissions**: `ask` prompts each tool (`Enter` allow once — change via **F4 → Allow key** or `/allowkey`, `^A` allow that tool kind for the session, `Esc` decline); `workspace` auto-allows reads, in-workspace edits, and safe local dev commands while still prompting on out-of-workspace writes or external/destructive commands like `git push` or `sudo`; `auto` auto-allows all sandboxed tools unattended. `/goal` automatically uses at least `workspace` permissions when the project is set to `ask`.
- **Background autonomy and safety checkpoints**: Approve the first N open project to-dos (up to 6) with `/auto N` to work through them sequentially, or `/auto off` to stop after the current item. Before `/auto N` or `/goal` begins (or whenever you run `/checkpoint [label]`), Wranglr saves a non-intrusive Git snapshot under `refs/wranglr/checkpoints/` without touching `HEAD` or your stash stack; inspect snapshots with `/checkpoints` and restore safely with `/rollback [N]`. Autonomy pauses automatically if an item fails, isn't marked done, or leaves a worktree for review.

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
   **Enter** (or your configured allow key) permits that route, and **Esc** declines. To allow automatic
   switches for this project, select **Automatic → Agy** or let Wranglr choose
   among enabled providers. **Off** disables transfers.
3. At 5% or less in either window, Wranglr can move the main orchestrator,
   domain leads, high-priority assignments and explicit `@provider:` jobs.
   Other work stays put until quota is exhausted. An explicit quota rejection
   can trigger one retry on another provider. Ordinary errors stay on the
   original provider. Running calls are never killed to force a transfer.

Automatic selection chooses the enabled provider with the highest measured
remaining capacity above 5%. A provider with unknown capacity is a last resort.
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
- Custom providers can supply a `usage_command` or compatible rate-limit events.
  An explicit quota error can trigger a handoff even without a usage feed.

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
- Codex uses `exec` with workspace write access. Claude uses print mode.
  Agy runs `agy acp --sandbox --stdio`. ACP tool permission requests appear in
  the TUI and apply to one action. Each CLI's own permissions and billing apply.
- A turn can run six assignments total across three top-level batches, with up
  to four concurrent delegated calls. Each domain lead may launch one batch of
  workers. A lead releases its slot while its workers run.
- Provider calls have no wall-clock timeout by default; stop a running call
  from the TUI if needed. Wranglr limits plain output, stderr and
  individual streamed events to 2 MiB each. Built-in adapters extract supported
  tool names and selected file or command names. Activity depends on what the
  CLI emits. Only Wranglr-managed agents appear in the tree.
- The SQLite database at `~/.local/state/wranglr/chat.sqlite3` (or under
  `$XDG_STATE_HOME`) stores chats, global Today items, project to-dos, branch
  questions, worker reports, recent activity and settings as plaintext. Drafts
  and queued messages stay in memory while switching projects. The main
  orchestrator gets up to 8,000 characters of recent chat on a fresh call and up to 1,600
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

For a custom-only roster, put `builtins = false` at the **top** of the TOML
file, before any provider sections. Wranglr skips built-in discovery. Each
configured ID can lead, delegate, work or serve as a backup.

Use `protocol = "acp"` for an Agent Client Protocol v1 stdio server. Wranglr
handles session setup, prompts, tool events and one-time permissions. Set any
required sandbox flags in the command. Here are two example adapters.

```toml
[providers.studio]
protocol = "acp"
command = ["my-acp-server", "--stdio"]
usage_command = ["my-quota-helper", "--json"]

[providers.reviewer]
protocol = "jsonl"
command = ["my-agent", "--json"]
resume_args = ["--json", "--resume", "{session}"]
input_price = 3.0
output_price = 15.0

[providers.nalle]
label = "Nalle GPU"
protocol = "openai"
endpoint = "http://nalle.tail404b37.ts.net:47832/v1"
# Optional: model = "qwen3-coder" (omit so the orchestrator can pick per task)
# Optional: api_key_env = "STRATA_API_KEY" (or store privately via /connect)
# Optional: local/remote downloaded model discovery & server switching (e.g. Strata):
# models_dir = "/models"
# models_command = ["ssh", "nalle", "ls", "-1", "/models"]
# switch_command = ["ssh", "nalle", "strata", "load", "{model_path}"]
```

### Connect any inference server (`/connect`, `/models`, `/model`, `/tailnet`)

Wranglr supports any OpenAI-compatible HTTP/HTTPS inference server (`protocol = "openai"`) from anywhere — Strata Desktop Local Sharing (`:47832`), Strata CLI (`:8080` / `:8081`), `llama-server`, LM Studio, vLLM, Ollama, or cloud providers like OpenRouter, Groq, Together, and Fireworks. Run `/connect` in chat to view presets and connected endpoints, or run `/connect name url|preset [model|-] [API_KEY_or_ENV_VAR]` to connect and hot-enable a server immediately without restarting Wranglr. Raw API keys are stored privately in `~/.local/state/wranglr/auth.json` (`0600`) and are never written to `providers.toml`, SQLite chat history, or any project repository. Use `/disconnect name` to remove an endpoint and delete its saved key. Run `wranglr --tailnet` or `/tailnet` inside chat to scan online Tailscale peers for inference endpoints, Bearer-auth-protected servers, and Tailscale Serve proxies. Remote HTTP endpoints default to `$0.00` token pricing for cost-aware routing, keep in-memory multi-turn conversation sessions while idle, auto-detect loaded models when `model` is omitted, and are automatically flagged as inference-only in orchestrator prompts so leads supply self-contained context.

**Orchestrator local model selection and switching**: Before delegating, Wranglr discovers available models for enabled inference providers from live `/v1/models` (or Ollama `/api/tags`), an optional `models_dir` or `models_command` (for example glancing at a shared downloaded-models folder over SSH), and any static `models` list in `providers.toml`. The orchestrator sees both currently loaded and downloaded models and can choose the best model for each assignment with `{"provider":"nalle","model":"glimmer","title":"...","task":"..."}`. Multi-model servers such as Ollama, LM Studio, and OpenRouter route directly by `model`; single-model servers such as Strata can configure `switch_command` (with `{model}` or `{model_path}`) so Wranglr automatically swaps and waits for `/v1/models` to load the chosen weights when it isn't already active. Use `/models [provider]` to inspect models, `/models folder provider /path [ssh_host]` and `/models switch provider cmd ... {model_path}` to configure discovery and switching live in chat, and `/model provider model|auto` to switch manually or return to automatic per-task selection.

The JSON Lines adapter accepts a final event like
`{"type":"result","session_id":"abc","result":"All checks passed"}`.
`resume_args` replaces **all** arguments after the executable when continuing,
so repeat any required model or sandbox flags. Include `{session}` once as a
separate argument. Without a usable ID or resume arguments the CLI starts fresh.
Session storage depends on the CLI.

An optional `usage_command` runs in a temporary directory on refresh. Supply a
read-only command that prints a JSON object such as
`{"five_hour":{"used_percentage":25},"seven_day":{"used_percentage":40}}`.
Each window can include `resets_at` as a Unix timestamp or ISO date-time.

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
