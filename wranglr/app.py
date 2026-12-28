"""Project navigation, composer and live swarm monitor."""

import asyncio
from pathlib import Path

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalGroup
from textual.widgets import Static, TextArea
from textual.widgets.option_list import Option

from .engine import Engine, MAX_BATCH, SKILL, Runner
from .providers import Provider, run_cli
from .state import Job, Project, Store, Turn
from .swarm import Projects, ProviderRow, Swarm
from .usage import LOW, Usage, Window, read_usage
from .widgets import (
    COLORS, DIM, ICE, MINT, MUTED, PAPER, PEACH, RED, AddProject, Approval, Composer,
    Activity, Details, EditTodo, Handoff, JobView, Link, Picker, Transcript, shorten, status_line,
)


class Wranglr(App):
    TITLE = "Wranglr"
    CSS_PATH = "wranglr.tcss"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        ("ctrl+n", "add", "Add project"),
        Binding("ctrl+t", "todo", "Add to-do", priority=True),
        ("ctrl+o", "projects", "Projects"),
        ("ctrl+p", "provider", "Orchestrator"),
        ("ctrl+g", "swarm", "Swarm"),
        ("ctrl+b", "panels", "Panels"),
        ("f1", "guide", "Guide"),
        ("f2", "toggle('left')", "Projects pane"),
        ("f3", "toggle('right')", "Swarm pane"),
        ("f4", "settings", "Settings"),
        ("f5", "usage", "Refresh usage"),
        ("ctrl+r", "roster", "Worker roster"),
        Binding("tab", "cycle(1)", "Next column", priority=True),
        Binding("shift+tab", "cycle(-1)", "Previous column", priority=True),
        Binding("ctrl+x", "stop", "Stop", priority=True),
        Binding("pageup", "scroll(-1)", "Earlier", priority=True),
        Binding("pagedown", "scroll(1)", "Later", priority=True),
    ]

    def __init__(self, store: Store, providers: dict[str, Provider], path: Path | None = None,
                 *, runner: Runner = run_cli, demo: bool = False):
        super().__init__()
        self.store = store
        self.providers = providers
        self.demo = demo
        self.engine = Engine(providers, self.changed, self.approve, runner, self.authorize)
        self.polling = False
        self.projects = self.store.projects()
        self.current = self.project(path or (self.projects[0].path if self.projects else Path.cwd()))
        self.store.visit(self.current)
        self.running: dict[Path, asyncio.Task] = {}
        self.unread: set[Path] = set()
        self.approvals = asyncio.Lock()
        self.hidden = set()
        self.reveal = None
        self.gamify = self.store.setting("xp", False)
        self.closing = False

    def project(self, path: Path) -> Project:
        for project in self.projects:
            if project.path == path:
                return project
        project = Project(path, next(iter(self.engine.available), "codex"))
        self.projects.append(project)
        return project

    def label(self, key: str) -> str:
        return self.providers[key].label if key in self.providers else key

    def compose(self) -> ComposeResult:
        with Horizontal(id="workspace"):
            with Vertical(id="left"):
                yield Link(Text.assemble(("◥◣ ", PEACH), ("Wranglr", "bold " + PAPER)),
                           lambda: self.action_toggle("left"), id="logo")
                with Horizontal(classes="section"):
                    self.todo_header = Link("", self.action_todo)
                    yield self.todo_header
                    yield Link("+  ^T", self.action_todo, id="add")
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
                with Vertical(id="compose"):
                    self.editor = Composer(placeholder="Message the orchestrator…",
                                           highlight_cursor_line=False, id="editor")
                    yield self.editor
                    with Horizontal(id="actions"):
                        self.provider_button = Link("", self.action_provider, id="provider")
                        yield self.provider_button
                        yield Link("·  Brief replies", self.show_skill, id="skill")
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
            if self.demo:
                yield Static(" DEMO ", id="demo")
            for key, label, action in [
                ("Tab", "Focus", lambda: self.action_cycle(1)),
                ("F2", "Projects", lambda: self.action_toggle("left")),
                ("F3", "Swarm", lambda: self.action_toggle("right")),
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
        self.chat.anchor()
        self.set_interval(0.15, self.tick)
        if not self.demo and self.store.directory:
            self.action_usage()
            self.set_interval(180, self.action_usage)
            self.set_interval(15, self.sync_roster)

    def action_usage(self):
        if self.demo:
            remaining = self.engine.usage["codex"].remaining()[0]
            value = {18: 4, 4: 0}.get(remaining, 18)
            self.engine.usage["codex"] = Usage(Window(value), Window(62), "Simulated Codex")
            self.sync_roster()
            return
        if self.polling or self.store.directory is None:
            return
        self.polling = True
        self.run_worker(self.poll_usage())

    async def poll_usage(self):
        async def poll(key: str, provider: Provider):
            if not provider.command or not provider.streaming:
                return
            try:
                snapshot = await read_usage(key, provider.command[0], self.store.directory)
            except (OSError, EOFError, ValueError, TypeError, KeyError, AttributeError):
                return
            old = self.engine.usage.get(key)
            if snapshot and (not old or snapshot.checked >= old.checked):
                self.engine.usage[key] = snapshot
                self.sync_roster()

        try:
            await asyncio.gather(*(poll(k, p) for k, p in self.providers.items()))
        finally:
            self.polling = False

    def sync_roster(self):
        project = self.current
        running = set()
        if project.active:
            turn = project.turns[-1]
            if turn.status in ("planning", "synthesizing"):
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
        self.reveal = None
        self.resize_panels()
        self.editor.focus()

    def focus_column(self, side: str):
        self.reveal = side
        self.resize_panels()
        column = self.project_list if side == "left" else self.team
        if side == "left":
            column.cursor = self.project_list.initial_row()
        column.focus()
        self.call_after_refresh(column.highlight)

    def action_cycle(self, step: int):
        columns = [self.project_list, self.editor, self.team]
        index = columns.index(self.focused) if self.focused in columns else 1
        target = columns[(index + step) % 3]
        if target is self.editor:
            self.focus_chat()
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
            elif index == 3 and not project.active and not self.demo:
                project.isolate = not project.isolate
                self.store.visit(project)
                self.notify("Isolate workers " + ("on" if project.isolate else "off"))
        state = "On" if self.gamify else "Off"
        mode = self.current.handoff.replace("to:", "auto → ")
        refresh = "Simulate Codex usage" if self.demo else "Refresh usage"
        items = [Option(f"Swarm XP            {state}"), Option(f"Quota handoffs      {mode}"),
                 Option(f"{refresh}    F5"),
                 Option(f"Isolate workers     {'On' if project.isolate else 'Off'}",
                        disabled=project.active or self.demo)]
        isolation_note = ("Isolation requires a real project." if self.demo else
                          "Isolated workers use clean Git worktrees. Edits stay there for review.")
        self.push_screen(Picker("Settings", items, note=(
            "Each successful delegated turn earns 10 XP. A level takes 50 XP. "
            "Handoffs and isolation are saved per project. " + isolation_note)), choose)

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
            self.project_list.scroll_home(animate=False)
            self.redraw()
        self.focus_chat()

    def redraw(self):
        self.project_list.refresh(recompose=True)
        self.team.refresh(recompose=True)
        self.chat.refresh(recompose=True)
        self.update_header()
        self.call_after_refresh(self.chat.anchor)

    def update_header(self):
        project = self.current
        self.update_todo_header()
        self.location.update(Text.assemble((project.name + "  ▾", "bold " + PAPER),
                                           ("\n" + shorten(project.path), MUTED)))
        lead = project.turns[-1].lead if project.active else project.lead
        color = COLORS.get(lead, ICE)
        self.provider_button.update(Text.assemble(("◆ ", color),
                                                  (self.label(lead) + " ▾", PAPER)))
        if project.active:
            self.send_button.update(Text(" ■  Stop  ^X ", "bold " + RED))
        else:
            self.send_button.update(Text(" Send  ↵ ", "bold #15161e on " + PEACH))
        turn = project.turns[-1] if project.turns else None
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
        self.swarm_header.update(Text.assemble(("Swarm", "bold " + PAPER),
                                                (f"  {count}", MUTED), ("   ^G", DIM)))

    def tick(self):
        if not self.current.active:
            return
        turn = self.current.turns[-1]
        self.badge.update(status_line(turn))
        for widget in self.chat.query("#progress"):
            widget.update(self.chat.progress(turn))
        for view in self.team.query(JobView):
            view.tick()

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
        elif turn.ended:
            self.unread.add(project.path)
            self.project_list.refresh(recompose=True)

    def update_todo_header(self):
        items = self.current.todos
        line = Text("TO-DO", MUTED)
        if items:
            done = sum(item.done for item in items)
            line.append(f"  {done}/{len(items)}", MINT if done == len(items) else DIM)
        self.todo_header.update(line)

    def action_todo(self):
        self.edit_todo(-1)

    def edit_todo(self, index: int):
        def finish(result):
            if result:
                action, text = result
                if action == "delete":
                    self.delete_todo(index)
                else:
                    self.change_todo(action, index, text)
        initial = self.current.todos[index].text if index >= 0 else ""
        self.push_screen(EditTodo(initial), finish)

    def delete_todo(self, index: int):
        def confirm(choice):
            if choice == 1:
                self.change_todo("delete", index)
        self.push_screen(Picker("Delete to-do?", [Option("Keep"), Option("Delete")],
                                note=self.current.todos[index].text), confirm)

    def change_todo(self, action, index, text=""):
        self.current.update_todo(action, index, text)
        self.store.visit(self.current)
        self.update_todo_header()
        n = len(self.current.todos)
        self.project_list.cursor = n - 1 if action == "add" else max(0, min(index, n - 1))
        self.project_list.refresh(recompose=True)

    def action_projects(self):
        items = [Option(Text.assemble((p.name, "bold " + PAPER),
                                     ("   " + shorten(p.path), MUTED))) for p in self.projects]
        items.append(Option("+ Open project"))
        def choose(index):
            if index == len(self.projects):
                self.action_add()
            elif index is not None:
                self.select(self.projects[index])
        self.push_screen(Picker("Projects", items, self.projects.index(self.current)), choose)

    def action_add(self):
        def choose(path):
            if path:
                self.select(self.project(path))
        self.push_screen(AddProject(self.current.path.parent), choose)

    def action_provider(self):
        if self.current.active:
            self.notify("Stop this run before changing orchestrators.")
            return
        keys = list(self.providers)
        options = []
        for key, provider in self.providers.items():
            color = COLORS.get(key, ICE)
            suffix = "  ✓" if self.current.lead == key else ""
            detail = "@" + key if provider.command else "CLI unavailable"
            line = Text.assemble(("◆  ", color), (provider.label, "bold " + PAPER),
                                 ("   " + detail, MUTED), (suffix, MINT))
            options.append(Option(line, disabled=not provider.command))
        def choose(index):
            if index is not None:
                self.current.lead = keys[index]
                self.store.visit(self.current)
                self.redraw()
                self.focus_chat()
        start = keys.index(self.current.lead) if self.current.lead in keys else 0
        self.push_screen(Picker("Choose orchestrator", options, start,
                                "The selected provider receives recent chat history on the next turn."),
                         choose)

    def action_swarm(self):
        if self.current.turns:
            self.inspect_turn(self.current.turns[-1])
        else:
            self.notify("Delegated tasks appear here once they start.")

    def inspect_turn(self, turn, job=None):
        self.push_screen(Activity(turn, job))

    def show_skill(self):
        self.push_screen(Details("Brief replies  ·  active", Text(SKILL)))

    def action_guide(self):
        guide = Text("One thread per directory. F4 enables isolated worker worktrees.\n\n")
        guide.append("Choose workers in the right column. ", "bold " + PEACH)
        guide.append("Click or Space toggles a provider. −/+ set parallel slots. "
                     "An @mention enables that provider for one turn. For instant dispatch, "
                     "write one @provider: task per line.\n\n")
        for keys, label in [
            ("Tab / Shift+Tab", "Cycle columns"), ("Esc", "Return to chat"),
            ("↑↓ / k j", "Move through a sidebar"), ("Enter", "Open selected item or send"),
            ("← → / h l", "Fold or expand a branch"), ("Space", "Toggle branch or worker"),
            ("F2 / F3", "Projects / swarm sidebar"), ("F4", "Settings and quota handoffs"),
            ("F5", "Refresh 5h / 7d remaining. — means unknown."),
            ("Ctrl+O / N", "Switch / open project"), ("Ctrl+P", "Choose orchestrator"),
            ("Ctrl+T", "Add a project to-do"),
            ("Space / e / d", "Toggle, edit or delete the selected to-do"),
            ("Ctrl+R", "Worker roster"), ("Ctrl+G", "Activity. Tab through agents to ask a lead."),
            ("Ctrl+B", "Toggle both sidebars"), ("PgUp / Dn", "Scroll chat"),
            ("Ctrl+J", "New line"), ("Ctrl+X", "Stop this run"), ("Ctrl+Q", "Stop all runs and quit"),
        ]:
            guide.append(keys.ljust(18), MINT).append(label + "\n")
        self.push_screen(Details("Wranglr  ·  Shortcuts", guide))

    def example(self, request: str):
        if not self.editor.text.strip():
            self.editor.load_text(request)
            self.editor.move_cursor(self.editor.document.end)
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
        self.editor.styles.height = min(5, max(2, self.editor.wrapped_document.height))

    async def approve(self, project: Project, jobs: list[Job]) -> bool:
        return await self.confirm_turn(Approval(project, jobs))

    async def authorize(self, project, source, target, reason):
        return await self.confirm_turn(Handoff(project, source, target, reason))

    async def confirm_turn(self, dialog):
        async with self.approvals:
            result = asyncio.get_running_loop().create_future()
            def resolve(choice):
                if not result.done():
                    result.set_result(bool(choice))
            await self.push_screen(dialog, resolve)
            return await result

    def send_or_stop(self):
        if self.current.active:
            self.action_stop()
        else:
            self.submit()

    def submit(self):
        project = self.current
        request = self.editor.text.strip()
        if not request:
            return
        if project.active:
            self.notify("Still working. Your draft will stay here.")
            return
        if project.lead not in self.engine.available:
            self.action_provider()
            return
        if not self.demo and not project.path.is_dir():
            self.notify("Project directory missing. Open another with Ctrl+N.", severity="error")
            return
        turn = Turn(request, project.lead)
        project.turns.append(turn)
        project.draft = ""
        self.editor.load_text("")
        self.focus_chat()
        self.store.save(project, turn)
        self.redraw()
        self.running[project.path] = asyncio.create_task(self.run_turn(project, turn))

    async def run_turn(self, project, turn):
        try:
            await self.engine.execute(project, turn)
        except Exception as exc:
            turn.stop(f"Run failed: {exc}", "failed")
            self.changed(project, turn)
        finally:
            self.running.pop(project.path, None)

    def action_stop(self):
        task = self.running.get(self.current.path)
        if task and not task.cancelling():
            task.cancel()
        elif not task:
            self.editor.action_cut()

    async def on_unmount(self):
        self.closing = True
        tasks = list(self.running.values())
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
