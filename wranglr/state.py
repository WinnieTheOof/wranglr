"""One project thread per canonical directory, with a durable record of each run."""

import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

SESSION_MODES = ("auto", "off", "disk")
PERMISSION_MODES = ("ask", "workspace", "auto")
PROJECT_SETTINGS = ("handoff", "roster", "isolate", "queue", "memory", "team", "review", "permissions", "history_start")
DEFAULT_ALLOW_KEY = "enter"
ALLOW_KEYS: tuple[tuple[str, str, str, str], ...] = (
    ("enter", "Enter", "Enter", "Fast default · press Enter to approve"),
    ("space", "Space", "Space", "Approve with the Space bar"),
    ("y", "y", "y", "Single-key approve (y)"),
    ("a", "a", "a", "Single-key approve (a)"),
    ("ctrl+y", "Ctrl+Y", "^Y", "Chorded · avoids accidental typing approvals"),
)
_ALLOW_KEY_ALIASES = {
    "enter": "enter", "return": "enter", "ret": "enter", "cr": "enter", "↵": "enter",
    "space": "space", "spc": "space", " ": "space",
    "y": "y",
    "a": "a",
    "ctrl+y": "ctrl+y", "ctrl-y": "ctrl+y", "^y": "ctrl+y", "c-y": "ctrl+y",
}


def normalize_allow_key(value: str | None, *, strict: bool = False) -> str:
    if isinstance(value, str):
        raw = " " if value == " " else value.strip().lower()
        if raw in _ALLOW_KEY_ALIASES:
            return _ALLOW_KEY_ALIASES[raw]
    if strict:
        choices = ", ".join(key for key, *_ in ALLOW_KEYS)
        raise ValueError(f"Choose an allow key: {choices}")
    return DEFAULT_ALLOW_KEY


def allow_key_label(value: str | None, *, short: bool = False) -> str:
    key = normalize_allow_key(value)
    for item_key, label, hint, _ in ALLOW_KEYS:
        if item_key == key:
            return hint if short else label
    return "Enter"


def matches_allow_key(configured: str | None, pressed: str) -> bool:
    key = normalize_allow_key(configured)
    got = (pressed or "").lower()
    if key == "enter":
        return got in ("enter", "return")
    return got == key


@dataclass
class Job:
    provider: str
    title: str
    task: str
    status: str = "queued"
    result: str = ""
    started: float = 0
    ended: float = 0
    role: str = "worker"
    priority: str = "normal"
    handoff_from: str = ""
    children: list["Job"] = field(default_factory=list)
    activity: list[str] = field(default_factory=list)
    messages: list[dict[str, str]] = field(default_factory=list)
    worktree: str = ""
    model: str = ""
    requested_model: str = ""
    worker_name: str = ""
    specialist: str = ""
    calls: list[dict] = field(default_factory=list)
    report_file: str = ""

    @classmethod
    def load(cls, data: dict) -> "Job":
        allowed = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in allowed}
        values["children"] = [cls.load(child) for child in values.get("children", [])]
        values["model"] = values.get("model") or ""
        values["requested_model"] = values.get("requested_model") or ""
        values["report_file"] = values.get("report_file") or ""
        return cls(**values)


