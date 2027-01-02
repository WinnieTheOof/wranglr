"""Private line-delimited transport between the terminal and the shared engine."""

import asyncio
import json
import signal
import sys
from dataclasses import asdict
from pathlib import Path

if not getattr(globals().get("__loader__"), "archive", None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wranglr.__main__ import main
from wranglr.control import COMMANDS, Controller, complete_command
from wranglr.engine import Engine, MAX_BATCH, SKILL
from wranglr.projects import (
    create_project_directory, discover_projects, resolve_directory, search_projects, shorten_path,
)
from wranglr.providers import ProviderError, run_cli, short_model
from wranglr import repo_config
from wranglr.state import Project, Turn, allow_key_label, normalize_allow_key
from wranglr.usage import Usage


def emit(**data):
    print(json.dumps(data, ensure_ascii=False, separators=(",", ":")), flush=True)


class Session:
    def __init__(self, store, providers, path):
        self.store = store
        self.dirty = asyncio.Event()
        self.engine = Engine(providers, self.changed, self.approve,
                             run_cli, self.handoff, self.dirty.set,
                             project_changed=self.project_changed, permit=self.permit_tool,
                             suspend=self.suspend_tui)
        self.controller = Controller(
            self.engine, store,
            refresh=lambda _: self.dirty.set(),
            notify=lambda text: emit(event="notice", text=str(text)),
            panel=lambda title, text: emit(
                event="panel", title=title, text=text,
                kind="diff" if (title.startswith("Diff") or title == "Project diff") else "text",
            ),
            nvim=lambda text: emit(event="nvim", title="Project diff", text=text, kind="diff"),
        )
        self.projects = store.projects()
        self.pending = {}
        self.pending_suspends = {}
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
            project = Project(path, self.engine.default_lead)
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
                # Saved directories that disappeared may be virtual.
                entries = {item["path"]: item for item in found}
                for path in known:
                    item = entries.setdefault(str(path), dict(path=str(path), name=path.name or str(path),
                                                               display=shorten_path(path), git=False))
                    item["open"] = True
                self.candidates = list(entries.values())
                if seq != self.search_id:
                    continue
            matches = await asyncio.to_thread(search_projects, query, self.candidates,
                                              current=current, limit=30,
                                              include_create=True)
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
            providers.append(dict(key=key, label=provider.label, installed=provider.installed,
                                  model=model, slots=p.slots.get(key, 0), five=five, week=week,
                                  blocked=quota.capacity == 0))
        projects = [dict(name=x.name, path=str(x.path), display=shorten_path(x.path),
                         active=x.active, unread=x.path in self.unread)
                    for x in self.projects]
        emit(event="state", projects=projects, selected=self.projects.index(p),
             focus=p.focus or 0,
             todos=[asdict(t) for t in p.todos],
             global_todos=[asdict(t) for t in self.store.global_todos()],
             queue=list(p.queue), isolate=p.isolate, sessions=p.session_mode,
             review=repo_config.effective_review(p),
             permissions=repo_config.effective_permissions(p),
             lead=p.lead, policy=p.handoff, providers=providers, xp=self.store.setting("xp", False),
             allow_key=normalize_allow_key(self.store.setting("allow_key")),
             turns=[self.serialize_turn(t) for t in p.turns], asking=("ask", p.path) in self.tasks)

    async def updates(self):
        # Wake on provider events or input. Only quota expiry needs an idle timer.
        while True:
            self.dirty.clear()
            self.controller.check_stalls(self.projects)
            self.publish()
            await asyncio.sleep(.04)  # coalesce bursts of concurrent tool activity
            try:
                await asyncio.wait_for(self.dirty.wait(), 30)
            except TimeoutError:
                pass

    def changed(self, project, turn):
        self.store.save(project, turn)
        if project is not self.current and (turn.ended or turn.question):
            self.unread.add(project.path)
        self.dirty.set()

    def project_changed(self, project):
        self.store.visit(project)
        self.dirty.set()

    async def confirm(self, project, prompt, *, kind="confirm", can_suspend=False):
        self.counter += 1
        key = self.counter
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            emit(event="permission", token=key, path=str(project.path), prompt=prompt, kind=kind,
                 can_suspend=1 if can_suspend else 0)
            return await future
        finally:
            self.pending.pop(key, None)
            emit(event="resolved", token=key)

    async def suspend_tui(self, project, provider_key, argv, cwd, banner):
        if not argv:
            return None
        self.counter += 1
        key = self.counter
        future = self.pending_suspends[key] = asyncio.get_running_loop().create_future()
        try:
            emit(event="suspend", token=key, argv=list(argv), cwd=str(cwd), banner=banner)
            result = await future
        finally:
            self.pending_suspends.pop(key, None)
            self.dirty.set()
        if isinstance(result, str):
            text = result.strip()
            if text.lstrip("-").isdigit() and text != "-":
                return int(text)
        return None

    async def approve(self, project, jobs):
        lines = [f"@{j.provider} · {j.title}\n{j.task}" for j in jobs]
        result = await self.confirm(project, "Allow these providers for this turn?\n\n" + "\n\n".join(lines))
        return result in ("yes", "once", "always", True)

    async def handoff(self, project, source, target, reason):
        result = await self.confirm(project, f"Allow @{source} → @{target} for this turn?\n{reason}\n\n"
                                    "The backup gets the assignment, brief context and project access.")
        return result in ("yes", "once", "always", True)

    async def permit_tool(self, project, provider_key, request):
        provider = self.engine.providers.get(provider_key)
        label = provider.label if provider else provider_key
        if request.kind == "suspend":
            parts = [f"@{provider_key} ({label}) needs interactive terminal approval:",
                     request.title or "Interactive permission"]
            if request.command:
                parts.append(f"Command: {request.command}")
            if request.detail:
                parts.append(request.detail)
            decision = await self.confirm(project, "\n\n".join(parts), kind="suspend", can_suspend=True)
            return "suspend" if decision == "suspend" else "deny"
        heading = request.title or "Tool action"
        if request.kind and request.kind.lower() not in heading.lower():
            heading = f"{heading} [{request.kind}]"
        parts = [f"@{provider_key} ({label}) requests tool permission:", heading]
        if request.detail:
            parts.append(request.detail)
        decision = await self.confirm(project, "\n\n".join(parts), kind="tool",
                                      can_suspend=bool(request.can_suspend))
        if decision == "suspend" and request.can_suspend:
            return "suspend"
        if decision == "always":
            return "always"
        return "once" if decision in ("yes", "once", True) else "deny"

    async def work(self, key, project, turn, job, question):
        try:
            await self.engine.ask(project, turn, job, question)
        except Exception as exc:
            emit(event="notice", text=str(exc))
        finally:
            if self.tasks.get(key) is asyncio.current_task():
                self.tasks.pop(key, None)
            self.dirty.set()

    async def usage(self):
        while True:
            self.refresh.clear()
            await self.engine.poll_usage(self.store.directory, self.dirty.set)
            try:
                await asyncio.wait_for(self.refresh.wait(), 180)
            except TimeoutError:
                pass

    def command(self, data):
        op, _, action = data["op"].partition(".")
        arg = data.get("arg", "")
        p = self.current
        if op in ("send", "ask", "slot", "lead", "cancel", "policy", "isolate", "todo", "queue", "permissions") and (
                data["selected"] != self.projects.index(p)):
            raise ValueError("Project changed. Check the selected project and try again.")
        if op == "permission":
            pending = self.pending.get(data["id"])
            if pending and not pending.done():
                pending.set_result(arg)
        elif op == "suspend_done":
            pending = self.pending_suspends.get(data["id"])
            if pending and not pending.done():
                pending.set_result(arg)
            return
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
                valid = bool(arg.strip()) and path.is_dir()
            except (OSError, RuntimeError, ValueError):
                valid = False
            if not valid:
                emit(event="picker_error", id=data.get("id", 0), text="Choose an existing project directory.")
                return
            self.select(path)
            emit(event="opened", id=data.get("id", 0))
        elif op == "create":
            init_git = bool(data.get("id", 1))
            try:
                path, git_ok = create_project_directory(Path(arg), init_git=init_git)
            except ValueError as exc:
                emit(event="picker_error", id=self.search_id, text=str(exc))
                return
            self.select(path)
            emit(event="opened", id=self.search_id)
            label = "Created & initialized Git" if git_ok else "Created project"
            emit(event="notice", text=f"{label} · {shorten_path(path)}")
        elif op == "remove_project":
            index = data["id"]
            if len(self.projects) <= 1:
                raise ValueError("Keep at least one project open.")
            if not 0 <= index < len(self.projects):
                raise ValueError("Select a project first.")
            target = self.projects[index]
            if target.active or self.controller.busy(target) or ("ask", target.path) in self.tasks:
                raise ValueError("Wait for this project to finish before removing it.")
            self.engine.sessions.reset(target.path)
            self.engine.clear_session_allows(target.path)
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
                self.store.visit(p)
            elif action == "delete":
                p.remove_queued(data["id"])
                self.store.visit(p)
            elif action == "clear":
                p.clear_queue()
                self.store.visit(p)
            elif action == "run":
                if p.active:
                    raise ValueError("A turn is already running.")
                self.controller.run_queued(p)
            else:
                raise ValueError("Unknown queue action.")
        elif op == "send":
            if not arg.strip():
                raise ValueError("Enter a message.")
            self.controller.submit(p, arg)
            emit(event="sent", selected=self.projects.index(p))
        elif op == "ask":
            turn = next(t for t in p.turns if t.id == data["turn"])
            job = turn.assignments[data["id"]]
            key = ("ask", p.path)
            if key not in self.tasks and arg.strip() and job.role == "lead":
                self.tasks[key] = asyncio.create_task(self.work(key, p, turn, job, arg))
        elif op == "cancel":
            turn_id = data.get("turn")
            turn = next((t for t in p.active_turns if t.id == turn_id), None)
            self.controller.stop(p, turn)
        elif op == "cancel_ask":
            task = self.tasks.get(("ask", p.path))
            if task and not task.cancelling():
                task.cancel()
        elif op == "xp":
            self.store.configure("xp", not self.store.setting("xp", False))
        elif op == "allow_key":
            key = normalize_allow_key(arg, strict=True)
            self.store.configure("allow_key", key)
            emit(event="notice", text=f"Allow key · {allow_key_label(key)}")
        elif op == "review":
            p.review = not repo_config.effective_review(p)
            self.store.visit(p)
            emit(event="notice", text="Independent review " + ("on" if p.review else "off"))
        elif op == "permissions":
            if arg in ("ask", "workspace", "auto"):
                p.permissions = arg
            else:
                p.cycle_permissions(repo_config.effective_permissions(p))
            if p.permissions == "ask":
                self.engine.clear_session_allows(p.path)
            self.store.visit(p)
            emit(event="notice", text="Tool permissions: " + p.permissions)
        elif op == "diff":
            self.controller.submit(p, "/diff")
        elif op == "complete":
            completed = complete_command(arg, p, self.engine.available)
            emit(event="completed", selected=self.projects.index(p), text=completed)
            return
        elif op == "refresh":
            self.refresh.set()
        elif op in ("slot", "lead", "policy", "isolate", "sessions"):
            if p.active or self.controller.busy(p):
                raise ValueError("Wait for this turn to finish before changing providers.")
            if op in ("isolate", "sessions"):
                self.engine.sessions.reset(p.path)
                if op == "isolate":
                    p.isolate = not p.isolate
                else:
                    p.cycle_sessions()
            elif op == "policy":
                if arg not in ("ask", "auto", "off") and arg not in {"to:" + k for k in p.slots}:
                    raise ValueError("Choose an enabled provider.")
                p.handoff = arg
            elif arg not in self.engine.available:
                raise ValueError("Provider unavailable.")
            elif op == "lead":
                if p.lead != arg:
                    self.engine.sessions.reset(p.path)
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
        poll = asyncio.create_task(self.usage())
        emit(event="skill", text=SKILL,
             commands=[dict(cmd=c, usage=u, summary=s, arg=a) for c, u, s, a in COMMANDS])
        updates = asyncio.create_task(self.updates())
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    data = json.loads(line)
                    if not isinstance(data, dict):
                        continue
                    if data["op"] == "quit":
                        break
                    self.command(data)
                except (KeyError, TypeError, ValueError, OSError, IndexError, StopIteration, ProviderError) as exc:
                    emit(event="notice", text=str(exc))
        finally:
            self.closing = True
            for fut in (*self.pending.values(), *self.pending_suspends.values()):
                if not fut.done():
                    fut.cancel()
            transport.close()
            tasks = [updates, poll, *self.tasks.values()]
            if self.search_task:
                tasks.append(self.search_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.controller.close()


def serve(store, providers, path):
    try:
        asyncio.run(Session(store, providers, path).run())
    finally:
        store.close()


if __name__ == "__main__":
    main(native=serve)
