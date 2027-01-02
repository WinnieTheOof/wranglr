"""Project navigation, composer and live swarm monitor."""

import asyncio
import subprocess
from pathlib import Path

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalGroup
from textual.widgets import Static, TextArea
from textual.widgets.option_list import Option

from .control import COMMANDS, Controller, complete_command, suggest_commands
from .diffview import open_nvim
from .engine import Engine, MAX_BATCH, SKILL, Runner
from . import repo_config
from .providers import Provider, run_cli, short_model
from .state import ALLOW_KEYS, Job, Project, Store, Turn, allow_key_label, normalize_allow_key
from .swarm import ProjectTodos, Projects, ProviderRow, Swarm
from .usage import LOW
from .widgets import (
    COLORS, DIM, ICE, MINT, MUTED, PAPER, PEACH, RED, AddProject, Approval, CommandPalette,
    Composer, Activity, Details, EditTodo, Handoff, JobView, Link, Picker, ProjectSwitcher,
    QueueDialog, RunProgress, ToolPermission, Transcript, format_diff, shorten, status_line,
)

CHORD_HINT = "^T: t Project to-dos · a Add project · g Add Today · h Helper · q Queue · Esc Cancel"


class Wranglr(App):
    TITLE = "Wranglr"
    CSS_PATH = "wranglr.tcss"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        ("ctrl+n", "add", "Add project"),
        Binding("ctrl+k", "palette", "Commands", priority=True),
        Binding("ctrl+t", "todo_chord", "To-dos & queue", priority=True),
        ("ctrl+o", "projects", "Projects"),
        ("ctrl+p", "provider", "Orchestrator"),
        ("ctrl+g", "swarm", "Swarm"),
        ("ctrl+b", "panels", "Panels"),
        ("f1", "guide", "Guide"),
        ("f2", "toggle('left')", "Projects pane"),
        ("f3", "toggle('right')", "Swarm pane"),
        ("f4", "settings", "Settings"),
        ("f5", "usage", "Refresh usage"),
        Binding("f6", "toggle_project_todos", "Project to-dos", priority=True),
        Binding("f7", "diff", "Project diff", priority=True),
        ("ctrl+r", "roster", "Worker roster"),
        Binding("tab", "cycle(1)", "Next column", priority=True),
        Binding("shift+tab", "cycle(-1)", "Previous column", priority=True),
        Binding("ctrl+x", "stop", "Stop", priority=True),
        Binding("pageup", "scroll(-1)", "Earlier", priority=True),
        Binding("pagedown", "scroll(1)", "Later", priority=True),
    ]

    def __init__(self, store: Store, providers: dict[str, Provider], path: Path | None = None,
                 *, runner: Runner = run_cli):
        super().__init__()
        self.store = store
        self.providers = providers
        self.engine = Engine(providers, self.changed, self.approve, runner, self.authorize,
                             project_changed=self.project_changed, permit=self.permit_tool,
                             suspend=self.suspend_tui)
        self.polling = False
        self.projects = self.store.projects()
        self.current = self.project(path or (self.projects[0].path if self.projects else Path.cwd()))
        self.store.visit(self.current)
        self.controller = Controller(self.engine, store, refresh=self.refresh_project,
                                     notify=self.notify, panel=self.show_panel, nvim=self.show_diff)
        self.unread: set[Path] = set()
        self.approvals = asyncio.Lock()
        self.hidden = set()
        self.reveal = None
        self.show_project_todos = False
        self.ctrl_t_chord = False
        self._chord_event = None
        self.gamify = self.store.setting("xp", False)
        self.vim_mode = bool(self.store.setting("vim", False))
        self.closing = False

    @property
    def allow_key(self) -> str:
        return normalize_allow_key(self.store.setting("allow_key"))

    def project(self, path: Path) -> Project:
        for project in self.projects:
            if project.path == path:
                return project
        project = Project(path, self.engine.default_lead)
        self.projects.append(project)
        return project

    def label(self, key: str) -> str:
        return self.providers[key].label if key in self.providers else key

    def model_for(self, key: str, explicit: str = "") -> str:
        provider = self.providers.get(key)
        fallback = self.engine.models.get(key) or (provider.model if provider else "")
        return short_model(explicit or fallback)

    def compose(self) -> ComposeResult:
        with Horizontal(id="workspace"):
            with Vertical(id="left"):
                yield Link(Text.assemble(("◥◣ ", PEACH), ("Wranglr", "bold " + PAPER)),
                           lambda: self.action_toggle("left"), id="logo")
                with Horizontal(classes="section", id="today-section"):
                    self.today_header = Link("", self.action_add_global_todo)
                    yield self.today_header
                    helper = Link("Helper", lambda: self.draft_today_helper(-1), id="today-helper")
                    helper.tooltip = "Draft personal-helper prompt for Today (a / Ctrl+T h)"
                    yield helper
                    add_today = Link("+", self.action_add_global_todo, id="add")
                    add_today.tooltip = "Add Today item (+ / Ctrl+T g)"
                    yield add_today
                self.project_list = Projects(id="projects")
                yield self.project_list
                yield Link("+ Open project    ^N", self.action_add, id="open")
            with Vertical(id="center"):
                with Horizontal(id="top"):
                    self.location = Link("", self.action_projects, id="location")
                    yield self.location
                    self.badge = Link("", self.action_swarm, id="badge")
                    yield self.badge
                self.chat = Transcript(id="chat")
                yield self.chat
                with Vertical(id="project-todos-drawer"):
                    with Horizontal(id="project-todos-header"):
                        self.project_todo_header = Link("", self.action_toggle_project_todos,
                                                        id="project-todos-title")
                        yield self.project_todo_header
                        yield Link("+ Add", self.action_add_project_todo, id="project-todos-add")
                        yield Link("× F6", self.action_toggle_project_todos, id="project-todos-close")
                    self.project_todos = ProjectTodos(id="project-todos")
                    yield self.project_todos
                self.question_bar = Link("", self.answer_question, id="question-bar")
                yield self.question_bar
                self.queue_bar = Link("", self.action_queue, id="queue-bar")
                self.queue_bar.tooltip = "Click or press Ctrl+T q to manage queued messages"
                yield self.queue_bar
                self.command_bar = Link("", self.complete_slash, id="command-bar")
                self.command_bar.tooltip = "Tab completes slash command · Ctrl+K opens command palette"
                yield self.command_bar
                with Vertical(id="compose"):
                    self.editor = Composer(placeholder="Message the orchestrator…  /help",
                                           highlight_cursor_line=False,
                                           vim_enabled=self.vim_mode, id="editor")
                    yield self.editor
                    with Horizontal(id="actions"):
                        self.provider_button = Link("", self.action_provider, id="provider")
                        yield self.provider_button
                        yield Link("·  Brief replies", self.show_skill, id="skill")
                        self.vim_badge = Link("", self.editor.toggle_vim_mode, id="vim-mode")
                        self.vim_badge.tooltip = "Vim mode · click to toggle Normal/Insert (F4 to configure)"
                        yield self.vim_badge
                        self.send_button = Link("", self.send_or_stop, id="send")
                        yield self.send_button
            with Vertical(id="right"):
                self.swarm_header = Link("", self.action_swarm, id="swarm-heading")
                yield self.swarm_header
                self.team = Swarm(id="swarm")
                yield self.team
                yield Static("", id="xp")
                with VerticalGroup(id="roster"):
                    yield Link("PROVIDERS   5h   7d    ^R", self.action_roster, classes="section")
                    for key in self.providers:
                        yield ProviderRow(key)
        with Horizontal(id="bar"):
            yield Static(CHORD_HINT, id="chord-hint", markup=False)
            for key, label, action in [
                ("Tab", "Focus", lambda: self.action_cycle(1)),
                ("F2", "Projects", lambda: self.action_toggle("left")),
                ("F3", "Swarm", lambda: self.action_toggle("right")),
                ("F6", "To-dos", self.action_toggle_project_todos),
                ("^T", "Menu", self.action_todo_chord),
                ("^P", "Lead", self.action_provider), ("^R", "Workers", self.action_roster),
                ("F4", "Settings", self.action_settings), ("F1", "Help", self.action_guide),
            ]:
                yield Link(Text.assemble((key, PAPER), (" " + label, MUTED)), action,
                           id="key-" + label.lower().split()[0])
            yield Link(Text.assemble(("^Q", PAPER), (" Quit", MUTED)),
                       self.exit, id="key-quit")

    def on_mount(self):
        self.editor.focus()
        self.resize_panels()
        self.update_header()
        self.grow()
        self.call_after_refresh(self.grow)
        self.chat.anchor()
        self.set_interval(0.15, self.tick)
        if self.store.directory:
            self.action_usage()
            self.set_interval(180, self.action_usage)
            self.set_interval(15, self.sync_roster)

    def action_usage(self):
        if self.polling or self.store.directory is None:
            return
        self.polling = True
        self.run_worker(self.poll_usage())

    async def poll_usage(self):
        try:
            await self.engine.poll_usage(self.store.directory, self.sync_roster)
        finally:
            self.polling = False

    def sync_roster(self):
        project = self.current
        running = set()
        for turn in project.active_turns:
            if turn.status in ("planning", "synthesizing", "reviewing"):
                running.add(turn.lead)
            running.update(job.provider for job in turn.assignments
                           if job.started and not job.ended and job.status != "working")

        def rank(row):
            if not isinstance(row, ProviderRow):
                return (-1, 0)
            key = row.key
            group = (0 if key in running else 1 if key == project.lead else
                     2 if key in project.slots else 3 if key in self.engine.available else 4)
            return group, list(self.providers).index(key)

        roster = self.query_one("#roster")
        rows = list(roster.children)
        if rows != sorted(rows, key=rank):
            choices = self.team.rows()
            cursor = choices[self.team.cursor] if self.team.cursor < len(choices) else None
            roster.sort_children(key=rank)
            if isinstance(cursor, ProviderRow):
                self.team.highlight(self.team.rows().index(cursor))
        for row in roster.query(ProviderRow):
            row.sync(row.key in running)


    def check_action(self, action, parameters):
        if len(self.screen_stack) > 1 and action not in ("quit", "help_quit"):
            return False
        return True

    def on_resize(self, event: events.Resize):
        self.resize_panels(event.size)
        self.grow()
        self.call_after_refresh(self.grow)

    def on_key(self, event: events.Key):
        self.handle_chord_key(event)

    def on_click(self, event: events.Click):
        self.cancel_chord()

    def cancel_chord(self):
        if self.ctrl_t_chord:
            self.ctrl_t_chord = False
            self.set_class(False, "chord")

    def action_todo_chord(self):
        if self.ctrl_t_chord:
            self.cancel_chord()
            self.action_toggle_project_todos()
            return
        self.ctrl_t_chord = True
        self.set_class(True, "chord")
        self.notify(CHORD_HINT)

    def handle_chord_key(self, event: events.Key) -> bool:
        if self._chord_event is event:
            return True
        if not self.ctrl_t_chord or len(self.screen_stack) > 1:
            return False
        self._chord_event = event
        key = event.key
        self.cancel_chord()
        event.prevent_default()
        event.stop()
        if key == "escape":
            return True
        if key in ("t", "T", "ctrl+t"):
            self.action_toggle_project_todos()
        elif key in ("a", "A"):
            self.action_add_project_todo()
        elif key in ("g", "G"):
            self.action_add_global_todo()
        elif key in ("h", "H"):
            self.draft_today_helper(-1)
        elif key in ("q", "Q"):
            self.action_queue()
        return True

    def resize_panels(self, size=None):
        width, height = size or self.size
        left = width >= 81 and "left" not in self.hidden
        right = width >= 108 and "right" not in self.hidden
        if self.reveal == "left":
            left, right = True, right and width >= 108
        elif self.reveal == "right":
            right, left = True, left and width >= 108
        self.set_class(not left, "no-left")
        self.set_class(not right, "no-right")
        self.set_class(width < 66 and bool(self.reveal), "single")
        self.set_class(width < 101, "compact")
        self.set_class(width < 62, "tiny")
        self.set_class(height < 29, "short")
        self.set_class(height < 20, "flat")

    def focus_chat(self):
        self.cancel_chord()
        self.reveal = None
        self.resize_panels()
        self.editor.focus()

    def focus_project_todos(self):
        self.cancel_chord()
        self.reveal = None
        self.resize_panels()
        self.show_project_todos = True
        self.refresh_project_todos()
        self.project_todos.focus()
        self.call_after_refresh(self.project_todos.highlight)

    def focus_column(self, side: str):
        self.cancel_chord()
        self.reveal = side
        self.resize_panels()
        column = self.project_list if side == "left" else self.team
        if side == "left":
            column.cursor = self.project_list.initial_row()
        column.focus()
        self.call_after_refresh(column.highlight)

    def action_cycle(self, step: int):
        if (step > 0 and self.focused is self.editor and self.editor.text.startswith("/")
                and not self.editor.text.startswith("//") and "\n" not in self.editor.text):
            if self.complete_slash():
                return
        self.cancel_chord()
        columns = [self.project_list, self.editor]
        if self.show_project_todos:
            columns.append(self.project_todos)
        columns.append(self.team)
        index = columns.index(self.focused) if self.focused in columns else 1
        target = columns[(index + step) % len(columns)]
        if target is self.editor:
            self.focus_chat()
        elif target is self.project_todos:
            self.focus_project_todos()
        else:
            self.focus_column("left" if target is self.project_list else "right")

    def action_toggle(self, side: str):
        if self.query_one("#" + side).display:
            self.hidden.add(side)
            self.focus_chat()
        else:
            self.hidden.discard(side)
            self.focus_column(side)

    def action_panels(self):
        self.hidden = set() if self.hidden else {"left", "right"}
        self.focus_chat()

    def action_roster(self):
        self.team.cursor = len(self.team.query(Link))
        self.focus_column("right")

    def action_settings(self):
        project = self.current

        def choose(index):
            if index == 0:
                self.gamify = not self.gamify
                self.store.configure("xp", self.gamify)
                self.update_header()
            elif index == 1:
                self.configure_handoffs()
            elif index == 2:
                self.action_usage()
            elif index == 3 and not project.active:
                project.cycle_sessions()
                self.engine.sessions.reset(project.path)
                self.store.visit(project)
                self.notify("Agent sessions · " + project.session_mode.title())
            elif index == 4 and not project.active:
                self.engine.sessions.reset(project.path)
                project.isolate = not project.isolate
                self.store.visit(project)
                self.notify("Isolate workers " + ("on" if project.isolate else "off"))
            elif index == 5:
                project.review = not repo_config.effective_review(project)
                self.store.visit(project)
                self.notify("Independent review " + ("on" if project.review else "off"))
            elif index == 6:
                self.action_diff()
            elif index == 7:
                mode = project.cycle_permissions(repo_config.effective_permissions(project))
                if mode == "ask":
                    self.engine.clear_session_allows(project.path)
                self.store.visit(project)
                self.notify(f"Tool permissions · {mode}")
            elif index == 8:
                self.configure_allow_key()
            elif index == 9:
                self.vim_mode = not self.vim_mode
                self.store.configure("vim", self.vim_mode)
                self.editor.set_vim_enabled(self.vim_mode)
                self.sync_vim_indicator()
                self.notify("Vim mode " + ("on" if self.vim_mode else "off"))
        state = "On" if self.gamify else "Off"
        mode = self.current.handoff.replace("to:", "auto → ")
        refresh = "Refresh usage"
        review_on = repo_config.effective_review(project)
        review_label = "On (repo)" if (review_on and project.review is None) else ("On" if review_on else "Off")
        perm_mode = repo_config.effective_permissions(project)
        perm_label = f"{perm_mode.title()} (repo)" if (project.permissions is None and perm_mode != "ask") else perm_mode.title()
        items = [Option(f"Swarm XP            {state}"), Option(f"Quota handoffs      {mode}"),
                 Option(f"{refresh}    F5"),
                 Option(f"Agent sessions       {project.session_mode.title()}",
                        disabled=project.active),
                 Option(f"Isolate workers     {'On' if project.isolate else 'Off'}",
                        disabled=project.active),
                 Option(f"Peer review         {review_label}"),
                 Option("Project diff        F7"),
                 Option(f"Tool permissions    {perm_label}"),
                 Option(f"Allow key           {allow_key_label(self.allow_key)}"),
                 Option(f"Vim mode            {'On' if self.vim_mode else 'Off'}")]
        isolation_note = "Isolated workers use clean Git worktrees. Edits stay there for review."
        self.push_screen(Picker("Settings", items, note=(
            "Tool permissions: Ask prompts each tool; Workspace auto-allows reads, local edits and safe "
            "commands; Auto allows all sandboxed tools unattended. " + isolation_note)), choose)

    def configure_allow_key(self):
        current = self.allow_key
        keys = [key for key, *_ in ALLOW_KEYS]
        options = [
            Option(Text.assemble(("◆ " if key == current else "  ", PEACH),
                                 (label.ljust(8), "bold " + PAPER),
                                 (" " + desc, MUTED)))
            for key, label, _, desc in ALLOW_KEYS
        ]

        def choose(index):
            if index is not None:
                key = keys[index]
                self.store.configure("allow_key", key)
                self.notify(f"Allow key · {allow_key_label(key)}")

        start = keys.index(current) if current in keys else 0
        self.push_screen(
            Picker("Allow key", options, start,
                   "Key used to allow tool, handoff and delegation prompts. Also available via /allowkey."),
            choose,
        )

    def configure_handoffs(self):
        project = self.current
        if project.active:
            self.notify("Wait for this turn to finish before changing handoffs.")
            return
        modes = {"ask": "Ask once per route each turn", "off": "Off",
                 "auto": "Automatic · enabled providers"}
        for key in project.slots:
            if key in self.engine.available:
                modes["to:" + key] = "Automatic → " + self.label(key)
        def choose(index):
            if index is not None:
                project.handoff = list(modes)[index]
                self.store.visit(project)
                self.notify(modes[project.handoff])
        start = list(modes).index(project.handoff) if project.handoff in modes else 0
        note = (f"At {LOW}% remaining, move leads and critical work. At zero, move any task. "
                "Automatic mode shares assignments, brief context and project access with "
                "enabled backups without asking. Ctrl+R selects providers.")
        self.push_screen(Picker("Quota handoffs", [Option(v) for v in modes.values()], start, note), choose)

    def action_scroll(self, direction: int):
        if direction == -1:
            self.chat.scroll_page_up(animate=False)
        else:
            self.chat.scroll_page_down(animate=False)

    def select(self, project: Project):
        if project is not self.current:
            self.current.draft = self.editor.text
            self.current = project
            self.unread.discard(project.path)
            self.store.visit(project)
            self.editor.load_text(project.draft)
            self.editor.move_cursor(self.editor.document.end)
            self.team.cursor = 0
            self.project_todos.cursor = 0
            self.project_list.scroll_home(animate=False)
            self.redraw()
            self.grow()
            self.call_after_refresh(self.grow)
        self.editor.reset_vim_mode()
        self.focus_chat()

    def redraw(self):
        self.project_list.refresh(recompose=True)
        self.project_todos.refresh(recompose=True)
        self.team.refresh(recompose=True)
        self.chat.refresh(recompose=True)
        self.update_header()
        self.call_after_refresh(self.chat.anchor)

    def update_header(self):
        project = self.current
        self.update_today_header()
        self.update_project_todo_header()
        self.update_queue_bar()
        self.location.update(Text.assemble((project.name + "  ▾", "bold " + PAPER),
                                           ("\n" + shorten(project.path), MUTED)))
        turn = project.current_turn
        lead = turn.lead if turn and not turn.ended else project.lead
        color = COLORS.get(lead, ICE)
        self.provider_button.update(Text.assemble(("◆ ", color),
                                                  (self.label(lead) + " ▾", PAPER)))
        self.update_question_bar()
        self.update_send_button()
        self.sync_vim_indicator()
        if turn:
            self.badge.update(status_line(turn))
        elif project.lead in self.engine.available:
            self.badge.update(Text("● Ready", MINT))
        else:
            self.badge.update(Text("○ Missing CLI", RED))
        self.sync_roster()
        xp = self.query_one("#xp")
        xp.display = self.gamify
        if self.gamify:
            score = 10 * sum(t.status == "done" and bool(t.jobs) for t in project.turns)
            bars = (score % 50) // 10
            xp.update(Text.assemble((f"Lv {1 + score // 50}  ", PEACH),
                                    ("▰" * bars + "▱" * (5 - bars), MINT),
                                    (f"  {score} XP", MUTED)))
        count = len(turn.assignments) if turn else 0
        tag = f" #{turn.id}" if turn and not turn.ended else ""
        self.swarm_header.update(Text.assemble(("Swarm" + tag, "bold " + PAPER),
                                                (f"  {count}", MUTED), ("   ^G", DIM)))

    def pending_question(self) -> Turn | None:
        turn = self.current.current_turn
        if turn and not turn.ended and turn.question:
            return turn
        return next((t for t in self.current.active_turns if t.question), None)

    def update_question_bar(self):
        question = self.pending_question()
        self.question_bar.display = question is not None
        if question:
            hint = f"/answer #{question.id}"
            self.question_bar.update(Text.assemble((hint + "   ", "bold " + PEACH),
                                                   (" ".join(question.question.split()), PAPER)))
            self.question_bar.tooltip = Text(question.question)
            self.editor.placeholder = f"Answer #{question.id}…  /also starts another task"
        elif self.current.active:
            self.editor.placeholder = "Queue a message…  /also  /steer  /help"
        else:
            self.editor.placeholder = "Message the orchestrator…  /help"

    def answer_question(self):
        if turn := self.pending_question():
            self.example(f"/answer #{turn.id} ")

    def sync_vim_indicator(self):
        if not hasattr(self, "vim_badge") or not self.vim_badge.is_mounted:
            return
        enabled = self.vim_mode
        self.vim_badge.display = enabled
        compose = self.query_one("#compose")
        is_normal = enabled and self.editor.vim.mode == "normal"
        compose.set_class(is_normal, "vim-normal")
        self.vim_badge.set_class(is_normal, "normal")
        if enabled:
            label = self.editor.vim.status_label
            style = "bold #15161e on " + ICE if is_normal else "bold " + MINT
            self.vim_badge.update(Text(f" {label} ", style))

    def update_send_button(self):
        if not hasattr(self, "send_button") or not self.send_button.is_mounted:
            return
        text = self.editor.text.strip()
        if self.current.active and not text:
            self.send_button.update(Text(" ■  Stop  ^X ", "bold " + RED))
            return
        action = "Send"
        if text.startswith("/"):
            action = "Run"
        elif self.current.active:
            action = "Answer" if self.pending_question() else "Queue"
        self.send_button.update(Text(f" {action}  ↵ ", "bold #15161e on " + PEACH))

    def update_command_bar(self):
        if not hasattr(self, "command_bar") or not self.command_bar.is_mounted:
            return
        text = self.editor.text
        suggestions = suggest_commands(text, self.current, self.engine.available, limit=4)
        self.command_bar.display = bool(suggestions)
        if suggestions:
            bar = Text()
            for idx, item in enumerate(suggestions):
                if idx:
                    bar.append("  ·  ", DIM)
                bar.append(item["label"], "bold " + PEACH if idx == 0 else ICE)
            bar.append("   Tab ↹  ^K", DIM)
            self.command_bar.update(bar)

    def complete_slash(self) -> bool:
        text = self.editor.text
        completed = complete_command(text, self.current, self.engine.available)
        if completed == text:
            return False
        self.editor.load_text(completed)
        self.editor.cursor_location = (0, len(completed))
        self.current.draft = completed
        self.grow()
        self.focus_chat()
        return True

    def action_palette(self):
        self.cancel_chord()

        def finish(result):
            if not result:
                return
            cmd, takes_arg = result
            if not takes_arg:
                try:
                    self.controller.submit(self.current, cmd)
                except ValueError as exc:
                    self.notify(str(exc), severity="error")
            else:
                self.example(cmd + " ")

        self.push_screen(CommandPalette(COMMANDS), finish)

    def update_queue_bar(self, *, refresh_dialog: bool = True):
        if not hasattr(self, "queue_bar") or not self.queue_bar.is_mounted:
            return
        queue = self.current.queue
        self.queue_bar.display = bool(queue)
        if queue:
            first = " ".join(queue[0].split())
            if len(first) > 60:
                first = first[:59] + "…"
            self.queue_bar.update(Text.assemble(
                (f"Queued ({len(queue)})", "bold " + PEACH),
                ("  ·  " + first, MUTED),
                ("   ^T q", DIM),
            ))
        if refresh_dialog and len(self.screen_stack) > 1 and isinstance(self.screen, QueueDialog):
            self.screen.refresh_queue()

    def project_changed(self, project: Project):
        self.store.visit(project)
        if self.closing:
            return
        if project is self.current:
            self.refresh_project_todos()

    def tick(self):
        self.controller.check_stalls(self.projects)
        if not self.current.active:
            return
        self.badge.update(status_line(self.current.current_turn))
        for widget in self.chat.query(RunProgress):
            widget.update(self.chat.progress(widget.turn))
        for view in self.team.query(JobView):
            view.tick()

    def refresh_project(self, project: Project):
        if self.closing:
            return
        if project is self.current:
            self.redraw()
        else:
            self.project_list.refresh(recompose=True)

    def changed(self, project: Project, turn: Turn):
        self.store.save(project, turn)
        if self.closing:
            return
        if project is self.current:
            if turn.ended:
                self.redraw()
            else:
                if turn.handoff_from and turn.status == "queued":
                    self.chat.refresh(recompose=True)
                self.update_header()
                self.team.refresh(recompose=True)
                self.tick()
        elif turn.ended or turn.question:
            self.unread.add(project.path)
            self.project_list.refresh(recompose=True)

    def update_today_header(self):
        items = self.store.global_todos()
        line = Text("TODAY", MUTED)
        if items:
            done = sum(item.done for item in items)
            line.append(f" {done}/{len(items)}", MINT if done == len(items) else DIM)
        self.today_header.update(line)

    def action_add_global_todo(self):
        self.cancel_chord()
        self.edit_global_todo(-1)

    def edit_global_todo(self, index: int):
        items = self.store.global_todos()
        if index >= len(items):
            return
        def finish(result):
            if result:
                action, text = result
                if action == "delete":
                    self.delete_global_todo(index)
                else:
                    self.change_global_todo(action, index, text)
        initial = items[index].text if index >= 0 else ""
        title = "Edit Today item" if initial else "Add Today item"
        self.push_screen(EditTodo(initial, title, "Global · shared across projects"), finish)

    def delete_global_todo(self, index: int):
        items = self.store.global_todos()
        if not 0 <= index < len(items):
            return
        def confirm(choice):
            if choice == 1:
                self.change_global_todo("delete", index)
        self.push_screen(Picker("Delete Today item?", [Option("Keep"), Option("Delete")],
                                note=items[index].text), confirm)

    def change_global_todo(self, action: str, index: int, text: str = ""):
        items = self.store.update_global_todo(action, index, text)
        self.update_today_header()
        n = len(items)
        if action == "add":
            self.project_list.cursor = n - 1
        elif action == "delete":
            total = n + len(self.projects)
            self.project_list.cursor = max(0, min(index, total - 1))
        else:
            self.project_list.cursor = max(0, min(index, max(0, n - 1)))
        self.project_list.refresh(recompose=True)

    def draft_today_helper(self, selected_index: int = -1):
        self.cancel_chord()
        items = self.store.global_todos()
        if 0 <= selected_index < len(items):
            selected = items[selected_index]
            lines = [f"Help me tackle this Today item:\n- {selected.text}"]
            others = [item.text for i, item in enumerate(items)
                      if i != selected_index and not item.done]
            if others:
                lines.append("Other open Today items:\n" + "\n".join(f"- {t}" for t in others))
            lines.append("Suggest concrete next steps and help me make progress.")
            prompt = "\n\n".join(lines)
        else:
            open_items = [item.text for item in items if not item.done]
            if open_items:
                prompt = (
                    "Help me plan and tackle my Today list:\n"
                    + "\n".join(f"- {t}" for t in open_items)
                    + "\n\nPrioritize these, suggest concrete next steps, and help me get started."
                )
            else:
                prompt = "Help me plan my Today list and decide the highest-priority next steps."
        existing = self.editor.text
        text = f"{existing}\n\n{prompt}" if existing.strip() else prompt
        self.editor.load_text(text)
        self.editor.move_cursor(self.editor.document.end)
        self.current.draft = text
        self.grow()
        self.call_after_refresh(self.grow)
        self.focus_chat()
        self.notify("Drafted Today helper prompt · Enter to send")

    def update_project_todo_header(self):
        drawer = self.query_one("#project-todos-drawer")
        drawer.display = self.show_project_todos
        items = self.current.todos
        line = Text("PROJECT TO-DO", MUTED)
        if items:
            done = sum(item.done for item in items)
            line.append(f"  {done}/{len(items)}", MINT if done == len(items) else DIM)
        self.project_todo_header.update(line)

    def refresh_project_todos(self):
        self.update_project_todo_header()
        self.project_todos.refresh(recompose=True)

    def action_toggle_project_todos(self):
        self.cancel_chord()
        self.show_project_todos = not self.show_project_todos
        self.refresh_project_todos()
        if self.show_project_todos:
            self.project_todos.focus()
            self.call_after_refresh(self.project_todos.highlight)
        elif self.focused is self.project_todos:
            self.focus_chat()

    def action_add_project_todo(self):
        self.cancel_chord()
        self.show_project_todos = True
        self.refresh_project_todos()
        self.edit_project_todo(-1)

    def edit_project_todo(self, index: int):
        if index >= len(self.current.todos):
            return
        def finish(result):
            if result:
                action, text = result
                if action == "delete":
                    self.delete_project_todo(index)
                else:
                    self.change_project_todo(action, index, text)
        initial = self.current.todos[index].text if index >= 0 else ""
        title = "Edit project to-do" if initial else "Add project to-do"
        self.push_screen(EditTodo(initial, title, self.current.name), finish)

    def delete_project_todo(self, index: int):
        if not 0 <= index < len(self.current.todos):
            return
        def confirm(choice):
            if choice == 1:
                self.change_project_todo("delete", index)
        self.push_screen(Picker("Delete project to-do?", [Option("Keep"), Option("Delete")],
                                note=self.current.todos[index].text), confirm)

    def change_project_todo(self, action: str, index: int, text: str = ""):
        self.current.update_todo(action, index, text)
        self.store.visit(self.current)
        n = len(self.current.todos)
        if action == "add":
            self.show_project_todos = True
            self.project_todos.cursor = n - 1
        else:
            self.project_todos.cursor = max(0, min(index, max(0, n - 1)))
        self.refresh_project_todos()

    def action_queue(self):
        self.cancel_chord()
        self.push_screen(QueueDialog(self.current))

    def action_projects(self):
        def choose(result):
            if result == "add":
                self.action_add()
            elif isinstance(result, Project):
                self.select(result)
        self.push_screen(ProjectSwitcher(self.projects, self.current), choose)

    def action_add(self):
        def choose(path):
            if path:
                self.select(self.project(path))
        self.push_screen(
            AddProject(self.current.path, [p.path for p in self.projects]),
            choose,
        )

    def remove_project(self, project: Project):
        if project not in self.projects:
            return
        if project.active or self.controller.busy(project):
            self.notify("Stop this project's active run before removing it.", severity="warning")
            return
        if len(self.projects) <= 1:
            self.notify("Cannot remove the last open project.", severity="warning")
            return

        def confirm(choice):
            if choice != 1 or project not in self.projects:
                return
            if project.active or self.controller.busy(project):
                self.notify("Stop this project's active run before removing it.", severity="warning")
                return
            if len(self.projects) <= 1:
                self.notify("Cannot remove the last open project.", severity="warning")
                return
            index = self.projects.index(project)
            self.engine.sessions.reset(project.path)
            self.engine.clear_session_allows(project.path)
            self.store.remove_project(project.path)
            self.projects.pop(index)
            self.unread.discard(project.path)
            if project is self.current:
                replacement = self.projects[min(index, len(self.projects) - 1)]
                self.select(replacement)
            else:
                todos = len(self.store.global_todos())
                self.project_list.cursor = min(self.project_list.cursor, todos + len(self.projects) - 1)
                self.project_list.refresh(recompose=True)
            self.notify(f"Removed {project.name}.")

        note = (f"{project.name}  ·  {shorten(project.path)}\n"
                "Removes saved thread history from Wranglr. Files on disk are untouched.")
        self.push_screen(Picker("Remove project?", [Option("Keep"), Option("Remove")], note=note), confirm)

    def action_provider(self):
        if self.current.active:
            self.notify("Stop this run before changing orchestrators.")
            return
        keys = list(self.providers)
        options = []
        for key, provider in self.providers.items():
            color = COLORS.get(key, ICE)
            suffix = "  ✓" if self.current.lead == key else ""
            model = self.model_for(key)
            tag = f"@{key} · {model}" if model else f"@{key}"
            detail = tag if provider.installed else f"{tag} · CLI unavailable"
            line = Text.assemble(("◆  ", color), (provider.label, "bold " + PAPER),
                                 ("   " + detail, MUTED), (suffix, MINT))
            options.append(Option(line, disabled=not provider.installed))
        def choose(index):
            if index is not None:
                if keys[index] != self.current.lead:
                    self.engine.sessions.reset(self.current.path)
                self.current.lead = keys[index]
                self.store.visit(self.current)
                self.redraw()
                self.focus_chat()
        start = keys.index(self.current.lead) if self.current.lead in keys else 0
        self.push_screen(Picker("Choose orchestrator", options, start,
                                "The selected provider receives recent chat history on the next turn."),
                         choose)

    def action_swarm(self):
        if turn := self.current.current_turn:
            self.inspect_turn(turn)
        else:
            self.notify("Delegated tasks appear here once they start.")

    def inspect_turn(self, turn, job=None):
        self.push_screen(Activity(turn, job))

    def focus_turn(self, turn: Turn):
        try:
            self.controller.submit(self.current, f"/focus #{turn.id}")
        except ValueError as exc:
            self.notify(str(exc), severity="warning")

    def show_panel(self, title: str, text: str):
        body = format_diff(text) if title.startswith("Diff") or title == "Project diff" else Text(text)
        self.push_screen(Details(title, body))

    def action_diff(self):
        try:
            self.controller.submit(self.current, "/diff")
        except ValueError as exc:
            self.notify(str(exc), severity="warning")

    def show_diff(self, text: str):
        try:
            with self.suspend():
                # Resume Textual even when the editor cannot start.
                try:
                    open_nvim(text)
                    return
                except (ValueError, OSError) as exc:
                    error = str(exc)
        except SuspendNotSupported:
            error = "This terminal cannot suspend Wranglr."
        self.show_panel("Project diff", text)
        self.notify(error, severity="warning")

    def show_skill(self):
        self.push_screen(Details("Brief replies  ·  active", Text(SKILL)))

    def action_guide(self):
        guide = Text("One thread per directory. F4 enables isolated worker worktrees.\n\n")
        guide.append("Choose workers in the right column. ", "bold " + PEACH)
        guide.append("Click or Space toggles a provider. −/+ set parallel slots. "
                     "An @mention enables that provider for one turn. For instant dispatch, "
                     "write one @provider: task per line.\n\n")
        for keys, label in [
            ("/help", "All commands, project memory, team and stats"),
            ("Ctrl+K / Tab", "Command palette / autocomplete slash commands"),
            ("/also task", "Start independent work alongside this run"),
            ("/steer #id note", "Update the lead at its next checkpoint"),
            ("/steer! #id note", "Interrupt and replan immediately"),
            ("/answer #id text", "Reply to a clarification"),
            ("/runs", "List runs and their numbers"),
            ("/focus #id", "Choose a run for the swarm, Ctrl+G and Ctrl+X"),
            ("/auto N", "Start N project to-dos. /auto off pauses."),
            ("/goal task", "Run autonomously until verified complete (/goal off wraps up)"),
            ("/permissions mode", "Set tool permissions: ask, workspace, or auto"),
            ("/suspend [provider]", "Suspend TUI for interactive provider CLI"),
            ("Tab / Shift+Tab", "Cycle columns and open project to-do drawer"),
            ("Esc", "Return to chat, cancel Ctrl+T chord, or close dialog"),
            ("↑↓ / k j", "Move through a sidebar or drawer"),
            ("Enter", "Open selected item, send, or queue while running"),
            ("← → / h l", "Fold or expand a branch"), ("Space", "Toggle item, branch, or worker"),
            ("F2 / F3 / F6", "Projects / swarm sidebar / project to-do drawer"),
            ("F7", "Inspect project Git diff"),
            ("F4", "Settings, handoffs, allow key and Vim mode"),
            (f"{allow_key_label(self.allow_key)} / ^A / Esc", "Allow once, session, or decline (F4 → Allow key)"),
            ("Vim mode (F4)", "Optional Normal/Insert editing in chatbox (Esc, hjkl, w/b/e, d/c/u)"),
            ("F5", "Refresh 5h / 7d remaining. — means unknown."),
            ("Ctrl+O / N", "Switch / open or create project"), ("Ctrl+P", "Choose orchestrator"),
            ("Ctrl+T t / ^T", "Toggle bottom project to-do drawer"),
            ("Ctrl+T a / g", "Add project to-do / add global Today item"),
            ("Ctrl+T h / q", "Draft Today helper prompt / open queued messages"),
            ("a / + / e / d", "Today helper, add, edit or delete; d removes project"),
            ("Queue dialog", "d Delete, c Clear, Enter Send next when idle"),
            ("Ctrl+R", "Worker roster"), ("Ctrl+G", "Activity. Tab through agents to ask a lead."),
            ("Ctrl+B", "Toggle both sidebars"), ("PgUp / Dn", "Scroll chat"),
            ("Ctrl+J", "New line"), ("Ctrl+X", "Stop the focused run"), ("Ctrl+Q", "Stop all runs and quit"),
        ]:
            guide.append(keys.ljust(18), MINT).append(label + "\n")
        self.push_screen(Details("Wranglr  ·  Shortcuts", guide))

    def example(self, request: str):
        if not self.editor.text.strip():
            self.editor.load_text(request)
            self.editor.move_cursor(self.editor.document.end)
            self.grow()
        self.focus_chat()

    def adjust(self, key: str, delta: int | None = None):
        if key not in self.engine.available:
            self.notify("Provider CLI unavailable.", severity="warning")
            return
        if self.current.active:
            self.notify("Wait for this turn to finish before changing workers.")
            return
        slots = self.current.slots.copy()
        value = slots.get(key, 0)
        if delta is None:
            value = 0 if value else 1
        else:
            value = min(MAX_BATCH, max(0, value + delta))
        if value:
            slots[key] = value
        else:
            slots.pop(key, None)
        self.current.roster = slots
        self.store.visit(self.current)
        self.update_header()

    @on(TextArea.Changed)
    def grow(self):
        if not hasattr(self, "editor") or not self.editor.is_mounted:
            return
        minimum = 2 if self.has_class("flat") else 3
        self.editor.styles.height = min(10, max(minimum, self.editor.wrapped_document.height))
        self.update_send_button()
        self.update_command_bar()

    async def approve(self, project: Project, jobs: list[Job]) -> bool:
        return await self.confirm_turn(Approval(project, jobs, allow_key=self.allow_key))

    async def authorize(self, project, source, target, reason):
        return await self.confirm_turn(Handoff(project, source, target, reason, allow_key=self.allow_key))

    async def permit_tool(self, project: Project, provider_key: str, request):
        return await self.confirm_turn(
            ToolPermission(project, provider_key, self.label(provider_key), request, allow_key=self.allow_key)
        )

    async def suspend_tui(self, project: Project, provider_key: str, argv: tuple[str, ...],
                          cwd: Path, banner: str) -> int | None:
        if not argv:
            return None
        try:
            with self.suspend():
                if banner:
                    print(banner, flush=True)
                try:
                    completed = subprocess.run(list(argv), cwd=str(cwd))
                    return completed.returncode
                except OSError as exc:
                    error = f"Could not start {self.label(provider_key)}: {exc}"
        except SuspendNotSupported:
            error = "This terminal cannot suspend Wranglr."
        self.notify(error, severity="warning")
        return None

    async def confirm_turn(self, dialog):
        async with self.approvals:
            result = asyncio.get_running_loop().create_future()
            def resolve(choice):
                if not result.done():
                    result.set_result(choice if isinstance(choice, str) else bool(choice))
            await self.push_screen(dialog, resolve)
            try:
                return await result
            except asyncio.CancelledError:
                if dialog.is_mounted:
                    dialog.dismiss(False)
                raise

    def start_next(self, project: Project) -> bool:
        if project.active or not project.queue:
            return False
        request = project.dequeue()
        try:
            self.controller.start(project, request)
        except ValueError as exc:
            project.queue.insert(0, request)
            self.notify(str(exc), severity="error")
            return False
        self.store.visit(project)
        return True

    def send_or_stop(self):
        if self.current.active and not self.editor.text.strip():
            self.action_stop()
        else:
            self.submit()

    def submit(self):
        project = self.current
        request = self.editor.text.strip()
        if not request:
            return
        try:
            self.controller.submit(project, request)
        except ValueError as exc:
            if not request.startswith("/") and not project.active and project.lead not in self.engine.available:
                self.action_provider()
            else:
                self.notify(str(exc), severity="error")
            return
        project.draft = ""
        self.editor.load_text("")
        self.editor.reset_vim_mode()
        self.grow()
        if len(self.screen_stack) == 1:
            self.focus_chat()

    def action_stop(self):
        if self.current.active:
            try:
                self.controller.stop(self.current)
            except ValueError as exc:
                self.notify(str(exc), severity="warning")
        else:
            self.editor.action_cut()

    async def on_unmount(self):
        self.closing = True
        await self.controller.close()
