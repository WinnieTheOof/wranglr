"""Small interactive pieces shared by the workspace and its dialogs."""

import os
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalGroup, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from .providers import ProviderError
from .state import Job, Turn

PEACH = "#ffb186"
MINT = "#81dbbf"
LILAC = "#bba5ff"
ICE = "#8fc8ff"
PAPER = "#e9ebf2"
MUTED = "#96a1b5"
DIM = "#707d93"
RED = "#ff8796"
COLORS = {"codex": MINT, "claude": PEACH, "agy": LILAC}
STATES = {"done": ("✓", MINT), "failed": ("×", RED), "stopped": ("■", MUTED),
          "queued": ("○", DIM), "partial": ("!", PEACH), "approval": ("?", PEACH)}


def shorten(path: Path) -> str:
    return "~/" + str(path.relative_to(Path.home())) if path.is_relative_to(Path.home()) else str(path)


def elapsed(item: Job | Turn) -> str:
    if not item.started:
        return ""
    t = max(0, int((item.ended or time.time()) - item.started))
    return f"{t // 60}m {t % 60:02}s" if t >= 60 else f"{t}s"


def indicator(status: str) -> tuple[str, str]:
    return STATES.get(status, ("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(time.monotonic() * 8) % 10], PEACH))


def status_line(item: Job | Turn) -> Text:
    glyph, color = indicator(item.status)
    return Text.assemble((glyph, "bold " + color), (" " + item.status.capitalize(), color),
                         ("  " + elapsed(item), DIM))


class Link(Static):
    def __init__(self, text: Text | str, click: Callable, **kwargs):
        super().__init__(text, markup=False, **kwargs)
        self.click = click

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.click()


class Composer(TextArea):
    def on_key(self, event: events.Key) -> None:
        if event.key in ("enter", "ctrl+j", "shift+enter", "alt+enter"):
            event.prevent_default()
            event.stop()
            if event.key == "enter":
                self.app.submit()
            else:
                self.paste_text("\n")

    def paste_text(self, text: str) -> None:
        result = self.replace(text, *self.selection, maintain_selection_offset=False)
        self.move_cursor(result.end_location)
        self.focus()


class Dialog(ModalScreen):
    BINDINGS = [("escape", "close", "Back")]

    def action_close(self):
        self.dismiss(None)


class Picker(Dialog):
    def __init__(self, title: str, items: list[Option], selected: int = 0, note: str = ""):
        super().__init__()
        self.heading, self.items, self.selected, self.note = title, items, selected, note

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.heading, classes="heading")
            yield OptionList(*self.items)
            if self.note:
                yield Static(self.note, classes="note", markup=False)
            yield Static("↑↓  Navigate    Enter  Select    Esc  Back", classes="keys")

    def on_mount(self):
        self.query_one(OptionList).highlighted = self.selected

    @on(OptionList.OptionSelected)
    def selected_option(self, event: OptionList.OptionSelected):
        self.dismiss(event.option_index)


class EditTodo(Dialog):
    def __init__(self, value: str = ""):
        super().__init__()
        self.value = value

    def compose(self):
        with Vertical(classes="dialog"):
            yield Static("Edit to-do" if self.value else "Add to-do", classes="heading")
            yield Input(self.value, placeholder="What needs doing?", select_on_focus=False)
            with Horizontal(classes="keys"):
                yield Link("Enter  Save   ", self.save)
                yield Link("Esc  Back   ", self.action_close)
                if self.value:
                    yield Link(Text("Delete", RED), lambda: self.dismiss(("delete", "")))

    def on_mount(self):
        self.query_one(Input).action_end()

    @on(Input.Submitted)
    def save(self):
        text = self.query_one(Input).value.strip()
        if text:
            self.dismiss(("edit" if self.value else "add", text))
        else:
            self.notify("Enter a to-do.")


class AddProject(Dialog):
    def __init__(self, parent: Path):
        super().__init__()
        self.directory = parent

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Open project", classes="heading")
            yield Input(str(self.directory / "") + os.sep, placeholder="~/Projects/my-app",
                        select_on_focus=False)
            yield Static("Choose a trusted directory. Agents run here.", id="path-note", markup=False)
            yield Static("Tab  Complete path    Enter  Open    Esc  Back", classes="keys")

    def on_mount(self):
        self.query_one(Input).action_end()

    def on_key(self, event: events.Key):
        if event.key == "tab":
            event.prevent_default()
            event.stop()
            field = self.query_one(Input)
            base, part = os.path.split(os.path.expanduser(field.value))
            try:
                matches = sorted(x.name for x in Path(base).iterdir()
                                 if x.name.startswith(part) and x.is_dir())
            except OSError:
                matches = []
            if matches:
                field.value = os.path.join(base, os.path.commonprefix(matches))
                if len(matches) == 1:
                    field.value += os.sep
                field.action_end()
            self.query_one("#path-note").update("   ".join(matches[:6]) or "No matching folder.")

    @on(Input.Submitted)
    def open(self, event: Input.Submitted):
        try:
            path = Path(event.value).expanduser().resolve()
            if event.value.strip() and path.is_dir():
                self.dismiss(path)
                return
        except (ValueError, RuntimeError, OSError):
            pass
        self.query_one("#path-note").update("Enter the path to an existing directory.")


class Details(Dialog):
    def __init__(self, heading: str, body: Text):
        super().__init__()
        self.heading, self.body = heading, body

    def compose(self):
        with Vertical(classes="dialog wide"):
            yield Static(self.heading, classes="heading", markup=False)
            with VerticalScroll():
                yield Static(self.body)
            yield Link("Esc  Close", self.action_close, classes="keys")


class Approval(Dialog):
    # A dialog can arrive while the user is typing in another project.
    BINDINGS = [("ctrl+y", "allow", "Allow")]

    def __init__(self, project, jobs: list[Job]):
        super().__init__()
        self.project, self.jobs = project, jobs

    def compose(self):
        with Vertical(classes="dialog wide"):
            yield Static("Allow another provider?", classes="heading")
            with VerticalScroll():
                yield Static(Text(f"{shorten(self.project.path)}\n\n"
                                  "Allow these providers to work in this directory for this turn?"))
                for job in self.jobs:
                    yield Static(Text.assemble((f"\n@{job.provider}   {job.title}\n", PEACH), job.task))
            with Horizontal(classes="keys"):
                yield Link(" ^Y  Allow turn ", self.action_allow)
                yield Link(" Esc  Decline batch ", self.action_close)

    def action_allow(self):
        self.dismiss(True)


class Handoff(Dialog):
    BINDINGS = [("ctrl+y", "allow", "Allow")]

    def __init__(self, project, source, target, reason):
        super().__init__()
        self.project, self.source, self.target, self.reason = project, source, target, reason

    def compose(self):
        with Vertical(classes="dialog"):
            yield Static("Allow a quota handoff?", classes="heading")
            yield Static(Text.assemble((shorten(self.project.path) + "\n\n", MUTED),
                                       (f"@{self.source} → @{self.target}", PEACH),
                                       (f"   {self.reason}\n\n", MUTED),
                                       "Allow this route for the rest of the turn? The backup receives "
                                       "the assignment, brief context and project access."))
            with Horizontal(classes="keys"):
                yield Link(" ^Y  Allow turn ", self.action_allow)
                yield Link(" Esc  Decline ", self.action_close)

    def action_allow(self):
        self.dismiss(True)


class Transcript(VerticalScroll, can_focus=False):
    def compose(self) -> ComposeResult:
        project = self.app.current
        self.set_class(not project.turns, "empty")
        if not project.turns:
            yield from self.welcome()
            return
        for turn in project.turns:
            when = time.strftime("%H:%M", time.localtime(turn.started))
            with VerticalGroup(classes="message"):
                yield Static(Text.assemble(("You", "bold " + ICE), ("   " + when, DIM)))
                yield Static(Text(turn.request), classes="prose")
            with VerticalGroup(classes="message answer"):
                label = self.app.label(turn.lead)
                route = f"   from {self.app.label(turn.handoff_from)}" if turn.handoff_from else ""
                yield Static(Text.assemble(("◆ ", PEACH), (label, "bold " + PAPER),
                                           ("   Orchestrator", DIM), (route, MUTED)))
                if turn.ended:
                    color = RED if turn.status == "failed" else PAPER
                    yield Static(Text(turn.reply, color), classes="prose")
                    if turn.jobs:
                        count = len(turn.assignments)
                        failed = sum(j.status == "failed" for j in turn.assignments)
                        info = f"  {count} task{'s' if count != 1 else ''}"
                        if failed:
                            info += f"  ·  {failed} failed"
                        line = status_line(turn).append(info + "  ›", RED if failed else MUTED)
                        yield Link(line, partial(self.app.inspect_turn, turn), classes="receipt")
                else:
                    yield Link(self.progress(turn), self.app.action_swarm, id="progress")

    def progress(self, turn: Turn) -> Text:
        text = status_line(turn)
        if turn.jobs:
            done = sum(bool(j.ended) for j in turn.assignments)
            text.append(f"   {done}/{len(turn.assignments)} tasks", MUTED)
        if turn.status == "working":
            latest = max((j.activity[-1] for j in turn.assignments if not j.ended and j.activity),
                         default="")
        else:
            latest = turn.activity[-1] if turn.activity else ""
        if latest:
            text.append("   " + latest[10:], ICE)
        return text

    def welcome(self):
        with VerticalGroup(id="welcome"):
            yield Static(Text.from_markup(
                "[#ffcc9e]◥██◣[/]                \n"
                " [#ffaf82]◥███◣[/]    [#ffcc9e]◢◤[/]      \n"
                "   [#ec886b]◥███◣[/][#ffac80]◢██◤[/]       \n"
                "    [#c66d67]◢██[/][#ffcb9b]███◤[/] [#ffae84]◢█◣[/]    \n"
                "   [#ec886b]◢◤[/] [#ffab80]◥██████◤[/][#ffce99]▀[/]   \n"
                "       [#d67c6d]◥██◤[/]        "), id="bird")
            yield Static("What should we tackle?", id="greeting")
            yield Static("Describe the goal or @mention a worker.", id="subtitle")
            available = list(self.app.engine.available)
            if not available:
                yield Static("No CLI found. Press Ctrl+P to check providers.", classes="example")
                return
            a, b = available[0], available[-1]
            examples = ["Map this project and explain where to start.",
                        f"@{a} review the code. @{b} check test coverage."]
            for example in examples:
                yield Link(Text.assemble(("↗  ", PEACH), (example, MUTED)),
                           partial(self.app.example, example), classes="example")


class JobView(Link):
    def __init__(self, turn: Turn, job: Job, last: bool, expanded: bool, prefix: str = ""):
        self.job, self.last, self.expanded, self.prefix = job, last, expanded, prefix
        super().__init__(self.label(), lambda: self.app.inspect_turn(turn, job))
        self.tooltip = "Click the arrow to expand. Enter opens activity."

    def on_click(self, event: events.Click):
        event.prevent_default()
        event.stop()
        offset = event.get_content_offset(self)
        if offset and offset.y == 0 and offset.x == len(self.prefix) + 2:
            self.app.team.toggle(self.job)
        else:
            self.click()

    def label(self) -> Text:
        branch, stem = ("╰─", "   ") if self.last else ("├─", "│  ")
        indent = "\n" + self.prefix + stem
        key = self.job.provider
        lead = self.job.role == "lead"
        line = Text.assemble((self.prefix + branch, DIM), ("▾ " if self.expanded else "▸ ", MUTED),
                             ("@" + key, "bold " + COLORS.get(key, ICE)))
        if lead:
            line.append(f"  Lead ({len(self.job.children)})", PEACH)
        if self.job.handoff_from:
            line.append(indent, DIM).append("↳ from @" + self.job.handoff_from, PEACH)
        line.append(indent, DIM).append(self.job.title, PAPER)
        line.append(indent, DIM).append_text(status_line(self.job))
        if self.expanded:
            if not lead or not self.job.children:
                summary = " ".join((self.job.result or self.job.task).split())
                line.append(indent, DIM).append(summary[:80] + ("…" if len(summary) > 80 else ""), MUTED)
            if self.job.activity:
                line.append(indent, DIM).append(self.job.activity[-1][10:], ICE)
        return line

    def tick(self):
        if not self.job.ended:
            self.update(self.label())


class Activity(Details):
    """Live snapshot of one turn, with optional direct Q&A for a particular lead."""

    BINDINGS = [("tab", "step(1)", "Next"), ("shift+tab", "step(-1)", "Previous")]

    def __init__(self, turn: Turn, job: Job | None):
        super().__init__("Swarm activity", Text())
        self.turn, self.job = turn, job
        self.pending = False
        self.drafts = {}

    def compose(self):
        with Vertical(classes="dialog wide", id="activity"):
            yield Static("Swarm activity", classes="heading")
            with VerticalScroll(id="reports"):
                yield Static("", id="activity-text")
            yield Input(placeholder="Ask this lead directly…", id="ask")
            with Horizontal(classes="keys"):
                yield Link("←  Previous  ", partial(self.action_step, -1))
                yield Link("Tab  Next  ", partial(self.action_step, 1))
                yield Link("Esc  Close", self.action_close)

    def on_mount(self):
        self.show_node()
        self.set_interval(0.5, self.update_activity)

    def action_step(self, delta: int):
        if self.pending:
            return
        self.drafts[id(self.job)] = self.query_one(Input).value
        nodes = [None, *self.turn.assignments]
        current = next(i for i, node in enumerate(nodes) if node is self.job)
        self.job = nodes[(current + delta) % len(nodes)]
        self.show_node()

    def show_node(self):
        field = self.query_one(Input)
        field.display = self.job is not None and self.job.role == "lead"
        field.value = self.drafts.get(id(self.job), "")
        if field.display:
            field.focus()
        else:
            self.query_one("#reports").focus()
        self.update_activity()
        reports = self.query_one("#reports")
        reports.anchor(False)
        reports.scroll_home(animate=False)

    def on_key(self, event: events.Key):
        if event.key in ("pageup", "pagedown"):
            reports = self.query_one("#reports")
            if event.key == "pageup":
                reports.scroll_page_up(animate=False)
            else:
                reports.scroll_page_down(animate=False)
            event.stop()

    def update_activity(self):
        turn, job = self.turn, self.job
        node = job or turn
        name = f"{job.title}  ·  @{job.provider}" if job else f"Swarm  ·  @{turn.lead}"
        self.query_one(".heading").update(Text(name, "bold " + PEACH))
        body = status_line(node)
        trees = [j for j in ([job, *job.children] if job else turn.assignments) if j.worktree]
        if trees:
            body.append("\n\nWorker worktrees", "bold " + PEACH)
            for worker in trees:
                body.append("\n" + worker.title + "  ", MUTED).append(worker.worktree, ICE)
            body.append("\n")
        body.append("\n" + (job.task if job else turn.request), MUTED)
        if node.activity:
            body.append("\n\n" + "\n".join(node.activity), ICE)
        for sub in job.children if job else turn.jobs:
            self.append_report(body, sub, "↳ ")
            for child in sub.children:
                self.append_report(body, child, "  ↳ ")
        result = job.result if job else turn.reply
        if result:
            body.append("\n\n" + result, PAPER)
        if job and job.role == "lead":
            body.append("\n\nDirect questions · Each uses a fresh call with this branch's context.", DIM)
            for msg in job.messages:
                body.append("\n\nYou   ", ICE).append(msg["question"])
                body.append("\nLead  ", PEACH).append(msg["answer"])
            if self.pending:
                body.append("\n\nWaiting for the lead…", PEACH)
        self.query_one("#activity-text").update(body)

    @staticmethod
    def append_report(body: Text, job: Job, prefix: str):
        body.append(f"\n\n{prefix}{job.title}  ", "bold " + PAPER)
        body.append(f"@{job.provider}   ", COLORS.get(job.provider, ICE))
        body.append_text(status_line(job))
        body.append("\n" + job.task, MUTED)
        if job.activity:
            body.append("\n" + job.activity[-1], ICE)
        if job.result:
            body.append("\n" + job.result)

    @on(Input.Submitted)
    def ask_lead(self, event: Input.Submitted):
        question = event.value.strip()
        if self.pending or not question or not self.job or self.job.role != "lead":
            return
        self.pending = True
        self.update_activity()
        self.query_one("#reports").anchor()
        self.run_worker(self.send_question(question))

    async def send_question(self, question):
        try:
            await self.app.engine.ask(self.app.current, self.turn, self.job, question)
            self.query_one(Input).value = ""
        except ProviderError as exc:
            self.notify(str(exc), severity="error")
        finally:
            self.pending = False
        self.update_activity()
        self.query_one("#reports").anchor()
