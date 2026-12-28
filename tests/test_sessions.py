"""Offline multi-turn providers. Logs contain only synthetic test inputs."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wranglr.acp import choose_permission_outcome
from wranglr.engine import Engine
from wranglr.providers import BUILTINS, discover
from wranglr.state import Project, Store, Todo, Turn
from wranglr.usage import Usage, Window


ACP = r'''
import json, os, sys, time
from pathlib import Path
sid = str(os.getpid())

def send(obj):
    print(json.dumps(obj), flush=True)

for i, line in enumerate(sys.stdin, 1):
    req = json.loads(line)
    assert req['id'] == i
    method = req['method']
    params = req['params']
    if i == 1:
        assert method == 'initialize'
        result = {'protocolVersion': 1}
    elif i == 2:
        assert method == 'session/new' and Path(params['cwd']) == Path.cwd()
        result = {'sessionId': sid, 'model': 'custom-v2'}
    else:
        assert method == 'session/prompt' and params['sessionId'] == sid
        text = params['prompt'][0]['text']
        with open('log', 'a') as log:
            print(json.dumps([sid, text]), file=log)
        result = {'stopReason': 'end_turn'}
        if text.startswith('You are a worker'):
            reply = 'worker result'
        else:
            data = json.loads(text.splitlines()[-1])
            request = data.get('request')
            if request == 'wait':
                time.sleep(60)
            if request == 'fail':
                send({'id': i, 'error': {'message': 'broken'}})
                continue
            if request == 'reuse worker':
                reply = json.dumps({'tasks': [{'provider': 'local', 'title': 'update', 'task': 'new',
                                               'session': 'api'}]})
            elif request == 'plan' and not data.get('workers'):
                reply = json.dumps({'tasks': [['local', 'branch', 'review', 'lead']]})
            elif data.get('scope') and not data.get('workers'):
                reply = json.dumps({'tasks': [['local', 'child', 'check']]})
            else:
                reply = sid + '/' + str(i)
        update = {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': reply}}
        send({'method': 'session/update', 'params': {'sessionId': sid, 'update': update}})
    send({'id': i, 'result': result})
    if i > 2 and Path('quit').exists():
        break
'''

JSONL = r'''
import json, sys
prompt = sys.stdin.read()
with open('log', 'a') as log:
    print(json.dumps([sys.argv[1:], prompt]), file=log)
if 'exec' in sys.argv:
    print(json.dumps({'type': 'thread.started', 'thread_id': 'codex-id'}))
    print(json.dumps({'type': 'item.completed', 'item': {'type':'agent_message', 'text':'ok'}}))
else:
    print(json.dumps({'type': 'result', 'session_id': 'cli-id', 'result': 'ok'}))
'''


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = self.root / "agent"
        self.install(ACP)
        self.config = self.root / "providers.toml"
        self.config.write_text(f'''builtins = false
[providers.local]
protocol = "acp"
command = ["{self.cli}", "--stdio"]
''')
        with patch("wranglr.providers.executable", side_effect=AssertionError("unexpected built-in probe")):
            providers = discover(self.config)
        self.project = Project(self.root, "local")
        self.engine = Engine(providers, lambda *_: None, AsyncMock())
        self.addAsyncCleanup(self.engine.sessions.close)

    def install(self, script):
        self.cli.write_text(f"#!{sys.executable}\n" + script)
        self.cli.chmod(0o700)

    async def execute(self, request, project=None):
        project = project or self.project
        turn = Turn(request, project.lead)
        project.turns.append(turn)
        async with asyncio.timeout(10):
            await self.engine.execute(project, turn)
        return turn

    def calls(self):
        return [json.loads(line) for line in (self.root / "log").read_text().splitlines()]

    async def test_project_and_branch_reuse_worker_isolation_and_delta_prompts(self):
        first = await self.execute("plan")
        self.assertEqual("done", first.status, first.reply)
        branch = first.jobs[0]
        self.assertEqual("worker result", branch.children[0].result)
        answer = await self.engine.ask(self.project, first, branch, "why?")
        self.project.todos.append(Todo("changed"))
        self.project.roster = {}
        second = await self.execute("follow up")
        calls = self.calls()
        lead, domain, worker = [row[0] for row in calls[:3]]
        self.assertEqual(3, len({lead, domain, worker}))
        self.assertEqual([lead, domain, worker, domain, lead, domain, lead], [row[0] for row in calls])
        self.assertEqual(domain + "/5", answer)
        self.assertEqual(lead + "/5", second.reply)
        self.assertEqual("custom-v2", second.model)
        self.assertIn("Resumed lead session", " ".join(second.activity))
        self.assertNotIn("history", calls[4][1])
        self.assertNotIn('"request"', calls[4][1])
        self.assertNotIn("worker result", calls[4][1])
        self.assertNotIn("history", calls[6][1])
        self.assertIn("No further delegation", calls[6][1])
        self.assertIn("changed", calls[6][1])
        self.assertNotIn("why?", calls[6][1])
        self.assertLess(len(calls[6][1]), len(calls[0][1]))
        await self.engine.sessions.close()
        for pid in (lead, domain, worker):
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid), 0)

    async def test_named_worker_can_be_reached_by_lead_and_human(self):
        first = await self.execute("@local/api: review")
        self.assertEqual("api", first.jobs[0].worker_name)
        planned = await self.execute("reuse worker")
        self.assertEqual("done", planned.status, planned.reply)
        self.assertIn("Resumed api session", " ".join(planned.jobs[0].activity))
        await self.execute("@local/ui: different role")
        await self.execute("@local: unnamed")
        workers = [pid for pid, text in self.calls() if text.startswith("You are a worker")]
        self.assertEqual(workers[0], workers[1])
        self.assertEqual(3, len(set(workers)))
        failed = await self.execute("@local/api: one\n@local/api: two")
        self.assertEqual("failed", failed.status)
        self.assertIn("Duplicate worker", failed.reply)
        self.assertFalse(failed.jobs)

    async def test_separate_project_direct_assignments_and_expiry(self):
        first = await self.execute("one")
        other = self.root / "other"
        other.mkdir()
        elsewhere = await self.execute("one", Project(other, "local"))
        self.assertNotEqual(first.reply, elsewhere.reply)
        with patch("wranglr.sessions.IDLE_SECONDS", .05):
            direct = await self.execute("@local: check this")
        self.assertEqual("done", direct.status, direct.reply)
        self.assertIn('"request":"@local: check this"', self.calls()[-1][1])
        self.assertNotIn("history", self.calls()[-1][1])
        await asyncio.sleep(.1)
        await self.execute("again")
        self.assertIn('"history":[{"user":"one"', self.calls()[-1][1])
        self.assertNotEqual(self.calls()[0][0], self.calls()[-1][0])

    async def test_idle_limit_only_evicts_oldest(self):
        other = self.root / "other"
        other.mkdir()
        project = Project(other, "local")
        with patch("wranglr.sessions.MAX_IDLE", 1):
            first = await self.execute("one")
            await self.execute("two", project)
            self.assertTrue((await self.execute("three", project)).reply.endswith("/4"))
            self.assertNotEqual(first.reply, (await self.execute("four")).reply)
        self.assertIn("history", self.calls()[-1][1])

    async def test_dead_process_and_failure_start_cold_without_replaying(self):
        (self.root / "quit").touch()
        await self.execute("one")
        async with asyncio.timeout(5):
            while self.engine.sessions._entries and next(iter(self.engine.sessions._entries.values())).session.alive:
                await asyncio.sleep(.01)
        (self.root / "quit").unlink()
        await self.execute("two")
        self.assertIn("history", self.calls()[-1][1])
        failed = await self.execute("fail")
        self.assertEqual("failed", failed.status)
        self.assertNotIn("agy", failed.reply.lower())
        await self.execute("three")
        self.assertEqual(4, len(self.calls()))
        self.assertIn("history", self.calls()[-1][1])

    async def test_cancellation_reaps_process_and_resets_context(self):
        await self.execute("start")
        task = asyncio.create_task(self.execute("wait"))
        async with asyncio.timeout(5):
            while len(self.calls()) < 2:
                await asyncio.sleep(.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.calls()[-1][0]), 0)
        await self.execute("next")
        self.assertIn("history", self.calls()[-1][1])

    async def test_quota_handoff_never_resumes_a_project_session(self):
        await self.execute("one")
        self.engine.providers["backup"] = self.engine.providers["local"]
        self.engine.available["backup"] = "Backup"
        self.project.roster = {"backup": 1}
        self.project.handoff = "auto"
        self.engine.usage["local"] = Usage(Window(0))
        handed = await self.execute("two")
        self.assertEqual("backup", handed.lead)
        self.engine.usage.clear()
        await self.execute("three")
        self.assertEqual(3, len({row[0] for row in self.calls()}))
        self.assertIn("Handoff from @local", self.calls()[1][1])
        self.assertIn("history", self.calls()[-1][1])

    async def test_codex_ephemeral_default_disk_opt_in_and_worker_stays_ephemeral(self):
        self.install(JSONL)
        codex = BUILTINS["codex"]
        self.engine.providers["local"] = replace(codex, command=(str(self.cli), *codex.command[1:]))
        await self.execute("one")
        await self.execute("two")
        self.project.session_mode = "disk"
        await self.execute("three")
        await self.execute("@local: worker")
        self.project.session_mode = "off"
        await self.execute("four")
        calls = self.calls()
        self.assertEqual([True, True, False, True, False, True], ["--ephemeral" in args for args, _ in calls])
        self.assertEqual(["resume", "codex-id", "-"], calls[4][0][-3:])
        self.assertTrue(all("workspace-write" in args and "--last" not in args for args, _ in calls))
        self.assertNotIn('"history"', calls[4][1])
        self.assertIn('"history"', calls[5][1])

    async def test_claude_and_custom_jsonl_resume_exact_id_with_usage_probe(self):
        self.install(JSONL)
        claude = BUILTINS["claude"]
        self.engine.providers["local"] = replace(claude, command=(str(self.cli), *claude.command[1:]))
        await self.execute("one")
        await self.execute("two")
        self.assertEqual(["--resume", "cli-id"], self.calls()[-1][0][-2:])
        self.config.write_text(f'''builtins = false
[providers.local]
protocol = "jsonl"
command = ["{self.cli}"]
resume_args = ["--thread", "{{session}}"]
usage_command = ["/bin/echo", '{{"five_hour":{{"used_percentage":35}}}}']
''')
        self.engine.providers = discover(self.config)
        await self.engine.poll_usage(self.root, lambda: None)
        self.assertEqual(65, self.engine.usage["local"].capacity)
        await self.execute("three")
        await self.execute("four")
        self.assertIn("history", self.calls()[2][1])
        self.assertEqual(["--thread", "cli-id"], self.calls()[3][0])

    def test_bad_config_and_persistent_permissions(self):
        for line in ('protocol="unknown"', 'protocol="acp"\nresume_args=["{session}"]',
                     'protocol="jsonl"\nresume_args=["--latest"]', 'usage_command="cmd"'):
            self.config.write_text('[providers.local]\ncommand=["/bin/echo"]\n' + line)
            with self.subTest(line=line), patch("wranglr.providers.executable", return_value=None):
                with self.assertRaises(ValueError):
                    discover(self.config)
        option = {"optionId": "allow", "kind": "allow_always"}
        self.assertEqual("cancelled", choose_permission_outcome((option,), True)["outcome"]["outcome"])

    def test_session_setting_round_trip_and_removal(self):
        store = Store()
        self.addCleanup(store.close)
        self.project.session_mode = "disk"
        store.visit(self.project)
        self.assertEqual("disk", store.projects()[0].session_mode)
        store.remove_project(self.root)
        store.visit(Project(self.root, "local"))
        self.assertEqual("auto", store.projects()[0].session_mode)