@dataclass
class Turn:
    request: str
    lead: str
    started: float = field(default_factory=time.time)
    ended: float = 0
    status: str = "planning"
    reply: str = ""
    jobs: list[Job] = field(default_factory=list)
    id: int | None = None
    handoff_from: str = ""
    activity: list[str] = field(default_factory=list)
    model: str = ""
    calls: list[dict] = field(default_factory=list)
    question: str = ""
    steering: list[str] = field(default_factory=list)
    clarifications: list[dict[str, str]] = field(default_factory=list)
    parallel: bool = False
    recovery: dict = field(default_factory=dict)
    review: bool = False
    auto_item: str = ""
    review_report: str = ""
    goal: bool = False
    goal_round: int = 0
    goal_audits: int = 0
    goal_stop: bool = False
    last_event: float = 0
    interrupted: bool = False

    def __post_init__(self):
        self.last_event = self.last_event or self.ended or self.started

    @property
    def assignments(self) -> list[Job]:
        return [item for job in self.jobs for item in (job, *job.children)]

    def stop(self, message: str, status: str = "stopped", *, at: float | None = None) -> None:
        self.status, self.reply, self.ended = status, message, at or time.time()
        for job in self.assignments:
            if not job.ended and job.status not in ("done", "partial", "failed"):
                job.status, job.ended = "stopped", self.ended

    @classmethod
    def load(cls, data: str, row_id: int) -> "Turn":
        allowed = {f.name for f in fields(cls)}
        values = {k: v for k, v in json.loads(data).items() if k in allowed}
        values["jobs"] = [Job.load(j) for j in values.get("jobs", [])]
        values["id"] = row_id
        values["model"] = values.get("model") or ""
        turn = cls(**values)
        if not turn.ended:
            # Keep the last checkpoint stable across restarts. A loaded snapshot
            # must never launch a provider or replay parts that already finished.
            turn.interrupted = True
            notice = "Interrupted before a final reply. Check the project for partial changes."
            turn.stop((turn.reply + "\n" + notice).strip(), at=turn.last_event)
        return turn


@dataclass
class Todo:
    text: str
    done: bool = False


def update_todo_list(items: list[Todo], action: str, index: int = -1, text: str = "") -> None:
    if action not in ("add", "edit", "toggle", "done", "undone", "delete"):
        raise ValueError("Unknown to-do action.")
    if action != "add" and not 0 <= index < len(items):
        raise ValueError("Select a to-do first.")
    if action in ("add", "edit"):
        text = " ".join(text.split())
        if not text:
            raise ValueError("Enter a to-do.")
        if action == "add":
            items.append(Todo(text))
        else:
            items[index].text = text
    elif action == "toggle":
        items[index].done = not items[index].done
    elif action == "done":
        items[index].done = True
    elif action == "undone":
        items[index].done = False
    elif action == "delete":
        items.pop(index)


@dataclass
class Project:
    path: Path
    lead: str
    turns: list[Turn] = field(default_factory=list)
    draft: str = ""
    roster: dict[str, int] | None = None
    handoff: str = "ask"
    todos: list[Todo] = field(default_factory=list)
    isolate: bool = False
    queue: list[str] = field(default_factory=list)
    session_mode: str = "auto"
    focus: int | None = None
    memory: list[str] = field(default_factory=list)
    team: dict[str, dict[str, str]] = field(default_factory=dict)
    review: bool | None = None
    permissions: str | None = None
    history_start: int = 0

    def cycle_sessions(self) -> None:
        self.session_mode = SESSION_MODES[(SESSION_MODES.index(self.session_mode) + 1) % len(SESSION_MODES)]

    def cycle_permissions(self, current: str | None = None) -> str:
        active = current if current in PERMISSION_MODES else (
            self.permissions if self.permissions in PERMISSION_MODES else PERMISSION_MODES[0]
        )
        self.permissions = PERMISSION_MODES[(PERMISSION_MODES.index(active) + 1) % len(PERMISSION_MODES)]
        return self.permissions

    def update_todo(self, action: str, index: int = -1, text: str = "") -> None:
        update_todo_list(self.todos, action, index, text)

    def enqueue(self, text: str) -> str:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Enter a message.")
        self.queue.append(cleaned)
        return cleaned

    def dequeue(self) -> str | None:
        return self.queue.pop(0) if self.queue else None

    def remove_queued(self, index: int) -> str:
        if not 0 <= index < len(self.queue):
            raise ValueError("Select a queued message first.")
        return self.queue.pop(index)

    def clear_queue(self) -> None:
        self.queue.clear()

    @property
    def slots(self) -> dict[str, int]:
        # Until customized, a project can use two workers of its lead provider.
        return {self.lead: 2} if self.roster is None else self.roster

    @property
    def name(self) -> str:
        return self.path.name or str(self.path)

    @property
    def active(self) -> bool:
        return any(not t.ended for t in reversed(self.turns))

    @property
    def active_turns(self) -> list[Turn]:
        return [t for t in self.turns if not t.ended]

    @property
    def current_turn(self) -> Turn | None:
        candidates = self.active_turns or self.turns
        if self.focus is not None:
            for turn in reversed(candidates):
                if turn.id == self.focus:
                    return turn
        return candidates[-1] if candidates else None


