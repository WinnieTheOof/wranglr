"""Project navigation, composer and live swarm monitor."""

import asyncio
from functools import partial
from pathlib import Path

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalGroup, VerticalScroll
from textual.widgets import Static, TextArea
from textual.widgets.option_list import Option

from .engine import Engine, SKILL, Runner
from .providers import Provider, run_cli
from .state import Job, Project, Store, Turn
from .widgets import (
    COLORS, DIM, ICE, MINT, MUTED, PAPER, PEACH, RED, AddProject, Approval, Composer,
    Details, JobView, Link, Picker, Transcript, details, shorten, status_line,
)


class Projects(VerticalScroll):
    def compose(self):
        for project in self.app.projects:
            selected = project is self.app.current
            glyph, color = ("◆", PEACH) if selected else ("◇", DIM)
            if project.active:
                glyph, color = "●", MINT
            elif project.path in self.app.unread:
                glyph, color = "●", ICE
            name = project.name
            if len(name) > 18:
                name = name[:17] + "…"
            line = Text.assemble((glyph + " ", color), (name, "bold " + PAPER if selected else MUTED))
            if project.draft and not selected:
                line.append(" *", PEACH)
            link = Link(line, partial(self.app.select, project), classes="project")
            link.set_class(selected, "current")
            link.tooltip = shorten(project.path)
            yield link


class Swarm(VerticalScroll):
    def compose(self):
        project = self.app.current
        yield Link(Text.assemble(("◆ ", PEACH), (self.app.label(project.lead), "bold " + PAPER)),
                   self.app.action_provider, id="root-agent")
        yield Static("  Orchestrator", id="root-role")
        turn = project.turns[-1] if project.turns else None
        if not turn or not turn.jobs:
            message = "Waiting for assignments" if project.active else "No delegated tasks"
            yield Static(Text.assemble(("╰─ ", DIM), (message, MUTED)), id="idle")
            return
        if turn.lead != project.lead:
            yield Static(Text(f"Last run · {self.app.label(turn.lead)}", MUTED))
        for index, job in enumerate(turn.jobs):
            yield JobView(turn, job, index == len(turn.jobs) - 1)


