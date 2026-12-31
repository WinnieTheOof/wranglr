import json
import tempfile
import unittest
from pathlib import Path

from wranglr.state import Job, Project, Store, Todo, Turn, update_todo_list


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
                                    ("toggle", -1, ""), ("done", 1, ""), ("undone", -1, ""),
                                    ("unknown", 0, ""), ("add", 0, "   "), ("edit", 0, "")]:
            with self.assertRaises(ValueError):
                project.update_todo(action, index, text)
        self.assertEqual([Todo("Keep me")], project.todos)

    def test_update_todo_list_done_undone_and_global_todos(self):
        items = [Todo("One")]
        update_todo_list(items, "done", 0)
        self.assertTrue(items[0].done)
        update_todo_list(items, "undone", 0)
        self.assertFalse(items[0].done)

        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            store = Store(path)
            self.assertEqual([], store.global_todos())
            updated = store.update_global_todo("add", text="Ship release")
            self.assertEqual([Todo("Ship release", False)], updated)
            updated = store.update_global_todo("done", 0)
            self.assertEqual([Todo("Ship release", True)], updated)
            updated = store.update_global_todo("undone", 0)
            self.assertEqual([Todo("Ship release", False)], updated)
            store.save_global_todos([Todo("Today task", False), Todo("Done task", True)])
            project = Project(path / "proj", "codex", todos=[Todo("Project task")])
            store.visit(project)
            store.close()

            restored = Store(path)
            try:
                self.assertEqual([Todo("Today task", False), Todo("Done task", True)],
                                 restored.global_todos())
                self.assertEqual([Todo("Project task")], restored.projects()[0].todos)
            finally:
                restored.close()

    def test_project_queue_helpers(self):
        project = Project(Path.cwd(), "codex")
        self.assertIsNone(project.dequeue())
        with self.assertRaisesRegex(ValueError, "Enter a message."):
            project.enqueue("   \n\t ")
        self.assertEqual("First", project.enqueue("  First  "))
        self.assertEqual("Second", project.enqueue("Second\n"))
        self.assertEqual("Third", project.enqueue("Third"))
        self.assertEqual(["First", "Second", "Third"], project.queue)
        self.assertEqual("Second", project.remove_queued(1))
        with self.assertRaises(ValueError):
            project.remove_queued(-1)
        with self.assertRaises(ValueError):
            project.remove_queued(5)
        self.assertEqual("First", project.dequeue())
        self.assertEqual(["Third"], project.queue)
        project.clear_queue()
        self.assertEqual([], project.queue)
        self.assertIsNone(project.dequeue())

    def test_turn_and_job_load_backwards_compatible_without_model(self):
        legacy = json.dumps({
            "request": "Legacy prompt",
            "lead": "codex",
            "started": 1.0,
            "ended": 2.0,
            "status": "done",
            "reply": "ok",
            "jobs": [{
                "provider": "claude",
                "title": "Review",
                "task": "Check",
                "status": "done",
                "result": "fine",
                "started": 1.0,
                "ended": 2.0,
                "children": [],
            }],
        })
        loaded = Turn.load(legacy, 7)
        self.assertEqual(7, loaded.id)
        self.assertEqual("", loaded.model)
        self.assertEqual("", loaded.jobs[0].model)

        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            project = Project(Path(root) / "p", "codex")
            store.visit(project)
            turn = Turn("Check", "codex", ended=5, status="done", model="gpt-5.3-codex",
                        jobs=[Job("claude", "Review", "Check", ended=5, status="done", model="claude-sonnet-4")])
            store.save(project, turn)
            restored = store.projects()[0].turns[0]
            store.close()
            self.assertEqual("gpt-5.3-codex", restored.model)
            self.assertEqual("claude-sonnet-4", restored.jobs[0].model)

    def test_turn_job_and_todos_ignore_unknown_fields_from_other_versions(self):
        payload = json.dumps({
            "request": "Forward compat",
            "lead": "codex",
            "started": 1.0,
            "ended": 2.0,
            "status": "done",
            "reply": "ok",
            "future_turn_field": {"nested": True},
            "jobs": [{
                "provider": "claude",
                "title": "Review",
                "task": "Check",
                "status": "done",
                "requested_model": "claude-sonnet-4",
                "children": [{
                    "provider": "agy",
                    "title": "Sub",
                    "task": "Verify",
                    "requested_model": "gemini-3",
                }],
            }],
        })
        loaded = Turn.load(payload, 9)
        self.assertEqual(9, loaded.id)
        self.assertEqual("Review", loaded.jobs[0].title)
        self.assertEqual("Sub", loaded.jobs[0].children[0].title)

        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            project = Project(Path(root) / "p", "codex")
            store.visit(project)
            store.configure(f"todos:{project.path}", [{"text": "Keep", "done": True, "extra": 1}])
            restored = store.projects()[0]
            store.close()
            self.assertEqual([Todo("Keep", True)], restored.todos)


class TodoUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from wranglr.demo import demo_app
        self.app = demo_app()
        self.addCleanup(self.app.store.close)

    async def test_global_today_crud_helper_and_shared_across_projects(self):
        from textual.widgets import Input
        from wranglr.swarm import TodoRow
        from wranglr.widgets import EditTodo, Picker

        app = self.app
        async with app.run_test(size=(128, 36)) as pilot:
            await pilot.press("w", "ctrl+t", "escape")
            self.assertFalse(app.ctrl_t_chord)
            self.assertEqual("w", app.editor.text)

            await pilot.press("ctrl+t", "g")
            self.assertIsInstance(app.screen, EditTodo)
            app.screen.query_one(Input).value = "Prep demos"
            await pilot.press("enter")
            self.assertEqual("w", app.editor.text)
            self.assertEqual(Todo("Prep demos"), app.store.global_todos()[-1])

            await pilot.press("shift+tab", "k", "space", "e")
            self.assertIsInstance(app.screen, EditTodo)
            self.assertEqual("Prep demos", app.screen.query_one(Input).value)
            app.screen.query_one(Input).value = "Ship demos"
            await pilot.press("enter")
            self.assertEqual(Todo("Ship demos", True), app.store.global_todos()[-1])

            await pilot.press("d", "escape")
            self.assertEqual(3, len(app.store.global_todos()))
            await pilot.press("d", "down", "enter")
            self.assertEqual(2, len(app.store.global_todos()))

            await pilot.press("plus")
            self.assertIsInstance(app.screen, EditTodo)
            app.screen.query_one(Input).value = "Write changelog"
            await pilot.press("enter")
            self.assertEqual(Todo("Write changelog"), app.store.global_todos()[-1])

            await pilot.press("a")
            self.assertIs(app.focused, app.editor)
            self.assertIn("Write changelog", app.editor.text)

            app.editor.load_text("")
            await pilot.press("ctrl+t", "h")
            self.assertIs(app.focused, app.editor)
            self.assertIn("Review pull requests", app.editor.text)

            await pilot.press("ctrl+o", "down", "enter")
            self.assertEqual("beacon", app.current.name)
            self.assertEqual(3, len(app.store.global_todos()))
            self.assertEqual(3, len(app.project_list.query(TodoRow)))

    async def test_long_today_list_mouse_and_wrapping(self):
        from wranglr.swarm import TodoRow
        from wranglr.widgets import EditTodo

        app = self.app
        items = [Todo("Review the index rebuild with the database team")]
        items.extend(Todo(f"Follow-up {i}") for i in range(50))
        app.store.save_global_todos(items)
        async with app.run_test(size=(110, 26)) as pilot:
            await pilot.press("shift+tab")
            self.assertEqual(0, app.project_list.cursor)
            self.assertEqual(0, app.project_list.scroll_y)
            first_row = app.project_list.query(TodoRow).first()
            self.assertEqual(2, first_row.size.height)
            self.assertIn("rebuild", str(first_row.content))
            await pilot.click(first_row)
            self.assertTrue(app.store.global_todos()[0].done)
            first_row = app.project_list.query(TodoRow).first()
            await pilot.click(first_row, offset=(first_row.size.width - 1, 0))
            self.assertIsInstance(app.screen, EditTodo)
            await pilot.press("escape")

    async def test_project_todo_drawer_chord_f6_and_engine_updates(self):
        from unittest.mock import AsyncMock
        from textual.widgets import Input
        from wranglr.widgets import EditTodo, Picker

        app = self.app
        async with app.run_test(size=(128, 36)) as pilot:
            drawer = app.query_one("#project-todos-drawer")
            self.assertFalse(drawer.display)

            await pilot.press("f6")
            self.assertTrue(drawer.display)
            self.assertIs(app.focused, app.project_todos)

            await pilot.press("f6")
            self.assertFalse(drawer.display)
            self.assertIs(app.focused, app.editor)

            await pilot.press("ctrl+t", "t")
            self.assertTrue(drawer.display)
            self.assertIs(app.focused, app.project_todos)

            await pilot.press("ctrl+t", "ctrl+t")
            self.assertFalse(drawer.display)
            self.assertIs(app.focused, app.editor)

            await pilot.press("w", "ctrl+t", "a")
            self.assertTrue(drawer.display)
            self.assertIsInstance(app.screen, EditTodo)
            app.screen.query_one(Input).value = "Rebuild index"
            await pilot.press("enter")
            self.assertEqual("w", app.editor.text)
            self.assertEqual(Todo("Rebuild index"), app.current.todos[-1])

            await pilot.press("tab")
            self.assertIs(app.focused, app.project_todos)
            await pilot.press("space", "e")
            self.assertIsInstance(app.screen, EditTodo)
            app.screen.query_one(Input).value = "Check imports"
            await pilot.press("enter")
            self.assertEqual(Todo("Check imports", True), app.store.projects()[0].todos[-1])

            await pilot.press("d", "escape")
            self.assertEqual(4, len(app.current.todos))
            await pilot.press("d", "down", "enter")
            self.assertEqual(3, len(app.current.todos))

            await pilot.press("escape")
            self.assertIs(app.focused, app.editor)

            app.engine.run = AsyncMock(
                return_value='Updated.\n```wranglr-todos\n[{"action":"add","text":"From engine"}]\n```'
            )
            app.editor.load_text("Add a project todo")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(Todo("From engine"), app.current.todos[-1])
            self.assertEqual(Todo("From engine"), app.store.projects()[0].todos[-1])

            await pilot.press("ctrl+o", "down", "enter")
            self.assertEqual("beacon", app.current.name)
            self.assertFalse(app.current.todos)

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
            await pilot.press("f4", "down", "down", "down", "down", "enter")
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
            self.assertTrue(options.get_option_at_index(4).disabled)
