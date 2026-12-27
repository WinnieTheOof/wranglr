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

    def stop(self, message: str, status: str = "stopped") -> None:
        self.status, self.reply, self.ended = status, message, time.time()
        for job in self.jobs:
            if not job.ended:
                job.status, job.ended = "stopped", self.ended

    @classmethod
    def load(cls, data: str, row_id: int) -> "Turn":
        values = json.loads(data)
        values["jobs"] = [Job(**j) for j in values["jobs"]]
        values["id"] = row_id
        turn = cls(**values)
        if not turn.ended:
            turn.stop("Interrupted before a final reply. Check the project for partial changes.")
        return turn


@dataclass
class Project:
    path: Path
    lead: str
    turns: list[Turn] = field(default_factory=list)
    draft: str = ""

    @property
    def name(self) -> str:
        return self.path.name or str(self.path)

    @property
    def active(self) -> bool:
        return bool(self.turns and not self.turns[-1].ended)


class Store:
    def __init__(self, directory: Path | None = None):
        if directory is not None:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "chat.sqlite3" if directory else ":memory:")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS projects (
                path TEXT PRIMARY KEY, lead TEXT, visited REAL
            );
            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY, project TEXT, data TEXT
            );
            CREATE INDEX IF NOT EXISTS thread ON turns (project, id);
        """)

    def visit(self, project: Project) -> None:
        with self.db:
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
            projects.append(Project(Path(path), lead, [Turn.load(data, key) for key, data in rows]))
        return projects

    def close(self) -> None:
        self.db.close()
