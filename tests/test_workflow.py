"""End-to-end tests for live steering, concurrent runs, memory, specialists, review, recovery, autonomy, and UI."""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wranglr import journal
from wranglr.control import Controller, complete_command, suggest_commands
from wranglr.engine import Engine
from wranglr.providers import Provider, discover
from wranglr.state import Job, Project, Store, Todo, Turn
from wranglr.usage import Usage, Window


class WorkflowEngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.providers = {
            "codex": Provider("Codex", ("fake-codex",), input_price=10.0, output_price=30.0),
            "claude": Provider("Claude", ("fake-claude",), input_price=3.0, output_price=15.0),
            "agy": Provider("Agy", ("fake-agy",), input_price=1.0, output_price=4.0),
        }
        self.runner = AsyncMock()
        self.approve = AsyncMock(return_value=True)
        self.panels: list[tuple[str, str]] = []
        self.notices: list[str] = []
        self.nvim_views: list[str] = []
        self.engine = Engine(
            self.providers,
            lambda p, t: self.store.save(p, t),
            self.approve,
            self.runner,
            project_changed=lambda p: self.store.visit(p),
        )
        self.project = Project(self.root / "repo", "codex", roster={"codex": 2, "claude": 1, "agy": 1})
        self.project.path.mkdir()
        self.store.visit(self.project)
        self.controller = Controller(
            self.engine,
            self.store,
            notify=self.notices.append,
            panel=lambda title, text: self.panels.append((title, text)),
            nvim=self.nvim_views.append,
        )
        self.addAsyncCleanup(self.controller.close)

    async def wait_idle(self, timeout=5.0):
        async with asyncio.timeout(timeout):
            while self.controller.tasks:
                await asyncio.sleep(0.01)

    async def test_clarification_question_concurrent_also_and_focus(self):
        release_second = asyncio.Event()
        prompts = []

        async def run(provider, prompt, cwd):
            prompts.append((provider.label, prompt))
            data = json.loads(prompt.splitlines()[-1])
            req = data.get("request", "")
            if req == "Design storage":
                if not data.get("clarifications"):
                    return json.dumps({"question": "SQLite or Postgres?"})
                ans = data["clarifications"][-1]["answer"]
                return f"Using {ans} for storage."
            await release_second.wait()
            return "Second task done."

        self.runner.side_effect = run
        self.controller.submit(self.project, "Design storage")
        async with asyncio.timeout(5):
            while not self.project.turns[0].question:
                await asyncio.sleep(0.01)
        first = self.project.turns[0]
        self.assertEqual("question", first.status)
        self.assertEqual("SQLite or Postgres?", first.question)

        # Start independent work concurrently while the first run waits for clarification.
        self.controller.submit(self.project, "/also Run independent check")
        self.assertEqual(2, len(self.project.active_turns))
        second = self.project.turns[1]
        self.assertEqual(second.id, self.project.focus)

        # Focus back to first run and answer via plain chat.
        self.controller.submit(self.project, f"/focus #{first.id}")
        self.assertEqual(first.id, self.project.focus)
        self.controller.submit(self.project, "Postgres")

        release_second.set()
        await self.wait_idle()
        self.assertEqual("done", first.status)
        self.assertEqual("Using Postgres for storage.", first.reply)
        self.assertEqual([{"question": "SQLite or Postgres?", "answer": "Postgres"}], first.clarifications)
        self.assertEqual("done", second.status)
        self.assertEqual("Second task done.", second.reply)

    async def test_live_steering_checkpoint_and_immediate_replan(self):
        worker_started = asyncio.Event()
        worker_release = asyncio.Event()
        seen_prompts = []

        async def run(provider, prompt, cwd):
            seen_prompts.append(prompt)
            if prompt.startswith("You are a worker"):
                worker_started.set()
                await worker_release.wait()
                return "worker done"
            data = json.loads(prompt.splitlines()[-1])
            if not data.get("workers"):
                return json.dumps({"tasks": [["claude", "Check", "Inspect files"]]})
            return "Final with steering: " + "; ".join(data.get("steering", []))

        self.runner.side_effect = run
        self.controller.submit(self.project, "Build feature")
        await asyncio.wait_for(worker_started.wait(), 5)
        turn = self.project.turns[0]
        self.controller.submit(self.project, "/steer Keep changes minimal")
        worker_release.set()
        await self.wait_idle()
        self.assertEqual("done", turn.status)
        self.assertIn("Keep changes minimal", turn.reply)

        # Now test /steer! immediate interrupt + replan with recovery snapshot.
        stuck = asyncio.Event()

        async def run_interrupt(provider, prompt, cwd):
            data = json.loads(prompt.splitlines()[-1])
            if not data.get("recovery"):
                stuck.set()
                await asyncio.sleep(60)
            return "Replanned: " + "; ".join(data["recovery"]["steering"])

        self.runner.side_effect = run_interrupt
        self.controller.submit(self.project, "Long job")
        await asyncio.wait_for(stuck.wait(), 5)
        old = self.project.turns[-1]
        self.controller.submit(self.project, f"/steer! #{old.id} Switch approach")
        await self.wait_idle()
        self.assertEqual("stopped", old.status)
        replanned = self.project.turns[-1]
        self.assertEqual("done", replanned.status)
        self.assertEqual("Replanned: Switch approach", replanned.reply)
        self.assertEqual(old.id, replanned.recovery["id"])

    async def test_memory_devlog_restart_and_recovery(self):
        prompts = []

        async def run(provider, prompt, cwd):
            prompts.append(json.loads(prompt.splitlines()[-1]))
            return "Completed step."

        self.runner.side_effect = run
        self.controller.submit(self.project, "/remember Always keep SQLite local.")
        self.controller.submit(self.project, "/memory")
        self.assertIn("Always keep SQLite local.", self.panels[-1][1])

        self.controller.submit(self.project, "First task")
        await self.wait_idle()
        self.assertEqual(["Always keep SQLite local."], prompts[-1]["memory"])

        # Restart drops earlier chat history but retains memory and recent milestones.
        self.controller.submit(self.project, "/restart")
        self.controller.submit(self.project, "Second task")
        await self.wait_idle()
        self.assertEqual([], prompts[-1]["history"])
        self.assertEqual(["Always keep SQLite local."], prompts[-1]["memory"])
        self.assertEqual("First task", prompts[-1]["milestones"][-1]["task"])

        self.controller.submit(self.project, "/devlog")
        self.assertIn("First task", self.panels[-1][1])
        self.assertIn("Second task", self.panels[-1][1])

        # Simulate a crash during an active run and reload from Store.
        crashed = Turn("Interrupted task", "codex", status="working",
                       jobs=[Job("claude", "Done part", "Step 1", "done", "Finished step 1")])
        self.store.save(self.project, crashed)
        reloaded = self.store.projects()[0]
        loaded_turn = reloaded.turns[-1]
        self.assertTrue(loaded_turn.interrupted)
        self.assertEqual("stopped", loaded_turn.status)
        snap = journal.recovery(loaded_turn)
        self.assertEqual(1, len(snap["completed"]))
        self.assertEqual("Done part", snap["completed"][0]["title"])

        # Forget pin removes it from future prompts.
        self.controller.submit(self.project, "/forget 1")
        self.assertEqual([], self.project.memory)

    async def test_specialists_auto_routing_peer_review_and_stats(self):
        async def run(provider, prompt, cwd):
            if prompt.startswith("You are an independent peer reviewer"):
                self.assertEqual("Agy", provider.label)
                return "LGTM, no regressions found."
            if prompt.startswith("You are the backend domain lead"):
                self.assertEqual("Claude", provider.label)
                return "Backend indexes look good."
            if prompt.startswith("You are a worker"):
                self.assertEqual("Agy", provider.label)
                return "Cheap worker finished."
            data = json.loads(prompt.splitlines()[-1])
            if not data.get("workers"):
                return json.dumps({
                    "hire": [{"name": "backend", "provider": "claude", "role": "API and DB"}],
                    "tasks": [
                        {"specialist": "backend", "task": "Inspect queries"},
                        {"provider": "auto", "title": "Quick lint", "task": "Check formatting"},
                    ],
                })
            return "All checks green."

        self.runner.side_effect = run
        self.controller.submit(self.project, "/review on")
        self.assertTrue(self.project.review)
        self.controller.submit(self.project, "Audit project")
        await self.wait_idle()

        turn = self.project.turns[-1]
        self.assertEqual("done", turn.status, turn.reply)
        self.assertIn("backend", self.project.team)
        self.assertEqual("backend", turn.jobs[0].specialist)
        self.assertEqual("lead", turn.jobs[0].role)
        self.assertEqual("agy", turn.jobs[1].provider)
        self.assertIn("@agy · LGTM", turn.review_report)

        self.controller.submit(self.project, "/team")
        self.assertIn("backend [claude]: API and DB", self.panels[-1][1])
        self.controller.submit(self.project, "/stats")
        self.assertIn("codex:", self.panels[-1][1])
        self.assertIn("agy:", self.panels[-1][1])

        self.controller.submit(self.project, "/fire backend")
        self.assertNotIn("backend", self.project.team)

    async def test_autonomy_runs_approved_todos_and_stops(self):
        self.project.todos = [Todo("Item one"), Todo("Item two"), Todo("Item three")]
        self.store.visit(self.project)

        async def run(provider, prompt, cwd):
            data = json.loads(prompt.splitlines()[-1])
            req = data["request"]
            idx = next(i for i, t in enumerate(self.project.todos) if t.text == req)
            return f"Done {req}.\n```wranglr-todos\n[{{\"action\":\"done\",\"index\":{idx}}}]\n```"

        self.runner.side_effect = run
        self.controller.submit(self.project, "/auto 2")
        await self.wait_idle()
        self.assertEqual([True, True, False], [t.done for t in self.project.todos])
        self.assertNotIn(self.project.path, self.controller.auto)

    async def test_acp_metrics_and_persistent_specialist_session(self):
        script = r'''
import json, os, sys
sid = str(os.getpid())
def send(obj):
    print(json.dumps(obj), flush=True)
for i, line in enumerate(sys.stdin, 1):
    req = json.loads(line)
    m = req["method"]
    if i == 1:
        res = {"protocolVersion": 1}
    elif i == 2:
        res = {"sessionId": sid}
    else:
        text = req["params"]["prompt"][0]["text"]
        if text.startswith("You are the backend domain lead"):
            reply = "spec:" + sid + ":" + str(i)
        else:
            data = json.loads(text.splitlines()[-1])
            if not data.get("workers"):
                reply = json.dumps({"tasks": [{"specialist": "backend", "task": "check"}]})
            else:
                reply = "lead:" + data["workers"][0]["report"]
        send({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "usage_update",
            "usage": {"input_tokens": 100, "output_tokens": 50, "cached_tokens": 20},
        }}})
        send({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply},
        }}})
        res = {"stopReason": "end_turn"}
    send({"id": i, "result": res})
'''
        cli = self.root / "acp_agent"
        cli.write_text(f"#!{sys.executable}\n" + script)
        cli.chmod(0o700)
        cfg = self.root / "providers.toml"
        cfg.write_text(f'''builtins = false
[providers.local]
protocol = "acp"
command = ["{cli}"]
input_price = 2.0
output_price = 6.0
''')
        with patch("wranglr.providers.executable", return_value=None):
            providers = discover(cfg)
        engine = Engine(providers, lambda *_: None, AsyncMock())
        self.addAsyncCleanup(engine.sessions.close)
        project = Project(self.project.path, "local", roster={"local": 2},
                          team={"backend": {"provider": "local", "role": "API"}})
        t1 = Turn("first", "local")
        project.turns.append(t1)
        await engine.execute(project, t1)
        t2 = Turn("second", "local")
        project.turns.append(t2)
        await engine.execute(project, t2)
        self.assertEqual("done", t1.status, t1.reply)
        self.assertEqual("done", t2.status, t2.reply)
        # Same specialist PID reused across two turns!
        pid1 = t1.jobs[0].result.split(":")[1]
        pid2 = t2.jobs[0].result.split(":")[1]
        self.assertEqual(pid1, pid2)
        self.assertTrue(t1.calls)
        self.assertEqual(100, t1.calls[0]["input_tokens"])
        self.assertIn("estimated_cost_usd", t1.calls[0])

    async def test_search_export_and_stall_alerts(self):
        self.controller.submit(self.project, "/remember Postgres pool max is 12")
        self.runner.return_value = "Migrated authentication middleware to JWT."
        self.controller.submit(self.project, "Upgrade auth layer")
        await self.wait_idle()

        self.controller.submit(self.project, "/search jwt auth")
        self.assertIn("Upgrade auth layer", self.panels[-1][1])
        self.assertIn("JWT", self.panels[-1][1])

        self.controller.submit(self.project, "/search postgres pool")
        self.assertIn("Memory #1", self.panels[-1][1])

        self.controller.submit(self.project, "/export devlog")
        exported = self.project.path / ".wranglr/devlog.md"
        self.assertTrue(exported.exists())
        text = exported.read_text()
        self.assertIn("Postgres pool max is 12", text)
        self.assertIn("Upgrade auth layer", text)

        self.controller.submit(self.project, "/export stats")
        self.assertTrue((self.project.path / ".wranglr/stats.md").exists())

        # Stall detection alerts once per stalled run, ignores pending clarification questions.
        stalled = Turn("Slow build", "codex", status="working", started=100.0, last_event=100.0)
        self.store.save(self.project, stalled)
        self.project.turns.append(stalled)
        before = len(self.notices)
        found = self.controller.check_stalls([self.project], threshold=60.0)
        self.assertEqual(1, len(found))
        self.assertEqual(before + 1, len(self.notices))
        self.assertIn("idle for", self.notices[-1])
        # Second check does not spam duplicate notices.
        self.controller.check_stalls([self.project], threshold=60.0)
        self.assertEqual(before + 1, len(self.notices))
        # Clarification question is not considered a stall.
        stalled.question = "Continue?"
        self.assertEqual([], self.controller.check_stalls([self.project], threshold=60.0))

    async def test_allowkey_setting_aliases_and_completion(self):
        from wranglr.control import complete_command, suggest_commands
        from wranglr.state import allow_key_label, matches_allow_key, normalize_allow_key

        self.assertEqual("enter", normalize_allow_key(None))
        self.assertEqual("enter", normalize_allow_key("return", strict=True))
        self.assertEqual("space", normalize_allow_key(" ", strict=True))
        self.assertEqual("ctrl+y", normalize_allow_key("^Y", strict=True))
        self.assertEqual("^Y", allow_key_label("ctrl+y", short=True))
        self.assertEqual("Enter", allow_key_label("enter"))
        self.assertTrue(matches_allow_key("enter", "enter"))
        self.assertFalse(matches_allow_key("enter", "y"))
        self.assertTrue(matches_allow_key("space", "space"))
        self.assertTrue(matches_allow_key("y", "Y"))
        self.assertTrue(matches_allow_key("ctrl+y", "ctrl+y"))
        with self.assertRaises(ValueError):
            normalize_allow_key("ctrl+a", strict=True)

        self.assertEqual("/allowkey space", complete_command("/allowkey sp", self.project))
        self.assertTrue(any(s["cmd"] == "/allowkey" for s in suggest_commands("/allow", self.project)))

        self.controller.submit(self.project, "/allowkey")
        self.assertIn("Allow key: Enter", self.notices[-1])

        self.controller.submit(self.project, "/allowkey space")
        self.assertEqual("space", self.store.setting("allow_key"))
        self.assertIn("Allow key · Space", self.notices[-1])

        self.controller.submit(self.project, "/allowkey ^y")
        self.assertEqual("ctrl+y", self.store.setting("allow_key"))
        self.assertIn("Allow key · Ctrl+Y", self.notices[-1])

        with self.assertRaises(ValueError):
            self.controller.submit(self.project, "/allowkey bogus")

    async def test_goal_mode_audits_multi_round_and_supports_off_and_blocked(self):
        # 1) Multi-round goal exceeds normal 3-round cap, triggers automatic audit when
        # marker is omitted, and strips <!-- GOAL_COMPLETE --> on completion.
        round_num = 0
        seen_prompts = []

        async def run_goal(provider, prompt, cwd):
            nonlocal round_num
            if prompt.startswith("You are a worker"):
                return "worker ok"
            seen_prompts.append(prompt)
            round_num += 1
            if round_num <= 4:
                return json.dumps({"tasks": [["codex", f"Step {round_num}", f"Do step {round_num}"]]})
            if round_num == 5:
                # Missing GOAL_COMPLETE triggers automatic audit round.
                return "All four steps look done."
            payload = json.loads(prompt.splitlines()[-1])
            self.assertIn("goal_audit", payload)
            return "Verified all checks and tests.\n\n<!-- GOAL_COMPLETE -->"

        self.runner.side_effect = run_goal
        self.controller.submit(self.project, "/goal Ship complete feature")
        await self.wait_idle()

        turn = self.project.turns[-1]
        self.assertTrue(turn.goal)
        self.assertEqual("done", turn.status, turn.reply)
        self.assertEqual(4, len(turn.jobs))
        self.assertEqual(1, turn.goal_audits)
        self.assertEqual("Verified all checks and tests.", turn.reply)
        self.assertNotIn("GOAL_COMPLETE", turn.reply)
        self.assertTrue(any("Goal audit 1/" in line for line in turn.activity))
        self.assertTrue(any("Goal complete" in line for line in turn.activity))

        # 2) /goal with no args opens Goal mode info panel.
        self.controller.submit(self.project, "/goal")
        self.assertEqual("Goal mode", self.panels[-1][0])

        # 3) <!-- GOAL_BLOCKED --> finishes as partial with marker stripped.
        self.runner.side_effect = None
        self.runner.return_value = "Need API key to continue.\n<!-- GOAL_BLOCKED -->"
        self.controller.submit(self.project, "/goal Deploy production")
        await self.wait_idle()
        blocked = self.project.turns[-1]
        self.assertEqual("partial", blocked.status)
        self.assertEqual("Need API key to continue.", blocked.reply)

        # 4) /goal off asks an active goal to wrap up without forcing audit rounds.
        gate = asyncio.Event()
        started = asyncio.Event()

        async def run_stoppable(provider, prompt, cwd):
            started.set()
            await gate.wait()
            return "Wrapped up cleanly without marker."

        self.runner.side_effect = run_stoppable
        self.controller.submit(self.project, "/goal Long audit")
        await asyncio.wait_for(started.wait(), 5)
        self.controller.submit(self.project, "/goal off")
        gate.set()
        await self.wait_idle()
        stopped_goal = self.project.turns[-1]
        self.assertEqual("done", stopped_goal.status)
        self.assertEqual(0, stopped_goal.goal_audits)
        self.assertEqual("Wrapped up cleanly without marker.", stopped_goal.reply)

    async def test_permissions_command_session_allow_and_goal_workspace_auto_approval(self):
        # ACP script that requests three permissions in one prompt:
        # 1) in-workspace edit, 2) safe test command, 3) external git push
        script = r'''
import json, sys
def send(o): print(json.dumps(o), flush=True)
def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None
init = recv()
send({'jsonrpc': '2.0', 'id': init['id'], 'result': {'protocolVersion': 1}})
sess = recv()
send({'jsonrpc': '2.0', 'id': sess['id'], 'result': {'sessionId': 's-pol'}})
while req := recv():
    text = req['params']['prompt'][0]['text']
    data = json.loads(text.splitlines()[-1])
    tag = data.get('request', '')
    if tag == 'TWO_EDITS':
        calls = [
            (10, {'toolCallId': 'e1', 'title': 'Edit a.py', 'kind': 'edit', 'locations': [{'path': 'a.py'}]}),
            (11, {'toolCallId': 'e2', 'title': 'Edit b.py', 'kind': 'edit', 'locations': [{'path': 'b.py'}]}),
        ]
    else:
        calls = [
            (20, {'toolCallId': 'c1', 'title': 'Edit app.py', 'kind': 'edit', 'locations': [{'path': 'app.py'}]}),
            (21, {'toolCallId': 'c2', 'title': 'Run tests', 'kind': 'execute', 'rawInput': {'CommandLine': 'pytest -q'}}),
            (22, {'toolCallId': 'c3', 'title': 'Push git', 'kind': 'execute', 'rawInput': {'CommandLine': 'git push origin main'}}),
        ]
    outcomes = []
    for rid, tc in calls:
        send({'jsonrpc': '2.0', 'id': rid, 'method': 'session/request_permission', 'params': {
            'sessionId': 's-pol',
            'toolCall': tc,
            'options': [
                {'optionId': 'allow_once', 'kind': 'allow_once', 'name': 'Allow once'},
                {'optionId': 'allow_always', 'kind': 'allow_always', 'name': 'Allow always'},
                {'optionId': 'reject_once', 'kind': 'reject_once', 'name': 'Deny'},
            ],
        }})
        resp = recv()
        outcomes.append(resp['result']['outcome']['optionId'])
    suffix = '\n<!-- GOAL_COMPLETE -->' if 'Autonomous /goal mode' in text else ''
    send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's-pol', 'update': {
        'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': ','.join(outcomes) + suffix}
    }}})
    send({'jsonrpc': '2.0', 'id': req['id'], 'result': {'stopReason': 'end_turn'}})
'''
        cli = self.root / "acp_perm"
        cli.write_text(f"#!{sys.executable}\n" + script)
        cli.chmod(0o700)
        providers = {"agy": Provider("Agy", (str(cli), "--stdio"), protocol="acp")}
        prompted = []
        decision_mode = ["always"]

        async def permit(project, key, req):
            prompted.append(req.title)
            return decision_mode[0]

        engine = Engine(providers, lambda p, t: self.store.save(p, t), AsyncMock(return_value=True), permit=permit)
        self.addAsyncCleanup(engine.sessions.close)
        proj = Project(self.project.path, "agy", session_mode="off")
        self.store.visit(proj)
        ctrl = Controller(engine, self.store, notify=self.notices.append)
        self.addAsyncCleanup(ctrl.close)

        # 1) ask mode with "always" decision remembers kind across calls in the session.
        ctrl.submit(proj, "TWO_EDITS")
        while ctrl.tasks:
            await asyncio.sleep(0.01)
        self.assertEqual(["Edit a.py"], prompted)
        self.assertEqual("allow_always,allow_always", proj.turns[-1].reply)

        # Switching back to /permissions ask clears session allows.
        prompted.clear()
        ctrl.submit(proj, "/permissions ask")
        decision_mode[0] = "once"
        ctrl.submit(proj, "TWO_EDITS")
        while ctrl.tasks:
            await asyncio.sleep(0.01)
        self.assertEqual(["Edit a.py", "Edit b.py"], prompted)

        # 2) /permissions workspace auto-allows local edit & pytest, still prompts for git push.
        prompted.clear()
        decision_mode[0] = "deny"
        ctrl.submit(proj, "/permissions workspace")
        self.assertEqual("workspace", proj.permissions)
        ctrl.submit(proj, "MIXED")
        while ctrl.tasks:
            await asyncio.sleep(0.01)
        self.assertEqual(["Push git"], prompted)
        self.assertEqual("allow_once,allow_once,reject_once", proj.turns[-1].reply)

        # 3) /permissions auto allows everything (including git push) without prompting.
        prompted.clear()
        ctrl.submit(proj, "/permissions auto")
        ctrl.submit(proj, "MIXED")
        while ctrl.tasks:
            await asyncio.sleep(0.01)
        self.assertEqual([], prompted)
        self.assertEqual("allow_always,allow_always,allow_always", proj.turns[-1].reply)

        # 4) /goal while project is in ask mode automatically uses workspace permissions.
        prompted.clear()
        ctrl.submit(proj, "/permissions ask")
        decision_mode[0] = "deny"
        ctrl.submit(proj, "/goal MIXED")
        while ctrl.tasks:
            await asyncio.sleep(0.01)
        self.assertEqual(["Push git"], prompted)
        self.assertEqual("allow_once,allow_once,reject_once", proj.turns[-1].reply)

        # Persistence check for project.permissions
        ctrl.submit(proj, "/permissions workspace")
        reloaded = next(p for p in self.store.projects() if p.path == proj.path)
        self.assertEqual("workspace", reloaded.permissions)

        # Command suggestions cover /goal and /permissions
        self.assertEqual("/permissions ", complete_command("/perm", proj, {"agy": "Agy"}))

    async def test_live_orchestrator_progress_milestones_and_activity_wakeups(self):
        wakeups = 0

        def on_activity():
            nonlocal wakeups
            wakeups += 1

        async def run(provider, prompt, cwd):
            if "You are a worker." in prompt:
                return "Worker report ok"
            if '"workers":[]' in prompt:
                return json.dumps({
                    "tasks": [
                        ["codex", "Parse input", "Check parser"],
                        ["claude", "Verify tests", "Run checks"],
                    ]
                })
            return "All done."

        engine = Engine(
            self.providers,
            lambda p, t: self.store.save(p, t),
            AsyncMock(return_value=True),
            run,
            activity=on_activity,
        )
        proj = Project(self.project.path, "codex", roster={"codex": 2, "claude": 1})
        self.store.visit(proj)
        ctrl = Controller(engine, self.store, notify=self.notices.append)
        self.addAsyncCleanup(ctrl.close)

        ctrl.submit(proj, "Run parallel tasks")
        while ctrl.tasks:
            await asyncio.sleep(0.01)

        turn = proj.turns[-1]
        self.assertEqual("done", turn.status)
        self.assertEqual("All done.", turn.reply)
        joined = "\n".join(turn.activity)
        self.assertIn("◆ Planning with @codex", joined)
        self.assertIn("→ Dispatched 2 tasks (@codex, @claude)", joined)
        self.assertIn("✓ @codex · Parse input", joined)
        self.assertIn("✓ @claude · Verify tests", joined)
        self.assertIn("◆ Synthesizing 2 reports", joined)
        self.assertGreaterEqual(wakeups, 5)
        self.assertTrue(any(s["insert"] == "/permissions workspace"
                            for s in suggest_commands("/permissions w", proj, {"agy": "Agy"})))
        self.assertTrue(any(s["insert"] == "/goal off"
                            for s in suggest_commands("/goal o", proj, {"agy": "Agy"})))

    async def test_suspend_fallback_on_permission_prompt_and_slash_suspend(self):
        from dataclasses import replace
        from wranglr.providers import BUILTINS, PermissionPromptError

        # 1) Headless PermissionPromptError -> suspend fallback -> automatic single retry.
        attempts = 0
        seen_requests = []
        suspend_calls = []

        async def flaky_runner(provider, prompt, cwd):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise PermissionPromptError("Codex exited 1. Approval required in terminal")
            return "RECOVERED_AFTER_SUSPEND"

        async def permit(project, key, req):
            seen_requests.append((key, req))
            return "suspend"

        async def suspend_handler(project, key, argv, cwd, banner):
            suspend_calls.append((key, argv, cwd, banner))
            return 0

        providers = {
            "codex": Provider("Codex", ("/usr/bin/codex", "exec"), "jsonl",
                              usage_source="codex", interactive_command=("/usr/bin/codex",)),
            "remote": Provider("Remote", (), "openai", endpoint="http://127.0.0.1:11434/v1"),
        }
        engine = Engine(
            providers, lambda p, t: self.store.save(p, t),
            AsyncMock(return_value=True), flaky_runner,
            permit=permit, suspend=suspend_handler,
        )
        proj = Project(self.project.path, "codex")
        self.store.visit(proj)
        ctrl = Controller(engine, self.store, notify=self.notices.append)
        self.addAsyncCleanup(ctrl.close)

        ctrl.submit(proj, "Run needing approval")
        while ctrl.tasks:
            await asyncio.sleep(0.01)

        turn = proj.turns[-1]
        self.assertEqual("done", turn.status)
        self.assertEqual("RECOVERED_AFTER_SUSPEND", turn.reply)
        self.assertEqual(2, attempts)
        self.assertEqual(1, len(seen_requests))
        self.assertEqual("suspend", seen_requests[0][1].kind)
        self.assertTrue(seen_requests[0][1].can_suspend)
        self.assertEqual(1, len(suspend_calls))
        self.assertEqual(("/usr/bin/codex", "-C", str(proj.path)), suspend_calls[0][1])

        # 2) Declining fallback fails without suspending.
        attempts = 0
        suspend_calls.clear()

        async def deny_permit(project, key, req):
            return "deny"

        engine.permit = deny_permit
        ctrl.submit(proj, "Run declined")
        while ctrl.tasks:
            await asyncio.sleep(0.01)
        self.assertEqual("failed", proj.turns[-1].status)
        self.assertEqual([], suspend_calls)

        # 3) Always failing with PermissionPromptError only retries once (no infinite loop).
        always_calls = 0

        async def always_prompt(provider, prompt, cwd):
            nonlocal always_calls
            always_calls += 1
            raise PermissionPromptError("Approval required")

        engine.run = always_prompt
        engine.permit = permit
        ctrl.submit(proj, "Loop guard")
        while ctrl.tasks:
            await asyncio.sleep(0.01)
        self.assertEqual("failed", proj.turns[-1].status)
        self.assertEqual(2, always_calls)
        self.assertEqual(1, len(suspend_calls))

        # 4) /suspend command, completions, and error guards.
        suspend_calls.clear()
        self.notices.clear()
        self.assertTrue(any(s["insert"] == "/suspend codex"
                            for s in suggest_commands("/suspend c", proj, engine.available)))
        ctrl.submit(proj, "/suspend codex")
        while ctrl._bg_tasks:
            await asyncio.sleep(0.01)
        self.assertEqual(1, len(suspend_calls))
        self.assertTrue(any("Returned from @codex (exit 0)" in n for n in self.notices))

        with self.assertRaisesRegex(ValueError, "no interactive terminal command"):
            ctrl.submit(proj, "/suspend remote")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            ctrl.submit(proj, "/suspend nope")

        # 5) Structured Codex RPC permission relay with mid-prompt ^S suspend -> re-prompt -> allow.
        cli_path = self.root / "fake-codex-rpc"
        cli_path.write_text("#!" + sys.executable + "\n" + r'''
import json, sys
def send(o): print(json.dumps(o), flush=True)
def recv(): return json.loads(sys.stdin.readline())
init = recv()
send({"jsonrpc": "2.0", "id": init["id"], "result": {}})
assert recv()["method"] == "initialized"
th = recv()
send({"jsonrpc": "2.0", "id": th["id"], "result": {"thread": {"id": "thr-42"}}})
turn = recv()
send({"jsonrpc": "2.0", "id": turn["id"], "result": {"turn": {"id": "t-1"}}})
send({"jsonrpc": "2.0", "id": "srv-1", "method": "item/commandExecution/requestApproval",
      "params": {"threadId": "thr-42", "command": "git push origin main", "cwd": "."}})
reply = recv()
decision = reply["result"]["decision"]
send({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"turnId": "t-1", "delta": "RPC:" + decision}})
send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": "t-1", "status": "completed"}}})
''')
        cli_path.chmod(0o700)
        rpc_base = BUILTINS["codex"]
        rpc_providers = {
            "codex": replace(
                rpc_base,
                command=(str(cli_path), *rpc_base.command[1:]),
                rpc_command=(str(cli_path), *rpc_base.rpc_command[1:]),
                interactive_command=(str(cli_path),),
            )
        }
        rpc_decisions = iter(["suspend", "once"])
        rpc_prompts = []
        rpc_suspends = []

        async def rpc_permit(project, key, req):
            rpc_prompts.append(req)
            return next(rpc_decisions)

        async def rpc_suspend(project, key, argv, cwd, banner):
            rpc_suspends.append(argv)
            return 0

        rpc_engine = Engine(
            rpc_providers, lambda p, t: self.store.save(p, t),
            AsyncMock(return_value=True), permit=rpc_permit, suspend=rpc_suspend,
        )
        rpc_proj = Project(self.project.path, "codex")
        rpc_proj.permissions = "ask"
        rpc_proj.session_mode = "disk"
        self.store.visit(rpc_proj)
        rpc_ctrl = Controller(rpc_engine, self.store, notify=self.notices.append)
        self.addAsyncCleanup(rpc_ctrl.close)

        rpc_ctrl.submit(rpc_proj, "Push changes")
        while rpc_ctrl.tasks:
            await asyncio.sleep(0.01)

        self.assertEqual("done", rpc_proj.turns[-1].status)
        self.assertEqual("RPC:accept", rpc_proj.turns[-1].reply)
        self.assertEqual(2, len(rpc_prompts))
        self.assertTrue(all(r.can_suspend for r in rpc_prompts))
        self.assertEqual([(str(cli_path), "resume", "thr-42")], rpc_suspends)


