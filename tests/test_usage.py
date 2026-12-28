import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from wranglr.demo import demo_app
from wranglr.engine import Engine
from wranglr.providers import Provider, ProviderError, QuotaExceeded, run_cli
from wranglr.state import Project, Turn
from wranglr.usage import (
    Usage, Window, agy_usage, claude_event, codex_usage, percent, read_usage, save_claude_status,
)


class UsageTests(unittest.IsolatedAsyncioTestCase):
    def test_codex_matches_durations_instead_of_position(self):
        data = {"rateLimits": {}, "rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 99, "windowDurationMins": 10080},
            "secondary": {"usedPercent": 26, "windowDurationMins": 300},
        }}}
        self.assertEqual((74, 1), codex_usage(data).remaining())
        data["ordinaryUsageAllowed"] = False
        self.assertEqual(0, codex_usage(data).capacity)
        data = {"rateLimits": {"primary": {"usedPercent": 100, "windowDurationMins": 15}}}
        self.assertEqual((None, None), codex_usage(data).remaining())

    def test_agy_distinguishes_provider_groups(self):
        data = {"command": {"data": {"groups": [
            {"buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1}]},
            {"buckets": [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.75},
                         {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0}]},
        ]}}}
        self.assertEqual((0, 75), agy_usage(data).remaining())

    def test_unknown_stale_and_reset_windows(self):
        self.assertEqual("—", percent(None))
        self.assertEqual("<1%", percent(0.7))
        self.assertEqual(76, Usage(Window(0, time.time()-2), Window(76)).capacity)
        self.assertIsNone(Usage(Window(0), checked=time.time()-1000).capacity)
        self.assertEqual((None, 48), Usage(Window(0, observed=time.time()-1000), Window(48)).remaining())

    async def test_claude_status_discards_unrelated_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            save_claude_status(directory, {"session_id": "unrelated", "rate_limits": {
                "five_hour": {"used_percentage": 20}, "seven_day": {"used_percentage": 10}}})
            self.assertNotIn("unrelated", (directory / "claude-usage.json").read_text())
            usage = await read_usage("claude", "unused", directory)
            self.assertEqual((80, 90), usage.remaining())
            update = claude_event({"type": "rate_limit_event", "rate_limit_info": {
                "rateLimitType": "five_hour", "utilization": .75}}, usage)
            self.assertEqual((25, 90), update.remaining())

    async def test_provider_errors_classified_only_on_failure(self):
        def cli(event):
            data = json.dumps(event)
            return Provider("test", (sys.executable, "-c", f"print({data!r})"), protocol="jsonl")
        for event in [
            {"type": "turn.failed", "error": {"codexErrorInfo": "usageLimitExceeded"}},
            {"type": "result", "is_error": True, "result": "You've hit your usage limit"},
            {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
        ]:
            with self.assertRaises(QuotaExceeded):
                await run_cli(cli(event), "", Path.cwd())
        result = await run_cli(cli({"type": "result", "result": "Usage limit reached"}), "", Path.cwd())
        self.assertEqual("Usage limit reached", result)
        with self.assertRaises(ProviderError) as raised:
            await run_cli(cli({"type": "result", "is_error": True, "result": "permission denied"}),
                          "", Path.cwd())
        self.assertNotIsInstance(raised.exception, QuotaExceeded)


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.run_cli = AsyncMock(return_value="OK")
        self.authorize = AsyncMock(return_value=True)
        providers = {k: Provider(k, ("fake",)) for k in ("codex", "claude", "agy")}
        self.engine = Engine(providers, lambda *_: None, AsyncMock(), self.run_cli, self.authorize)
        self.engine.usage = {"codex": Usage(Window(55), Window(4)),
                             "agy": Usage(Window(62), Window(82)), "claude": Usage(Window(88))}
        self.project = Project(Path.cwd(), "codex", roster={"codex": 2, "claude": 1, "agy": 1})

    async def execute(self, request="Review backend"):
        turn = Turn(request, self.project.lead)
        self.project.turns.append(turn)
        async with asyncio.timeout(3):
            await self.engine.execute(self.project, turn)
        return turn

    def labels(self):
        return [call.args[0].label for call in self.run_cli.await_args_list]

    async def test_permission_once_per_turn_with_lead_and_multiple_jobs(self):
        turn = await self.execute("@codex: A\n@codex: B")
        self.assertEqual(["claude", "claude", "claude"], self.labels())
        self.assertEqual("claude", turn.lead)
        self.assertEqual("codex", turn.handoff_from)
        self.assertEqual("codex", self.project.lead)
        self.assertEqual(1, self.authorize.await_count)
        await self.execute()
        self.assertEqual(2, self.authorize.await_count)

    async def test_declined_or_disabled_routes_stay_put(self):
        self.authorize.return_value = False
        await self.execute("@codex: A")
        self.project.handoff = "off"
        self.engine.usage["codex"] = Usage(Window(0))
        result = await self.execute()
        self.assertEqual("failed", result.status)
        self.assertEqual(["codex", "codex"], self.labels())
        self.assertEqual(1, self.authorize.await_count)

    async def test_critical_work_moves_before_regular_jobs(self):
        self.project.lead = "claude"
        self.project.handoff = "auto"
        plan = {"tasks": [["codex", "normal", "N"], ["codex", "important", "I", "worker", "high"]]}
        self.run_cli.side_effect = [json.dumps(plan), "priority report", "routine report", "Done"]
        turn = await self.execute()
        self.assertEqual(["claude", "claude", "codex", "claude"], self.labels())
        self.assertEqual(["codex", "claude"], [job.provider for job in turn.jobs])
        self.assertEqual("Done", turn.reply)
        self.authorize.assert_not_awaited()

    async def test_limit_mid_call_transfers_once_and_bounds_context(self):
        self.project.handoff = "to:agy"
        self.project.turns = [Turn("unrelated older prompt", "codex", reply="older"),
                              Turn("prior", "codex", reply="long" * 1500)]
        self.engine.usage.clear()
        self.run_cli.side_effect = [QuotaExceeded("limit"), "Finished"]
        turn = await self.execute()
        self.assertEqual("Finished", turn.reply)
        self.assertEqual(["codex", "agy"], self.labels())
        prompt = self.run_cli.call_args.args[1]
        self.assertIn("Handoff from @codex", prompt)
        self.assertIn("Review backend", prompt)
        self.assertNotIn("unrelated older prompt", prompt)
        self.assertNotIn("long" * 130, prompt)
        self.assertEqual(0, self.engine.usage["codex"].capacity)

    async def test_no_retry_loop_or_spill_to_other_provider(self):
        self.engine.usage.clear()
        self.project.handoff = "auto"
        self.run_cli.side_effect = QuotaExceeded("out")
        turn = await self.execute()
        self.assertEqual("failed", turn.status)
        self.assertEqual(["codex", "claude"], self.labels())

    async def test_do_not_retry_an_ordinary_failure(self):
        self.engine.usage.clear()
        self.run_cli.side_effect = ProviderError("bad sign-in")
        turn = await self.execute()
        self.assertEqual("failed", turn.status)
        self.assertEqual(["codex"], self.labels())

    async def test_backup_must_be_enabled_and_not_depleted(self):
        self.project.handoff = "to:agy"
        self.project.roster = {"codex": 1, "claude": 1}
        self.engine.usage["codex"] = Usage(Window(0))
        await self.execute()
        self.project.roster["agy"] = 1
        self.engine.usage["agy"] = Usage(Window(60), Window(0))
        await self.execute()
        self.run_cli.assert_not_awaited()

    async def test_failed_worker_preserves_sibling_and_respects_slot(self):
        self.engine.usage.clear()
        self.project.lead = "claude"
        self.project.handoff = "auto"
        self.project.roster = {"codex": 1, "agy": 1}
        active = 0
        async def run(provider, prompt, cwd):
            nonlocal active
            if provider.label == "codex":
                raise QuotaExceeded("quota")
            if provider.label == "agy":
                active += 1
                self.assertEqual(1, active)
                await asyncio.sleep(.01)
                active -= 1
            return "OK"

        self.run_cli.side_effect = run
        turn = await self.execute("@codex: first\n@codex: queued\n@agy: sibling")
        self.assertEqual("done", turn.status)
        self.assertEqual(1, self.labels().count("codex"))
        self.assertEqual(3, self.labels().count("agy"))


class QuotaUITests(unittest.IsolatedAsyncioTestCase):
    async def test_demo_approval_changes_active_order_without_auto_permission(self):
        from wranglr.widgets import Handoff
        from wranglr.swarm import ProviderRow
        app = demo_app()
        self.addCleanup(app.store.close)
        release = asyncio.Event()
        async def hold(*args):
            await release.wait()
            return "Finished"
        app.engine.run = hold
        async with app.run_test(size=(128, 36)) as pilot:
            await pilot.press("f5", "a", "enter")
            self.assertIsInstance(app.screen, Handoff)
            await pilot.press("y", "enter")
            self.assertIsInstance(app.screen, Handoff)
            await pilot.press("ctrl+y")
            await pilot.pause()
            self.assertEqual("agy", app.query(ProviderRow).first().key)
            release.set()
            await pilot.pause()
            self.assertEqual("codex", app.current.lead)
            self.assertEqual("agy", app.current.turns[-1].lead)

    async def test_settings_are_per_project(self):
        app = demo_app()
        self.addCleanup(app.store.close)
        async with app.run_test(size=(128, 36)) as pilot:
            await pilot.press("f4", "down", "enter", "end", "enter")
            self.assertEqual("to:agy", app.current.handoff)
            restored = {p.name: p.handoff for p in app.store.projects()}
            self.assertEqual("to:agy", restored["atlas"])
            self.assertEqual("ask", restored["beacon"])