class Rookery(App):
    TITLE = "Rookery"
    CSS_PATH = "rookery.tcss"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        ("ctrl+n", "add", "Add project"),
        ("ctrl+o", "projects", "Projects"),
        ("ctrl+p", "provider", "Orchestrator"),
        ("ctrl+g", "swarm", "Swarm"),
        ("ctrl+b", "panels", "Panels"),
        ("f1", "guide", "Guide"),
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
        self.engine = Engine(providers, self.changed, self.approve, runner)
        self.projects = self.store.projects()
        self.current = self.project(path or (self.projects[0].path if self.projects else Path.cwd()))
        self.store.visit(self.current)
        self.running: dict[Path, asyncio.Task] = {}
        self.unread: set[Path] = set()
        self.approvals = asyncio.Lock()
        self.hide_panels = False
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
                yield Static(Text.assemble(("◥◣ ", PEACH), ("Rookery", "bold " + PAPER)), id="logo")
                with Horizontal(classes="section"):
                    yield Static("PROJECTS")
                    yield Link("+  ^N", self.action_add, id="add")
                self.project_list = Projects(id="projects")
                yield self.project_list
                yield Link("＋ Open project", self.action_add, id="open")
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
                with VerticalGroup(id="roster"):
                    yield Static("PROVIDERS", classes="section")
                    for key, provider in self.providers.items():
                        mark = "● " if provider.command else "○ "
                        color = COLORS.get(key, ICE) if provider.command else DIM
                        row = Text.assemble((mark, color), (provider.label + "  ", PAPER),
                                            ("@" + key if provider.command else "missing", MUTED))
                        yield Link(row, partial(self.mention, key), classes="provider-row")
        with Horizontal(id="bar"):
            if self.demo:
                yield Static(" DEMO ", id="demo")
            for key, label, action in [
                ("^O", "Projects", self.action_projects), ("^N", "Open", self.action_add),
                ("^P", "Lead", self.action_provider), ("^G", "Swarm", self.action_swarm),
                ("^J", "New line", self.new_line), ("F1", "Help", self.action_guide),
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

    def check_action(self, action, parameters):
        if len(self.screen_stack) > 1 and action not in ("quit", "help_quit"):
            return False
        return True

    def on_resize(self, event: events.Resize):
        self.resize_panels(event.size)

    def resize_panels(self, size=None):
        width, height = size or self.size
        self.set_class(width < 81 or self.hide_panels, "no-left")
        self.set_class(width < 108 or self.hide_panels, "no-right")
        self.set_class(width < 89, "compact")
        self.set_class(width < 62, "tiny")
        self.set_class(height < 29, "short")
        self.set_class(height < 20, "flat")

    def action_panels(self):
        self.hide_panels = not self.hide_panels
        self.resize_panels()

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
            self.redraw()
        self.editor.focus()

    def redraw(self):
        self.project_list.refresh(recompose=True)
        self.team.refresh(recompose=True)
        self.chat.refresh(recompose=True)
        self.update_header()
        self.call_after_refresh(self.chat.anchor)
        self.call_after_refresh(self.reveal_current)

    def reveal_current(self):
        for link in self.project_list.query(".current"):
            link.scroll_visible(animate=False)

    def update_header(self):
        project = self.current
        self.location.update(Text.assemble((project.name + "  ▾", "bold " + PAPER),
                                           ("\n" + shorten(project.path), MUTED)))
        color = COLORS.get(project.lead, ICE)
        self.provider_button.update(Text.assemble(("◆ ", color),
                                                  (self.label(project.lead) + " ▾", PAPER)))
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
        count = len(turn.jobs) if turn else 0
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
                self.update_header()
                self.team.refresh(recompose=True)
                self.tick()
        elif turn.ended:
            self.unread.add(project.path)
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
                self.editor.focus()
        start = keys.index(self.current.lead) if self.current.lead in keys else 0
        self.push_screen(Picker("Choose orchestrator", options, start,
                                "The selected provider receives recent chat history on the next turn."),
                         choose)

    def action_swarm(self):
        if self.current.turns:
            self.inspect_turn(self.current.turns[-1])
        else:
            self.notify("Delegated tasks appear here once they start.")

    def inspect_turn(self, turn):
        if turn.jobs:
            self.push_screen(details(turn, turn.jobs))
        else:
            self.notify(f"{self.label(turn.lead)} · {turn.status} · no delegated tasks")

    def show_skill(self):
        self.push_screen(Details("Brief replies  ·  active", Text(SKILL)))

    def action_guide(self):
        guide = Text("One thread per directory. Choose a lead with Ctrl+P.\n\n")
        guide.append("Describe the goal in normal language. ", "bold " + PEACH)
        guide.append("An @mention allows that worker provider for this turn. You'll be asked "
                     "before routing to any other provider. Workers share the project directory. "
                     "Use trusted projects only.\n\n")
        for keys, label in [
            ("Ctrl+O / N", "Switch / open project"), ("Ctrl+P", "Choose orchestrator"),
            ("Ctrl+G", "Inspect this swarm"), ("Ctrl+B", "Toggle sidebars"),
            ("PgUp / Dn", "Scroll chat"), ("Ctrl+J", "New line"), ("Enter", "Send"),
            ("Ctrl+X", "Stop this run"), ("Ctrl+Q", "Stop all runs and quit"),
        ]:
            guide.append(keys.ljust(14), MINT).append(label + "\n")
        self.push_screen(Details("Rookery  ·  Shortcuts", guide))

    def example(self, request: str):
        if not self.editor.text.strip():
            self.editor.load_text(request)
            self.editor.move_cursor(self.editor.document.end)
        self.editor.focus()

    def mention(self, key: str):
        if key not in self.engine.available:
            self.notify("Provider CLI unavailable.", severity="warning")
            return
        prefix = self.editor.document.get_text_range((0, 0), self.editor.cursor_location)
        space = " " if prefix and not prefix[-1].isspace() else ""
        self.editor.paste_text(f"{space}@{key} ")

    def new_line(self):
        self.editor.paste_text("\n")

    @on(TextArea.Changed)
    def grow(self):
        self.editor.styles.height = min(5, max(2, self.editor.wrapped_document.height))

    async def approve(self, project: Project, jobs: list[Job]) -> bool:
        async with self.approvals:
            result = asyncio.get_running_loop().create_future()
            def resolve(choice):
                if not result.done():
                    result.set_result(bool(choice))
            await self.push_screen(Approval(project, jobs), resolve)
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
        self.editor.focus()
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
