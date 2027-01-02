import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from textual.widgets import Input, OptionList

from tests.fixtures import sample_app
from wranglr.app import Wranglr
from wranglr.projects import shorten_path
from wranglr.providers import Provider
from wranglr.state import Store
from wranglr.widgets import (
    AddProject, Approval, CommandPalette, Details, JobView, Picker, ProjectSwitcher, QueueDialog,
)

PLAN = json.dumps({"tasks": [{"provider": "claude", "title": "Review", "task": "Check docs"}]})


class InterfaceTests(unittest.IsolatedAsyncioTestCase):
    def make_app(self, runner, path: Path | None = None):
        providers = {k: Provider(k.capitalize(), ("fake",)) for k in ("codex", "claude")}
        app = Wranglr(Store(), providers, path=path, runner=runner)
        self.addCleanup(app.store.close)
        return app

    async def test_f4_session_choice_is_per_project_and_codex_disk_is_opt_in(self):
        app = self.make_app(AsyncMock())
        async with app.run_test(size=(128, 36)) as pilot:
            self.assertEqual("auto", app.current.session_mode)
            for mode in ("off", "disk", "auto"):
                await pilot.press("f4", "down", "down", "down", "enter")
                self.assertEqual(mode, app.current.session_mode)
                self.assertEqual(mode, app.store.projects()[0].session_mode)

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
            await pilot.press("y")
            self.assertEqual(1, runner.await_count)
            await pilot.press("enter")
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
        app = sample_app()
        self.addCleanup(app.store.close)
        async with app.run_test(size=(125, 35)) as pilot:
            self.assertTrue(app.query_one("#right").display)
            await pilot.click(".provider-row")
            self.assertEqual("", app.editor.text)
            self.assertNotIn("codex", app.current.slots)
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

    async def test_keyboard_columns_toggle_and_return_to_untouched_draft(self):
        app = sample_app()
        self.addCleanup(app.store.close)
        async with app.run_test(size=(125, 35)) as pilot:
            await pilot.press("p", "j", "space", "shift+tab")
            self.assertIs(app.focused, app.project_list)
            await pilot.press("j", "enter")
            self.assertEqual("beacon", app.current.name)
            self.assertIs(app.focused, app.editor)
            await pilot.press("shift+tab", "k", "enter")
            self.assertEqual("pj ", app.editor.text)
            await pilot.press("f2")
            self.assertFalse(app.query_one("#left").display)
            self.assertTrue(app.query_one("#right").display)
            await pilot.press("f2", "escape", "f3")
            self.assertTrue(app.query_one("#left").display)
            self.assertFalse(app.query_one("#right").display)
            await pilot.press("f3", "escape")
            self.assertTrue(app.query_one("#right").display)
            self.assertEqual("pj ", app.editor.text)

    async def test_narrow_swarm_and_project_are_temporarily_available(self):
        app = self.make_app(AsyncMock())
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("tab")
            self.assertIs(app.focused, app.team)
            self.assertTrue(app.query_one("#right").display)
            await pilot.press("tab")
            self.assertIs(app.focused, app.project_list)
            self.assertFalse(app.query_one("#right").display)
            await pilot.press("escape")
            self.assertFalse(app.query_one("#left").display)
            self.assertIs(app.focused, app.editor)

    async def test_roster_toggles_counts_and_xp_persistence(self):
        app = self.make_app(AsyncMock())
        async with app.run_test(size=(125, 35)) as pilot:
            await pilot.press("w", "ctrl+r", "down", "space", "plus")
            self.assertEqual({"claude": 2, "codex": 2}, app.current.slots)
            await pilot.press("minus", "up", "space", "escape")
            self.assertEqual({"claude": 1}, app.store.projects()[0].slots)
            self.assertEqual("w", app.editor.text)
            await pilot.click(".provider-row", offset=(22, 0))
            self.assertEqual({"claude": 1, "codex": 1}, app.current.slots)
            self.assertFalse(app.query_one("#xp").display)
            await pilot.press("f4", "enter")
            self.assertTrue(app.query_one("#xp").display)
            self.assertTrue(app.store.setting("xp"))

    async def test_branch_expansion_and_direct_question(self):
        app = sample_app()
        self.addCleanup(app.store.close)
        app.engine.run = AsyncMock(return_value="Answer")
        async with app.run_test(size=(125, 35)) as pilot:
            await pilot.click(JobView, offset=(2, 0))
            self.assertEqual(1, len(app.team.query(JobView)))
            await pilot.click(JobView, offset=(2, 0))
            self.assertEqual(3, len(app.team.query(JobView)))
            app.focus_chat()
            await pilot.press("tab", "j", "h")
            self.assertEqual(1, len(app.team.query(JobView)))
            await pilot.press("l")
            self.assertEqual(3, len(app.team.query(JobView)))
            await pilot.press("enter")
            self.assertIsInstance(app.focused, Input)
            await pilot.press("w", "h", "y", "enter")
            lead = app.current.turns[-1].jobs[0]
            self.assertEqual([{"question": "why", "answer": "Answer"}], lead.messages)
            self.assertEqual(2, len(app.current.turns))
            self.assertEqual("Claude", app.engine.run.call_args.args[0].label)
            await pilot.press("escape", "escape")
            self.assertIs(app.focused, app.editor)

    async def test_add_project_fuzzy_search_tab_completion_and_invalid_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            alpha = root / "alpha-service"
            beta = root / "beta-portal"
            nested = beta / "nested-ui"
            gamma = root / "gamma-docs"
            (alpha / ".git").mkdir(parents=True)
            nested.mkdir(parents=True)
            gamma.mkdir()
            discovered = [
                {"path": str(alpha), "name": alpha.name, "display": shorten_path(alpha),
                 "git": True, "open": True},
                {"path": str(beta), "name": beta.name, "display": shorten_path(beta),
                 "git": False, "open": False},
                {"path": str(gamma), "name": gamma.name, "display": shorten_path(gamma),
                 "git": False, "open": False},
            ]
            app = self.make_app(AsyncMock(), path=alpha)
            with patch("wranglr.widgets.discover_projects", return_value=discovered):
                async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
                    await pilot.press("ctrl+n")
                    self.assertIsInstance(app.screen, AddProject)
                    await pilot.pause()
                    self.assertIsInstance(app.focused, Input)
                    await pilot.press("g", "d")
                    self.assertIsInstance(app.focused, Input)
                    self.assertEqual(str(gamma), app.screen.matches[0]["path"])
                    await pilot.press("enter")
                    self.assertEqual(gamma, app.current.path)

                    await pilot.press("ctrl+n")
                    await pilot.pause()
                    await pilot.press("b", "p", "tab")
                    field = app.screen.query_one(Input)
                    self.assertTrue(field.value.endswith(os.sep))
                    self.assertIn("beta-portal", field.value)
                    self.assertIsInstance(app.focused, Input)
                    self.assertIn(str(nested), [m["path"] for m in app.screen.matches])
                    await pilot.press("ctrl+n")
                    self.assertIsInstance(app.focused, Input)
                    self.assertEqual(1, app.screen.query_one(OptionList).highlighted)
                    await pilot.press("enter")
                    self.assertEqual(nested, app.current.path)

                    # Existing regular file cannot be opened or created.
                    blocker = root / "not-a-dir"
                    blocker.write_text("file")
                    await pilot.press("ctrl+n")
                    await pilot.pause()
                    app.screen.query_one(Input).value = str(blocker)
                    await pilot.press("enter")
                    self.assertIsInstance(app.screen, AddProject)
                    note = app.screen.query_one("#path-note")
                    self.assertTrue(note.has_class("error"))
                    self.assertIn("existing directory", str(note.content).lower())

                    # Typing a new path offers + new with a confirmation picker (Esc cancels, Enter creates).
                    brand_new = root / "brand-new-app"
                    app.screen.query_one(Input).value = str(brand_new)
                    await pilot.pause()
                    await pilot.press("enter")
                    self.assertIsInstance(app.screen, Picker)
                    await pilot.press("escape")
                    self.assertIsInstance(app.screen, AddProject)
                    self.assertFalse(brand_new.exists())
                    await pilot.press("enter")
                    self.assertIsInstance(app.screen, Picker)
                    await pilot.press("enter")
                    self.assertTrue(brand_new.is_dir())
                    self.assertEqual(brand_new, app.current.path)

    async def test_fuzzy_project_switcher_ctrl_o(self):
        app = sample_app()
        self.addCleanup(app.store.close)
        async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
            await pilot.press("ctrl+o")
            self.assertIsInstance(app.screen, ProjectSwitcher)
            self.assertIsInstance(app.focused, Input)
            await pilot.press("f", "n")
            self.assertEqual("field-notes", app.screen.entries[0].name)
            await pilot.press("enter")
            self.assertEqual("field-notes", app.current.name)

            await pilot.press("ctrl+o", "down", "enter")
            self.assertIsInstance(app.screen, AddProject)
            await pilot.press("escape")

            await pilot.press("ctrl+o", "b", "c", "n", "enter")
            self.assertEqual("beacon", app.current.name)

    async def test_remove_project_and_guards(self):
        release = asyncio.Event()

        async def hold(*args):
            await release.wait()
            return "Done."

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            first_dir = root / "first"
            second_dir = root / "second"
            third_dir = root / "third"
            for directory in (first_dir, second_dir, third_dir):
                directory.mkdir()

            app = self.make_app(hold, path=first_dir)
            second = app.project(second_dir)
            third = app.project(third_dir)
            app.store.visit(second)
            app.store.visit(third)
            first = app.current

            async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
                app.select(third)
                await pilot.pause()
                await pilot.press("a", "enter")
                self.assertTrue(third.active)

                app.select(second)
                await pilot.pause()
                await pilot.press("shift+tab", "j", "d")
                self.assertNotIsInstance(app.screen, Picker)
                self.assertIn(third, app.projects)

                release.set()
                await pilot.pause()
                self.assertFalse(third.active)

                await pilot.press("d")
                self.assertIsInstance(app.screen, Picker)
                self.assertEqual("Remove project?", app.screen.heading)
                await pilot.press("escape")
                self.assertIn(third, app.projects)

                await pilot.press("d", "down", "enter")
                self.assertEqual([first, second], app.projects)
                self.assertEqual({first.path, second.path}, {p.path for p in app.store.projects()})
                self.assertIs(app.current, second)

                first.draft = "back to first"
                await pilot.press("d", "down", "enter")
                self.assertIs(app.current, first)
                self.assertEqual([first], app.projects)
                self.assertEqual([first.path], [p.path for p in app.store.projects()])
                self.assertEqual("back to first", app.editor.text)

                await pilot.press("shift+tab", "d")
                self.assertNotIsInstance(app.screen, Picker)
                self.assertEqual([first], app.projects)
                self.assertEqual([first.path], [p.path for p in app.store.projects()])

    async def test_swarm_provider_and_model_display(self):
        app = sample_app()
        self.addCleanup(app.store.close)
        app.engine.models["codex"] = "openai/gpt-5.4-codex-20260101"
        self.assertEqual("gpt-5.4-codex", app.model_for("codex"))
        self.assertEqual("custom-v1", app.model_for("codex", "vendor/custom-v1-20260202"))
        app.engine.models.pop("codex", None)
        self.assertEqual("gpt-5.3-codex", app.model_for("codex"))

        async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
            self.assertIn("gpt-5.3-codex", str(app.query_one("#root-role").content))
            job_texts = [str(view.content) for view in app.team.query(JobView)]
            self.assertTrue(any("claude-sonnet-4" in text for text in job_texts))
            self.assertTrue(any("gemini-2.5-pro" in text for text in job_texts))
            self.assertTrue(any("gpt-5.3-codex" in text for text in job_texts))

            await pilot.press("ctrl+g")
            self.assertIn("@codex · gpt-5.3-codex", str(app.screen.query_one(".heading").content))
            activity_body = str(app.screen.query_one("#activity-text").content)
            self.assertIn("@claude · claude-sonnet-4", activity_body)
            self.assertIn("@agy · gemini-2.5-pro", activity_body)
            await pilot.press("tab")
            self.assertIn("@claude · claude-sonnet-4", str(app.screen.query_one(".heading").content))
            await pilot.press("escape")

            await pilot.press("ctrl+p")
            self.assertIsInstance(app.screen, Picker)
            options = app.screen.query_one(OptionList)
            rendered = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
            self.assertTrue(any("@codex · gpt-5.3-codex" in line for line in rendered))
            self.assertTrue(any("@claude · claude-sonnet-4" in line for line in rendered))
            self.assertTrue(any("@agy · gemini-2.5-pro" in line for line in rendered))
            await pilot.press("escape")

    async def test_growing_prompt_box_on_change_mount_select_and_resize(self):
        app = sample_app()
        self.addCleanup(app.store.close)
        async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
            self.assertEqual(3, app.editor.size.height)

            app.editor.load_text("\n".join(f"line {i}" for i in range(7)))
            await pilot.pause()
            self.assertEqual(7, app.editor.size.height)

            app.editor.load_text("\n".join(f"line {i}" for i in range(15)))
            await pilot.pause()
            self.assertEqual(10, app.editor.size.height)

            first = app.current
            second = app.projects[1]
            app.select(second)
            await pilot.pause()
            self.assertEqual(3, app.editor.size.height)

            app.select(first)
            await pilot.pause()
            self.assertEqual(10, app.editor.size.height)

            app.editor.load_text("")
            await pilot.pause()
            self.assertEqual(3, app.editor.size.height)

            await pilot.resize_terminal(100, 18)
            await pilot.pause()
            self.assertTrue(app.has_class("flat"))
            self.assertEqual(2, app.editor.size.height)

    async def test_message_queueing_auto_dequeue_stop_and_queue_dialog(self):
        gate1 = asyncio.Event()
        gate2 = asyncio.Event()
        gate3 = asyncio.Event()
        gates = [gate1, gate2, gate3]
        calls = []

        async def run(provider, prompt, cwd):
            index = len(calls)
            calls.append(prompt)
            await gates[index].wait()
            return f"Reply {index + 1}"

        app = self.make_app(run)
        async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
            app.editor.load_text("First turn")
            await pilot.press("enter")
            await pilot.pause()
            self.assertTrue(app.current.active)
            self.assertIn("Stop  ^X", str(app.send_button.content))
            self.assertFalse(app.queue_bar.display)

            app.editor.load_text("Second turn")
            await pilot.pause()
            self.assertIn("Queue  ↵", str(app.send_button.content))
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual("", app.editor.text)
            self.assertEqual(["Second turn"], app.current.queue)
            self.assertTrue(app.queue_bar.display)
            self.assertIn("Queued (1)", str(app.queue_bar.content))
            self.assertIn("Stop  ^X", str(app.send_button.content))

            app.editor.load_text("Third turn")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(["Second turn", "Third turn"], app.current.queue)
            self.assertIn("Queued (2)", str(app.queue_bar.content))

            # Finishing turn 1 auto-dequeues and starts turn 2.
            gate1.set()
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(2, len(app.current.turns))
            self.assertEqual("Second turn", app.current.turns[1].request)
            self.assertEqual(["Third turn"], app.current.queue)
            self.assertTrue(app.current.active)

            # Stopping turn 2 must NOT auto-dequeue turn 3.
            await pilot.press("ctrl+x")
            await pilot.pause()
            self.assertFalse(app.current.active)
            self.assertEqual("stopped", app.current.turns[1].status)
            self.assertEqual(["Third turn"], app.current.queue)
            self.assertTrue(app.queue_bar.display)

            # Manage queue via Ctrl+T q: delete, clear, and send next when idle.
            app.current.enqueue("Fourth turn")
            app.update_queue_bar()
            await pilot.press("ctrl+t", "q")
            self.assertIsInstance(app.screen, QueueDialog)
            await pilot.press("d")
            self.assertEqual(["Fourth turn"], app.current.queue)
            await pilot.press("enter")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, QueueDialog)
            self.assertEqual(3, len(app.current.turns))
            self.assertEqual("Fourth turn", app.current.turns[2].request)
            self.assertEqual([], app.current.queue)
            self.assertFalse(app.queue_bar.display)

            app.current.enqueue("Clear me")
            app.update_queue_bar()
            await pilot.pause()  # Wait for the newly visible bar to have a click target.
            await pilot.click("#queue-bar")
            self.assertIsInstance(app.screen, QueueDialog)
            await pilot.press("c")
            self.assertEqual([], app.current.queue)
            await pilot.press("escape")
            self.assertNotIsInstance(app.screen, QueueDialog)

            gate3.set()
            await pilot.pause()

    async def test_vim_mode_f4_persistence_badge_and_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "store"
            proj_dir = Path(tmp) / "proj"
            proj_dir.mkdir()
            providers = {k: Provider(k.capitalize(), ("fake",)) for k in ("codex", "claude")}

            app = Wranglr(Store(data_dir), providers, path=proj_dir, runner=AsyncMock())
            self.addCleanup(app.store.close)
            async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
                self.assertFalse(app.vim_mode)
                self.assertFalse(app.store.setting("vim", False))
                self.assertFalse(app.query_one("#vim-mode").display)

                # Toggle Vim mode on via F4 Settings (index 9, at the end).
                await pilot.press("f4")
                self.assertIsInstance(app.screen, Picker)
                options = app.screen.query_one(OptionList)
                self.assertEqual(10, options.option_count)
                self.assertIn("Vim mode", str(options.get_option_at_index(9).prompt))
                await pilot.press(*(["down"] * 9), "enter")
                self.assertTrue(app.vim_mode)
                self.assertTrue(app.store.setting("vim", False))
                self.assertTrue(app.query_one("#vim-mode").display)
                self.assertIn("INSERT", str(app.query_one("#vim-mode").content))

                # Click badge to toggle between Insert and Normal mode.
                await pilot.click("#vim-mode")
                self.assertEqual("normal", app.editor.vim.mode)
                self.assertTrue(app.query_one("#compose").has_class("vim-normal"))
                self.assertIn("NORMAL", str(app.query_one("#vim-mode").content))
                await pilot.click("#vim-mode")
                self.assertEqual("insert", app.editor.vim.mode)
                self.assertFalse(app.query_one("#compose").has_class("vim-normal"))

                # Guide mentions Vim mode.
                await pilot.press("f1")
                self.assertIsInstance(app.screen, Details)
                self.assertIn("Vim mode", str(app.screen.body))
                await pilot.press("escape")

            # Re-open app against the same Store: Vim mode persists enabled.
            reloaded = Wranglr(Store(data_dir), providers, path=proj_dir, runner=AsyncMock())
            self.addCleanup(reloaded.store.close)
            async with reloaded.run_test(size=(128, 36)) as pilot, asyncio.timeout(8):
                self.assertTrue(reloaded.vim_mode)
                self.assertTrue(reloaded.editor.vim.enabled)
                self.assertTrue(reloaded.query_one("#vim-mode").display)

    async def test_vim_mode_motions_insert_entries_and_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            first_dir = root / "first"
            second_dir = root / "second"
            first_dir.mkdir()
            second_dir.mkdir()
            app = self.make_app(AsyncMock(return_value="Done."), path=first_dir)
            second = app.project(second_dir)
            app.store.configure("vim", True)
            app.vim_mode = True
            async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(20):
                app.editor.set_vim_enabled(True)
                app.editor.load_text("  alpha beta gamma\nsecond line")
                app.editor.move_cursor((0, 7))
                await pilot.press("escape")
                self.assertEqual("normal", app.editor.vim.mode)
                self.assertEqual((0, 6), app.editor.cursor_location)
                self.assertTrue(app.query_one("#compose").has_class("vim-normal"))

                # Motions: 0, ^, 2w, b, e, $, G, gg.
                await pilot.press("0")
                self.assertEqual((0, 0), app.editor.cursor_location)
                await pilot.press("^")
                self.assertEqual((0, 2), app.editor.cursor_location)
                await pilot.press("2", "w")
                self.assertEqual((0, 13), app.editor.cursor_location)
                await pilot.press("b")
                self.assertEqual((0, 8), app.editor.cursor_location)
                await pilot.press("e")
                self.assertEqual((0, 11), app.editor.cursor_location)
                await pilot.press("$")
                self.assertEqual((0, 17), app.editor.cursor_location)
                await pilot.press("G")
                self.assertEqual((1, 0), app.editor.cursor_location)
                await pilot.press("g", "g")
                self.assertEqual((0, 2), app.editor.cursor_location)

                # Unrecognized printable key is consumed (no text insertion) and pending badge works.
                await pilot.press("2", "d")
                self.assertIn("NORMAL 2d", str(app.query_one("#vim-mode").content))
                await pilot.press("escape")
                self.assertEqual("NORMAL", app.editor.vim.status_label)
                await pilot.press("z")
                self.assertEqual("  alpha beta gamma\nsecond line", app.editor.text)

                # Insert entries: i, I, a, A, o, O.
                await pilot.press("i", "X", "escape")
                self.assertTrue(app.editor.text.startswith("  Xalpha"))
                await pilot.press("I", "Y", "escape")
                self.assertTrue(app.editor.text.startswith("  YXalpha"))
                await pilot.press("a", "Z", "escape")
                self.assertTrue(app.editor.text.startswith("  YZ"))
                await pilot.press("A", "!", "escape")
                self.assertTrue(app.editor.text.splitlines()[0].endswith("gamma!"))
                await pilot.press("o", "m", "escape")
                self.assertEqual("m", app.editor.text.splitlines()[1])
                await pilot.press("O", "a", "escape")
                self.assertEqual("a", app.editor.text.splitlines()[1])

                # select() resets to Insert mode.
                self.assertEqual("normal", app.editor.vim.mode)
                app.select(second)
                await pilot.pause()
                self.assertEqual("insert", app.editor.vim.mode)
                self.assertFalse(app.query_one("#compose").has_class("vim-normal"))

                # submit() from Normal mode sends and resets to Insert mode.
                app.editor.load_text("hello")
                app.editor.move_cursor((0, 5))
                await pilot.press("escape")
                self.assertEqual("normal", app.editor.vim.mode)
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual("insert", app.editor.vim.mode)
                self.assertEqual("", app.editor.text)

    async def test_vim_mode_edits_undo_redo_and_shortcuts_non_interference(self):
        app = self.make_app(AsyncMock(return_value="Done."))
        app.store.configure("vim", True)
        app.vim_mode = True
        async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(20):
            app.editor.set_vim_enabled(True)
            app.editor.load_text("one two three four\nsecond line\nthird line")
            app.editor.move_cursor((0, 0))
            await pilot.press("escape")
            self.assertEqual("normal", app.editor.vim.mode)

            # x + u + ctrl+r (redo in normal mode, NOT roster).
            await pilot.press("x")
            self.assertTrue(app.editor.text.startswith("ne two"))
            await pilot.press("u")
            self.assertTrue(app.editor.text.startswith("one two"))
            await pilot.press("ctrl+r")
            self.assertIs(app.focused, app.editor)
            self.assertTrue(app.editor.text.startswith("ne two"))
            await pilot.press("u")
            self.assertTrue(app.editor.text.startswith("one two"))

            # 2dw / dw / cw / D / C / dd
            await pilot.press("2", "d", "w")
            self.assertEqual("three four", app.editor.text.splitlines()[0])
            await pilot.press("c", "w", "3", "escape")
            self.assertEqual("3 four", app.editor.text.splitlines()[0])
            await pilot.press("w", "D")
            self.assertEqual("3 ", app.editor.text.splitlines()[0])
            await pilot.press("0", "C", "f", "escape")
            self.assertEqual("f", app.editor.text.splitlines()[0])
            await pilot.press("j", "d", "d")
            self.assertEqual(["f", "third line"], app.editor.text.splitlines())

            # Wranglr shortcuts still work in Normal mode.
            await pilot.press("ctrl+k")
            self.assertIsInstance(app.screen, CommandPalette)
            await pilot.press("escape")
            await pilot.press("ctrl+t", "t")
            self.assertTrue(app.show_project_todos)
            await pilot.press("escape")
            self.assertIs(app.focused, app.editor)
            self.assertEqual("normal", app.editor.vim.mode)
            await pilot.press("tab")
            self.assertIs(app.focused, app.project_todos)
            await pilot.press("escape")
            self.assertIs(app.focused, app.editor)

            # ctrl+j inserts newline in Normal mode.
            before_lines = len(app.editor.text.splitlines())
            await pilot.press("ctrl+j")
            self.assertEqual(before_lines + 1, len(app.editor.text.splitlines()))

            # In Insert mode, ctrl+r still opens worker roster.
            await pilot.press("i")
            self.assertEqual("insert", app.editor.vim.mode)
            await pilot.press("ctrl+r")
            self.assertIs(app.focused, app.team)

    async def test_tool_permission_suspend_modal_and_ctrl_s(self):
        from wranglr.acp import PermissionRequest
        from wranglr.widgets import ToolPermission

        app = self.make_app(AsyncMock(return_value="Done."))
        async with app.run_test(size=(128, 36)) as pilot, asyncio.timeout(10):
            # Structured tool modal with can_suspend=True supports Ctrl+S suspend.
            req = PermissionRequest("Run command", kind="execute", detail="Command: git push", can_suspend=True)
            task = asyncio.create_task(app.permit_tool(app.current, "codex", req))
            await pilot.pause()
            self.assertIsInstance(app.screen, ToolPermission)
            await pilot.press("ctrl+s")
            self.assertEqual("suspend", await task)

            # Fallback suspend modal dismisses "suspend" on Enter and "deny" on Escape.
            fallback = PermissionRequest(
                "Suspend TUI for Codex", kind="suspend",
                detail="Approval required", command="codex -C /tmp", can_suspend=True,
            )
            task2 = asyncio.create_task(app.permit_tool(app.current, "codex", fallback))
            await pilot.pause()
            self.assertIsInstance(app.screen, ToolPermission)
            await pilot.press("enter")
            self.assertEqual("suspend", await task2)

            task3 = asyncio.create_task(app.permit_tool(app.current, "codex", fallback))
            await pilot.pause()
            await pilot.press("escape")
            self.assertEqual("deny", await task3)
