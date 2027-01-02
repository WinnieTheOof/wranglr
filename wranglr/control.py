"""One set of chat commands and run lifecycle rules for both terminal clients."""

import asyncio
import os
import re
import shlex
import time
from dataclasses import replace
from pathlib import Path

from . import auth, checkpoints, diffview, economics, journal, local_models, repo_config, specialists, tailnet, worktrees
from .providers import Provider, interactive_argv
from .state import ALLOW_KEYS, PERMISSION_MODES, Project, Turn, allow_key_label, normalize_allow_key

MAX_ACTIVE = 4
MAX_AUTO = 6
COMMANDS: tuple[tuple[str, str, str, bool], ...] = (
    ("/also", "/also task", "Start independent work alongside active runs", True),
    ("/queue", "/queue task", "Enqueue a message even while a question is open", True),
    ("/runs", "/runs", "Show active runs, questions and stall idle time", False),
    ("/focus", "/focus #id", "Select an active swarm for sidebar and controls", True),
    ("/steer", "/steer [#id] note", "Redirect the lead at its next checkpoint", True),
    ("/steer!", "/steer! [#id] note", "Stop current calls and replan from progress", True),
    ("/answer", "/answer [#id] text", "Answer a pending clarification question", True),
    ("/stop", "/stop [#id]", "Cancel a run and pause queue draining", False),
    ("/recover", "/recover [#id]", "Continue a stopped, partial or failed run", False),
    ("/restart", "/restart", "Reset lead context while keeping memory and devlog", False),
    ("/memory", "/memory", "Show pinned project memory and milestones", False),
    ("/remember", "/remember note", "Pin a fact or architectural decision", True),
    ("/forget", "/forget N", "Remove a numbered project memory pin", True),
    ("/devlog", "/devlog", "Inspect the project timeline and next steps", False),
    ("/search", "/search query", "Search past runs, reports, steering and memory", True),
    ("/export", "/export [devlog|memory|stats]", "Export project records to .wranglr/*.md", False),
    ("/team", "/team", "List persistent project specialists", False),
    ("/hire", "/hire name provider role", "Hire a persistent domain specialist", True),
    ("/fire", "/fire name", "Remove a hired specialist", True),
    ("/stats", "/stats", "Inspect measured usage, duration and USD costs", False),
    ("/config", "/config", "Show active .wranglr.toml and provider config", False),
    ("/connect", "/connect name url|preset [model|-] [key|ENV]", "Connect any OpenAI-compatible inference server privately", False),
    ("/disconnect", "/disconnect name", "Remove a connected inference endpoint and its saved key", True),
    ("/models", "/models [provider | folder ... | switch ...]", "List local models or configure folder/switch commands", False),
    ("/model", "/model provider model|auto", "Switch or set the default model for an inference provider", True),
    ("/tailnet", "/tailnet [scan | add name url [model]]", "Discover or add local Tailscale inference servers", False),
    ("/review", "/review on|off|task", "Toggle peer review or run a reviewed task", True),
    ("/goal", "/goal task|off", "Run autonomously until verified complete", True),
    ("/permissions", "/permissions ask|workspace|auto", "Set tool permission policy for this project", True),
    ("/allowkey", "/allowkey [key]", "Set the key used to allow permission prompts", True),
    ("/suspend", "/suspend [provider]", "Suspend TUI to run a provider CLI interactively", False),
    ("/auto", "/auto N|off", "Work through the first N open to-dos (max 6)", True),
    ("/diff", "/diff [#id N]", "View project or worker worktree Git diff", False),
    ("/nvim", "/nvim [#id N]", "Open read-only diff in Neovim", False),
    ("/worktrees", "/worktrees", "List retained isolated worker checkouts", False),
    ("/apply", "/apply #id N", "Apply a retained worker checkout into the project", True),
    ("/discard", "/discard #id N", "Remove a retained worker checkout", True),
    ("/checkpoint", "/checkpoint [label]", "Save a non-intrusive Git safety snapshot", False),
    ("/checkpoints", "/checkpoints", "List saved safety checkpoints", False),
    ("/rollback", "/rollback [N]", "Restore working tree from safety checkpoint N", False),
    ("/help", "/help", "Show all chat commands", False),
)
HELP = """Enter sends a prompt. During work it queues the next message.
When the lead asks a question, plain chat answers it.

RUNS
/also task           Start independent work now, in the same project
/queue task          Enqueue even when a question is pending
/runs                Show active runs, questions and recovery points
/focus #id           Select an active swarm
/steer [#id] note    Redirect at the next lead checkpoint
/steer! [#id] note   Stop current calls and replan from saved progress
/answer [#id] text   Answer a clarification
/stop [#id]          Cancel and pause queue draining
/recover [#id]       Continue a stopped, partial or failed run
/restart             Reset lead context, keeping memory and history

PROJECT
/memory              Show project memory
/remember note       Pin a fact or decision
/forget N            Remove a numbered pin
/devlog              Inspect the project timeline
/search query        Search runs, reports, steering notes and memory
/export [kind]       Export devlog, memory or stats to .wranglr/*.md
/team                List persistent specialists
/hire name provider role
/fire name           Remove a specialist
/stats               Inspect measured usage, time and costs
/config              Show active .wranglr.toml and provider config
/connect [name url|preset [model|-] [key|ENV]]  Connect any inference server
/disconnect name     Remove a connected inference server and saved API key
/models [provider]   List loaded & downloaded models (or configure folder/switch)
/model provider name Switch active local model (or 'auto' for orchestrator choice)
/tailnet             Scan Tailscale peers for local inference servers
/review task         Run with an independent review
/review on|off       Set the default for this project
/goal task           Run autonomously until verified complete (auto-checkpoints)
/goal off            Wrap up an active /goal at its next checkpoint
/permissions [mode]  Set tool permissions: ask, workspace, or auto
/allowkey [key]      Set approval key: enter, space, y, a, or ctrl+y
/suspend [provider]  Suspend TUI to run a provider CLI interactively
/auto N              Work through the first N open project to-dos (max 6)
/auto off            Stop after the current item
/diff or /nvim       View project changes, or add #id N for a worker tree
/worktrees           List retained isolated worker checkouts
/apply #id N         Apply a retained worker checkout cleanly to the repo
/discard #id N       Remove a retained worker checkout
/checkpoint [label]  Save a Git safety snapshot (auto-saved before /auto)
/checkpoints         List saved safety checkpoints
/rollback [N]        Restore working tree from safety checkpoint N

Use // to send a literal leading slash. IDs are optional unless noted.
A stopped CLI may leave edits behind. Review the diff before resuming."""


