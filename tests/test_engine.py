import asyncio
import hashlib
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from wranglr import journal
from wranglr.engine import (
    REPORT_INLINE_LIMIT,
    DelegationJSONError,
    Engine,
    _persist_full_report,
    apply_todo_updates,
    extract_todo_updates,
    lead_prompt,
    parse_plan,
    parse_question,
    reports,
)
from wranglr.providers import Provider, ProviderError, QuotaExceeded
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
        self.assertEqual(len(payload["project_todos"]), 20)
        self.assertEqual(payload["project_todos"][0], {"index": 0, "text": "Finished", "done": True})
        self.assertEqual(payload["project_todos"][1], {"index": 1, "text": "@agy: check coverage", "done": False})
        self.assertEqual(len(payload["project_todos"][2]["text"]), 160)
        self.assertIn("wranglr-todos", prompt)
        self.assertNotIn("agy", prompt.splitlines()[-2])
        self.assertEqual(self.runner.await_count, 1)

    async def test_invalid_assignments_never_launch(self):
        for malformed in [plan("agy", "unknown"), plan(*(["agy"] * 5)), '{"tasks":[',
                          '{"tasks":[42]}', '{"tasks":[]}']:
            with self.subTest(malformed=malformed), self.assertRaises(ProviderError):
                parse_plan(malformed, self.engine.available, 4)
        self.assertEqual(1, len(parse_plan("```json\n" + plan("agy") + "\n```",
                                           self.engine.available, 1)))

    async def test_tolerant_json_extraction_repair_and_false_positive_protection(self):
        # Trailing commas, comments, BOM, invalid backslash escapes, and raw newlines inside strings.
        repaired = '\ufeff{"tasks": [["agy", "Check", "Line 1\nMatch \\s+ and \\d+ in C:\\Users",],], // delegate\n}'
        jobs = parse_plan(repaired, self.engine.available, 4)
        self.assertEqual(1, len(jobs))
        self.assertEqual("Line 1\nMatch \\s+ and \\d+ in C:\\Users", jobs[0].task)

        # Brief prose wrapping a fenced JSON block or raw JSON object.
        wrapped_fence = 'I will delegate this:\n```jsonc\n{"tasks":[["claude","Audit","Inspect API",],]}\n```'
        self.assertEqual(["claude"], [j.provider for j in parse_plan(wrapped_fence, self.engine.available, 4)])
        wrapped_raw = 'Delegating now: {"tasks":[["agy","Tests","Run unit tests"]]}'
        self.assertEqual(["agy"], [j.provider for j in parse_plan(wrapped_raw, self.engine.available, 4)])

        # Delegation JSON combined with a wranglr-todos block.
        combo = plan("claude") + '\n\n```wranglr-todos\n[{"action":"add","text":"Track check",}]\n```'
        self.assertEqual(["claude"], [j.provider for j in parse_plan(combo, self.engine.available, 4)])
        cleaned, todo_ops = extract_todo_updates('Done.\n```wranglr-todos\n[{"action":"add","text":"Ship",}]\n```')
        self.assertEqual("Done.", cleaned)
        self.assertEqual([{"action": "add", "text": "Ship"}], todo_ops)

        # Wrapped & trailing-comma question JSON.
        self.assertEqual("Which branch?", parse_question('Quick check:\n```json\n{"question": "Which branch?",}\n```'))

        # Prose mentioning "tasks": or non-Wranglr JSON examples (including standalone JSON) must NOT crash.
        prose_samples = [
            'I updated the endpoint so empty lists return "tasks": [] cleanly.',
            'Add this to VS Code `tasks.json`:\n```json\n{"version": "2.0.0", "tasks": [{"label": "build", "type": "shell"}]}\n```',
            '```json\n{"version": "2.0.0", "tasks": [{"label": "build", "type": "shell"}]}\n```',
            '{"version": "2.0.0", "tasks": [{"label": "build", "type": "shell"}]}',
            '# Protocol\n' + ('Explanation text. ' * 25) + '\n{"question":"one concise question"}',
        ]
        for sample in prose_samples:
            with self.subTest(sample=sample[:40]):
                self.assertEqual([], parse_plan(sample, self.engine.available, 4))
        self.assertEqual("", parse_question(prose_samples[4]))

        # Genuinely truncated delegation JSON still raises DelegationJSONError (subclass of ProviderError).
        with self.assertRaises(DelegationJSONError):
            parse_plan('{"tasks":[["agy","Broken"', self.engine.available, 4)

        # A `tasks` mention in a value or nested example is not a malformed root directive.
        self.assertEqual([], parse_plan('{"note":"the word tasks: is here"}', self.engine.available, 4))
        self.assertEqual([], parse_plan('{"example":{"tasks":[42]}}', self.engine.available, 4))

    async def test_malformed_delegation_json_auto_repairs_for_lead_and_domain_lead(self):
        # Top-level lead emits broken JSON once, then repairs cleanly.
        self.project.roster = {"codex": 1, "agy": 1, "claude": 1}
        self.runner.side_effect = [
            '{"tasks":[["agy","Review","Check auth"',
            plan("agy"),
            "Auth verified.",
            "All checks passed.",
        ]
        turn = await self.execute("Review auth")
        self.assertEqual("done", turn.status)
        self.assertEqual("All checks passed.", turn.reply)
        self.assertEqual(1, len(turn.jobs))
        self.assertTrue(any("Repairing invalid JSON" in line for line in turn.activity))

        # Domain lead emits broken JSON once, then repairs cleanly.
        self.runner.reset_mock()
        self.runner.side_effect = [
            json.dumps({"tasks": [["claude", "Backend", "Check backend", "lead"]]}),
            '{"tasks":[["agy","Tests","Run tests"',
            json.dumps({"tasks": [["agy", "Tests", "Run tests"]]}),
            "Tests green.",
            "Backend healthy.",
            "Everything looks good.",
        ]
        turn2 = await self.execute("Audit backend")
        self.assertEqual("done", turn2.status)
        self.assertEqual("Everything looks good.", turn2.reply)
        self.assertEqual(1, len(turn2.jobs[0].children))

        # Repeatedly broken JSON stops after MAX_JSON_REPAIRS instead of looping forever.
        self.runner.reset_mock()
        self.runner.side_effect = ['{"tasks":['] * 5
        turn3 = await self.execute("Broken loop")
        self.assertEqual("failed", turn3.status)
        self.assertIn("Invalid delegation JSON", turn3.reply)
        self.assertEqual(3, self.runner.await_count)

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

    async def test_model_tracking_streaming_and_quota_handoff_clears_model(self):
        script = """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread": {"model": "gpt-5.3-codex"}}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "All set."}}))
"""
        changed_events = []
        activity_calls = []
        providers = {
            "codex": Provider("Codex", (sys.executable, "-c", script), protocol="jsonl"),
            "claude": Provider("Claude", ("fake",), model="claude-sonnet-4"),
        }
        self.engine = Engine(
            providers,
            lambda p, t: changed_events.append((t.lead, t.model)),
            self.approve,
            activity=lambda: activity_calls.append(True),
        )
        self.assertEqual({"claude": "claude-sonnet-4"}, self.engine.models)
        turn = await self.execute("check model")
        self.assertEqual("All set.", turn.reply)
        self.assertEqual("gpt-5.3-codex", turn.model)
        self.assertEqual("gpt-5.3-codex", self.engine.models["codex"])
        self.assertIn(("codex", "gpt-5.3-codex"), changed_events)
        self.assertTrue(activity_calls)

        # Quota handoff clears node.model before invoking backup provider
        observed_before_backup = []
        async def handoff_runner(provider, prompt, cwd):
            if provider.label == "Codex":
                raise QuotaExceeded("Codex usage limit reached.")
            observed_before_backup.append((provider.label, self.project.turns[-1].model))
            return "Recovered on backup."

        providers = {
            "codex": Provider("Codex", ("fake",), model="gpt-5.3-codex"),
            "agy": Provider("Agy", ("fake",), model="gemini-2.5-pro"),
        }
        seen_models = []
        self.engine = Engine(
            providers,
            lambda p, t: seen_models.append((t.lead, t.status, t.model)),
            self.approve,
            runner=handoff_runner,
        )
        self.project.roster = {"codex": 1, "agy": 1}
        self.project.handoff = "auto"
        turn = await self.execute("fallback check")
        self.assertEqual("Recovered on backup.", turn.reply)
        self.assertEqual("agy", turn.lead)
        self.assertEqual("gemini-2.5-pro", turn.model)
        self.assertIn(("agy", "queued", ""), seen_models)
        self.assertEqual([("Agy", "gemini-2.5-pro")], observed_before_backup)

    async def test_extract_and_apply_todo_updates_and_engine_wiring(self):
        reply_with_blocks = (
            "Finished the fix.\n\n"
            "```wranglr-todos\n"
            '[{"action": "done", "index": 0}, {"action": "add", "text": "Write docs"}]\n'
            "```\n\n"
            "```WRANGLR-TODOS\n"
            "not valid json\n"
            "```\n"
        )
        cleaned, updates = extract_todo_updates(reply_with_blocks)
        self.assertEqual("Finished the fix.", cleaned)
        self.assertEqual([{"action": "done", "index": 0}, {"action": "add", "text": "Write docs"}], updates)

        # apply_todo_updates safety, cap at 20, and changed flag
        project = Project(Path.cwd(), "codex", todos=[Todo("First")])
        self.assertFalse(apply_todo_updates(project, [
            "bad",
            {"action": "unknown", "index": 0},
            {"action": "done", "index": True},
            {"action": "done", "index": 99},
            {"action": "add", "text": 123},
            {"action": "add", "text": "   "},
        ]))
        self.assertEqual([Todo("First")], project.todos)

        bulk = [{"action": "add", "text": f"Item {i}"} for i in range(25)]
        self.assertTrue(apply_todo_updates(project, bulk))
        self.assertEqual(21, len(project.todos))
        self.assertTrue(apply_todo_updates(project, [
            {"action": "done", "index": 0},
            {"action": "undone", "index": 0},
            {"action": "toggle", "index": 0},
            {"action": "edit", "index": 0, "text": "Updated first"},
            {"action": "delete", "index": 1},
        ]))
        self.assertEqual(Todo("Updated first", True), project.todos[0])
        self.assertFalse(apply_todo_updates(project, [{"action": "done", "index": 0}]))

        # Wire into Engine.execute for both delegation JSON and final replies
        project_updates = []
        providers = {k: Provider(k, ("fake",)) for k in ("codex", "claude")}
        self.project = Project(Path.cwd(), "codex", roster={"codex": 1, "claude": 1},
                               todos=[Todo("Check auth")])
        self.runner.side_effect = [
            json.dumps({
                "tasks": [["claude", "Audit", "Audit auth"]],
                "todos": [{"action": "add", "text": "Add auth test"}],
            }),
            "Auth looks solid.",
            'All done.\n\n```wranglr-todos\n[{"action": "done", "index": 0}]\n```',
        ]
        self.engine = Engine(
            providers, lambda *_: None, self.approve, self.runner,
            project_changed=project_updates.append,
        )
        turn = await self.execute("Audit auth and track it")
        self.assertEqual("All done.", turn.reply)
        self.assertEqual([Todo("Check auth", True), Todo("Add auth test", False)], self.project.todos)
        self.assertEqual(2, len(project_updates))

    async def test_engine_relays_acp_tool_permission_and_restores_status(self):
        script = """
import json, sys
def send(o): print(json.dumps(o), flush=True)
def recv(): return json.loads(sys.stdin.readline())
init = recv()
send({'jsonrpc': '2.0', 'id': init['id'], 'result': {'protocolVersion': 1}})
sess = recv()
send({'jsonrpc': '2.0', 'id': sess['id'], 'result': {
    'sessionId': 's-perm',
    'models': {'currentModelId': 'models/gemini-2.5-pro'},
}})
req = recv()
send({'jsonrpc': '2.0', 'id': 5, 'method': 'session/request_permission', 'params': {
    'sessionId': 's-perm',
    'toolCall': {
        'toolCallId': 'call-1',
        'title': 'Run command',
        'kind': 'execute',
        'rawInput': {'CommandLine': 'git push'},
    },
    'options': [
        {'optionId': 'allow_once', 'kind': 'allow_once', 'name': 'Allow once'},
        {'optionId': 'reject_once', 'kind': 'reject_once', 'name': 'Deny'},
    ],
}})
perm = recv()
choice = perm['result']['outcome']['optionId']
send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's-perm', 'update': {
    'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'Result: ' + choice}
}}})
send({'jsonrpc': '2.0', 'id': req['id'], 'result': {'stopReason': 'end_turn'}})
"""
        with tempfile.TemporaryDirectory() as tmp:
            agy = Path(tmp) / "agy"
            agy.write_text(f"#!{sys.executable}\n" + script)
            agy.chmod(0o700)
            providers = {"agy": Provider("Agy", (str(agy), "acp", "--sandbox", "--stdio"), protocol="acp")}
            statuses = []
            seen_requests = []

            async def permit(project, key, req):
                seen_requests.append((project.path, key, req.title, req.detail, project.turns[-1].status))
                return True

            self.project = Project(Path(tmp), "agy")
            self.engine = Engine(
                providers,
                lambda p, t: statuses.append(t.status),
                self.approve,
                permit=permit,
            )
            self.addAsyncCleanup(self.engine.sessions.close)
            turn = Turn("Push changes", "agy")
            self.project.turns.append(turn)
            await self.engine.execute(self.project, turn)
            self.assertEqual("Result: allow_once", turn.reply)
            self.assertEqual("done", turn.status)
            self.assertEqual("models/gemini-2.5-pro", turn.model)
            self.assertEqual([(Path(tmp), "agy", "Run command", "Command: git push", "approval")], seen_requests)
            self.assertIn("approval", statuses)
            self.assertTrue(any("Permission · Run command" in line for line in turn.activity))
            self.assertTrue(any("Allowed · Run command" in line for line in turn.activity))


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

    def test_corrupted_json_rows_are_skipped_gracefully(self):
        store = Store()
        self.addCleanup(store.close)
        proj = Project(Path("/corrupt"), "codex")
        store.visit(proj)
        store.save(proj, Turn("good", "codex", status="done", reply="ok", ended=10))
        with store.db:
            store.db.execute("INSERT INTO turns(project,data) VALUES (?,?)", (str(proj.path), "{not valid json"))
            store.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", ("todos:" + str(proj.path), "{bad"))
        self.assertEqual("fallback", store.setting("todos:" + str(proj.path), "fallback"))
        loaded = store.projects()
        self.assertEqual(1, len(loaded))
        self.assertEqual(1, len(loaded[0].turns))
        self.assertEqual("good", loaded[0].turns[0].request)


class ReportPreservationTests(unittest.IsolatedAsyncioTestCase):
    def test_short_report_omits_truncation_fields_and_writes_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Project(Path(tmp), "codex")
            turn = Turn("check", "codex", id=7)
            short_text = "x" * REPORT_INLINE_LIMIT
            job = Job("nalle", "Review", "Check file", status="done", result=short_text)

            self.assertEqual("", _persist_full_report(project, turn, job))
            self.assertEqual("", job.report_file)

            digest = hashlib.sha256(str(project.path.resolve()).encode()).hexdigest()[:12]
            temp_reports = Path(tempfile.gettempdir()) / "wranglr-reports" / digest
            self.assertFalse(temp_reports.exists())

            payload = reports([job])
            self.assertEqual(1, len(payload))
            self.assertEqual(short_text, payload[0]["report"])
            self.assertNotIn("truncated", payload[0])
            self.assertNotIn("total_chars", payload[0])
            self.assertNotIn("report_file", payload[0])

    def test_long_report_persists_in_git_repo_without_dirtying_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            project = Project(repo, "codex")
            turn = Turn("check", "codex", id=12)
            full_text = "BEGIN\n" + ("patch line\n" * 300) + "END-SENTINEL"
            self.assertGreater(len(full_text), REPORT_INLINE_LIMIT)
            job = Job("nalle", "Patch", "Generate patch", status="done", result=full_text)

            saved = _persist_full_report(project, turn, job)
            self.assertTrue(saved)
            self.assertEqual(saved, job.report_file)
            saved_path = Path(saved)
            expected_dir = (repo / ".git" / "wranglr" / "reports").resolve()
            self.assertEqual(expected_dir, saved_path.parent)
            self.assertTrue(saved_path.name.startswith("turn-12-nalle-"))
            self.assertTrue(saved_path.name.endswith(".md"))
            self.assertEqual(full_text, saved_path.read_text(encoding="utf-8"))
            self.assertEqual(0o600, stat.S_IMODE(saved_path.stat().st_mode))

            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual("", status.stdout.strip())

            # Second job in the same turn gets a distinct file path.
            job2 = Job("nalle", "Patch 2", "Generate patch 2", status="done", result=full_text)
            saved2 = _persist_full_report(project, turn, job2)
            self.assertTrue(saved2)
            self.assertNotEqual(saved, saved2)

    def test_long_report_falls_back_to_temp_dir_for_non_git_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Project(Path(tmp), "codex")
            turn = Turn("check", "codex", id=None)
            full_text = "A" * (REPORT_INLINE_LIMIT + 500) + "TAIL"
            job = Job("nalle", "Analyze", "Analyze code", status="done", result=full_text)

            saved = _persist_full_report(project, turn, job)
            self.assertTrue(saved)
            saved_path = Path(saved)
            try:
                digest = hashlib.sha256(str(project.path.resolve()).encode()).hexdigest()[:12]
                expected_dir = (Path(tempfile.gettempdir()) / "wranglr-reports" / digest).resolve()
                self.assertEqual(expected_dir, saved_path.parent)
                self.assertTrue(saved_path.name.startswith("turn-0-nalle-"))
                self.assertEqual(full_text, saved_path.read_text(encoding="utf-8"))
                self.assertEqual(0o600, stat.S_IMODE(saved_path.stat().st_mode))
            finally:
                if saved_path.exists():
                    saved_path.unlink()

    async def test_reports_and_engine_execute_pass_report_file_to_orchestrator(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            full_text = "HEADER\n" + ("detailed line\n" * 250) + "FINAL-TAIL"
            self.assertGreater(len(full_text), REPORT_INLINE_LIMIT)

            captured_prompts = []

            async def run(provider, prompt, cwd):
                if provider.label == "codex":
                    captured_prompts.append(prompt)
                    if len(captured_prompts) == 1:
                        return plan("nalle")
                    return "Synthesized using full report."
                return full_text

            providers = {
                "codex": Provider("codex", ("fake",)),
                "nalle": Provider("nalle", ("fake",)),
            }
            project = Project(repo, "codex", roster={"codex": 1, "nalle": 1})
            engine = Engine(providers, lambda *_: None, AsyncMock(return_value=True), run)
            turn = Turn("Delegate long output", "codex", id=5)
            project.turns.append(turn)

            await engine.execute(project, turn)

            self.assertEqual("Synthesized using full report.", turn.reply)
            self.assertEqual(1, len(turn.jobs))
            job = turn.jobs[0]
            self.assertTrue(job.report_file)
            self.assertEqual(full_text, Path(job.report_file).read_text(encoding="utf-8"))

            rep = reports(turn.jobs)[0]
            self.assertEqual(full_text[:REPORT_INLINE_LIMIT], rep["report"])
            self.assertTrue(rep["truncated"])
            self.assertEqual(len(full_text), rep["total_chars"])
            self.assertEqual(job.report_file, rep["report_file"])

            self.assertEqual(2, len(captured_prompts))
            synth_prompt = captured_prompts[1]
            self.assertIn("report_file", synth_prompt)
            payload = json.loads(synth_prompt.splitlines()[-1])
            worker_report = payload["workers"][0]
            self.assertTrue(worker_report["truncated"])
            self.assertEqual(len(full_text), worker_report["total_chars"])
            self.assertEqual(job.report_file, worker_report["report_file"])

            # Resumed prompt also includes the report_file guidance.
            resumed = lead_prompt(project, turn, "Finish directly.", resumed=True, reported=0)
            self.assertIn("report_file", resumed)

            # Journal recovery and devlog entry surface report_file when present.
            snap = journal.recovery(turn)
            self.assertEqual(job.report_file, snap["completed"][0]["report_file"])
            self.assertIn(job.report_file, journal._entry(turn))

    def test_job_load_backwards_compatible_without_report_file(self):
        legacy = {
            "provider": "nalle",
            "title": "Legacy",
            "task": "Old row",
            "status": "done",
            "result": "ok",
            "children": [
                {"provider": "codex", "title": "Child", "task": "Subtask", "status": "done"}
            ],
        }
        job = Job.load(legacy)
        self.assertEqual("", job.report_file)
        self.assertEqual("", job.children[0].report_file)

        # Also verify SQLite Turn.load when report_file is missing in stored JSON.
        store = Store()
        try:
            proj = Project(Path("/legacy"), "codex")
            store.visit(proj)
            row_data = json.dumps({
                "request": "old",
                "lead": "codex",
                "ended": 100,
                "status": "done",
                "reply": "done",
                "jobs": [legacy],
            })
            with store.db:
                store.db.execute("INSERT INTO turns(project,data) VALUES (?,?)", (str(proj.path), row_data))
            loaded = store.projects()[0].turns[0]
            self.assertEqual("", loaded.jobs[0].report_file)
        finally:
            store.close()
