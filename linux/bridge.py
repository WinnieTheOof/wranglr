"""Private line-delimited transport between the terminal and the shared engine."""

import asyncio
import json
import signal
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wranglr.__main__ import main
from wranglr.demo import simulate
from wranglr.engine import Engine, MAX_BATCH, SKILL
from wranglr.projects import discover_projects, resolve_directory, search_projects, shorten_path
from wranglr.providers import ProviderError, run_cli, short_model
from wranglr.state import Project, Turn
from wranglr.usage import Usage, Window, read_usage


def emit(**data):
    print(json.dumps(data, ensure_ascii=False, separators=(",", ":")), flush=True)


class Session:
    def __init__(self, store, providers, path, usage):
        self.store = store
        self.demo = usage is not None
        self.dirty = asyncio.Event()
        self.engine = Engine(providers, self.changed, self.approve,
                             simulate if self.demo else run_cli, self.handoff, self.dirty.set,
                             project_changed=self.project_changed, permit=self.permit_tool)
        self.engine.usage.update(usage or {})
        self.projects = store.projects()
        self.pending = {}
        self.tasks = {}
        self.counter = 0
        self.unread = set()
        self.closing = False
        self.candidates = []
        self.search_id = 0
        self.pending_search = None
        self.search_task = None
        self.dirty.set()
        self.refresh = asyncio.Event()
        self.select(path or (self.projects[0].path if self.projects else Path.cwd()))

    def select(self, path):
        project = next((p for p in self.projects if p.path == path), None)
        if project is None:
            project = Project(path, next(iter(self.engine.available), "codex"))
            self.projects.append(project)
        self.current = project
        self.store.visit(project)
        self.unread.discard(path)
        self.candidates = []

    async def search(self):
        # Coalesce keystrokes while discovery or scoring runs in a worker thread.
        while self.pending_search is not None:
            seq, query = self.pending_search
            self.pending_search = None
            current = self.current.path
            if not query or not self.candidates:
                known = [p.path for p in self.projects]
                found = await asyncio.to_thread(discover_projects, current=current, known=known)
                # Demo projects and saved directories that disappeared may be virtual.
                entries = {item["path"]: item for item in found}
                for path in known:
                    item = entries.setdefault(str(path), dict(path=str(path), name=path.name or str(path),
                                                               display=shorten_path(path), git=False))
                    item["open"] = True
                self.candidates = list(entries.values())
                if seq != self.search_id:
                    continue
            matches = await asyncio.to_thread(search_projects, query, self.candidates,
                                              current=current, limit=30)
            if seq == self.search_id:
                emit(event="matches", id=seq, items=matches)

    def model_for(self, key, raw=""):
        provider = self.engine.providers.get(key)
        fallback = self.engine.models.get(key) or (provider.model if provider else "")
        return short_model(raw or fallback)

    def serialize_job(self, job):
        data = asdict(job)
        data["model"] = self.model_for(job.provider, job.model)
        data["children"] = [self.serialize_job(child) for child in job.children]
        return data

    def serialize_turn(self, turn):
        data = asdict(turn)
        data["model"] = self.model_for(turn.lead, turn.model)
        data["jobs"] = [self.serialize_job(job) for job in turn.jobs]
        return data

    def publish(self):
        p = self.current
        providers = []
        for key, provider in self.engine.providers.items():
            quota = self.engine.usage.get(key, Usage())
            five, week = quota.remaining()
            model = short_model(self.engine.models.get(key) or provider.model)
            providers.append(dict(key=key, label=provider.label, installed=bool(provider.command),
                                  model=model, slots=p.slots.get(key, 0), five=five, week=week,
                                  blocked=quota.capacity == 0))
        projects = [dict(name=x.name, path=str(x.path), display=shorten_path(x.path),
                         active=x.active, unread=x.path in self.unread)
                    for x in self.projects]
        emit(event="state", demo=self.demo, projects=projects, selected=self.projects.index(p),
             todos=[asdict(t) for t in p.todos],
             global_todos=[asdict(t) for t in self.store.global_todos()],
             queue=list(p.queue), isolate=p.isolate,
             lead=p.lead, policy=p.handoff, providers=providers, xp=self.store.setting("xp", False),
             turns=[self.serialize_turn(t) for t in p.turns], asking=("ask", p.path) in self.tasks)

    async def updates(self):
        # Wake on provider events or input. Only quota expiry needs an idle timer.
        while True:
            self.dirty.clear()
            self.publish()
            await asyncio.sleep(.04)  # coalesce bursts of concurrent tool activity
            try:
                await asyncio.wait_for(self.dirty.wait(), 30)
            except TimeoutError:
                pass

    def changed(self, project, turn):
        self.store.save(project, turn)
        if project is not self.current and turn.ended:
            self.unread.add(project.path)
        self.dirty.set()

    def project_changed(self, project):
        self.store.visit(project)
        self.dirty.set()

    def _can_start(self, project):
        if project.lead not in self.engine.available:
            return "Choose an installed lead with Ctrl+P."
        if not self.demo and not project.path.is_dir():
            return "Project directory missing."
        return None

    def _start_turn(self, project, text):
        error = self._can_start(project)
        if error:
            raise ValueError(error)
        turn = Turn(text.strip(), project.lead)
        self.store.save(project, turn)
        project.turns.append(turn)
        key = ("turn", project.path)
        self.tasks[key] = asyncio.create_task(self.work(key, project, turn))
        return turn

    async def confirm(self, project, prompt):
        self.counter += 1
        key = self.counter
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            emit(event="permission", token=key, path=str(project.path), prompt=prompt)
            return await future
        finally:
            self.pending.pop(key, None)
            emit(event="resolved", token=key)

    async def approve(self, project, jobs):
        lines = [f"@{j.provider} · {j.title}\n{j.task}" for j in jobs]
        return await self.confirm(project, "Allow these providers for this turn?\n\n" + "\n\n".join(lines))

    async def handoff(self, project, source, target, reason):
        return await self.confirm(project, f"Allow @{source} → @{target} for this turn?\n{reason}\n\n"
                                  "The backup gets the assignment, brief context and project access.")

    async def permit_tool(self, project, provider_key, request):
        provider = self.engine.providers.get(provider_key)
        label = provider.label if provider else provider_key
        heading = request.title or "Tool action"
        if request.kind and request.kind.lower() not in heading.lower():
            heading = f"{heading} [{request.kind}]"
        parts = [f"@{provider_key} ({label}) requests tool permission:", heading]
        if request.detail:
            parts.append(request.detail)
        return await self.confirm(project, "\n\n".join(parts))

    async def work(self, key, project, turn, job=None, question=None):
        try:
            if job:
                await self.engine.ask(project, turn, job, question)
            else:
                await self.engine.execute(project, turn)
        except Exception as exc:
            if job:
                emit(event="notice", text=str(exc))
            else:
                turn.stop(f"Run failed: {exc}", "failed")
                self.changed(project, turn)
        finally:
            if self.tasks.get(key) is asyncio.current_task():
                self.tasks.pop(key, None)
            if (not job and not self.closing and turn.ended and turn.status != "stopped"
                    and project.queue and project in self.projects and not self._can_start(project)):
                next_msg = project.dequeue()
                if next_msg is not None:
                    self._start_turn(project, next_msg)
            self.dirty.set()

    async def usage(self):
        async def poll(key, provider):
            if not provider.command or not provider.streaming:
                return
            try:
                data = await read_usage(key, provider.command[0], self.store.directory)
            except (OSError, EOFError, ValueError, TypeError, KeyError, AttributeError):
                return
            if data and (key not in self.engine.usage or data.checked >= self.engine.usage[key].checked):
                self.engine.usage[key] = data
                self.dirty.set()

        while True:
            self.refresh.clear()
            await asyncio.gather(*(poll(k, p) for k, p in self.engine.providers.items()))
            try:
                await asyncio.wait_for(self.refresh.wait(), 180)
            except TimeoutError:
                pass

    def command(self, data):
        op, _, action = data["op"].partition(".")
        arg = data.get("arg", "")
        p = self.current
        if op in ("send", "ask", "slot", "lead", "cancel", "policy", "isolate", "todo", "queue") and (
                data["selected"] != self.projects.index(p)):
            raise ValueError("Project changed. Check the selected project and try again.")
        if op == "permission":
            pending = self.pending.get(data["id"])
            if pending and not pending.done():
                pending.set_result(arg == "yes")
        elif op == "select":
            if arg:
                target = next((x.path for x in self.projects if str(x.path) == arg), None)
                if target is None:
                    raise ValueError("Select a project first.")
                self.select(target)
            else:
                index = data["id"]
                if not 0 <= index < len(self.projects):
                    raise ValueError("Select a project first.")
                self.select(self.projects[index].path)
        elif op == "search":
            self.search_id = data["id"]
            self.pending_search = self.search_id, arg
            if self.search_task is None or self.search_task.done():
                self.search_task = asyncio.create_task(self.search())
            return
        elif op == "open":
            try:
                path = resolve_directory(arg, p.path) or Path(arg).expanduser().resolve()
                valid = bool(arg.strip()) and (
                    path.is_dir() or (self.demo and any(x.path == path for x in self.projects))
                )
            except (OSError, RuntimeError, ValueError):
                valid = False
            if not valid:
                emit(event="picker_error", id=data.get("id", 0), text="Choose an existing project directory.")
                return
            self.select(path)
            emit(event="opened", id=data.get("id", 0))
        elif op == "remove_project":
            index = data["id"]
            if len(self.projects) <= 1:
                raise ValueError("Keep at least one project open.")
            if not 0 <= index < len(self.projects):
                raise ValueError("Select a project first.")
            target = self.projects[index]
            if target.active or ("ask", target.path) in self.tasks:
                raise ValueError("Wait for this project to finish before removing it.")
            self.store.remove_project(target.path)
            self.projects.pop(index)
            self.unread.discard(target.path)
            self.candidates = []
            if target is p:
                self.select(self.projects[min(index, len(self.projects) - 1)].path)
        elif op == "todo":
            p.update_todo(action, data["id"], arg)
            self.store.visit(p)
        elif op == "global_todo":
            self.store.update_global_todo(action, data["id"], arg)
        elif op == "queue":
            if action == "add":
                p.enqueue(arg)
            elif action == "delete":
                p.remove_queued(data["id"])
            elif action == "clear":
                p.clear_queue()
            elif action == "run":
                if p.active:
                    raise ValueError("A turn is already running.")
                if not p.queue:
                    raise ValueError("Queue is empty.")
                error = self._can_start(p)
                if error:
                    raise ValueError(error)
                next_msg = p.dequeue()
                if next_msg is not None:
                    self._start_turn(p, next_msg)
            else:
                raise ValueError("Unknown queue action.")
        elif op == "send":
            if not arg.strip():
                raise ValueError("Enter a message.")
            if p.active:
                p.enqueue(arg)
                emit(event="sent", selected=self.projects.index(p))
                emit(event="notice", text=f"Queued ({len(p.queue)}) · ^T q to manage")
            else:
                self._start_turn(p, arg)
                emit(event="sent", selected=self.projects.index(p))
        elif op == "ask":
            turn = next(t for t in p.turns if t.id == data["turn"])
            job = turn.assignments[data["id"]]
            key = ("ask", p.path)
            if key not in self.tasks and arg.strip() and job.role == "lead":
                self.tasks[key] = asyncio.create_task(self.work(key, p, turn, job, arg))
        elif op in ("cancel", "cancel_ask"):
            task = self.tasks.get(("turn" if op == "cancel" else "ask", p.path))
            if task and not task.cancelling():
                task.cancel()
        elif op == "xp":
            self.store.configure("xp", not self.store.setting("xp", False))
        elif op == "refresh":
            if self.demo:
                left = self.engine.usage["codex"].remaining()[0]
                self.engine.usage["codex"] = Usage(Window({18: 4, 4: 0}.get(left, 18)), Window(62))
            self.refresh.set()
        elif op in ("slot", "lead", "policy", "isolate"):
            if p.active:
                raise ValueError("Wait for this turn to finish before changing providers.")
            if op == "isolate":
                if self.demo:
                    raise ValueError("Worker isolation needs a real project.")
                p.isolate = not p.isolate
            elif op == "policy":
                if arg not in ("ask", "auto", "off") and arg not in {"to:" + k for k in p.slots}:
                    raise ValueError("Choose an enabled provider.")
                p.handoff = arg
            elif arg not in self.engine.available:
                raise ValueError("Provider unavailable.")
            elif op == "lead":
                p.lead = arg
            else:
                slots = p.slots.copy()
                count = max(0, min(MAX_BATCH, data["id"]))
                if count:
                    slots[arg] = count
                else:
                    slots.pop(arg, None)
                p.roster = slots
            self.store.visit(p)
        self.dirty.set()

    async def run(self):
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=1024 * 1024)
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, reader.feed_eof)
        poll = None if self.demo else asyncio.create_task(self.usage())
        emit(event="skill", text=SKILL)
        updates = asyncio.create_task(self.updates())
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    data = json.loads(line)
                    if data["op"] == "quit":
                        break
                    self.command(data)
                except (KeyError, ValueError, OSError, IndexError, StopIteration, ProviderError) as exc:
                    emit(event="notice", text=str(exc))
        finally:
            self.closing = True
            transport.close()
            tasks = [updates, *self.tasks.values()] + ([poll] if poll else [])
            if self.search_task:
                tasks.append(self.search_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def serve(store, providers, path, usage):
    try:
        asyncio.run(Session(store, providers, path, usage).run())
    finally:
        store.close()


if __name__ == "__main__":
    main(native=serve)
