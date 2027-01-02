"""Small interactive pieces shared by the workspace and its dialogs."""

import asyncio
import os
import time
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalGroup, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from .acp import PermissionRequest
from .projects import (
    create_project_directory, discover_projects, fuzzy_score, resolve_directory, search_projects,
    shorten_path,
)
from .providers import ProviderError, short_model
from .state import (
    DEFAULT_ALLOW_KEY, Job, Project, Turn, allow_key_label, matches_allow_key, normalize_allow_key,
)
from .vim import VimAction, VimState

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
          "queued": ("○", DIM), "partial": ("!", PEACH), "approval": ("?", PEACH),
          "question": ("?", PEACH)}


def shorten(path: Path) -> str:
    return shorten_path(path)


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
    def __init__(self, *args, vim_enabled: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.vim = VimState(enabled=vim_enabled)

    def set_vim_enabled(self, enabled: bool) -> None:
        self.vim.set_enabled(enabled)
        self._sync_vim_ui()

    def reset_vim_mode(self) -> None:
        self.vim.reset_to_insert()
        self._sync_vim_ui()

    def toggle_vim_mode(self) -> None:
        if not self.vim.enabled:
            return
        if self.vim.mode == "insert":
            row, col = self.cursor_location
            action = self.vim.handle_key("escape", self.text.split("\n"), row, col)
            self._apply_vim_action(action)
        else:
            self.vim.reset_to_insert()
        self._sync_vim_ui()
        self.focus()

    def _sync_vim_ui(self) -> None:
        if self.is_mounted and hasattr(self.app, "sync_vim_indicator"):
            self.app.sync_vim_indicator()

    def _clamp_normal_cursor(self) -> None:
        if self.vim.mode != "normal":
            return
        lines = self.text.split("\n") or [""]
        row, col = self.cursor_location
        row = max(0, min(row, len(lines) - 1))
        col = max(0, min(col, max(0, len(lines[row]) - 1)))
        self.move_cursor((row, col))

    def _apply_vim_action(self, action: VimAction) -> None:
        if action.kind == "noop":
            return
        if action.kind == "move":
            if self.vim.mode == "normal":
                self.history.checkpoint()
            if action.cursor is not None:
                self.move_cursor(action.cursor)
            return
        if action.kind == "delete":
            self.history.checkpoint()
            if action.start is not None and action.end is not None and action.start != action.end:
                self.delete(action.start, action.end, maintain_selection_offset=False)
            if action.cursor is not None:
                self.move_cursor(action.cursor)
            if self.vim.mode == "normal":
                self.history.checkpoint()
            return
        if action.kind == "replace":
            self.history.checkpoint()
            if action.start is not None and action.end is not None:
                self.replace(action.text, action.start, action.end, maintain_selection_offset=False)
            if action.cursor is not None:
                self.move_cursor(action.cursor)
            return
        if action.kind == "undo":
            self.action_undo()
            self._clamp_normal_cursor()
            return
        if action.kind == "redo":
            self.redo()
            self._clamp_normal_cursor()
            return
        if action.kind == "submit":
            self.app.submit()
            return
        if action.kind == "newline":
            self.paste_text("\n")

    def on_key(self, event: events.Key) -> None:
        if self.app.handle_chord_key(event):
            return
        if self.vim.enabled:
            row, col = self.cursor_location
            action = self.vim.handle_key(
                event.key,
                self.text.split("\n"),
                row,
                col,
                character=event.character,
                is_printable=event.is_printable,
            )
            if action.kind != "passthrough":
                event.prevent_default()
                event.stop()
                self._apply_vim_action(action)
                self._sync_vim_ui()
                return
            self._sync_vim_ui()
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
    def __init__(self, value: str = "", title: str = "", note: str = ""):
        super().__init__()
        self.value = value
        self.heading = title or ("Edit to-do" if value else "Add to-do")
        self.note = note

    def compose(self):
        with Vertical(classes="dialog"):
            yield Static(self.heading, classes="heading")
            if self.note:
                yield Static(self.note, classes="note", markup=False)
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


class QueueDialog(Dialog):
    """Inspect and manage queued follow-up messages for the current project."""

    BINDINGS = [
        ("escape", "close", "Close"),
        ("d", "delete_selected", "Delete"),
        ("c", "clear_all", "Clear"),
        ("enter", "send_next", "Send next"),
    ]

    def __init__(self, project: Project):
        super().__init__()
        self.project = project

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide", id="queue-dialog"):
            yield Static("Queued messages", classes="heading")
            yield Static("", id="queue-note", classes="note", markup=False)
            yield OptionList(id="queue-options")
            with Horizontal(classes="keys"):
                yield Link("Enter  Send next   ", self.action_send_next, id="queue-run")
                yield Link("d  Delete   ", self.action_delete_selected, id="queue-delete")
                yield Link("c  Clear   ", self.action_clear_all, id="queue-clear")
                yield Link("Esc  Close", self.action_close)

    def on_mount(self) -> None:
        self.refresh_queue()
        self.query_one("#queue-options", OptionList).focus()

    def refresh_queue(self, selected: int | None = None) -> None:
        if not self.is_mounted:
            return
        queue = self.project.queue
        options = self.query_one("#queue-options", OptionList)
        if selected is None:
            selected = options.highlighted if options.highlighted is not None else 0
        options.clear_options()
        note = self.query_one("#queue-note", Static)
        run_link = self.query_one("#queue-run", Link)
        delete_link = self.query_one("#queue-delete", Link)
        clear_link = self.query_one("#queue-clear", Link)
        if not queue:
            options.display = False
            note.update("No queued messages.")
            run_link.display = False
            delete_link.display = False
            clear_link.display = False
            return
        options.display = True
        delete_link.display = True
        clear_link.display = True
        run_link.display = not self.project.active
        note.update(
            "Runs automatically when the project is idle."
            if self.project.active
            else "Idle · Enter sends the next queued message."
        )
        for index, message in enumerate(queue):
            preview = " ".join(message.split())
            if len(preview) > 96:
                preview = preview[:95] + "…"
            options.add_option(Option(Text.assemble((f"{index + 1}. ", PEACH), (preview, PAPER))))
        options.highlighted = max(0, min(selected, len(queue) - 1))

    def action_delete_selected(self) -> None:
        if not self.project.queue:
            return
        options = self.query_one("#queue-options", OptionList)
        index = options.highlighted
        if index is None or not 0 <= index < len(self.project.queue):
            index = 0
        self.project.remove_queued(index)
        self.app.store.visit(self.project)
        self.app.update_queue_bar(refresh_dialog=False)
        self.refresh_queue(min(index, max(0, len(self.project.queue) - 1)))

    def action_clear_all(self) -> None:
        if not self.project.queue:
            return
        self.project.clear_queue()
        self.app.store.visit(self.project)
        self.app.update_queue_bar(refresh_dialog=False)
        self.refresh_queue(0)

    def action_send_next(self) -> None:
        if not self.project.queue:
            return
        if self.project.active:
            self.notify("Waiting for the current turn to finish.")
            return
        if self.app.start_next(self.project):
            self.dismiss(None)

    @on(OptionList.OptionSelected)
    def selected_option(self, event: OptionList.OptionSelected) -> None:
        self.action_send_next()

    def on_key(self, event: events.Key) -> None:
        if event.key in ("j", "k"):
            options = self.query_one("#queue-options", OptionList)
            if options.option_count:
                if event.key == "j":
                    options.action_cursor_down()
                else:
                    options.action_cursor_up()
            event.stop()
            event.prevent_default()


class FilterOptions(OptionList, can_focus=False):
    """OptionList that stays unfocused so keyboard input stays in the filter field."""


class ProjectSwitcher(Dialog):
    def __init__(self, projects: list[Project], current: Project):
        super().__init__()
        self.projects = list(projects)
        self.current = current
        self.entries: list[Project | None] = []
        self._last_query: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog fuzzy-dialog"):
            yield Static("Projects", classes="heading")
            yield Input("", placeholder="Filter projects…", select_on_focus=False)
            yield FilterOptions(id="switcher-options")
            yield Static("↑↓  Navigate    Enter  Select    Esc  Back", classes="keys")

    def on_mount(self) -> None:
        self.refresh_options("")
        self.query_one(Input).focus()

    def _option_for(self, project: Project | None) -> Option:
        if project is None:
            return Option(Text("+ Open project", PEACH))
        glyph, color = ("◆ ", PEACH) if project is self.current else ("◇ ", DIM)
        if any(t.question for t in project.active_turns):
            glyph, color = "? ", PEACH
        elif project.active:
            glyph, color = "● ", MINT
        return Option(Text.assemble(
            (glyph, color),
            (project.name, "bold " + PAPER if project is self.current else PAPER),
            ("   " + shorten(project.path), MUTED),
        ))

    def refresh_options(self, query: str) -> None:
        text = query.strip()
        if not text:
            entries: list[Project | None] = [*self.projects, None]
            selected = self.projects.index(self.current) if self.current in self.projects else 0
        else:
            ranked = []
            for index, project in enumerate(self.projects):
                name_score = fuzzy_score(text, project.name)
                path_score = fuzzy_score(text, shorten(project.path))
                if name_score is not None:
                    score = max(name_score + 20, path_score) if path_score is not None else name_score + 20
                else:
                    score = path_score
                if score is not None:
                    ranked.append((score, -index, project))
            ranked.sort(key=lambda item: item[:2], reverse=True)
            entries = [project for _, _, project in ranked]
            entries.append(None)
            selected = 0

        self.entries = entries
        self._last_query = query
        options = self.query_one(OptionList)
        options.clear_options()
        options.add_options([self._option_for(entry) for entry in entries])
        if entries:
            options.highlighted = selected

    def _dismiss_index(self, index: int | None) -> None:
        if index is None or not 0 <= index < len(self.entries):
            return
        entry = self.entries[index]
        self.dismiss("add" if entry is None else entry)

    @on(Input.Changed)
    def filter_projects(self, event: Input.Changed) -> None:
        if event.value != self._last_query:
            self.refresh_options(event.value)

    def on_key(self, event: events.Key) -> None:
        if event.key in ("up", "down", "ctrl+n", "ctrl+p"):
            event.prevent_default()
            event.stop()
            field = self.query_one(Input)
            if self._last_query != field.value:
                self.refresh_options(field.value)
            options = self.query_one(OptionList)
            if options.option_count:
                if event.key in ("down", "ctrl+n"):
                    options.action_cursor_down()
                else:
                    options.action_cursor_up()

    @on(Input.Submitted)
    def select_current(self, event: Input.Submitted) -> None:
        if self._last_query != event.value:
            self.refresh_options(event.value)
        self._dismiss_index(self.query_one(OptionList).highlighted)

    @on(OptionList.OptionSelected)
    def selected_option(self, event: OptionList.OptionSelected) -> None:
        self._dismiss_index(event.option_index)


class AddProject(Dialog):
    def __init__(self, current: Path, known: Iterable[Path] = (), *, allow_create: bool = True):
        super().__init__()
        self.current = current
        self.known = tuple(known)
        self.allow_create = allow_create
        self.candidates = self._seed_candidates()
        self.matches: list[dict] = []
        self._last_query: str | None = None
        self._prev_query: str | None = None
        self._scanning = False
        self._error = ""

    def _seed_candidates(self) -> list[dict]:
        seen: set[Path] = set()
        items: list[dict] = []
        for raw in (self.current, *self.known):
            if raw is None:
                continue
            try:
                path = raw.expanduser().resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                continue
            if path in seen or not path.is_dir():
                continue
            seen.add(path)
            git = path / ".git"
            try:
                is_git = git.is_dir() or git.is_file()
            except OSError:
                is_git = False
            items.append({
                "path": str(path),
                "name": path.name or str(path),
                "display": shorten_path(path),
                "git": is_git,
                "open": True,
            })
        return items

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide fuzzy-dialog"):
            yield Static("Open project", classes="heading")
            yield Input("", placeholder="Search projects, enter path, or type a new name…", select_on_focus=False)
            yield FilterOptions(id="project-options")
            yield Static("", id="path-note", markup=False)
            yield Static("↑↓  Select    Tab  Complete    Enter  Open / Create    Esc  Back", classes="keys")

    def on_mount(self) -> None:
        self.refresh_matches("")
        self.query_one(Input).focus()
        self.run_worker(self._discover(), exclusive=True)

    async def _discover(self) -> None:
        self._scanning = True
        self._update_note()
        try:
            discovered = await asyncio.to_thread(
                discover_projects, current=self.current, known=self.known
            )
        except (OSError, RuntimeError, ValueError):
            discovered = self.candidates
        finally:
            self._scanning = False
        if not self.is_mounted:
            return
        self.candidates = discovered
        self.refresh_matches(self.query_one(Input).value)

    @staticmethod
    def _format_candidate(item: dict) -> Text:
        if item.get("create"):
            line = Text.assemble(("+ ", MINT), (item["name"], "bold " + PAPER))
            line.append("  ")
            line.append("new", MINT)
            line.append("   " + item["display"], MUTED)
            return line
        glyph, color = ("◆ ", PEACH) if item.get("open") else ("◇ ", DIM)
        line = Text.assemble((glyph, color), (item["name"], "bold " + PAPER))
        tags = []
        if item.get("open"):
            tags.append(("open", MINT))
        if item.get("git"):
            tags.append(("git", ICE))
        if tags:
            line.append("  ")
            for idx, (label, style) in enumerate(tags):
                if idx:
                    line.append(" · ", DIM)
                line.append(label, style)
        line.append("   " + item["display"], MUTED)
        return line

    def _update_note(self) -> None:
        if not self.is_mounted:
            return
        note = self.query_one("#path-note", Static)
        note.set_class(bool(self._error), "error")
        if self._error:
            note.update(self._error)
            return
        query = self.query_one(Input).value.strip()
        if self._scanning:
            note.update("Scanning projects…  Choose a trusted directory. Agents run here.")
        elif self.matches:
            note.update("Choose a trusted directory. Agents run here.")
        elif query:
            note.update("No matching project. Enter a full directory path.")
        else:
            note.update("Choose a trusted directory. Agents run here.")

    def _show_error(self, message: str) -> None:
        self._error = message
        self._update_note()

    def refresh_matches(self, query: str) -> None:
        options = self.query_one(OptionList)
        previous = None
        if self.matches and options.highlighted is not None and 0 <= options.highlighted < len(self.matches):
            previous = self.matches[options.highlighted]["path"]
        self.matches = search_projects(query, self.candidates, current=self.current,
                                       limit=30, include_create=self.allow_create)
        self._last_query = query
        options.clear_options()
        if self.matches:
            options.add_options([Option(self._format_candidate(item)) for item in self.matches])
            if previous is not None and query == self._prev_query:
                selected = next((i for i, item in enumerate(self.matches) if item["path"] == previous), 0)
            else:
                selected = 0
            options.highlighted = selected
        options.display = bool(self.matches)
        self._prev_query = query
        self._update_note()

    @on(Input.Changed)
    def filter_matches(self, event: Input.Changed) -> None:
        self._error = ""
        if event.value == self._last_query:
            self._update_note()
            return
        self.refresh_matches(event.value)

    def on_key(self, event: events.Key) -> None:
        if event.key in ("up", "down", "ctrl+n", "ctrl+p"):
            event.prevent_default()
            event.stop()
            field = self.query_one(Input)
            if self._last_query != field.value:
                self.refresh_matches(field.value)
            options = self.query_one(OptionList)
            if options.option_count:
                if event.key in ("down", "ctrl+n"):
                    options.action_cursor_down()
                else:
                    options.action_cursor_up()
            return
        if event.key == "tab":
            event.prevent_default()
            event.stop()
            field = self.query_one(Input)
            if self._last_query != field.value:
                self.refresh_matches(field.value)
            options = self.query_one(OptionList)
            idx = options.highlighted
            if self.matches and idx is not None and 0 <= idx < len(self.matches):
                item = self.matches[idx]
                base = item["path"] if field.value.strip().startswith(os.sep) else item["display"]
                completed = base if base.endswith(os.sep) else base + os.sep
                self._error = ""
                field.value = completed
                field.action_end()
                self.refresh_matches(completed)
            else:
                self._show_error("No matching folder.")

    def _confirm_create(self, item: dict) -> None:
        options = [
            Option("Create & initialize Git"),
            Option("Create folder only"),
            Option("Cancel"),
        ]

        def finish(choice: int | None) -> None:
            if choice in (0, 1):
                try:
                    path, git_ok = create_project_directory(Path(item["path"]), init_git=(choice == 0))
                except ValueError as exc:
                    self._show_error(str(exc))
                    self.query_one(Input).focus()
                    return
                label = "Created & initialized Git" if git_ok else "Created project"
                self.app.notify(f"{label} · {shorten_path(path)}")
                self.dismiss(path)
                return
            self.query_one(Input).focus()

        self.app.push_screen(
            Picker("Create project?", options, 0, f"Directory: {item['display']}"),
            finish,
        )

    @on(Input.Submitted)
    def open(self, event: Input.Submitted) -> None:
        value = event.value
        if self._last_query != value:
            self.refresh_matches(value)
        options = self.query_one(OptionList)
        idx = options.highlighted
        if self.matches and idx is not None and 0 <= idx < len(self.matches):
            item = self.matches[idx]
            if item.get("create"):
                self._confirm_create(item)
                return
            path = resolve_directory(item["path"], self.current)
            if path is not None:
                self.dismiss(path)
                return
        path = resolve_directory(value, self.current)
        if path is not None:
            self.dismiss(path)
            return
        self._show_error("Enter the path to an existing directory.")

    @on(OptionList.OptionSelected)
    def choose_option(self, event: OptionList.OptionSelected) -> None:
        idx = event.option_index
        if 0 <= idx < len(self.matches):
            item = self.matches[idx]
            if item.get("create"):
                self._confirm_create(item)
                return
            path = resolve_directory(item["path"], self.current)
            if path is not None:
                self.dismiss(path)
                return
        self._show_error("Enter the path to an existing directory.")


def format_diff(text: str) -> Text:
    """Colorize unified diff output for the built-in panel viewer."""
    out = Text()
    for i, line in enumerate(text.splitlines()):
        if i:
            out.append("\n")
        if line.startswith(("diff --git ", "Untracked files:", "===")):
            style = "bold " + PEACH
        elif line.startswith(("+++ ", "--- ", "index ")):
            style = "bold " + PAPER
        elif line.startswith("@@"):
            style = "bold " + ICE
        elif line.startswith("+"):
            style = MINT
        elif line.startswith("-"):
            style = RED
        elif line.startswith("[") and "truncated" in line.lower():
            style = MUTED
        else:
            style = PAPER
        out.append(line, style)
    return out


class CommandPalette(Dialog):
    """Filterable slash-command palette opened with Ctrl+K."""

    def __init__(self, commands: tuple[tuple[str, str, str, bool], ...]):
        super().__init__()
        self.commands = list(commands)
        self.entries: list[tuple[str, str, str, bool]] = []
        self._last_query: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog fuzzy-dialog"):
            yield Static("Commands  ·  ^K", classes="heading")
            yield Input("", placeholder="Filter slash commands…", select_on_focus=False)
            yield FilterOptions(id="palette-options")
            yield Static("↑↓  Navigate    Enter  Run or fill    Esc  Back", classes="keys")

    def on_mount(self) -> None:
        self.refresh_options("")
        self.query_one(Input).focus()

    def _option_for(self, entry: tuple[str, str, str, bool]) -> Option:
        cmd, usage, summary, takes_arg = entry
        return Option(Text.assemble(
            (usage.ljust(24), "bold " + PEACH if not takes_arg else "bold " + ICE),
            ("  " + summary, MUTED),
        ))

    def refresh_options(self, query: str) -> None:
        text = query.strip().lstrip("/")
        if not text:
            entries = list(self.commands)
        else:
            ranked = []
            for idx, entry in enumerate(self.commands):
                cmd, usage, summary, _ = entry
                cmd_score = fuzzy_score(text, cmd.lstrip("/"))
                sum_score = fuzzy_score(text, summary)
                if cmd_score is not None:
                    score = max(cmd_score + 20, sum_score) if sum_score is not None else cmd_score + 20
                else:
                    score = sum_score
                if score is not None:
                    ranked.append((score, -idx, entry))
            ranked.sort(key=lambda item: item[:2], reverse=True)
            entries = [entry for _, _, entry in ranked]
        self.entries = entries
        self._last_query = query
        options = self.query_one(OptionList)
        options.clear_options()
        options.add_options([self._option_for(entry) for entry in entries])
        if entries:
            options.highlighted = 0

    def _dismiss_index(self, index: int | None) -> None:
        if index is None or not 0 <= index < len(self.entries):
            return
        cmd, _, _, takes_arg = self.entries[index]
        self.dismiss((cmd, takes_arg))

    @on(Input.Changed)
    def filter_commands(self, event: Input.Changed) -> None:
        if event.value != self._last_query:
            self.refresh_options(event.value)

    def on_key(self, event: events.Key) -> None:
        if event.key in ("up", "down", "ctrl+n", "ctrl+p"):
            event.prevent_default()
            event.stop()
            field = self.query_one(Input)
            if self._last_query != field.value:
                self.refresh_options(field.value)
            options = self.query_one(OptionList)
            if not self.entries:
                return
            step = -1 if event.key in ("up", "ctrl+p") else 1
            current = options.highlighted if options.highlighted is not None else 0
            options.highlighted = (current + step) % len(self.entries)
        elif event.key in ("home", "end"):
            event.prevent_default()
            event.stop()
            options = self.query_one(OptionList)
            if self.entries:
                options.highlighted = 0 if event.key == "home" else len(self.entries) - 1

    @on(Input.Submitted)
    def submit(self, event: Input.Submitted) -> None:
        if self._last_query != event.value:
            self.refresh_options(event.value)
        options = self.query_one(OptionList)
        self._dismiss_index(options.highlighted if options.highlighted is not None else 0)

    @on(OptionList.OptionSelected)
    def selected(self, event: OptionList.OptionSelected) -> None:
        self._dismiss_index(event.option_index)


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


class ConfirmDialog(Dialog):
    def __init__(self, allow_key: str = DEFAULT_ALLOW_KEY):
        super().__init__()
        self.allow_key = normalize_allow_key(allow_key)

    @property
    def allow_hint(self) -> str:
        return allow_key_label(self.allow_key, short=True)

    def on_key(self, event: events.Key) -> None:
        if matches_allow_key(self.allow_key, event.key):
            event.prevent_default()
            event.stop()
            self.action_allow()

    def action_allow(self):
        self.dismiss(True)


class Approval(ConfirmDialog):
    def __init__(self, project, jobs: list[Job], allow_key: str = DEFAULT_ALLOW_KEY):
        super().__init__(allow_key)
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
                yield Link(f" {self.allow_hint}  Allow turn ", self.action_allow)
                yield Link(" Esc  Decline batch ", self.action_close)


class Handoff(ConfirmDialog):
    def __init__(self, project, source, target, reason, allow_key: str = DEFAULT_ALLOW_KEY):
        super().__init__(allow_key)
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
                yield Link(f" {self.allow_hint}  Allow turn ", self.action_allow)
                yield Link(" Esc  Decline ", self.action_close)


class ToolPermission(ConfirmDialog):
    BINDINGS = [
        ("ctrl+a", "allow_always", "Allow session"),
        ("ctrl+s", "suspend", "Suspend TUI"),
    ]

    def __init__(self, project, provider_key: str, label: str, request: PermissionRequest,
                 allow_key: str = DEFAULT_ALLOW_KEY):
        super().__init__(allow_key)
        self.project = project
        self.provider_key = provider_key
        self.label = label
        self.request = request

    @property
    def _is_suspend(self) -> bool:
        return self.request.kind == "suspend"

    def compose(self):
        is_suspend = self._is_suspend
        heading = self.request.title or ("Interactive permission" if is_suspend else "Tool action")
        if not is_suspend and self.request.kind and self.request.kind.lower() not in heading.lower():
            heading = f"{heading} [{self.request.kind}]"
        with Vertical(classes="dialog wide"):
            yield Static("Interactive permission fallback" if is_suspend else "Permission required", classes="heading")
            with VerticalScroll():
                if is_suspend:
                    body = Text.assemble(
                        (shorten(self.project.path) + "\n\n", MUTED),
                        (f"@{self.provider_key} ({self.label})", PEACH),
                        (" needs interactive terminal approval:\n\n", PAPER),
                        (heading, "bold " + PAPER),
                    )
                    if self.request.command:
                        body.append(f"\n\nCommand: {self.request.command}", ICE)
                else:
                    body = Text.assemble(
                        (shorten(self.project.path) + "\n\n", MUTED),
                        (f"@{self.provider_key} ({self.label})", PEACH),
                        (" requests tool permission:\n\n", PAPER),
                        (heading, "bold " + PAPER),
                    )
                if self.request.detail:
                    body.append("\n\n" + self.request.detail, MUTED)
                yield Static(body)
            with Horizontal(classes="keys"):
                if is_suspend:
                    yield Link(f" {self.allow_hint}/^S  Suspend TUI ", self.action_suspend)
                    yield Link(" Esc  Decline ", self.action_close)
                else:
                    yield Link(f" {self.allow_hint}  Allow once ", self.action_allow)
                    yield Link(" ^A  Allow session ", self.action_allow_always)
                    if self.request.can_suspend:
                        yield Link(" ^S  Suspend ", self.action_suspend)
                    yield Link(" Esc  Decline ", self.action_close)

    def action_allow(self):
        if self._is_suspend:
            self.action_suspend()
        else:
            self.dismiss("once")

    def action_allow_always(self):
        if not self._is_suspend:
            self.dismiss("always")

    def action_suspend(self):
        if self._is_suspend or self.request.can_suspend:
            self.dismiss("suspend")

    def action_close(self):
        self.dismiss("deny")


def run_notes(turn: Turn, *, compact: bool) -> Text:
    """Keep live updates visible without repeating the full branch history in chat."""
    notes = Text()
    steering = turn.steering
    clarifications = turn.clarifications
    if compact:
        steering = steering[-2:]
        clarifications = clarifications[-2:]

    def line(label, value, color):
        if notes:
            notes.append("\n")
        if compact:
            value = " ".join(value.split())
            if len(value) > 160:
                value = value[:159] + "…"
        notes.append(label + "  ", color).append(value, MUTED)

    for instruction in steering:
        line("↳ Steer", instruction, ICE)
    for message in clarifications:
        line("?", message["question"], PEACH)
        line("You", message["answer"], ICE)
    if turn.question and not turn.ended:
        if notes:
            notes.append("\n")
        notes.append("?  ", PEACH).append(turn.question, PAPER)
        notes.append(f"\n   /answer #{turn.id} ", "bold " + PEACH).append("your reply", DIM)
    if turn.review_report:
        line("Review", turn.review_report, MINT)
    return notes


class RunProgress(Link):
    def __init__(self, turn: Turn, line: Text):
        self.turn = turn
        super().__init__(line, lambda: self.app.inspect_turn(turn), classes="progress")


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
                number = f"  #{turn.id}" if turn.id is not None else ""
                yield Static(Text.assemble(("You", "bold " + ICE), (number, MUTED), ("   " + when, DIM)))
                yield Static(Text(turn.request), classes="prose")
            with VerticalGroup(classes="message answer"):
                label = self.app.label(turn.lead)
                route = f"   from {self.app.label(turn.handoff_from)}" if turn.handoff_from else ""
                role_label = (
                    f"   ◎ Goal r{turn.goal_round}" if turn.goal and not turn.ended and turn.goal_round
                    else ("   ◎ Goal" if turn.goal else "   Orchestrator")
                )
                yield Static(Text.assemble(("◆ ", PEACH), (label, "bold " + PAPER),
                                           (role_label, PEACH if turn.goal else DIM), (route, MUTED)))
                if turn.ended:
                    if notes := run_notes(turn, compact=True):
                        yield Static(notes, classes="prose")
                    color = RED if turn.status == "failed" else PAPER
                    yield Static(Text(turn.reply, color), classes="prose")
                    if turn.jobs or turn.steering or turn.clarifications or turn.review_report:
                        count = len(turn.assignments)
                        failed = sum(j.status == "failed" for j in turn.assignments)
                        info = f"  {count} task{'s' if count != 1 else ''}" if count else "   Activity"
                        if failed:
                            info += f"  ·  {failed} failed"
                        line = status_line(turn).append(info + "  ›", RED if failed else MUTED)
                        yield Link(line, partial(self.app.inspect_turn, turn), classes="receipt")
                else:
                    yield RunProgress(turn, self.progress(turn))

    @staticmethod
    def _strip_time(event: str) -> str:
        if len(event) >= 10 and event[2] == ":" and event[5] == ":" and event[8:10] == "  ":
            return event[10:]
        return event

    @classmethod
    def _activity_style(cls, event: str, *, latest: bool) -> str:
        if not latest:
            return DIM
        body = cls._strip_time(event)
        if body.startswith(("? ", "◎ ")):
            return PEACH
        if body.startswith("× "):
            return RED
        if body.startswith("✓ "):
            return MINT
        return ICE

    @classmethod
    def _append_job_progress(cls, text: Text, job: Job, depth: int = 0) -> None:
        st = job.status
        indent = "  " * min(depth, 2)
        prefix = "↳ " if depth > 0 else ""
        secs = int(max(0, (job.ended or time.time()) - job.started)) if job.started else 0
        if st == "done":
            glyph, glyph_style = "✓", MINT
        elif st in ("failed", "stopped"):
            glyph, glyph_style = "×", RED
        elif st == "approval":
            glyph, glyph_style = "?", "bold " + PEACH
        elif not job.started:
            glyph, glyph_style = "·", DIM
        else:
            glyph, glyph_style = "▶", PEACH
        text.append(f"\n{indent}{prefix}")
        text.append(glyph + " ", glyph_style)
        text.append("@" + job.provider, "bold " + COLORS.get(job.provider, ICE))
        text.append(" · " + job.title, PAPER if not job.ended else MUTED)
        if job.ended:
            text.append(f"  ({secs}s)", DIM)
            if st != "done":
                text.append("  " + st, RED)
        elif not job.started:
            text.append("  queued", DIM)
        elif st == "approval":
            text.append(f"  ({secs}s)  waiting for approval", PEACH)
        else:
            ev = cls._strip_time(job.activity[-1]) if job.activity else ""
            tail = ev if ev else f"{st or 'working'}…"
            text.append(f"  ({secs}s)  ", DIM)
            text.append(tail, ICE if ev else MUTED)
        for child in job.children:
            cls._append_job_progress(text, child, depth + 1)

    def progress(self, turn: Turn) -> Text:
        text = status_line(turn)
        if turn.jobs:
            done = sum(bool(j.ended) for j in turn.assignments)
            text.append(f"   {done}/{len(turn.assignments)} tasks", MUTED)
        text.append("   ›", DIM)
        if turn.jobs:
            done_top = sum(j.status == "done" for j in turn.jobs)
            skip_done = max(0, done_top - 4)
            if skip_done:
                noun = "task" if skip_done == 1 else "tasks"
                text.append(f"\n✓ {skip_done} earlier {noun} completed", DIM)
            skipped = 0
            for job in turn.jobs:
                if job.status == "done" and skipped < skip_done:
                    skipped += 1
                    continue
                self._append_job_progress(text, job, 0)
        keep = 2 if (turn.jobs and turn.status == "working") else 4
        trail = turn.activity[-keep:] if turn.activity else []
        for idx, event in enumerate(trail):
            style = self._activity_style(event, latest=(idx == len(trail) - 1))
            text.append("\n" + event, style)
        if not turn.jobs and not trail:
            text.append(f"\n… Starting @{turn.lead}", DIM)
        if notes := run_notes(turn, compact=True):
            text.append("\n").append_text(notes)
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
            yield Static("Describe the goal or @mention a worker. Type /help for commands.", id="subtitle")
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

    def on_mount(self):
        self.update(self.label())

    def _model(self) -> str:
        try:
            return self.app.model_for(self.job.provider, self.job.model)
        except Exception:
            return short_model(self.job.model)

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
        model = self._model()
        line = Text.assemble((self.prefix + branch, DIM), ("▾ " if self.expanded else "▸ ", MUTED),
                             ("@" + key, "bold " + COLORS.get(key, ICE)))
        if lead:
            line.append(f"  Lead ({len(self.job.children)})", PEACH)
        if model:
            line.append(indent, DIM).append(model, DIM)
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
        key = job.provider if job else turn.lead
        model = self.app.model_for(key, node.model)
        tag = f"@{key} · {model}" if model else f"@{key}"
        name = f"{job.title}  ·  {tag}" if job else f"Swarm #{turn.id}  ·  {tag}"
        self.query_one(".heading").update(Text(name, "bold " + PEACH))
        body = status_line(node)
        trees = [j for j in ([job, *job.children] if job else turn.assignments) if j.worktree]
        if trees:
            body.append("\n\nWorker worktrees", "bold " + PEACH)
            for worker in trees:
                body.append("\n" + worker.title + "  ", MUTED).append(worker.worktree, ICE)
            body.append("\n")
        body.append("\n" + (job.task if job else turn.request), MUTED)
        if not job and (notes := run_notes(turn, compact=False)):
            body.append("\n\n").append_text(notes)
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
            body.append("\n\nDirect questions stay in this branch.", DIM)
            for msg in job.messages:
                body.append("\n\nYou   ", ICE).append(msg["question"])
                body.append("\nLead  ", PEACH).append(msg["answer"])
            if self.pending:
                body.append("\n\nWaiting for the lead…", PEACH)
        self.query_one("#activity-text").update(body)

    def append_report(self, body: Text, job: Job, prefix: str):
        model = self.app.model_for(job.provider, job.model)
        body.append(f"\n\n{prefix}{job.title}  ", "bold " + PAPER)
        body.append(f"@{job.provider}", COLORS.get(job.provider, ICE))
        if model:
            body.append(f" · {model}", DIM)
        body.append("   ")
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