class WorkflowUITests(unittest.IsolatedAsyncioTestCase):
    async def test_textual_commands_question_bar_and_parallel_runs(self):
        from wranglr.app import Wranglr
        from wranglr.widgets import Details, RunProgress

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        store = Store(root / "state")
        self.addCleanup(store.close)
        repo = root / "proj"
        repo.mkdir()
        providers = {"codex": Provider("Codex", ("fake",))}
        release = asyncio.Event()

        async def run(provider, prompt, cwd):
            data = json.loads(prompt.splitlines()[-1])
            if data.get("request") == "Need info":
                if not data.get("clarifications"):
                    return json.dumps({"question": "Which branch?"})
                return "Branch is " + data["clarifications"][-1]["answer"]
            await release.wait()
            return "Parallel done"

        app = Wranglr(store, providers, path=repo, runner=run)
        async with app.run_test(size=(128, 36)) as pilot:
            # /help opens Details panel.
            app.editor.load_text("/help")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Details)
            await pilot.press("escape")
            await pilot.pause()

            # Clarification question displays question-bar and plain chat answers it.
            app.editor.load_text("Need info")
            await pilot.press("enter")
            async with asyncio.timeout(5):
                while not app.current.turns[0].question:
                    await asyncio.sleep(0.01)
            await pilot.pause()
            self.assertTrue(app.question_bar.display)

            # Start parallel run with /also and verify two RunProgress widgets.
            app.editor.load_text("/also Other task")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(2, len(list(app.chat.query(RunProgress))))

            # Answer the pending question with plain text.
            app.editor.load_text("main")
            await pilot.press("enter")
            release.set()
            async with asyncio.timeout(5):
                while app.controller.tasks:
                    await asyncio.sleep(0.01)
            await pilot.pause()
            self.assertEqual("Branch is main", app.current.turns[0].reply)
            self.assertEqual("Parallel done", app.current.turns[1].reply)

    async def test_slash_completion_and_command_palette_and_colored_diff(self):
        from wranglr.app import Wranglr
        from wranglr.widgets import CommandPalette, Details, format_diff

        styled = format_diff("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n")
        self.assertIn("+new", styled.plain)
        self.assertTrue(len(styled.spans) >= 5)

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        store = Store(root / "state")
        self.addCleanup(store.close)
        repo = root / "proj"
        repo.mkdir()
        providers = {"codex": Provider("Codex", ("fake",)), "claude": Provider("Claude", ("fake",))}
        app = Wranglr(store, providers, path=repo, runner=AsyncMock(return_value="ok"))
        app.current.team["backend"] = {"provider": "claude", "role": "API"}
        app.current.memory.append("Keep things simple")

        # Pure completion tests
        self.assertEqual("/devlog", complete_command("/dev", app.current, app.engine.available))
        self.assertEqual("/fire backend", complete_command("/fire b", app.current, app.engine.available))
        self.assertEqual("/hire api claude ", complete_command("/hire api cl", app.current, app.engine.available))
        self.assertEqual("/forget 1", complete_command("/forget ", app.current, app.engine.available))
        self.assertTrue(any(s["cmd"] == "/steer" for s in suggest_commands("/st", app.current, app.engine.available)))

        async with app.run_test(size=(128, 36)) as pilot:
            # Typing /dev shows command bar, Tab completes to /devlog.
            app.editor.load_text("/dev")
            await pilot.pause()
            self.assertTrue(app.command_bar.display)
            await pilot.press("tab")
            await pilot.pause()
            self.assertEqual("/devlog", app.editor.text)

            # Ctrl+K opens CommandPalette; filtering for "stats" and pressing Enter opens stats panel.
            app.editor.load_text("")
            await pilot.press("ctrl+k")
            await pilot.pause()
            self.assertIsInstance(app.screen, CommandPalette)
            await pilot.press("s", "t", "a", "t", "s", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Details)
            await pilot.press("escape")
            await pilot.pause()

            # Filtering for "remember" fills "/remember " into the composer.
            await pilot.press("ctrl+k")
            await pilot.pause()
            await pilot.press("r", "e", "m", "e", "m", "b", "e", "r", "enter")
            await pilot.pause()
            self.assertEqual("/remember ", app.editor.text)


if __name__ == "__main__":
    unittest.main()