class Store:
    def __init__(self, directory: Path | None = None):
        self.directory = directory
        if directory is not None:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "chat.sqlite3" if directory else ":memory:")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS projects (
                path TEXT PRIMARY KEY, lead TEXT, visited REAL
            );
            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY, project TEXT, data TEXT
            );
            CREATE INDEX IF NOT EXISTS thread ON turns (project, id);
        """)

    def setting(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def configure(self, key: str, value) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def global_todos(self) -> list[Todo]:
        raw = self.setting("global_todos", [])
        if not isinstance(raw, list):
            return []
        return [Todo(item["text"], bool(item.get("done", False)))
                for item in raw if isinstance(item, dict) and isinstance(item.get("text"), str)]

    def save_global_todos(self, items: list[Todo]) -> None:
        self.configure("global_todos", [asdict(t) for t in items])

    def update_global_todo(self, action: str, index: int = -1, text: str = "") -> list[Todo]:
        items = self.global_todos()
        update_todo_list(items, action, index, text)
        self.save_global_todos(items)
        return items

    def visit(self, project: Project) -> None:
        with self.db:
            preferences = {key: getattr(project, key) for key in PROJECT_SETTINGS}
            preferences.update(sessions=project.session_mode, todos=[asdict(t) for t in project.todos])
            self.db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)",
                                [(f"{key}:{project.path}", json.dumps(value))
                                 for key, value in preferences.items()])
            self.db.execute("""
                INSERT INTO projects VALUES (?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET lead=excluded.lead, visited=excluded.visited
            """, (str(project.path), project.lead, time.time()))

    def remove_project(self, path: Path) -> bool:
        with self.db:
            row = self.db.execute("DELETE FROM projects WHERE path=?", (str(path),))
            self.db.execute("DELETE FROM turns WHERE project=?", (str(path),))
            self.db.executemany("DELETE FROM settings WHERE key=?",
                                [(f"{key}:{path}",) for key in (*PROJECT_SETTINGS, "todos", "sessions")])
            return row.rowcount > 0

    def save(self, project: Project, turn: Turn) -> None:
        data = json.dumps(asdict(turn), ensure_ascii=False)
        path = str(project.path)
        with self.db:
            if turn.id is None:
                # Dequeue and record its launch together. Subsequent progress
                # callbacks must not overwrite a newer queue snapshot.
                self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                                ("queue:" + path, json.dumps(project.queue)))
                row = self.db.execute("INSERT INTO turns(project,data) VALUES (?,?)", (path, data))
            else:
                self.db.execute("UPDATE turns SET data=? WHERE project=? AND id=?", (data, path, turn.id))
                return
        turn.id = row.lastrowid

    def projects(self) -> list[Project]:
        projects = []
        for path, lead in self.db.execute("SELECT path,lead FROM projects ORDER BY visited DESC"):
            rows = self.db.execute("SELECT id,data FROM turns WHERE project=? ORDER BY id", (path,))
            loaded_turns = []
            for key, data in rows:
                try:
                    loaded_turns.append(Turn.load(data, key))
                except (ValueError, TypeError, KeyError):
                    continue
            projects.append(Project(Path(path), lead, loaded_turns,
                                    roster=self.setting("roster:" + path),
                                    handoff=self.setting("handoff:" + path, "ask"),
                                    todos=[Todo(t["text"], bool(t.get("done", False)))
                                           for t in self.setting("todos:" + path, [])
                                           if isinstance(t, dict) and isinstance(t.get("text"), str)],
                                    isolate=self.setting("isolate:" + path, False),
                                    session_mode=self.setting("sessions:" + path, "auto"),
                                    queue=self.setting("queue:" + path, []),
                                    memory=self.setting("memory:" + path, []),
                                    team=self.setting("team:" + path, {}),
                                    review=self.setting("review:" + path),
                                    permissions=self.setting("permissions:" + path),
                                    history_start=self.setting("history_start:" + path, 0)))
        return projects

    def close(self) -> None:
        self.db.close()
