import tempfile
import unittest
from pathlib import Path

from wranglr.state import Job, Project, Store, Todo, Turn


class ProjectStateTests(unittest.TestCase):
    def test_sidebar_and_worktrees_survive_restart_per_directory(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            store = Store(path)
            one = Project(path / "one", "codex", isolate=True)
            one.update_todo("add", text="verify  \n deletion")
            one.update_todo("add", text="other")
            one.update_todo("toggle", 0)
            one.update_todo("edit", 0, "test deletions")
            one.update_todo("delete", 1)
            store.visit(one)
            store.visit(Project(path / "two", "agy"))
            job = Job("agy", "Index", "Fix index", worktree="/tmp/wranglr/index")
            store.save(one, Turn("Review", "codex", ended=1, jobs=[job]))
            store.close()

            restored = Store(path)
            try:
                projects = {p.name: p for p in restored.projects()}
                self.assertEqual([Todo("test deletions", True)], projects["one"].todos)
                self.assertTrue(projects["one"].isolate)
                self.assertEqual(job.worktree, projects["one"].turns[0].jobs[0].worktree)
                self.assertFalse(projects["two"].todos)
                self.assertFalse(projects["two"].isolate)
            finally:
                restored.close()

    def test_invalid_operation_cannot_change_another_row(self):
        project = Project(Path.cwd(), "codex", todos=[Todo("Keep me")])
        for action, index, text in [("edit", -1, "oops"), ("delete", 1, ""),
                                    ("toggle", -1, ""), ("add", 0, "   "), ("edit", 0, "")]:
            with self.assertRaises(ValueError):
                project.update_todo(action, index, text)
        self.assertEqual([Todo("Keep me")], project.todos)


class TodoUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from wranglr.demo import demo_app
        self.app = demo_app()
        self.addCleanup(self.app.store.close)

    async def test_keyboard_add_toggle_edit_delete_and_preserve_draft(self):
        from textual.widgets import Input
        from wranglr.widgets import EditTodo, Picker

        app = self.app
        async with app.run_test(size=(128, 36)) as pilot:
            await pilot.press("w", "ctrl+t")
            self.assertIsInstance(app.screen, EditTodo)
            app.screen.query_one(Input).value = "Rebuild index"
            await pilot.press("enter")
            self.assertEqual("w", app.editor.text)
            self.assertEqual(Todo("Rebuild index"), app.current.todos[-1])
            await pilot.press("shift+tab", "k", "space", "e")
            self.assertIsInstance(app.screen, EditTodo)
            self.assertEqual("Rebuild index", app.screen.query_one(Input).value)
            app.screen.query_one(Input).value = "Check imports"
            await pilot.press("enter")
            self.assertEqual(Todo("Check imports", True), app.store.projects()[0].todos[-1])
            await pilot.press("d", "escape")
            self.assertEqual(4, len(app.current.todos))
            await pilot.press("d")
            self.assertIsInstance(app.screen, Picker)
            await pilot.press("down", "enter")
            self.assertEqual(3, len(app.current.todos))
            self.assertEqual("w", app.editor.text)

    async def test_long_list_mouse_and_switcher(self):
        from wranglr.swarm import TodoRow
        from wranglr.widgets import EditTodo

        app = self.app
        app.current.todos[0].text = "Review the index rebuild with the database team"
        app.current.todos.extend(Todo(f"Follow-up {i}") for i in range(50))
        async with app.run_test(size=(110, 26)) as pilot:
            await pilot.press("shift+tab")
            self.assertEqual(0, app.project_list.cursor)
            self.assertEqual(0, app.project_list.scroll_y)
            self.assertEqual(2, app.query_one(TodoRow).size.height)
            self.assertIn("rebuild", str(app.query_one(TodoRow).content))
            await pilot.click(TodoRow)
            self.assertTrue(app.current.todos[0].done)
            row = app.query_one(TodoRow)
            await pilot.click(row, offset=(row.size.width - 1, 0))
            self.assertIsInstance(app.screen, EditTodo)
            await pilot.press("escape", "ctrl+o", "down", "enter")
            self.assertEqual("beacon", app.current.name)
            self.assertFalse(app.current.todos)
            await pilot.press("ctrl+o", "up", "enter")
            self.assertTrue(app.current.todos[0].done)

    async def test_nested_worktree_and_live_tool_label(self):
        app = self.app
        async with app.run_test(size=(128, 36)) as pilot:
            turn = app.current.turns[-1]
            child = turn.jobs[0].children[0]
            child.worktree = "/tmp/wranglr/child/review"
            active = Turn("Check", "agy", status="working",
                          jobs=[Job("agy", "Index", "Fix", activity=["12:30:45  › Read · index.ts"])])
            self.assertIn("› Read · index.ts", app.chat.progress(active).plain)
            await pilot.press("ctrl+g")
            self.assertIn(child.worktree, str(app.screen.query_one("#activity-text").content))
            await pilot.press("tab")
            self.assertIn(child.worktree, str(app.screen.query_one("#activity-text").content))

    async def test_isolation_setting_in_project(self):
        from wranglr.app import Wranglr
        app = Wranglr(self.app.store, self.app.providers)
        async with app.run_test(size=(128, 36)) as pilot:
            await pilot.press("f4", "end", "enter")
            self.assertTrue(app.current.isolate)
            restored = {p.name: p.isolate for p in app.store.projects()}
            self.assertTrue(restored["atlas"])
            self.assertFalse(restored["beacon"])

    async def test_demo_cannot_enable_isolation(self):
        from textual.widgets import OptionList
        async with self.app.run_test(size=(128, 36)) as pilot:
            await pilot.press("f4")
            options = self.app.screen.query_one(OptionList)
            self.assertTrue(options.get_option_at_index(3).disabled)
