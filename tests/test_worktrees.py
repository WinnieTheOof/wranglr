"""Integration checks using disposable local Git repositories only."""

import asyncio
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from wranglr import worktrees
from wranglr.engine import Engine
from wranglr.providers import Provider, ProviderError, QuotaExceeded, run_cli
from wranglr.state import Project, Turn
from wranglr.worktrees import finish, prepare


@unittest.skipUnless(shutil.which("git"), "worktree isolation needs Git")
class WorktreeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source repo"
        self.repo.mkdir()
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.root / "user state")))
        self.git("init", "--quiet")
        (self.repo / "src").mkdir()
        (self.repo / "src/file").write_text("baseline")
        (self.repo / ".gitignore").write_text("ignored\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", "-c", "user.name=Wranglr", "-c", "user.email=tests@example.invalid",
             "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={os.devnull}", *args],
            cwd=cwd or self.repo, env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            text=True,
        ).strip()

    async def test_parallel_subdirectory_workers_and_clean_cleanup(self):
        one, two = await asyncio.gather(prepare(self.repo / "src"), prepare(self.repo / "src"))
        self.assertNotEqual(one.root, two.root)
        self.assertFalse(one.root.is_relative_to(self.repo))
        (one.path / "file").write_text("isolated")
        self.assertEqual((two.path / "file").read_text(), "baseline")
        self.assertEqual((self.repo / "src/file").read_text(), "baseline")
        self.assertEqual(await finish(two), "")
        self.assertFalse(two.root.exists())
        self.assertIn(str(one.root), await finish(one))
        self.assertEqual((one.path / "file").read_text(), "isolated")
        self.assertEqual(self.git("status", "--short"), "")

    async def test_inherited_git_variables_cannot_redirect_the_worker(self):
        tree = await prepare(self.repo)
        git = Provider("git", ("git", "rev-parse", "--show-toplevel"))
        with patch.dict(os.environ, GIT_DIR=str(self.repo / ".git"), GIT_WORK_TREE=str(self.repo)):
            path = await run_cli(git, "", tree.path, isolated=True)
        self.assertEqual(Path(path), tree.root)
        self.assertEqual(await finish(tree), "")

    async def test_keeps_ignored_untracked_and_staged_changes(self):
        for name in ("ignored", "untracked", "staged"):
            with self.subTest(name):
                tree = await prepare(self.repo)
                file = tree.path / name
                file.write_text("worker output")
                if name == "staged":
                    self.git("add", name, cwd=tree.path)
                self.assertIn(str(tree.path), await finish(tree))
                self.assertEqual(file.read_text(), "worker output")

    async def test_keeps_commits_even_with_clean_status(self):
        tree = await prepare(self.repo)
        (tree.path / "src/file").write_text("committed")
        self.git("commit", "-qam", "worker change", cwd=tree.path)
        head = self.git("rev-parse", "HEAD", cwd=tree.path)
        note = await finish(tree)
        self.assertIn(str(tree.path), note)
        self.assertIn(head, note)
        self.assertIn("cherry-pick", note)
        self.assertTrue(tree.path.exists())
        self.assertEqual(self.git("rev-parse", "HEAD"), tree.base)

    async def test_rejects_dirty_missing_and_unborn_repos(self):
        with self.assertRaisesRegex(ProviderError, "Git checkout"):
            await prepare(self.root)
        empty = self.root / "empty"
        empty.mkdir()
        self.git("init", "-q", cwd=empty)
        with self.assertRaisesRegex(ProviderError, "commit"):
            await prepare(empty)
        (self.repo / "src/file").write_text("do not alter")
        with self.assertRaisesRegex(ProviderError, "clean checkout"):
            await prepare(self.repo)
        self.assertEqual((self.repo / "src/file").read_text(), "do not alter")

    async def test_replaced_directory_is_never_removed(self):
        tree = await prepare(self.repo)
        tree.path.rename(self.root / "moved")
        tree.path.mkdir()
        self.assertIn("identity changed", await finish(tree))
        self.assertTrue(tree.path.is_dir())

    async def test_cancelled_prepare_reclaims_clean_checkout(self):
        created, release = threading.Event(), threading.Event()
        real_prepare = worktrees._prepare

        def pause(project):
            tree = real_prepare(project)
            created.set()
            release.wait(5)
            return tree

        with patch.object(worktrees, "_prepare", pause):
            task = asyncio.create_task(prepare(self.repo))
            self.assertTrue(await asyncio.to_thread(created.wait, 5))
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    async def test_handoff_continues_in_same_tree_and_reports_pending_review(self):
        project = Project(self.repo, "codex", roster={"codex": 1, "agy": 1}, isolate=True, handoff="auto")
        turn = Turn("@codex: Edit the file", "codex")
        project.turns.append(turn)
        paths = []

        async def run(provider, prompt, cwd):
            if prompt.startswith("You are a worker"):
                paths.append(cwd)
                self.assertNotEqual(cwd, self.repo)
                (cwd / "src/file").write_text("started")
                raise QuotaExceeded("end of window")
            if "You are a worker" in prompt:
                paths.append(cwd)
                self.assertEqual(provider.label, "agy")
                self.assertEqual((cwd / "src/file").read_text(), "started")
                (cwd / "src/file").write_text("finished")
                return "Edited"
            self.assertEqual(cwd, self.repo)
            self.assertIn(str(paths[0]), prompt)
            return "Ready to review."

        providers = {k: Provider(k, ("fake",)) for k in project.roster}
        engine = Engine(providers, lambda *_: None, None, run)
        await engine.execute(project, turn)
        self.assertEqual("done", turn.status)
        self.assertEqual(paths, [Path(turn.jobs[0].worktree)] * 2)
        self.assertEqual("finished", (paths[0] / "src/file").read_text())
        self.assertEqual("baseline", (self.repo / "src/file").read_text())
        self.assertIn("Ctrl+G", turn.reply)

    async def test_worker_stopped_after_edit_keeps_checkout(self):
        project = Project(self.repo, "codex", isolate=True)
        turn = Turn("@codex: Edit", "codex")
        started = asyncio.Event()

        async def run(provider, prompt, cwd):
            (cwd / "src/file").write_text("partial")
            started.set()
            await asyncio.Future()

        engine = Engine({"codex": Provider("codex", ("fake",))}, lambda *_: None, None, run)
        task = asyncio.create_task(engine.execute(project, turn))
        await asyncio.wait_for(started.wait(), 10)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(turn.status, "stopped")
        self.assertIn("Ctrl+G", turn.reply)
        checkout = Path(turn.jobs[0].worktree)
        self.assertEqual("partial", (checkout / "src/file").read_text())
        self.assertEqual("baseline", (self.repo / "src/file").read_text())