def target(project, arg, *, active=True, pending=False):
    """Only treat an explicit #number at the start as an address."""
    match = re.match(r"^#(\d+)(?:\s+|$)", arg)
    turns = project.active_turns if active else project.turns
    if match:
        turn = next((t for t in turns if t.id == int(match[1])), None)
        arg = arg[match.end():].strip()
    else:
        turn = project.current_turn
        if pending and not (turn and turn.question):
            turn = next((t for t in turns if t.question), None)
    if not turn or (active and turn.ended):
        raise ValueError("No matching active run. See /runs." if active else "Unknown run. See /runs.")
    if pending and not turn.question:
        raise ValueError("That run isn't waiting for an answer.")
    return turn, arg


def require(text, example):
    if not text:
        raise ValueError(f"Usage: {example}")
    return text


def _common_prefix(values: list[str]) -> str:
    if not values:
        return ""
    prefix = values[0]
    for item in values[1:]:
        while not item.startswith(prefix):
            prefix = prefix[:-1]
            if not prefix:
                return ""
    return prefix


def suggest_commands(text: str, project: Project, available: dict | None = None,
                     limit: int = 8) -> list[dict]:
    """Return matching slash commands or contextual argument completions."""
    if not text.startswith("/") or text.startswith("//") or "\n" in text:
        return []
    if " " not in text:
        query = text.lower()
        prefix_hits = []
        other_hits = []
        for cmd, usage, summary, takes_arg in COMMANDS:
            entry = {
                "cmd": cmd,
                "insert": cmd + (" " if takes_arg else ""),
                "label": usage,
                "hint": summary,
                "immediate": not takes_arg,
            }
            if cmd.startswith(query):
                prefix_hits.append(entry)
            elif query[1:] and (query[1:] in cmd or query[1:] in summary.lower()):
                other_hits.append(entry)
        return (prefix_hits + other_hits)[:limit]

    cmd, _, rest = text.partition(" ")
    cmd = cmd.lower()
    arg = rest.lstrip()
    results: list[dict] = []

    def add(insert: str, label: str, hint: str, *, immediate: bool = False):
        if not arg or insert[len(cmd) + 1:].lower().startswith(arg.lower()):
            results.append({"cmd": cmd, "insert": insert, "label": label, "hint": hint, "immediate": immediate})

    if cmd in ("/focus", "/steer", "/steer!", "/stop"):
        suffix = " " if cmd in ("/steer", "/steer!") else ""
        for t in project.active_turns:
            add(f"{cmd} #{t.id}{suffix}", f"#{t.id} @{t.lead}", " ".join(t.request.split())[:60],
                immediate=cmd in ("/focus", "/stop"))
    elif cmd == "/answer":
        candidates = [t for t in project.active_turns if t.question] or project.active_turns
        for t in candidates:
            add(f"/answer #{t.id} ", f"#{t.id}", (t.question or t.request)[:60])
    elif cmd == "/recover":
        for t in reversed(project.turns):
            if t.status in ("failed", "partial", "stopped"):
                add(f"/recover #{t.id}", f"#{t.id} {t.status}", " ".join(t.request.split())[:60], immediate=True)
    elif cmd in ("/diff", "/nvim", "/apply", "/discard"):
        for t in reversed(project.turns):
            for idx, job in enumerate(t.assignments, 1):
                if job.worktree:
                    add(f"{cmd} #{t.id} {idx}", f"#{t.id} {idx} · {job.title}", job.worktree[-50:], immediate=True)
    elif cmd == "/fire":
        for name in sorted(project.team):
            entry = project.team[name]
            add(f"/fire {name}", name, f"[{entry['provider']}] {entry['role']}", immediate=True)
    elif cmd == "/hire":
        parts = arg.split()
        if len(parts) == 1 and rest.endswith(" "):
            for key in sorted(available or ()):
                add(f"/hire {parts[0]} {key} ", f"{parts[0]} {key}", "Provider for specialist")
        elif len(parts) == 2 and not rest.endswith(" "):
            for key in sorted(available or ()):
                if key.startswith(parts[1].lstrip("@").lower()):
                    results.append({
                        "cmd": cmd,
                        "insert": f"/hire {parts[0]} {key} ",
                        "label": f"{parts[0]} {key}",
                        "hint": "Provider for specialist",
                        "immediate": False,
                    })
    elif cmd == "/review":
        for opt, desc in (("on", "Enable peer review by default"), ("off", "Disable default peer review")):
            add(f"/review {opt}", opt, desc, immediate=True)
    elif cmd == "/goal":
        add("/goal off", "off", "Wrap up active /goal at its next checkpoint", immediate=True)
    elif cmd == "/permissions":
        for opt, desc in (
            ("ask", "Prompt for every tool permission request"),
            ("workspace", "Auto-allow reads, workspace edits and safe local commands"),
            ("auto", "Auto-allow all tool requests (unattended / sandboxed)"),
        ):
            add(f"/permissions {opt}", opt, desc, immediate=True)
    elif cmd == "/allowkey":
        for key, label, _, desc in ALLOW_KEYS:
            add(f"/allowkey {key}", key, f"{label} · {desc}", immediate=True)
    elif cmd == "/suspend":
        for key in sorted(available or ()):
            add(f"/suspend {key}", key, "Suspend TUI for interactive provider CLI", immediate=True)
    elif cmd == "/auto":
        open_count = sum(1 for t in project.todos if not t.done)
        for n in range(1, min(MAX_AUTO, open_count) + 1):
            add(f"/auto {n}", str(n), f"Run first {n} open project to-do{'s' if n != 1 else ''}", immediate=True)
        add("/auto off", "off", "Stop autonomy after the current item", immediate=True)
    elif cmd == "/connect":
        parts = arg.split()
        if len(parts) <= 1 and not rest.endswith(" "):
            for preset, (url, label, desc) in tailnet.CONNECT_PRESETS.items():
                add(f"/connect {preset} {preset} ", f"{preset} ({label})", f"{desc} · {url}")
        elif len(parts) == 1 and rest.endswith(" "):
            for preset, (url, label, desc) in tailnet.CONNECT_PRESETS.items():
                add(f"/connect {parts[0]} {preset} ", preset, f"{desc} · {url}")
    elif cmd == "/disconnect":
        for key in sorted(available or ()):
            add(f"/disconnect {key}", key, "Disconnect provider and delete saved API key", immediate=True)
    elif cmd == "/models":
        parts = arg.split()
        if len(parts) <= 1 and not rest.endswith(" "):
            for opt, desc in (
                ("folder ", "Configure local/SSH models folder: /models folder provider /path [ssh_host]"),
                ("scan ", "Configure models listing command: /models scan provider cmd..."),
                ("switch ", "Configure model switch command: /models switch provider cmd... {model_path}"),
            ):
                add(f"/models {opt}", opt.strip(), desc)
            for key in sorted(available or ()):
                add(f"/models {key}", key, "Refresh & inspect models for this provider", immediate=True)
        elif len(parts) == 1 and rest.endswith(" ") and parts[0].lower() in ("folder", "scan", "switch"):
            sub = parts[0].lower()
            for key in sorted(available or ()):
                add(f"/models {sub} {key} ", f"{sub} {key}", f"Configure {sub} for @{key}")
    elif cmd == "/model":
        parts = arg.split()
        if len(parts) <= 1 and not rest.endswith(" "):
            for key in sorted(available or ()):
                add(f"/model {key} ", key, "Choose or switch local model for this provider")
        elif len(parts) == 1 and rest.endswith(" "):
            add(f"/model {parts[0]} auto", f"{parts[0]} auto", "Let the orchestrator pick the model per task", immediate=True)
    elif cmd == "/tailnet":
        for opt, desc in (
            ("scan", "Scan online Tailscale peers for inference endpoints"),
            ("add ", "Save and enable an OpenAI/Ollama endpoint: /tailnet add name url [model]"),
        ):
            add(f"/tailnet {opt}", opt.strip(), desc, immediate=opt == "scan")
    elif cmd == "/export":
        for kind, desc in (
            ("devlog", "Full devlog, memory, team and stats Markdown"),
            ("memory", "Pinned project memory and milestones Markdown"),
            ("stats", "Measured usage, duration and cost Markdown"),
        ):
            add(f"/export {kind}", kind, desc, immediate=True)
    elif cmd == "/forget":
        for idx, note in enumerate(project.memory, 1):
            add(f"/forget {idx}", str(idx), " ".join(note.split())[:60], immediate=True)

    return results[:limit]


