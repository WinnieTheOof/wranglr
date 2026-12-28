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
