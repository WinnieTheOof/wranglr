"""One project thread per canonical directory, with a durable record of each run."""

import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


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

    @classmethod
    def load(cls, data: dict) -> "Job":
        data["children"] = [cls.load(child) for child in data.get("children", [])]
        return cls(**data)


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

    @property
    def assignments(self) -> list[Job]:
        return [item for job in self.jobs for item in (job, *job.children)]

    def stop(self, message: str, status: str = "stopped") -> None:
        self.status, self.reply, self.ended = status, message, time.time()
        for job in self.assignments:
            if not job.ended:
                job.status, job.ended = "stopped", self.ended

    @classmethod
    def load(cls, data: str, row_id: int) -> "Turn":
        values = json.loads(data)
        values["jobs"] = [Job.load(j) for j in values["jobs"]]
        values["id"] = row_id
        turn = cls(**values)
        if not turn.ended:
            turn.stop("Interrupted before a final reply. Check the project for partial changes.")
        return turn


@dataclass
class Todo:
    text: str
    done: bool = False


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

    def update_todo(self, action: str, index: int = -1, text: str = "") -> None:
        if action != "add" and not 0 <= index < len(self.todos):
            raise ValueError("Select a to-do first.")
        if action in ("add", "edit"):
            text = " ".join(text.split())
            if not text:
                raise ValueError("Enter a to-do.")
            if action == "add":
                self.todos.append(Todo(text))
            else:
                self.todos[index].text = text
        elif action == "toggle":
            self.todos[index].done = not self.todos[index].done
        elif action == "delete":
            self.todos.pop(index)
        else:
            raise ValueError("Unknown to-do action.")

    @property
    def slots(self) -> dict[str, int]:
        # Until customized, a project can use two workers of its lead provider.
        return {self.lead: 2} if self.roster is None else self.roster

    @property
    def name(self) -> str:
        return self.path.name or str(self.path)

    @property
    def active(self) -> bool:
        return bool(self.turns and not self.turns[-1].ended)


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
        return json.loads(row[0]) if row else default

    def configure(self, key: str, value) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def visit(self, project: Project) -> None:
        with self.db:
            preferences = {"handoff": project.handoff, "roster": project.roster,
                           "isolate": project.isolate, "todos": [asdict(t) for t in project.todos]}
            self.db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)",
                                [(f"{key}:{project.path}", json.dumps(value))
                                 for key, value in preferences.items()])
            self.db.execute("""
                INSERT INTO projects VALUES (?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET lead=excluded.lead, visited=excluded.visited
            """, (str(project.path), project.lead, time.time()))

    def save(self, project: Project, turn: Turn) -> None:
        with self.db:
            data = json.dumps(asdict(turn), ensure_ascii=False)
            if turn.id is None:
                row = self.db.execute("INSERT INTO turns(project,data) VALUES (?,?)",
                                      (str(project.path), data))
                turn.id = row.lastrowid
            else:
                self.db.execute("UPDATE turns SET data=? WHERE id=?", (data, turn.id))

    def projects(self) -> list[Project]:
        projects = []
        for path, lead in self.db.execute("SELECT path,lead FROM projects ORDER BY visited DESC"):
            rows = self.db.execute("SELECT id,data FROM turns WHERE project=? ORDER BY id", (path,))
            projects.append(Project(Path(path), lead, [Turn.load(data, key) for key, data in rows],
                                    roster=self.setting("roster:" + path),
                                    handoff=self.setting("handoff:" + path, "ask"),
                                    todos=[Todo(**t) for t in self.setting("todos:" + path, [])],
                                    isolate=self.setting("isolate:" + path, False)))
        return projects

    def close(self) -> None:
        self.db.close()
