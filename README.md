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

The demo uses scripted responses and in-memory projects. Try sending a message,
opening the swarm with **Ctrl+G**, and switching projects while workers finish.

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

> Have @claude review indexing, @agy check the tests, and @codex look for
> slow queries. Don't edit files. Tell me the most useful fix.

The lead can answer directly or return assignments. Rookery runs independent
assignments together and sends reports back to the same lead. The bundled
[Brief replies skill](rookery/skills/brief-replies/SKILL.md) asks for one
concise answer that preserves blockers and uncertainty. Click a worker or a
past task count to inspect its instructions and output.

**An @mention allows that provider for the entire turn**, including when
pasted into the composer. The lead can also delegate to its own provider.
If it proposes another provider, inspect the assignments and press **Ctrl+Y**
to allow it for this turn or **Esc** to decline the batch. Switching the
lead shares recent conversation history with the newly selected provider
on your next message.

| Shortcut | Action |
| --- | --- |
| Ctrl+N | Open a trusted project directory. Tab completes paths. |
| Ctrl+O | Switch project. Active runs continue in the background. |
| Ctrl+P | Choose this project's orchestrator. |
| Ctrl+G | Inspect the latest swarm. |
| Ctrl+B | Hide or restore the sidebars. |
| Enter / Ctrl+J | Send / insert a new line. |
| PgUp / PgDn | Scroll conversation history. |
| Ctrl+X | Stop the active run in this project. |
| F1 / Esc | Show help / dismiss a dialog. |
| Ctrl+Q | Stop all local runs and quit. |

## Execution and storage

- Use trusted directories and CLIs. Providers inherit your shell environment
  and run in the same project directory. The lead is instructed to split edits
  across files, but there is no isolation between workers. Stopping a process
  does not revert edits or guarantee cancellation of remote work.
- Codex uses ephemeral `exec` with workspace write access. Claude uses print
  mode. Agy uses sandboxed print mode with a prompt argument, which may be
  visible in local process listings. Each CLI's own permissions and billing
  apply. Interactive permission prompts are not relayed.
- Rookery can launch up to four workers at once and six total over three
  batches per turn. Each CLI invocation has a 15-minute timeout and a 2 MiB
  limit per output stream. The swarm tracks Rookery assignments only.
- History, worker reports and project choices live in a local plaintext SQLite
  database at `~/.local/state/rookery/chat.sqlite3` (or under `$XDG_STATE_HOME`).
  Drafts stay in memory while switching projects. Each lead call receives up
  to 16,000 characters of recent turns and up to 6,000 characters per current
  worker report. Providers may keep their own logs.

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
separate argument. Click the provider to insert `@local` or choose it as lead.

An orchestrator must follow the supplied prompt and return either plain text
or a JSON object like this when delegating. Rookery validates the whole
batch against the installed provider IDs before starting it.

```json
{"tasks":[{"provider":"local","title":"Review tests","task":"Check deletion coverage without editing files."}]}
```

## Test

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Tests use headless terminal sessions and local subprocesses. No provider
accounts or network access are required.
