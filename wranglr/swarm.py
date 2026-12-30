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
        if self.app.handle_chord_key(event):
            return
        key = event.key
        if key == "escape":
            self.app.focus_chat()
            event.stop()
            event.prevent_default()
            return
        rows = self.rows()
        if not rows:
            return
        self.cursor = min(self.cursor, len(rows) - 1)
        row = rows[self.cursor]
        if key in ("j", "down", "k", "up"):
            self.highlight((self.cursor + (1 if key in ("j", "down") else -1)) % len(rows))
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
    def __init__(self, index, item, *, on_toggle=None, on_edit=None, hint=""):
        self.index = index
        self.item = item
        self._on_edit = on_edit
        super().__init__("", on_toggle or (lambda: self.app.change_global_todo("toggle", index)),
                         classes="todo")
        self.tooltip = Text(item.text + "\n" + (hint or "Space  Toggle    a  Helper    e  Edit    d  Delete"))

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
            if self._on_edit:
                self._on_edit()
            else:
                self.app.edit_global_todo(self.index)
        else:
            self.click()


class Projects(Column):
    def rows(self):
        return [row for row in self.query(Link) if isinstance(row, TodoRow) or row.has_class("project")]

    def initial_row(self):
        # Keep the checklist in view when the project list falls below the fold.
        n = len(self.app.store.global_todos())
        selected = self.app.projects.index(self.app.current)
        height = sum(max(1, row.size.height) for row in self.query(TodoRow))
        if n and height + 5 + selected * 2 >= self.app.size.height - 10:
            return 0
        return n + selected

    def on_key(self, event: events.Key):
        if self.app.handle_chord_key(event):
            return
        todos = len(self.app.store.global_todos())
        if event.key == "plus":
            event.stop()
            event.prevent_default()
            self.app.action_add_global_todo()
            return
        if event.key == "a":
            event.stop()
            event.prevent_default()
            self.app.draft_today_helper(self.cursor if self.cursor < todos else -1)
            return
        rows = self.rows()
        if not rows:
            return
        self.cursor = min(self.cursor, len(rows) - 1)
        if event.key in ("e", "d") and self.cursor < todos:
            event.stop()
            event.prevent_default()
            if event.key == "e":
                self.app.edit_global_todo(self.cursor)
            else:
                self.app.delete_global_todo(self.cursor)
        elif event.key == "d":
            index = self.cursor - todos
            if 0 <= index < len(self.app.projects):
                event.stop()
                event.prevent_default()
                self.app.remove_project(self.app.projects[index])

    def compose(self):
        items = self.app.store.global_todos()
        for index, item in enumerate(items):
            yield TodoRow(
                index,
                item,
                on_toggle=partial(self.app.change_global_todo, "toggle", index),
                on_edit=partial(self.app.edit_global_todo, index),
                hint="Space  Toggle    a  Helper    e  Edit    d  Delete",
            )
        if not items:
            yield Link("＋ Add Today item", self.app.action_add_global_todo, classes="add-todo")
        yield Link("PROJECTS         ^O", self.app.action_projects, classes="project-heading")
        for project in self.app.projects:
            selected = project is self.app.current
            glyph, color = ("◆", PEACH) if selected else ("◇", DIM)
            if any(t.question for t in project.active_turns):
                glyph, color = "?", PEACH
            elif project.active:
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
            link.tooltip = shorten(project.path) + "\nd  Remove project"
            yield link
        self.call_after_refresh(self.highlight)


class ProjectTodos(Column):
    def rows(self):
        return [row for row in self.query(Link) if isinstance(row, TodoRow)]

    def on_key(self, event: events.Key):
        if self.app.handle_chord_key(event):
            return
        if event.key in ("a", "plus"):
            event.stop()
            event.prevent_default()
            self.app.action_add_project_todo()
            return
        rows = self.rows()
        if not rows:
            return
        self.cursor = min(self.cursor, len(rows) - 1)
        if event.key in ("e", "d") and self.cursor < len(self.app.current.todos):
            event.stop()
            event.prevent_default()
            if event.key == "e":
                self.app.edit_project_todo(self.cursor)
            else:
                self.app.delete_project_todo(self.cursor)

    def compose(self):
        items = self.app.current.todos
        for index, item in enumerate(items):
            yield TodoRow(
                index,
                item,
                on_toggle=partial(self.app.change_project_todo, "toggle", index),
                on_edit=partial(self.app.edit_project_todo, index),
                hint="Space  Toggle    a/+  Add    e  Edit    d  Delete",
            )
        if not items:
            yield Link("＋ Add a project to-do", self.app.action_add_project_todo, classes="add-todo")
        self.call_after_refresh(self.highlight)


class ProviderRow(Link):
    def __init__(self, key: str):
        self.key = key
        super().__init__("", lambda: self.app.adjust(key), classes="provider-row")

    def sync(self, running=False):
        provider = self.app.providers[self.key]
        n = self.app.current.slots.get(self.key, 0) if provider.installed else 0
        usage = self.app.engine.usage.get(self.key, Usage())
        color = COLORS.get(self.key, ICE)
        marker = "▶ " if running else "● " if n else "○ "
        if usage.capacity == 0:
            marker, color = "× ", RED
        row = Text.assemble((marker, color if running or n or usage.capacity == 0 else DIM),
                            (provider.label, PAPER if n or running else MUTED))
        row.truncate(9, overflow="ellipsis", pad=True)
        if provider.installed:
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
        turn = project.current_turn
        lead = turn.lead if project.active and turn else project.lead
        explicit = turn.model if (turn and turn.lead == lead) else ""
        model = self.app.model_for(lead, explicit)
        yield Link(Text.assemble(("◆ ", PEACH), (self.app.label(lead), "bold " + PAPER)),
                   self.app.action_swarm, id="root-agent")
        role = Text("  Orchestrator", MUTED)
        if model:
            role.append(" · " + model, DIM)
        yield Static(role, id="root-role")
        if len(project.active_turns) > 1:
            for run in project.active_turns:
                marker, color = ("?", PEACH) if run.question else ("●", MINT) if run is turn else ("○", DIM)
                text = Text.assemble((f"{marker} #{run.id}  ", color),
                                     (" ".join(run.request.split()), PAPER if run is turn else MUTED))
                row = Link(text, partial(self.app.focus_turn, run), classes="run-choice")
                row.tooltip = Text(f"Focus #{run.id} · {run.request[:160]}")
                yield row
        if not turn or not turn.jobs:
            message = "Waiting for assignments" if project.active else "No delegated tasks"
            yield Static(Text.assemble(("╰─ ", DIM), (message, MUTED)), id="idle")
        else:
            if turn.lead != lead:
                last_model = self.app.model_for(turn.lead, turn.model)
                last_text = f"Last run · {self.app.label(turn.lead)}" + (f" · {last_model}" if last_model else "")
                yield Static(Text(last_text, MUTED))
            for index, job in enumerate(turn.jobs):
                last = index == len(turn.jobs) - 1
                expanded = self.expanded.get(id(job), job.role == "lead")
                yield JobView(turn, job, last, expanded)
                if expanded:
                    for sub, child in enumerate(job.children):
                        yield JobView(turn, child, sub == len(job.children) - 1,
                                      self.expanded.get(id(child), False), "   " if last else "│  ")
        self.call_after_refresh(self.highlight)
