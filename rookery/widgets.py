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


def details(turn: Turn, jobs: list[Job]) -> Details:
    content = Text.assemble((turn.request, MUTED))
    for job in jobs:
        content.append(f"\n\n{job.title}  ", "bold " + PAPER)
        content.append(f"@{job.provider}    ", COLORS.get(job.provider, ICE))
        content.append_text(status_line(job))
        content.append("\n" + job.task, MUTED)
        if job.result:
            content.append("\n\n" + job.result)
    return Details("Swarm activity", content)


class JobView(Link):
    def __init__(self, turn: Turn, job: Job, last: bool):
        self.job, self.last = job, last
        super().__init__(self.label(), lambda: self.app.push_screen(details(turn, [job])))

    def label(self) -> Text:
        branch, stem = ("╰─ ", "   ") if self.last else ("├─ ", "│  ")
        key = self.job.provider
        return Text.assemble((branch, DIM), ("@" + key, "bold " + COLORS.get(key, ICE)),
                             ("\n" + stem, DIM), (self.job.title, PAPER),
                             ("\n" + stem, DIM), status_line(self.job))

    def tick(self):
        if not self.job.ended:
            self.update(self.label())


class Transcript(VerticalScroll):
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
                yield Static(Text.assemble(("◆ ", PEACH), (label, "bold " + PAPER),
                                           ("   Orchestrator", DIM)))
                if turn.ended:
                    color = RED if turn.status == "failed" else PAPER
                    yield Static(Text(turn.reply, color), classes="prose")
                    if turn.jobs:
                        count = len(turn.jobs)
                        failed = sum(j.status == "failed" for j in turn.jobs)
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
            done = sum(bool(j.ended) for j in turn.jobs)
            text.append(f"   {done}/{len(turn.jobs)} tasks", MUTED)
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
