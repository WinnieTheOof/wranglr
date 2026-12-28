"""Short-lived, process-local sessions for leads and named workers."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from .providers import Provider, Session
from .state import Job, Project

IDLE_SECONDS = 600
MAX_IDLE = 8


@dataclass
class Entry:
    key: str
    provider: Provider
    branch: Job | None
    isolate: bool
    session: Session
    timer: asyncio.TimerHandle | None = None


def _scope(path: Path, branch: Job | None) -> tuple[Path, int | str]:
    if branch and branch.specialist:
        return path, f"specialist/{branch.provider}/{branch.specialist}"
    if branch and branch.worker_name:
        return path, f"{branch.provider}/{branch.worker_name}"
    # Entry keeps the domain job alive so id() cannot be recycled.
    return path, id(branch)


class AgentSessions:
    """Lease each session to a single prompt. Never share by provider or job title."""

    def __init__(self):
        self._entries: dict[tuple[Path, int | str], Entry] = {}
        self._closing: set[asyncio.Task] = set()

    def _discard(self, scope):
        entry = self._entries.pop(scope, None)
        if entry and entry.timer:
            entry.timer.cancel()
            task = asyncio.create_task(entry.session.close())
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)
        # A checked-out connection will be closed when its lease ends.

    def forget(self, path: Path, branch: Job | None = None):
        self._discard(_scope(path, branch))

    def reset(self, path: Path):
        for scope in list(self._entries):
            if scope[0] == path:
                self._discard(scope)

    async def close(self):
        for scope in list(self._entries):
            self._discard(scope)
        await asyncio.gather(*self._closing)

    @asynccontextmanager
    async def borrow(self, project: Project, key: str, provider: Provider, branch: Job | None):
        scope = _scope(project.path, branch)
        entry = self._entries.get(scope)
        if entry and not entry.timer:
            # Never interrupt an in-flight prompt to answer a side question.
            yield None
            return
        if entry and (entry.key != key or entry.provider != provider or entry.isolate != project.isolate
                      or not entry.session.alive):
            self._discard(scope)
            entry = None
        if not provider.reusable(project.session_mode):
            self._discard(scope)
            yield None
            return
        if entry:
            entry.timer.cancel()
            entry.timer = None
        else:
            entry = Entry(key, provider, branch, project.isolate, Session())
            self._entries[scope] = entry
        success = False
        try:
            yield entry.session
            success = True
        finally:
            current = self._entries.get(scope) is entry
            if current:
                del self._entries[scope]
            if current and success and entry.session.alive:
                entry.timer = asyncio.get_running_loop().call_later(IDLE_SECONDS, self._discard, scope)
                self._entries[scope] = entry
                idle = [s for s, e in self._entries.items() if e.timer]
                if len(idle) > MAX_IDLE:
                    self._discard(idle[0])
            else:
                await entry.session.close()
