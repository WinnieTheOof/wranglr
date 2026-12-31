"""Tests for Git worktree apply/discard lifecycle and non-intrusive safety checkpoints."""

import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wranglr import checkpoints, worktrees
from wranglr.control import Controller
from wranglr.engine import Engine
from wranglr.providers import Provider
from wranglr.state import Job, Project, Store, Todo, Turn


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    res = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return res.stdout.strip()


class CheckpointAndWorktreeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.root / "state"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "app.txt").write_text("v1\n")
        (self.repo / ".gitignore").write_text("ignored.log\n")
        _git(self.repo, "add", "app.txt", ".gitignore")
        _git(self.repo, "commit", "-m", "initial")

    async def test_worktree_apply_and_discard_lifecycle(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)}):
            tree = await worktrees.prepare(self.repo)
            (tree.path / "app.txt").write_text("v1\nworker edit\n")
            (tree.path / "new_file.txt").write_text("created by worker\n")
            note = await worktrees.finish(tree)
            self.assertIn("retained", note)

            store = Store(self.state)
            self.addCleanup(store.close)
            project = Project(self.repo, "codex")
            turn = Turn("Make change", "codex", status="done", ended=1.0,
                        jobs=[Job("codex", "Edit", "Update app", "done", "ok", worktree=str(tree.path))])
            store.save(project, turn)
            project.turns.append(turn)

            panels, notices = [], []
            engine = Engine({"codex": Provider("Codex", ("fake",))}, lambda p, t: store.save(p, t), AsyncMock())
            ctrl = Controller(engine, store, panel=lambda t, b: panels.append((t, b)), notify=notices.append)
            self.addAsyncCleanup(ctrl.close)

            ctrl.submit(project, "/worktrees")
            self.assertIn(f"#{turn.id} 1", panels[-1][1])

            # Dirty main repo blocks /apply cleanly without modifying or deleting the worktree.
            (self.repo / "app.txt").write_text("dirty\n")
            with self.assertRaisesRegex(ValueError, "uncommitted changes"):
                ctrl.submit(project, f"/apply #{turn.id} 1")
            self.assertTrue(tree.path.exists())
            (self.repo / "app.txt").write_text("v1\n")

            # Clean main repo applies both tracked edit and untracked file and removes the worktree.
            ctrl.submit(project, f"/apply #{turn.id} 1")
            self.assertEqual("v1\nworker edit\n", (self.repo / "app.txt").read_text())
            self.assertEqual("created by worker\n", (self.repo / "new_file.txt").read_text())
            self.assertFalse(tree.path.exists())
            self.assertEqual("", turn.jobs[0].worktree)

            # Now test /discard on a second worktree.
            _git(self.repo, "add", "-A")
            _git(self.repo, "commit", "-m", "apply worker")
            tree2 = await worktrees.prepare(self.repo)
            (tree2.path / "app.txt").write_text("throwaway\n")
            await worktrees.finish(tree2)
            turn2 = Turn("Other", "codex", status="done", ended=2.0,
                         jobs=[Job("codex", "Scratch", "Try", "done", "ok", worktree=str(tree2.path))])
            store.save(project, turn2)
            project.turns.append(turn2)

            ctrl.submit(project, f"/discard #{turn2.id} 1")
            self.assertFalse(tree2.path.exists())
            self.assertEqual("", turn2.jobs[0].worktree)
            self.assertEqual("v1\nworker edit\n", (self.repo / "app.txt").read_text())

    def test_discard_refuses_unmanaged_directory(self):
        outside = self.root / "outside"
        outside.mkdir()
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)}):
            with self.assertRaises(ValueError):
                worktrees.discard_worktree(self.repo, outside)
            with self.assertRaises(ValueError):
                worktrees.discard_worktree(self.repo, self.repo)

    async def test_checkpoints_create_rollback_and_auto_checkpoint(self):
        # Create ignored file (must survive rollback untouched!) and a tracked edit + untracked file.
        (self.repo / "ignored.log").write_text("keep me\n")
        (self.repo / "app.txt").write_text("v2 before risky edit\n")
        (self.repo / "note.txt").write_text("important note\n")

        cp1 = checkpoints.create(self.repo, "before-refactor")
        self.assertTrue(cp1.oid)
        # Creating a checkpoint must not touch git stash or HEAD.
        self.assertEqual("", _git(self.repo, "stash", "list"))
        self.assertEqual("initial", _git(self.repo, "log", "-1", "--pretty=%s"))

        # Make destructive edits and add an extra untracked file.
        (self.repo / "app.txt").write_text("broken\n")
        (self.repo / "note.txt").unlink()
        (self.repo / "junk.txt").write_text("remove me\n")

        msg = checkpoints.rollback(self.repo, 1)
        self.assertIn("Restored checkpoint #1", msg)
        self.assertEqual("v2 before risky edit\n", (self.repo / "app.txt").read_text())
        self.assertEqual("important note\n", (self.repo / "note.txt").read_text())
        self.assertFalse((self.repo / "junk.txt").exists())
        self.assertEqual("keep me\n", (self.repo / "ignored.log").read_text())
        # Pre-rollback backup was also created so rollback itself is reversible.
        all_cps = checkpoints.list_checkpoints(self.repo)
        self.assertGreaterEqual(len(all_cps), 2)
        self.assertIn("pre-rollback", all_cps[0].label)

        # /auto N automatically saves a safety checkpoint before running items.
        store = Store(self.state)
        self.addCleanup(store.close)
        project = Project(self.repo, "codex", todos=[Todo("Auto task")])
        store.visit(project)
        notices = []

        async def run(provider, prompt, cwd):
            return 'Done.\n```wranglr-todos\n[{"action":"done","index":0}]\n```'

        engine = Engine({"codex": Provider("Codex", ("fake",))}, lambda p, t: store.save(p, t),
                        AsyncMock(), run, project_changed=lambda p: store.visit(p))
        ctrl = Controller(engine, store, notify=notices.append)
        self.addAsyncCleanup(ctrl.close)
        ctrl.submit(project, "/auto 1")
        while ctrl.tasks:
            await asyncio.sleep(0.01)
        self.assertTrue(any("Saved safety checkpoint" in n for n in notices))
        self.assertTrue(any("before-auto-1" in c.label for c in checkpoints.list_checkpoints(self.repo)))

    def test_rollback_preserves_symlink_target_and_handles_oldest_checkpoint(self):
        (self.repo / "app.txt").write_text("target-v0\n")
        checkpoints.create(self.repo, "oldest")
        # Create a symlink pointing to an existing repo file and a dangling symlink after checkpoint.
        (self.repo / "alias.txt").symlink_to("app.txt")
        (self.repo / "dangling.txt").symlink_to(self.root / "missing-file")

        checkpoints.rollback(self.repo, 1)
        self.assertTrue((self.repo / "app.txt").exists())
        self.assertEqual("target-v0\n", (self.repo / "app.txt").read_text())
        self.assertFalse((self.repo / "alias.txt").is_symlink())
        self.assertFalse((self.repo / "dangling.txt").is_symlink())

        # Fill checkpoints up to MAX_CHECKPOINTS and roll back to the oldest (#MAX_CHECKPOINTS).
        (self.repo / "app.txt").write_text("oldest-state\n")
        checkpoints.create(self.repo, "slot-oldest")
        for i in range(checkpoints.MAX_CHECKPOINTS - 1):
            (self.repo / "app.txt").write_text(f"state-{i}\n")
            checkpoints.create(self.repo, f"slot-{i}")
        all_cps = checkpoints.list_checkpoints(self.repo)
        self.assertEqual(checkpoints.MAX_CHECKPOINTS, len(all_cps))

        msg = checkpoints.rollback(self.repo, checkpoints.MAX_CHECKPOINTS)
        self.assertIn(f"Restored checkpoint #{checkpoints.MAX_CHECKPOINTS}", msg)
        self.assertEqual("oldest-state\n", (self.repo / "app.txt").read_text())

    async def test_apply_rejects_untracked_nested_repo_before_modifying_main_repo(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)}):
            tree = await worktrees.prepare(self.repo)
            (tree.path / "app.txt").write_text("v1\nmodified\n")
            nested = tree.path / "nested"
            nested.mkdir()
            _git(nested, "init", "-b", "main")
            (nested / "sub.txt").write_text("nested\n")
            await worktrees.finish(tree)

            with self.assertRaisesRegex(ValueError, "non-file untracked path"):
                worktrees.apply_worktree(self.repo, tree.path)
            # Main repo remained completely unmodified.
            self.assertEqual("v1\n", (self.repo / "app.txt").read_text())
            self.assertFalse((self.repo / "nested").exists())


if __name__ == "__main__":
    unittest.main()