def complete_command(text: str, project: Project, available: dict | None = None) -> str:
    """Complete a slash command or its argument using Tab."""
    suggestions = suggest_commands(text, project, available, limit=20)
    if not suggestions:
        return text
    if len(suggestions) == 1:
        return suggestions[0]["insert"]
    if " " not in text:
        names = [s["cmd"] for s in suggestions]
        prefix = _common_prefix(names)
        if len(prefix) > len(text):
            return prefix
        return suggestions[0]["insert"]
    inserts = [s["insert"] for s in suggestions]
    prefix = _common_prefix(inserts)
    if len(prefix) > len(text):
        return prefix
    return suggestions[0]["insert"]


def runs(project):
    rows = []
    for t in [*project.active_turns, *(t for t in reversed(project.turns) if t.ended)][:30]:
        status = "interrupted" if t.interrupted else t.status
        goal_tag = f"  [goal r{t.goal_round or 1}]" if t.goal else ""
        rows.append(f"#{t.id}  {status}{goal_tag}  @{t.lead}  {' '.join(t.request.split())[:100]}")
        if t.question:
            rows.append(f"    {t.question}")
        if not t.ended and not t.question:
            idle = int(time.time() - (t.last_event or t.started))
            rows.append(f"    Last activity {idle}s ago" + (" · check for a stall" if idle >= 300 else ""))
    return "\n".join(rows) or "No runs yet."


