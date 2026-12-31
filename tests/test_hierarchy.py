import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from wranglr.engine import Engine, MAX_JOBS
from wranglr.providers import Provider, ProviderError, run_cli
from wranglr.state import Job, Project, Store, Turn


def plan(*jobs):
    return json.dumps({"tasks": jobs})


class HierarchyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        providers = {k: Provider(k, ("fake",)) for k in ("codex", "claude", "agy")}
        self.runner = AsyncMock()
        self.approve = AsyncMock(return_value=False)
        self.engine = Engine(providers, lambda *_: None, self.approve, self.runner)
        self.project = Project(Path.cwd(), "codex", roster={"claude": 1, "agy": 1})

    async def execute(self, prompt):
        turn = Turn(prompt, self.project.lead)
        self.project.turns.append(turn)
        async with asyncio.timeout(3):
            await self.engine.execute(self.project, turn)
        return turn

    async def test_one_slot_lead_can_run_same_provider_and_compact_results(self):
        self.runner.side_effect = [
            plan(["claude", "API", "Check API", "lead"]),
            plan(["claude", "API tests", "Check tests"]),
            "Private child detail", "Tests passed", "Looks good."
        ]
        turn = await self.execute("Arrange a review")
        parent, child = turn.assignments
        self.assertEqual(parent.children, [child])
        self.assertEqual("Private child detail", child.result)
        calls = self.runner.await_args_list
        self.assertIn("Private child detail", calls[3].args[1])
        self.assertNotIn("Private child detail", calls[4].args[1])
        self.assertIn("Tests passed", calls[4].args[1])
        self.assertEqual("Looks good.", turn.reply)
        self.approve.assert_not_called()

    async def test_worker_limit_shared_across_branches(self):
        self.project.roster = {"claude": 4}
        running = peak = 0

        async def run(provider, prompt, cwd):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.sleep(.01)
                if prompt.startswith("You are a worker"):
                    return "ok"
                data = json.loads(prompt.splitlines()[-1])
                if data.get("workers"):
                    return "done"
                if "scope" in data:
                    return plan(*[["claude", "work", "check"]] * 2)
                return plan(["claude", "API", "a", "lead"], ["claude", "UI", "b", "lead"])
            finally:
                running -= 1

        self.runner.side_effect = run
        turn = await self.execute("Review")
        self.assertEqual(len(turn.assignments), MAX_JOBS)
        self.assertEqual(4, peak)
        self.assertEqual("done", turn.status)

    async def test_hierarchy_cannot_escape_roster_or_add_leads(self):
        for bad in (["codex", "Task", "run"], ["agy", "Task", "run", "lead"]):
            self.runner.side_effect = [plan(["claude", "API", "check", "lead"]), plan(bad), "Blocked"]
            turn = await self.execute("Review")
            self.assertEqual("partial", turn.status)
            self.assertEqual("failed", turn.jobs[0].status)
            self.assertFalse(turn.jobs[0].children)
        self.approve.assert_not_called()

    async def test_roster_disabled_and_one_turn_override(self):
        self.project.roster = {}
        self.runner.side_effect = ["ok", plan(["agy", "Docs", "check"]), "updated", "done", "alone"]
        await self.execute("Hello")
        turn = await self.execute("Ask @agy for help")
        await self.execute("Hello")
        self.assertEqual("done", turn.status)
        self.assertEqual(["codex", "codex", "agy", "codex", "codex"],
                         [call.args[0].label for call in self.runner.await_args_list])
        self.assertIn("No further delegation", self.runner.call_args.args[1])
        self.assertFalse(self.project.roster)

    async def test_instant_dispatch_bypasses_planning_and_respects_slots(self):
        running = peak = 0
        async def run(provider, prompt, cwd):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(.02)
            running -= 1
            return "OK"

        self.runner.side_effect = run
        turn = await self.execute("@claude: Review API\n@claude: Review UI")
        self.assertEqual("done", turn.status)
        calls = self.runner.await_args_list
        self.assertEqual(["claude", "claude", "codex"], [call.args[0].label for call in calls])
        self.assertNotIn("Review UI", calls[0].args[1])
        self.assertEqual(1, peak)

    async def test_cancellation_reaches_queued_and_active_children(self):
        started = asyncio.Event()
        async def run(provider, prompt, cwd):
            if prompt.startswith("You are a worker"):
                started.set()
                await asyncio.sleep(10)
            if provider.label == "claude":
                return plan(["agy", "A", "A"], ["agy", "B", "B"])
            return plan(["claude", "API", "coordinate", "lead"])

        self.runner.side_effect = run
        task = asyncio.create_task(self.execute("Review"))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(["stopped"] * 3, [j.status for j in self.project.turns[0].assignments])

    async def test_question_stays_in_branch_and_survives_reload(self):
        store = Store()
        self.addCleanup(store.close)
        store.visit(self.project)
        store.configure("xp", True)
        lead = Job("claude", "API", "review", role="lead", children=[Job("agy", "A", "check")])
        turn = Turn("private main chat", "codex", ended=1, jobs=[lead, Job("agy", "B", "unrelated")])
        self.engine.changed = store.save
        self.runner.return_value = "Branch answer"
        await self.engine.ask(self.project, turn, lead, "Why?")
        call = self.runner.call_args
        self.assertEqual(call.args[0].label, "claude")
        self.assertNotIn("unrelated", call.args[1])
        self.assertNotIn("private main chat", call.args[1])
        project = store.projects()[0]
        self.assertEqual(project.roster, self.project.roster)
        self.assertTrue(store.setting("xp"))
        self.assertEqual("Branch answer", project.turns[0].jobs[0].messages[0]["answer"])


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def stream(self, events):
        data = "\n".join(map(json.dumps, events))
        provider = Provider("fake", (sys.executable, "-c", f"print({data!r})"), protocol="jsonl")
        actions = []
        output = await run_cli(provider, "", Path.cwd(), activity=actions.append)
        return actions, output

    async def test_codex_events(self):
        actions, text = await self.stream([
            {"type": "item.started", "item": {"type": "command_execution", "command": "pytest secret"}},
            {"type": "item.completed", "item": {"type": "reasoning", "text": "hidden"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "passed"}},
        ])
        self.assertEqual(["› Run · pytest"], actions)
        self.assertEqual("passed", text)

    async def test_print_events(self):
        actions, text = await self.stream([
            {"type": "assistant", "message": {"content": [
                {"type": "thinking", "thinking": "hidden"},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/private/app.py"}},
                {"type": "text", "text": "reviewing"}]}},
            {"type": "result", "result": "good"},
        ])
        self.assertEqual(["… Thinking", "› Read · app.py", "✎ Drafting response"], actions)
        self.assertNotIn("hidden", " ".join(actions))
        self.assertNotIn("reviewing", " ".join(actions))
        self.assertEqual("good", text)
        with self.assertRaisesRegex(ProviderError, "offline"):
            await self.stream([{"type": "result", "is_error": True, "result": "offline"}])
