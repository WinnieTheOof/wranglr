"""Focusable columns and the provider controls in the right rail."""

from functools import partial

from rich.text import Text
from textual import events
from textual.containers import VerticalScroll
from textual.widgets import Static

from .engine import MAX_BATCH
from .usage import LOW, Usage, percent
from .widgets import COLORS, DIM, ICE, MINT, MUTED, PAPER, PEACH, RED, JobView, Link, shorten


class Column(VerticalScroll):
    cursor = 0

    def rows(self) -> list[Link]:
        return list(self.query(Link))

    def highlight(self, cursor: int | None = None):
        rows = self.rows()
        if not rows:
            return
        if cursor is not None:
            self.cursor = cursor
        self.cursor = max(0, min(len(rows) - 1, self.cursor))
        for index, row in enumerate(rows):
            row.set_class(self.has_focus and index == self.cursor, "cursor")
        if self.has_focus:
            rows[self.cursor].scroll_visible(animate=False)

    def on_focus(self):
        self.highlight()

    def on_blur(self):
        for row in self.rows():
            row.remove_class("cursor")

    def on_key(self, event: events.Key):
        rows = self.rows()
        if not rows:
            return
        self.cursor = min(self.cursor, len(rows) - 1)
        row = rows[self.cursor]
        key = event.key
        if key in ("j", "down", "k", "up"):
            self.highlight((self.cursor + (1 if key in ("j", "down") else -1)) % len(rows))
        elif key == "escape":
            self.app.focus_chat()
        elif key in ("enter", "space"):
            if key == "space" and isinstance(row, JobView):
                self.toggle(row.job)
            else:
                row.click()
        elif key in ("h", "l", "left", "right") and isinstance(row, JobView):
            self.toggle(row.job, key in ("right", "l"))
        elif key in ("plus", "equals_sign", "minus") and isinstance(row, ProviderRow):
            self.app.adjust(row.key, -1 if key == "minus" else 1)
        else:
            return
        event.stop()
        event.prevent_default()


class TodoRow(Link):
    def __init__(self, index, item):
        self.index = index
        self.item = item
        super().__init__("", lambda: self.app.change_todo("toggle", index), classes="todo")
        self.tooltip = Text(item.text + "\nSpace  Toggle    e  Edit    d  Delete")

    def on_resize(self, event: events.Resize):
        width = max(2, self.content_size.width - 4)
        first = Text(self.item.text).wrap(self.app.console, width, overflow="fold")[0].plain
        rest = self.item.text[len(first):].lstrip()
        color = MUTED if self.item.done else PAPER
        line = Text("✓ " if self.item.done else "○ ", MINT if self.item.done else DIM)
        line.append(first, color)
        line.truncate(width + 2, pad=True)
        line.append(" ⋯", DIM)
        if rest:
            more = Text(rest, color)
            more.truncate(width + 1, overflow="ellipsis")
            line.append("\n  ").append_text(more)
        self.styles.height = 2 if rest else 1
        self.update(line)

    def on_click(self, event: events.Click):
        event.prevent_default()
        event.stop()
        pos = event.get_content_offset(self)
        if pos and pos.y == 0 and pos.x >= self.content_size.width - 2:
            self.app.edit_todo(self.index)
        else:
            self.click()


class Projects(Column):
    def rows(self):
        return [row for row in self.query(Link) if isinstance(row, TodoRow) or row.has_class("project")]

    def initial_row(self):
        # Keep the checklist in view when the project list falls below the fold.
        n = len(self.app.current.todos)
        selected = self.app.projects.index(self.app.current)
        height = sum(max(1, row.size.height) for row in self.query(TodoRow))
        if n and height + 5 + selected * 2 >= self.app.size.height - 10:
            return 0
        return n + selected

    def on_key(self, event: events.Key):
        if event.key in ("e", "d") and self.cursor < len(self.app.current.todos):
            event.stop()
            event.prevent_default()
            if event.key == "e":
                self.app.edit_todo(self.cursor)
            else:
                self.app.delete_todo(self.cursor)

    def compose(self):
        for index, item in enumerate(self.app.current.todos):
            yield TodoRow(index, item)
        if not self.app.current.todos:
            yield Link("＋ Add a to-do", self.app.action_todo, classes="add-todo")
        yield Link("PROJECTS         ^O", self.app.action_projects, classes="project-heading")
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
        self.call_after_refresh(self.highlight)


class ProviderRow(Link):
    def __init__(self, key: str):
        self.key = key
        super().__init__("", lambda: self.app.adjust(key), classes="provider-row")

    def sync(self, running=False):
        provider = self.app.providers[self.key]
        n = self.app.current.slots.get(self.key, 0) if provider.command else 0
        usage = self.app.engine.usage.get(self.key, Usage())
        color = COLORS.get(self.key, ICE)
        marker = "▶ " if running else "● " if n else "○ "
        if usage.capacity == 0:
            marker, color = "× ", RED
        row = Text.assemble((marker, color if running or n or usage.capacity == 0 else DIM),
                            (provider.label, PAPER if n or running else MUTED))
        row.truncate(9, overflow="ellipsis", pad=True)
        if provider.command:
            for left in usage.remaining():
                style = DIM if left is None else RED if left <= LOW else PEACH if left <= 20 else MINT
                row.append(percent(left).rjust(5), style)
            row.append(" − ", MUTED if n else DIM)
            row.append(str(n), "bold " + color if n else DIM)
            row.append(" +", MUTED if n < MAX_BATCH else DIM)
            label = usage.source or provider.label
            self.tooltip = (f"{label} · 5h / 7d remaining. — unavailable. F5 refresh.\n"
                            f"@{self.key} · Click to toggle. −/+ set parallel slots.")
        else:
            row.append("  CLI missing", DIM)
        self.update(row)

    def on_click(self, event: events.Click):
        event.prevent_default()
        event.stop()
        pos = event.get_content_offset(self)
        if pos and pos.x >= 20:
            self.app.adjust(self.key, -1 if pos.x < 22 else 1)
        else:
            self.click()


class Swarm(Column):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.expanded: dict[int, bool] = {}

    def rows(self):
        return [*self.query(Link), *self.app.query(ProviderRow)]

    def toggle(self, job, expand=None):
        key = id(job)
        current = self.expanded.get(key, job.role == "lead")
        self.expanded[key] = not current if expand is None else expand
        self.refresh(recompose=True)

    def compose(self):
        project = self.app.current
        lead = project.turns[-1].lead if project.active else project.lead
        yield Link(Text.assemble(("◆ ", PEACH), (self.app.label(lead), "bold " + PAPER)),
                   self.app.action_swarm, id="root-agent")
        yield Static("  Orchestrator", id="root-role")
        turn = project.turns[-1] if project.turns else None
        if not turn or not turn.jobs:
            message = "Waiting for assignments" if project.active else "No delegated tasks"
            yield Static(Text.assemble(("╰─ ", DIM), (message, MUTED)), id="idle")
        else:
            if turn.lead != lead:
                yield Static(Text(f"Last run · {self.app.label(turn.lead)}", MUTED))
            for index, job in enumerate(turn.jobs):
                last = index == len(turn.jobs) - 1
                expanded = self.expanded.get(id(job), job.role == "lead")
                yield JobView(turn, job, last, expanded)
                if expanded:
                    for sub, child in enumerate(job.children):
                        yield JobView(turn, child, sub == len(job.children) - 1,
                                      self.expanded.get(id(child), False), "   " if last else "│  ")
        self.call_after_refresh(self.highlight)
