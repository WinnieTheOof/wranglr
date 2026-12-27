import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from textual.widgets import Input

from rookery.app import Rookery
from rookery.demo import demo_app
from rookery.providers import Provider
from rookery.state import Store
from rookery.widgets import AddProject, Approval, Details, JobView, Picker

PLAN = json.dumps({"tasks": [{"provider": "claude", "title": "Review", "task": "Check docs"}]})


class InterfaceTests(unittest.IsolatedAsyncioTestCase):
    def make_app(self, runner):
        providers = {k: Provider(k.capitalize(), ("fake",)) for k in ("codex", "claude")}
        app = Rookery(Store(), providers, runner=runner)
        self.addCleanup(app.store.close)
        return app

    async def test_switch_while_running_and_restore_drafts(self):
        release = asyncio.Event()
        async def hold(*args):
            await release.wait()
            return "Finished."

        app = self.make_app(hold)
        async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
            await pilot.press("a", "ctrl+j", "b", "enter", "x")
            first = app.current
            self.assertEqual("a\nb", first.turns[0].request)
            self.assertTrue(first.active)
            with tempfile.TemporaryDirectory() as tmp:
                await pilot.press("ctrl+n")
                self.assertIsInstance(app.screen, AddProject)
                app.screen.query_one(Input).value = tmp
                await pilot.press("enter")
                self.assertEqual(Path(tmp).resolve(), app.current.path)
                self.assertEqual("", app.editor.text)
                await pilot.press("ctrl+p")
                self.assertIsInstance(app.screen, Picker)
                await pilot.press("down", "enter", "z")
                self.assertEqual("claude", app.current.lead)
                release.set()
                await pilot.pause()
                self.assertIn(first.path, app.unread)
                await pilot.press("ctrl+o", "up", "enter")
                self.assertIs(app.current, first)
                self.assertEqual("x", app.editor.text)
                self.assertEqual("Finished.", first.turns[0].reply)
                self.assertEqual("codex", app.current.lead)
                self.assertEqual("z", app.projects[-1].draft)

    async def test_approval_and_inspection(self):
        runner = AsyncMock(side_effect=[PLAN, "reviewed", "Summary."])
        app = self.make_app(runner)
        async with app.run_test(size=(128, 36)) as pilot:
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            self.assertEqual(1, runner.await_count)
            await pilot.press("y", "enter")
            self.assertEqual(1, runner.await_count)
            await pilot.press("ctrl+y")
            await pilot.pause()
            self.assertEqual("Summary.", app.current.turns[0].reply)
            self.assertEqual(1, len(app.team.query(JobView)))
            await pilot.click(JobView)
            self.assertIsInstance(app.screen, Details)
            await pilot.press("escape", "ctrl+g")
            self.assertIsInstance(app.screen, Details)
            await pilot.press("escape")
            await pilot.click("#skill")
            self.assertIsInstance(app.screen, Details)

    async def test_stop_active_worker(self):
        async def run(provider, *args):
            if provider.label == "Codex":
                return PLAN
            await asyncio.sleep(10)
        app = self.make_app(run)
        async with app.run_test() as pilot:
            app.editor.load_text("Use @claude")
            await pilot.press("enter")
            self.assertEqual("working", app.current.turns[0].status)
            await pilot.press("ctrl+x")
            await pilot.pause()
            self.assertFalse(app.current.active)
            self.assertEqual("stopped", app.current.turns[0].jobs[0].status)

    async def test_quit_stops_background_work(self):
        app = self.make_app(lambda *args: asyncio.sleep(20))
        async with app.run_test() as pilot:
            await pilot.press("a", "enter")
            self.assertTrue(app.current.active)
        self.assertFalse(app.current.active)
        self.assertEqual("stopped", app.current.turns[0].status)

    async def test_responsive_layout_and_mouse(self):
        app = demo_app()
        self.addCleanup(app.store.close)
        async with app.run_test(size=(125, 35)) as pilot:
            self.assertTrue(app.query_one("#right").display)
            await pilot.click(".provider-row")
            self.assertEqual("@codex ", app.editor.text)
            await pilot.resize_terminal(95, 29)
            self.assertFalse(app.query_one("#right").display)
            self.assertTrue(app.query_one("#left").display)
            await pilot.resize_terminal(80, 24)
            self.assertFalse(app.query_one("#left").display)
            self.assertGreater(app.editor.size.width, 68)
            await pilot.resize_terminal(125, 35)
            self.assertTrue(app.query_one("#right").display)
            await pilot.press("ctrl+b")
            self.assertFalse(app.query_one("#right").display)
            await pilot.press("ctrl+b")
            self.assertTrue(app.query_one("#right").display)