class Controller:
    def __init__(self, engine, store, *, refresh=lambda _: None, notify=lambda _: None,
                 panel=lambda *_: None, nvim=lambda _: None, config_path: Path | None = None,
                 auth_path: Path | None = None):
        self.engine, self.store = engine, store
        self.refresh, self.notify, self.panel, self.nvim = refresh, notify, panel, nvim
        self.config_path = config_path or (
            Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "wranglr/providers.toml"
        )
        self.auth_path = auth_path
        self.tasks = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self.auto = {}
        self.paused = set()
        self.redirects = {}
        self._stall_notified: set[tuple[Path, int]] = set()
        self.closing = False

    def _connect_provider(self, project: Project, raw_arg: str) -> None:
        if not raw_arg:
            lines = ["Connect any OpenAI-compatible inference server (local, Tailscale, or cloud)", ""]
            http_provs = [(k, p) for k, p in self.engine.providers.items() if p.protocol == "openai"]
            if http_provs:
                lines.append("Connected endpoints:")
                for key, prov in http_provs:
                    key_status = (f"env:{prov.api_key_env}" if prov.api_key_env
                                  else "saved key" if auth.has_key(key, auth_path=self.auth_path)
                                  else "no key")
                    model_str = f" · {prov.model}" if prov.model else " · auto-detect model"
                    lines.append(f"  ● @{key}  {prov.endpoint}{model_str} ({key_status})")
                lines.append("")
            lines.append("Presets:")
            for preset, (url, label, desc) in tailnet.CONNECT_PRESETS.items():
                lines.append(f"  {preset.ljust(12)} {desc} ({url})")
            lines.extend([
                "",
                "Usage:",
                "  /connect name url|preset [model|-] [API_KEY_or_ENV_VAR]",
                "  /disconnect name",
                "",
                "API keys are saved privately to ~/.local/state/wranglr/auth.json (0600),",
                "never to providers.toml, SQLite chat history, or any project repo.",
            ])
            self.panel("Connect inference", "\n".join(lines))
            return

        parts = raw_arg.split()
        if len(parts) < 2 or len(parts) > 4:
            raise ValueError("Usage: /connect name url|preset [model|-] [API_KEY_or_ENV_VAR]")
        name = parts[0].lower().lstrip("@")
        target_spec = parts[1]
        preset = tailnet.CONNECT_PRESETS.get(target_spec.lower())
        url = preset[0] if preset else target_spec
        label = preset[1] if preset and name == target_spec.lower() else name.capitalize()
        model_name = "" if len(parts) < 3 or parts[2] == "-" else parts[2]
        cred = parts[3] if len(parts) >= 4 else ""

        api_key_env = ""
        saved_secret = False
        if cred:
            if re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", cred) and not cred.startswith(("SK_", "OR_")):
                api_key_env = cred
            else:
                auth.set_key(name, cred, auth_path=self.auth_path)
                saved_secret = True

        tailnet.save_provider(self.config_path, name, url, label=label, model=model_name, api_key_env=api_key_env)
        existing = self.engine.providers.get(name)
        prov = Provider(
            label, (), "openai", model_name,
            input_price=0.0, output_price=0.0, endpoint=url.rstrip("/"),
            api_key_env=api_key_env, key=name,
            models=existing.models if existing and existing.protocol == "openai" else (),
            models_dir=existing.models_dir if existing and existing.protocol == "openai" else "",
            models_command=existing.models_command if existing and existing.protocol == "openai" else (),
            switch_command=existing.switch_command if existing and existing.protocol == "openai" else (),
        )
        self.engine.register_provider(name, prov)
        slots = project.slots.copy()
        slots.setdefault(name, 1)
        project.roster = slots
        self.store.visit(project)
        auth_note = " · key saved in auth.json (0600)" if saved_secret else (
            f" · using ${api_key_env}" if api_key_env else ""
        )
        self.notify(f"Connected @{name} ({prov.endpoint}){auth_note}")

    def _disconnect_provider(self, project: Project, name: str) -> None:
        if self.busy(project):
            raise ValueError("Stop active runs before disconnecting a provider.")
        key = require(name, "/disconnect name").lower().lstrip("@")
        removed_cfg = tailnet.remove_provider(self.config_path, key)
        removed_key = auth.delete_key(key, auth_path=self.auth_path)
        prov = self.engine.providers.get(key)
        if prov and prov.protocol == "openai":
            self.engine.unregister_provider(key)
            if project.roster is not None and key in project.roster:
                slots = project.roster.copy()
                slots.pop(key, None)
                project.roster = slots
                self.store.visit(project)
        if not (removed_cfg or removed_key or (prov and prov.protocol == "openai")):
            raise ValueError(f"No connected inference provider named @{key}.")
        self.notify(f"Disconnected @{key} and removed saved credentials.")

    def _scan_tailnet(self, peer_filter: str = "") -> None:
        async def run():
            try:
                peers, endpoints = await asyncio.to_thread(tailnet.scan, peer_filter)
            except ValueError as exc:
                self.notify(str(exc))
                return
            if not self.closing:
                self.panel("Tailnet inference", tailnet.describe_scan(peers, endpoints))

        self.notify("Scanning tailnet for inference servers…")
        task = asyncio.create_task(run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _require_openai_provider(self, raw_key: str) -> tuple[str, Provider]:
        key = raw_key.strip().lower().lstrip("@")
        prov = self.engine.providers.get(key)
        if prov is None or prov.protocol != "openai":
            raise ValueError(f"@{key} is not a connected OpenAI-compatible inference provider.")
        return key, prov

    def _show_models_panel(self, only: str = "") -> None:
        target_keys = [only] if only else None

        async def run():
            catalogs = await self.engine.refresh_models(target_keys, force=True, timeout=5.0)
            if not self.closing:
                self.panel(
                    f"Models · @{only}" if only else "Local models",
                    local_models.describe_models(
                        self.engine.providers, catalogs, self.engine.models, only=only
                    ),
                )

        self.notify(f"Refreshing models for @{only}…" if only else "Refreshing local models…")
        task = asyncio.create_task(run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _models_command(self, project: Project, raw_arg: str) -> None:
        if not raw_arg:
            self._show_models_panel()
            return
        try:
            parts = shlex.split(raw_arg)
        except ValueError as exc:
            raise ValueError(f"Invalid command quoting: {exc}") from exc
        if not parts:
            self._show_models_panel()
            return
        sub = parts[0].lower()
        if sub == "folder":
            if len(parts) not in (3, 4):
                raise ValueError("Usage: /models folder provider /path/to/models [ssh_host|off]")
            key, prov = self._require_openai_provider(parts[1])
            folder = parts[2].strip()
            if folder.lower() == "off":
                new_dir, new_cmd = "", ()
            elif len(parts) == 4:
                ssh_host = parts[3].strip()
                if ssh_host.startswith("-") or any(c.isspace() for c in ssh_host):
                    raise ValueError("Invalid SSH host name.")
                new_dir = folder
                new_cmd = ("ssh", ssh_host, "ls", "-1", folder)
            else:
                new_dir = folder
                new_cmd = ()
            tailnet.save_provider(
                self.config_path, key, prov.endpoint,
                label=prov.label, model=prov.model, api_key_env=prov.api_key_env,
                models_dir=new_dir, models_command=new_cmd,
            )
            self.engine.register_provider(key, replace(prov, models_dir=new_dir, models_command=new_cmd))
            if new_dir:
                self.notify(f"Configured models folder for @{key} ({new_dir}).")
                self._show_models_panel(key)
            else:
                self.notify(f"Cleared models folder for @{key}.")
            return
        if sub == "scan":
            if len(parts) < 3:
                raise ValueError("Usage: /models scan provider cmd [args...] | /models scan provider off")
            key, prov = self._require_openai_provider(parts[1])
            new_cmd = () if (len(parts) == 3 and parts[2].lower() == "off") else tuple(parts[2:])
            tailnet.save_provider(
                self.config_path, key, prov.endpoint,
                label=prov.label, model=prov.model, api_key_env=prov.api_key_env,
                models_command=new_cmd,
            )
            self.engine.register_provider(key, replace(prov, models_command=new_cmd))
            if new_cmd:
                self.notify(f"Configured models scan command for @{key}.")
                self._show_models_panel(key)
            else:
                self.notify(f"Cleared models scan command for @{key}.")
            return
        if sub == "switch":
            if len(parts) < 3:
                raise ValueError("Usage: /models switch provider cmd ... {model_path} | /models switch provider off")
            key, prov = self._require_openai_provider(parts[1])
            new_cmd = () if (len(parts) == 3 and parts[2].lower() == "off") else tuple(parts[2:])
            tailnet.save_provider(
                self.config_path, key, prov.endpoint,
                label=prov.label, model=prov.model, api_key_env=prov.api_key_env,
                switch_command=new_cmd,
            )
            self.engine.register_provider(key, replace(prov, switch_command=new_cmd))
            if new_cmd:
                self.notify(f"Configured model switch command for @{key}.")
            else:
                self.notify(f"Cleared model switch command for @{key}.")
            return
        if len(parts) == 1:
            key, _ = self._require_openai_provider(parts[0])
            self._show_models_panel(key)
            return
        raise ValueError("Usage: /models [provider | folder ... | scan ... | switch ...]")

    def _switch_model(self, project: Project, raw_arg: str) -> None:
        parts = raw_arg.split(maxsplit=1)
        if len(parts) != 2:
            raise ValueError("Usage: /model provider model|auto")
        key, prov = self._require_openai_provider(parts[0])
        target_model = parts[1].strip()
        if target_model.lower() in ("auto", "-"):
            tailnet.save_provider(
                self.config_path, key, prov.endpoint,
                label=prov.label, model="", api_key_env=prov.api_key_env,
            )
            self.engine.register_provider(key, replace(prov, model=""))
            self.engine.sessions.reset(project.path)
            self.notify(f"@{key} set to auto model selection (orchestrator chooses per task).")
            return

        safe_model = local_models.validate_model_id(target_model)
        cat = self.engine.model_catalogs.get(key)
        if cat is not None:
            resolved = cat.resolve(safe_model)
            if resolved is not None:
                safe_model = resolved.id

        if prov.switch_command:
            async def run_switch():
                try:
                    active = await local_models.ensure_model(
                        prov, safe_model, provider_key=key,
                        activity=lambda msg: self.notify(f"@{key} {msg}"),
                    )
                except (RuntimeError, ValueError) as exc:
                    if not self.closing:
                        self.notify(f"Model switch failed for @{key}: {exc}")
                    return
                if self.closing:
                    return
                tailnet.save_provider(
                    self.config_path, key, prov.endpoint,
                    label=prov.label, model=active, api_key_env=prov.api_key_env,
                )
                self.engine.register_provider(key, replace(prov, model=active))
                self.engine.sessions.reset(project.path)
                self.notify(f"Switched @{key} to {active}.")
                self.refresh(project)

            self.notify(f"Switching @{key} to {safe_model}…")
            task = asyncio.create_task(run_switch())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return

        tailnet.save_provider(
            self.config_path, key, prov.endpoint,
            label=prov.label, model=safe_model, api_key_env=prov.api_key_env,
        )
        self.engine.register_provider(key, replace(prov, model=safe_model))
        self.engine.sessions.reset(project.path)
        self.notify(f"Set default model for @{key} to {safe_model}.")

    def check_stalls(self, projects: list[Project], *, threshold: float = 300.0) -> list[tuple[Project, Turn]]:
        """Notify once when an active non-waiting run has had no activity for >= threshold seconds."""
        now = time.time()
        stalled: list[tuple[Project, Turn]] = []
        active_keys: set[tuple[Path, int]] = set()
        for project in projects:
            for turn in project.active_turns:
                if turn.id is None:
                    continue
                key = (project.path, turn.id)
                active_keys.add(key)
                if turn.question or turn.status == "approval":
                    self._stall_notified.discard(key)
                    continue
                idle = now - (turn.last_event or turn.started)
                if idle >= threshold:
                    stalled.append((project, turn))
                    if key not in self._stall_notified:
                        self._stall_notified.add(key)
                        mins = max(1, int(idle // 60))
                        self.notify(f"{project.name} · #{turn.id} idle for {mins}m · check /runs or /steer!")
                else:
                    self._stall_notified.discard(key)
        self._stall_notified &= active_keys
        return stalled

    def busy(self, project):
        return project.active or any(path == project.path for path, _ in self.tasks)

    def check(self, project):
        if project.lead not in self.engine.available:
            raise ValueError("Choose an installed lead with Ctrl+P.")
        if not project.path.is_dir():
            raise ValueError("Project directory missing. Open another with Ctrl+N.")

    def start(self, project, text, *, parallel=False, previous=None, review=False, item="", goal=False):
        self.check(project)
        if self.closing or (project.active and not parallel):
            raise ValueError("Use /also for independent work or /steer for the current run.")
        if len(project.active_turns) >= MAX_ACTIVE:
            raise ValueError("Four active runs. Use /queue or wait for a slot.")
        if not project.active:
            self.paused.discard(project.path)
        turn = Turn(require(text.strip(), "Enter a task"), project.lead, parallel=parallel,
                    review=review or repo_config.effective_review(project), auto_item=item,
                    goal=goal, recovery=journal.recovery(previous) if previous else {})
        self.store.save(project, turn)
        project.turns.append(turn)
        project.focus = turn.id
        key = (project.path, turn.id)
        task = asyncio.create_task(self._run(project, turn))
        self.tasks[key] = task
        # A task can be cancelled before its coroutine gets a first timeslice.
        task.add_done_callback(lambda _: self._finished(project, turn))
        self.refresh(project)
        return turn

    async def _run(self, project, turn):
        try:
            await self.engine.execute(project, turn)
        except Exception as exc:
            turn.stop(f"Run failed: {exc}", "failed")
            self.engine.changed(project, turn)

    def _finished(self, project, turn):
        key = (project.path, turn.id)
        self.tasks.pop(key, None)
        if not turn.ended:
            turn.stop("Stopped. Check the project for partial changes.")
            self.engine.changed(project, turn)
        redirect = self.redirects.pop(key, "")
        if self.closing:
            return
        try:
            if redirect:
                self.start(project, turn.request, previous=turn, parallel=bool(project.active),
                           review=turn.review, goal=turn.goal)
                return
            if turn.auto_item:
                done = any(t.text == turn.auto_item and t.done for t in project.todos)
                if turn.status != "done" or not done or any(j.worktree for j in turn.assignments):
                    self.auto.pop(project.path, None)
                    self.paused.add(project.path)
                    self.notify(f"{project.name} · Autonomy paused. Check #{turn.id}.")
            if turn.status in ("failed", "stopped"):
                self.paused.add(project.path)
                self.auto.pop(project.path, None)
            if not project.active and project.path not in self.paused:
                if project.queue:
                    self.run_queued(project)
                elif project.path in self.auto:
                    self._next_item(project)
        except ValueError as exc:
            self.auto.pop(project.path, None)
            self.notify(str(exc))
        self.refresh(project)

    def run_queued(self, project):
        if not project.queue:
            raise ValueError("Queue is empty.")
        text = project.dequeue()
        try:
            return self.start(project, text)
        except Exception:
            project.queue.insert(0, text)
            raise

    def _next_item(self, project):
        items = self.auto[project.path]
        while items:
            text = items.pop(0)
            matches = [t for t in project.todos if t.text == text]
            if len(matches) != 1:
                self.auto.pop(project.path)
                raise ValueError("Autonomy paused. An approved item changed or is ambiguous.")
            if not matches[0].done:
                self.start(project, text, item=text)
                return
        self.auto.pop(project.path)
        self.notify(f"{project.name} · Approved checklist finished.")

    def stop(self, project, turn=None):
        turn = turn or project.current_turn
        if turn and (task := self.tasks.get((project.path, turn.id))):
            self.auto.pop(project.path, None)
            self.paused.add(project.path)
            self.redirects.pop((project.path, turn.id), None)
            if not task.cancelling():
                task.cancel()
            return True
        return False

    def _answer(self, project, arg):
        turn, answer = target(project, arg, pending=True)
        self.engine.answer(turn, require(answer, "/answer [#id] text"))

    def submit(self, project: Project, text: str):
        text = text.strip()
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.lower(), arg.strip()
        if not text.startswith("/") or text.startswith("//"):
            if text.startswith("//"):
                text = text[1:]
            if any(t.question for t in project.active_turns):
                turn, _ = target(project, "", pending=True)
                self.engine.answer(turn, require(text, "Enter an answer"))
                return
            if not project.active:
                self.start(project, text)
                return
            cmd, arg = "/queue", text
        if cmd == "/queue":
            project.enqueue(arg)
            self.store.visit(project)
            self.notify(f"Queued ({len(project.queue)}) · Ctrl+T q to manage")
        elif cmd == "/also":
            self.start(project, require(arg, "/also task"), parallel=project.active)
        elif cmd == "/answer":
            self._answer(project, arg)
        elif cmd in ("/steer", "/steer!", "/stop", "/focus"):
            turn, note = target(project, arg)
            if cmd == "/focus":
                if not arg.startswith("#") or note:
                    raise ValueError("Usage: /focus #id")
                project.focus = turn.id
            elif cmd == "/stop":
                if note or not self.stop(project, turn):
                    raise ValueError("Usage: /stop [#id]")
            else:
                require(note, f"{cmd} [#id] note")
                if cmd == "/steer" and turn.question:
                    raise ValueError(f"Answer the pending question with /answer #{turn.id} text.")
                task = self.tasks.get((project.path, turn.id))
                if not task or task.cancelling():
                    raise ValueError("That run is already stopping.")
                turn.steering.append(note)
                self.engine.changed(project, turn)
                if cmd == "/steer!":
                    self.auto.pop(project.path, None)
                    self.redirects[project.path, turn.id] = note
                    task.cancel()
                    self.notify(f"#{turn.id} · Stopping calls and replanning from progress.")
                else:
                    self.notify(f"#{turn.id} · Guidance saved for the next checkpoint.")
        elif cmd == "/recover":
            if project.active:
                raise ValueError("Wait for active work to finish before recovery.")
            if arg:
                previous, rest = target(project, arg, active=False)
            else:
                previous = next((t for t in reversed(project.turns)
                                 if t.status in ("failed", "partial", "stopped")), None)
                rest = ""
            if rest or not previous or previous.status not in ("failed", "partial", "stopped"):
                raise ValueError("Choose a stopped, partial or failed run from /runs.")
            self.engine.sessions.reset(project.path)
            self.start(project, previous.request, previous=previous, review=previous.review, goal=previous.goal)
        elif cmd == "/restart":
            if self.busy(project):
                raise ValueError("Stop active runs before restarting, or use /steer! to replan.")
            self.engine.sessions.reset(project.path)
            self.engine.clear_session_allows(project.path)
            project.history_start = max((t.id or 0 for t in project.turns), default=0)
            self.store.visit(project)
            self.notify("Fresh orchestrator. Project memory, team and devlog retained.")
        elif cmd == "/goal":
            if not arg:
                active_goals = [t for t in project.active_turns if t.goal]
                eff = repo_config.effective_permissions(project)
                goal_perm = "workspace" if eff == "ask" else eff
                lines = [
                    "Autonomous /goal mode runs across multiple rounds and audits completion "
                    "before stopping (up to 12 rounds / 24 assignments).",
                    f"Effective tool permissions during /goal: {goal_perm} (project: {eff})",
                    "",
                    "Usage:",
                    "  /goal <task>    Start an autonomous goal (auto-saves Git checkpoint)",
                    "  /goal off       Ask active goal to wrap up at the next checkpoint",
                    "  /permissions    Set ask, workspace, or auto tool permissions",
                ]
                if active_goals:
                    lines.append("")
                    lines.append("Active goals:")
                    for t in active_goals:
                        lines.append(
                            f"  #{t.id}  round {t.goal_round or 1}  audits {t.goal_audits}  "
                            f"{'wrapping up' if t.goal_stop else t.status}  ·  {' '.join(t.request.split())[:80]}"
                        )
                self.panel("Goal mode", "\n".join(lines))
            elif arg.lower() == "off":
                active_goals = [t for t in project.active_turns if t.goal]
                if not active_goals:
                    raise ValueError("No active /goal run. See /runs.")
                for t in active_goals:
                    t.goal_stop = True
                    self.engine.changed(project, t)
                self.notify("Goal will wrap up at the next checkpoint · Ctrl+X stops immediately.")
            else:
                self.check(project)
                if project.active:
                    raise ValueError("Finish or stop the active run before starting /goal.")
                cp_note = ""
                try:
                    cp = checkpoints.create(project.path, "before-goal")
                    cp_note = f" · checkpoint {cp.oid}"
                except ValueError:
                    pass
                turn = self.start(project, arg, goal=True)
                eff = repo_config.effective_permissions(project)
                goal_perm = "workspace" if eff == "ask" else eff
                self.notify(f"Goal #{turn.id} started · {goal_perm} permissions{cp_note}")
        elif cmd == "/permissions":
            eff = repo_config.effective_permissions(project)
            if not arg:
                self.notify(f"Tool permissions: {eff} · /permissions ask|workspace|auto")
            elif arg.lower() in PERMISSION_MODES:
                mode = arg.lower()
                project.permissions = mode
                if mode == "ask":
                    self.engine.clear_session_allows(project.path)
                self.store.visit(project)
                self.notify(f"Tool permissions: {mode}")
            else:
                raise ValueError("Usage: /permissions ask|workspace|auto")
        elif cmd == "/allowkey":
            if not arg:
                current = normalize_allow_key(self.store.setting("allow_key"))
                choices = ", ".join(k for k, *_ in ALLOW_KEYS)
                self.notify(f"Allow key: {allow_key_label(current)} · /allowkey <{choices}> or F4")
            else:
                key = normalize_allow_key(arg, strict=True)
                self.store.configure("allow_key", key)
                self.notify(f"Allow key · {allow_key_label(key)}")
        elif cmd == "/suspend":
            if self.engine.suspend is None:
                raise ValueError("This terminal cannot suspend Wranglr.")
            key = arg.lstrip("@").lower() if arg else project.lead
            provider = self.engine.providers.get(key)
            if provider is None or not provider.installed:
                raise ValueError(f"Provider @{key} is unavailable.")
            selected_model = self.engine.models.get(key) or provider.model
            argv = interactive_argv(provider, project.path, model=selected_model)
            if not argv:
                raise ValueError(f"{provider.label} has no interactive terminal command.")
            banner = f"── Wranglr suspended for @{key} ({provider.label}) · exit CLI to return ──"

            async def _run_suspend():
                try:
                    code = await self.engine.suspend_interactive(project, key, argv, project.path, banner)
                    if code is None:
                        self.notify(f"Could not suspend TUI for @{key}.")
                    else:
                        self.notify(f"Returned from @{key} (exit {code}).")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.notify(f"Suspend failed for @{key}: {exc}")
                finally:
                    self.refresh(project)

            task = asyncio.create_task(_run_suspend())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        elif cmd == "/auto":
            if arg == "off":
                self.auto.pop(project.path, None)
                self.notify("Autonomy off. Current work can finish.")
            elif not arg:
                selected = self.auto.get(project.path, [])
                self.panel("Autonomy", ("Remaining approved items\n" + "\n".join(selected)
                           if project.path in self.auto else "Off") +
                           "\n\n/auto N approves the first N open items (1–6). /auto off stops after this item.\n\n"
                           + "\n".join(t.text for t in project.todos if not t.done))
            else:
                if self.busy(project) or project.queue:
                    raise ValueError("Finish or clear current work and queue before starting autonomy.")
                self.check(project)
                if not re.fullmatch(r"[1-6]", arg):
                    raise ValueError(f"Use /auto 1 through /auto {MAX_AUTO} or /auto off.")
                items = [t.text for t in project.todos if not t.done][:int(arg)]
                if not items:
                    raise ValueError("No open project to-dos.")
                try:
                    cp = checkpoints.create(project.path, f"before-auto-{len(items)}")
                    self.notify(f"Saved safety checkpoint {cp.oid} before autonomy.")
                except ValueError:
                    pass
                self.auto[project.path] = items
                self._next_item(project)
        elif cmd == "/review":
            if arg in ("on", "off"):
                project.review = arg == "on"
                self.store.visit(project)
                self.notify("Independent review " + arg)
            elif arg:
                self.start(project, arg, review=True)
            else:
                state = "on" if repo_config.effective_review(project) else "off"
                self.notify(f"Review {state} · /review on|off or /review task")
        elif cmd == "/remember":
            require(arg, "/remember fact or decision")
            if len(arg) > 500 or len(project.memory) >= 24:
                raise ValueError("Use up to 24 notes of 500 characters each. See /memory.")
            if arg not in project.memory:
                project.memory.append(arg)
                self.store.visit(project)
            self.notify("Pinned to project memory.")
        elif cmd == "/forget":
            if not arg.isdigit() or not 1 <= int(arg) <= len(project.memory):
                raise ValueError("Use /forget N with a pin number from /memory.")
            project.memory.pop(int(arg) - 1)
            self.engine.sessions.reset(project.path)
            self.store.visit(project)
            self.notify("Pin removed from future project context.")
        elif cmd in ("/hire", "/fire"):
            if self.busy(project):
                raise ValueError("Finish active work before editing the team.")
            if cmd == "/hire":
                parts = arg.split(maxsplit=2)
                if len(parts) != 3:
                    raise ValueError("Usage: /hire name provider role")
                specialists.hire(project, parts[0], parts[1].lstrip("@"), parts[2], self.engine.available)
            else:
                specialists.fire(project, arg)
            self.engine.sessions.reset(project.path)
            self.store.visit(project)
            self.panel("Specialists", specialists.describe(project))
        elif cmd in ("/diff", "/nvim"):
            path = project.path
            if arg:
                turn, index = target(project, arg, active=False)
                if not index.isdigit() or not 1 <= int(index) <= len(turn.assignments):
                    raise ValueError("Use /diff #run N with a 1-based assignment number.")
                worker = turn.assignments[int(index) - 1]
                if not worker.worktree:
                    raise ValueError("No retained worktree for that assignment.")
                path = Path(worker.worktree)
            view = diffview.snapshot(path)
            if cmd == "/nvim":
                self.nvim(view)
            else:
                self.panel(f"Diff · {path.name}", view)
        elif cmd in ("/apply", "/discard"):
            if self.busy(project):
                raise ValueError(f"Stop active work before running {cmd}.")
            turn, index = target(project, require(arg, f"{cmd} #run N"), active=False)
            if not index.isdigit() or not 1 <= int(index) <= len(turn.assignments):
                raise ValueError(f"Use {cmd} #run N with a 1-based assignment number.")
            worker = turn.assignments[int(index) - 1]
            if not worker.worktree:
                raise ValueError("No retained worktree for that assignment.")
            wt_path = Path(worker.worktree)
            msg = (worktrees.apply_worktree(project.path, wt_path) if cmd == "/apply"
                   else worktrees.discard_worktree(project.path, wt_path))
            worker.worktree = ""
            self.store.save(project, turn)
            self.notify(msg)
        elif cmd == "/checkpoint":
            cp = checkpoints.create(project.path, arg or "manual")
            self.notify(f"Saved checkpoint {cp.oid} ({cp.label}).")
        elif cmd == "/rollback":
            if self.busy(project):
                raise ValueError("Stop active runs before rolling back files.")
            idx = 1
            if arg:
                if not arg.isdigit() or int(arg) < 1:
                    raise ValueError("Usage: /rollback [N]")
                idx = int(arg)
            msg = checkpoints.rollback(project.path, idx)
            self.notify(msg)
        elif cmd == "/search":
            self.panel(f"Search · {arg[:40]}", journal.search(project, require(arg, "/search query")))
        elif cmd == "/export":
            out_path = journal.export_markdown(
                project,
                arg or "devlog",
                stats_text=economics.stats(project, self.engine.providers),
                team_text=specialists.describe(project),
            )
            rel = out_path.relative_to(project.path.resolve())
            self.notify(f"Exported Markdown to {rel}")
        elif cmd == "/connect":
            self._connect_provider(project, arg)
        elif cmd == "/disconnect":
            self._disconnect_provider(project, arg)
        elif cmd == "/models":
            self._models_command(project, arg)
        elif cmd == "/model":
            self._switch_model(project, arg)
        elif cmd == "/tailnet":
            if not arg or arg.lower() == "scan" or arg.lower().startswith("scan "):
                _, _, filt = arg.partition(" ")
                self._scan_tailnet(filt.strip())
            elif arg.lower().startswith("add "):
                self._connect_provider(project, arg[4:].strip())
            else:
                raise ValueError("Usage: /tailnet [scan [peer] | add name url [model|-] [key|ENV]]")
        elif cmd == "/help":
            self.panel("Wranglr commands", HELP)
        elif cmd in ("/runs", "/memory", "/devlog", "/team", "/stats", "/config", "/worktrees", "/checkpoints"):
            title, render = {
                "/runs": ("Runs", runs),
                "/memory": ("Project memory", journal.memory),
                "/devlog": ("Devlog", journal.devlog),
                "/team": ("Specialists", specialists.describe),
                "/stats": ("Agent usage", lambda p: economics.stats(p, self.engine.providers)),
                "/config": ("Configuration", lambda p: repo_config.describe(p, self.engine.providers)),
                "/worktrees": ("Worker checkouts", worktrees.describe_all),
                "/checkpoints": ("Safety checkpoints", lambda p: checkpoints.describe(p.path)),
            }[cmd]
            self.panel(title, render(project))
        else:
            raise ValueError("Unknown command. See /help or use // for a literal slash.")
        self.refresh(project)

    async def close(self):
        self.closing = True
        tasks = [*self.tasks.values(), *self._bg_tasks]
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.engine.sessions.close()
