# Rookery

Run a team of CLI agents from one conversation per project. Choose Codex,
Claude Code, Agy or a custom CLI to lead. Ask for the outcome in plain language,
or name the workers and divide the work yourself.

![Rookery's offline demo with three projects, one conversation and three completed assignments](docs/preview.png)

## Start

Use Python 3.11+ on macOS or Linux. From a fresh checkout, create an isolated
environment and install the project.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
./bin/rookery --demo
```

The demo uses scripted responses and in-memory projects. Press **Tab**, **↓**,
then **Enter** to inspect the indexing lead. Ask a question there, or press
**Esc** twice to get back to the main chat.

For real work, install and sign in to at least one provider CLI separately.
The doctor command lists the executables Rookery found. It does not check login
status, model access or available credits.

```sh
./bin/rookery --doctor
./bin/rookery ~/Projects/my-app
```

With no path, Rookery opens the most recent project, or the current directory
on first launch. A terminal at least 108 columns wide shows both sidebars.

## Give the lead a task

> Have @claude lead the indexing review. Use @agy for coverage and @codex
> for queries. Keep this read-only and tell me the most useful fix.

The [preset skill](rookery/skills/brief-replies/SKILL.md) asks the orchestrator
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
| F4 | Toggle optional project XP. Each successful delegated turn earns 10 XP, with 50 XP per level. |
| Ctrl+N / Ctrl+O | Open a directory / switch project. Active runs continue in the background. |
| Ctrl+P / Ctrl+R | Choose orchestrator / adjust provider slots. |
| Ctrl+G / Ctrl+B | Inspect the latest swarm / toggle both sidebars. |
| Enter / Ctrl+J | Select or send / insert a new line. |
| PgUp / PgDn | Scroll conversation history or activity. |
| Ctrl+X / Ctrl+Q | Stop this project run / stop all and quit. |
| F1 | Show keyboard help. |

## Execution and storage

- Use trusted directories and CLIs. Providers inherit your shell environment
  and run in the same project directory. The lead is instructed to split edits
  across files, but there is no isolation between workers. Stopping a process
  does not revert edits or guarantee cancellation of remote work.
- Codex uses ephemeral `exec` with workspace write access. Claude uses print
  mode. Agy uses sandboxed print mode with a prompt argument, which may be
  visible in local process listings. Each CLI's own permissions and billing
  apply. Interactive permission prompts are not relayed.
- A turn can run six assignments total across three top-level batches, with
  up to four concurrent delegated calls. Each domain lead may launch one
  batch of workers. A lead releases its slot while its workers run.
- A CLI call times out after 15 minutes. Rookery limits plain output, stderr
  and individual streamed events to 2 MiB each. Built-in adapters extract
  supported tool names and selected file or command names. Activity depends
  on what the CLI emits. Only Rookery-managed agents appear in the tree.
- The SQLite database at `~/.local/state/rookery/chat.sqlite3` (or under
  `$XDG_STATE_HOME`) stores chats, branch questions, worker reports, recent
  activity and settings as plaintext. Drafts stay in memory while switching
  projects. The main orchestrator gets up to 8,000 characters of recent chat
  and up to 1,600 characters per direct report. Switching the orchestrator
  shares this context with the next provider. Providers may keep their own logs.

## Add a CLI

Define a provider in `~/.config/rookery/providers.toml` (or under
`$XDG_CONFIG_HOME`). Restart Rookery to load changes. Reusing an existing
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
or a JSON object like this when delegating. Rookery validates the whole
batch before starting it. Append `"lead"` as a fourth value to give a
domain lead permission to coordinate workers. Object-form assignments
with `provider`, `title`, `task` and optional `role` are also accepted.

```json
{"tasks":[["local","Review tests","Check deletion coverage without editing files."]]}
```

## Test

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Tests use headless terminal sessions and local subprocesses. No provider
accounts or network access are required.
