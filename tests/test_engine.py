import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from wranglr.engine import Engine, parse_plan
from wranglr.providers import Provider, ProviderError
from wranglr.state import Job, Project, Store, Todo, Turn


def plan(*keys):
    return json.dumps({"tasks": [
        {"provider": k, "title": f"Part {i}", "task": f"Do part {i}"}
        for i, k in enumerate(keys)
    ]})


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.approve = AsyncMock(return_value=True)
        self.runner = AsyncMock()
        providers = {k: Provider(k, ("fake",)) for k in ("codex", "claude", "agy")}
        self.engine = Engine(providers, lambda *_: None, self.approve, self.runner)
        self.project = Project(Path.cwd(), "codex")

    async def execute(self, request="check"):
        turn = Turn(request, "codex")
        self.project.turns.append(turn)
        await self.engine.execute(self.project, turn)
        return turn

    async def test_parallel_delegation_folds_results_into_one_response(self):
        rendezvous = asyncio.Barrier(2)
        async def run(provider, prompt, cwd):
            self.assertEqual(self.project.path, cwd)
            if provider.label == "codex":
                if "report from" in prompt:
                    self.assertIn("report from agy", prompt)
                    self.assertIn("report from claude", prompt)
                    return "Both checks passed."
                return plan("claude", "agy")
            await asyncio.wait_for(rendezvous.wait(), 2)
            return "report from " + provider.label

        self.runner.side_effect = run
        result = await self.execute("Ask @Claude and @agy to review.")
        self.assertEqual("Both checks passed.", result.reply)
        self.assertEqual(["done", "done"], [j.status for j in result.jobs])
        self.assertEqual(["claude", "agy"], [j.provider for j in result.jobs])
        self.approve.assert_not_called()

    async def test_approval_is_per_provider_per_turn(self):
        self.runner.side_effect = [plan("agy"), "first", plan("agy"), "second", "summary",
                                   plan("agy"), "third", "another"]
        await self.execute()
        await self.execute()
        self.assertEqual(2, self.approve.await_count)

    async def test_rejection_halts_entire_batch(self):
        self.runner.return_value = plan("codex", "claude")
        self.approve.return_value = False
        turn = await self.execute("joe@claude is an email")
        self.assertEqual(1, self.runner.await_count)
        self.assertEqual("stopped", turn.status)
        self.assertTrue(all(j.status == "stopped" for j in turn.jobs))

    async def test_failed_worker_preserves_sibling_report(self):
        self.runner.side_effect = [plan("agy", "codex"), ProviderError("offline"), "ok", "One issue."]
        turn = await self.execute()
        self.assertEqual("partial", turn.status)
        self.assertEqual("offline", turn.jobs[0].result)
        self.assertEqual("ok", turn.jobs[1].result)
        self.assertIn("offline", self.runner.call_args.args[1])

    async def test_supervisor_cannot_recurse_or_exceed_cap(self):
        self.runner.side_effect = [plan("codex"), "report"] * 4
        turn = await self.execute()
        self.assertEqual(3, len(turn.jobs))
        self.assertEqual("failed", turn.status)
        self.assertEqual(7, self.runner.await_count)

    async def test_project_checklist_is_bounded_context_not_implicit_delegation(self):
        self.project.todos = [Todo("Finished", True), Todo("@agy: check coverage")]
        self.project.todos.extend(Todo("x" * 250) for _ in range(20))
        self.runner.return_value = "OK"
        await self.execute("Review")
        prompt = self.runner.await_args.args[1]
        payload = json.loads(prompt.splitlines()[-1])
        self.assertEqual(payload["request"], "Review")
        self.assertEqual(payload["open_todos"], ["@agy: check coverage"] + ["x"*160]*11)
        self.assertNotIn("agy", prompt.splitlines()[-2])
        self.assertEqual(self.runner.await_count, 1)

    async def test_invalid_assignments_never_launch(self):
        for malformed in [plan("agy", "unknown"), plan(*(["agy"] * 5)), '{"tasks":[',
                          '{"tasks":[42]}', '{"tasks":[]}']:
            with self.subTest(malformed=malformed), self.assertRaises(ProviderError):
                parse_plan(malformed, self.engine.available, 4)
        self.assertEqual(1, len(parse_plan("```json\n" + plan("agy") + "\n```",
                                           self.engine.available, 1)))

    async def test_real_process_round_trip_and_history(self):
        script = """
import json, sys
p = sys.stdin.read()
if p.startswith('You are a worker'):
    print('worker completed')
else:
    data = json.loads(p.splitlines()[-1])
    if data['history']:
        print('Earlier answer was ' + data['history'][-1]['reply'])
    elif data['workers']:
        print(data['workers'][0]['report'])
    else:
        print(json.dumps({'tasks':[{'provider':'other','title':'Example','task':'Check'}]}))
"""
        providers = {k: Provider(k, (sys.executable, "-c", script)) for k in ("codex", "other")}
        self.engine = Engine(providers, lambda *_: None, self.approve)
        first = await self.execute("use @other")
        self.assertEqual(first.reply, "worker completed")
        second = await self.execute("what happened?")
        self.assertEqual(second.reply, "Earlier answer was worker completed")


class StoreTests(unittest.TestCase):
    def test_reload_and_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            a, b = Project(Path("/a"), "claude"), Project(Path("/b"), "codex")
            store.visit(a)
            store.visit(b)
            turn = Turn("hello", a.lead)
            store.save(a, turn)
            turn.reply = "response"
            turn.status, turn.ended = "done", 10
            store.save(a, turn)
            store.save(b, Turn("other", b.lead, jobs=[Job("codex", "test", "check")]))
            store.close()
            store = Store(Path(tmp))
            projects = {p.path: p for p in store.projects()}
            store.close()
            self.assertEqual(projects[a.path].turns, [turn])
            self.assertEqual(projects[a.path].lead, a.lead)
            self.assertEqual(projects[b.path].turns[0].status, "stopped")
            self.assertEqual(projects[b.path].turns[0].jobs[0].status, "stopped")
