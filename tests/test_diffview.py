from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from wranglr import diffview


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _git(repo: pathlib.Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", os.fspath(repo), *args],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_clean_git_env(),
    )


def _init_repo(repo: pathlib.Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")


@unittest.skipUnless(shutil.which("git"), "git is not available")
class TestSnapshotRealRepo(unittest.TestCase):
    def test_clean_repo_returns_no_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _init_repo(repo)
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "initial")

            self.assertEqual(diffview.snapshot(repo), "No changes.\n")

    def test_staged_unstaged_deleted_and_untracked_vs_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _init_repo(repo)
            (repo / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
            (repo / "a.txt").write_text("a-old\n", encoding="utf-8")
            (repo / "b.txt").write_text("b-old\n", encoding="utf-8")
            (repo / "c.txt").write_text("c-old\n", encoding="utf-8")
            (repo / "del.txt").write_text("bye\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "initial")

            # Staged change
            (repo / "a.txt").write_text("a-staged\n", encoding="utf-8")
            _git(repo, "add", "a.txt")

            # Unstaged change
            (repo / "b.txt").write_text("b-unstaged\n", encoding="utf-8")

            # Staged and then modified again
            (repo / "c.txt").write_text("c-staged\n", encoding="utf-8")
            _git(repo, "add", "c.txt")
            (repo / "c.txt").write_text("c-final\n", encoding="utf-8")

            # Staged new file
            (repo / "added.txt").write_text("new-content\n", encoding="utf-8")
            _git(repo, "add", "added.txt")

            # Deleted tracked file
            (repo / "del.txt").unlink()

            # Untracked and ignored files
            (repo / "untracked.txt").write_text("secret\n", encoding="utf-8")
            (repo / "ignored.log").write_text("ignore me\n", encoding="utf-8")

            out = diffview.snapshot(repo)
            self.assertIn("+a-staged", out)
            self.assertIn("+b-unstaged", out)
            self.assertIn("+c-final", out)
            self.assertNotIn("+c-staged", out)
            self.assertIn("added.txt", out)
            self.assertIn("+new-content", out)
            self.assertIn("-bye", out)
            self.assertIn("# Untracked files (1):", out)
            self.assertIn("  untracked.txt", out)
            self.assertNotIn("ignored.log", out)

    def test_new_repo_unborn_head_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _init_repo(repo)
            self.assertEqual(diffview.snapshot(repo), "No changes.\n")

    def test_new_repo_unborn_head_staged_unstaged_and_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _init_repo(repo)
            (repo / "first.txt").write_text("line1\n", encoding="utf-8")
            _git(repo, "add", "first.txt")
            (repo / "first.txt").write_text("line1\nline2\n", encoding="utf-8")
            (repo / "notes.txt").write_text("todo\n", encoding="utf-8")

            out = diffview.snapshot(repo)
            self.assertIn("first.txt", out)
            self.assertIn("+line1", out)
            self.assertIn("+line2", out)
            self.assertIn("# Untracked files (1):", out)
            self.assertIn("  notes.txt", out)

    def test_subdirectory_path_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _init_repo(repo)
            sub = repo / "pkg"
            sub.mkdir()
            (sub / "mod.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "initial")
            (sub / "mod.py").write_text("x = 2\n", encoding="utf-8")

            out = diffview.snapshot(sub)
            self.assertIn("+x = 2", out)

    def test_ignores_inherited_git_dir_and_work_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo_a = root / "repo_a"
            repo_b = root / "repo_b"
            repo_a.mkdir()
            repo_b.mkdir()
            _init_repo(repo_a)
            _init_repo(repo_b)

            (repo_a / "a.txt").write_text("repo-a\n", encoding="utf-8")
            _git(repo_a, "add", "a.txt")
            _git(repo_a, "commit", "-m", "a")

            (repo_b / "b.txt").write_text("repo-b\n", encoding="utf-8")
            _git(repo_b, "add", "b.txt")
            _git(repo_b, "commit", "-m", "b")
            (repo_b / "b.txt").write_text("repo-b-changed\n", encoding="utf-8")

            with mock.patch.dict(
                os.environ,
                {
                    "GIT_DIR": os.fspath(repo_a / ".git"),
                    "GIT_WORK_TREE": os.fspath(repo_a),
                },
            ):
                out = diffview.snapshot(repo_b)

            self.assertIn("+repo-b-changed", out)
            self.assertNotIn("repo-a", out)

    def test_ignores_external_diff_tool_and_pager(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            sentinel = root / "ran.marker"
            tool = root / "bad_tool.sh"
            tool.write_text(
                f"#!/bin/sh\ntouch {os.fspath(sentinel)}\nexit 99\n",
                encoding="utf-8",
            )
            tool.chmod(0o755)

            _init_repo(repo)
            (repo / "file.txt").write_text("before\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _git(repo, "commit", "-m", "initial")
            _git(repo, "config", "diff.external", os.fspath(tool))
            _git(repo, "config", "core.pager", os.fspath(tool))
            (repo / "file.txt").write_text("after\n", encoding="utf-8")

            with mock.patch.dict(
                os.environ,
                {
                    "GIT_EXTERNAL_DIFF": os.fspath(tool),
                    "GIT_PAGER": os.fspath(tool),
                    "PAGER": os.fspath(tool),
                },
            ):
                out = diffview.snapshot(repo)

            self.assertIn("+after", out)
            self.assertFalse(sentinel.exists())

    def test_sanitizes_terminal_escape_sequences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _init_repo(repo)
            (repo / "payload.txt").write_text("clean\n", encoding="utf-8")
            _git(repo, "add", "payload.txt")
            _git(repo, "commit", "-m", "initial")

            evil = (
                "\x1b[31mred\x1b[0m"
                "\x1b]52;c;SGVsbG8=\x07"
                "\x1b]0;title\x1b\\"
                "\x9b2J"
                "safe\roverwrite\x07\x08\u202ebidi\n"
            )
            (repo / "payload.txt").write_text(evil, encoding="utf-8")
            (repo / "bad\x1b[31m\nname.txt").write_text("x\n", encoding="utf-8")

            out = diffview.snapshot(repo)
            for forbidden in ("\x1b", "\x9b", "\x07", "\x08", "\r", "\u202e"):
                self.assertNotIn(forbidden, out)
            self.assertIn("red", out)
            self.assertIn("  bad\\nname.txt", out)

    def test_bounds_large_diff_and_untracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _init_repo(repo)
            (repo / "big.txt").write_text("start\n", encoding="utf-8")
            _git(repo, "add", "big.txt")
            _git(repo, "commit", "-m", "initial")
            (repo / "big.txt").write_text(
                "".join(f"line-{i:04d}-" + ("x" * 40) + "\n" for i in range(100)),
                encoding="utf-8",
            )
            for i in range(10):
                (repo / f"u{i:02d}.txt").write_text("u\n", encoding="utf-8")

            with (
                mock.patch.object(diffview, "MAX_DIFF_BYTES", 512),
                mock.patch.object(diffview, "MAX_UNTRACKED_FILES", 3),
            ):
                out = diffview.snapshot(repo)

            self.assertIn("# ... diff truncated ...", out)
            self.assertIn("# Untracked files (3+):", out)
            self.assertIn("# ... and 7 more untracked files", out)

            with mock.patch.object(diffview, "MAX_DIFF_LINES", 5):
                out_lines = diffview.snapshot(repo)
            self.assertIn("# ... diff truncated ...", out_lines)

    def test_non_repo_nonexistent_and_bare_raise_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plain = root / "plain"
            plain.mkdir()
            with self.assertRaises(ValueError):
                diffview.snapshot(plain)

            with self.assertRaises(ValueError):
                diffview.snapshot(root / "does-not-exist")

            bare = root / "bare.git"
            bare.mkdir()
            _git(bare, "init", "--bare")
            with self.assertRaises(ValueError):
                diffview.snapshot(bare)


class TestSnapshotMocks(unittest.TestCase):
    def test_missing_git_raises_value_error(self) -> None:
        with mock.patch.object(diffview.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "git is not available"):
                diffview.snapshot(pathlib.Path("/tmp"))

    def test_git_timeout_raises_value_error(self) -> None:
        real_popen = subprocess.Popen

        def slow_popen(*args, **kwargs):
            return real_popen(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                stdin=kwargs.get("stdin"),
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
                bufsize=kwargs.get("bufsize", 0),
            )

        with (
            mock.patch.object(diffview.shutil, "which", return_value="/usr/bin/git"),
            mock.patch.object(diffview, "DEFAULT_GIT_TIMEOUT", 0.15),
            mock.patch.object(diffview.subprocess, "Popen", side_effect=slow_popen),
        ):
            with self.assertRaisesRegex(ValueError, "timed out"):
                diffview.snapshot(pathlib.Path("/tmp"))

    def test_sanitize_text_strips_controls_and_preserves_safe_chars(self) -> None:
        raw = "a\tb\r\nc\x1b[1;32mgreen\x1b[0m\x1bP1$r\x1b\\d\x00e\u2066f"
        self.assertEqual(diffview._sanitize_text(raw), "a\tb\ncgreendef")


class _FakeTTY:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class TestOpenNvim(unittest.TestCase):
    def test_missing_nvim_raises_value_error(self) -> None:
        with mock.patch.object(diffview.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "Neovim"):
                diffview.open_nvim("diff text\n")

    def test_missing_tty_raises_value_error(self) -> None:
        with (
            mock.patch.object(diffview.shutil, "which", return_value="/usr/bin/nvim"),
            mock.patch("wranglr.diffview.open", create=True, side_effect=OSError("no tty")),
        ):
            with self.assertRaisesRegex(ValueError, "/dev/tty"):
                diffview.open_nvim("diff text\n")

    def test_launches_readonly_nvim_on_tty_and_removes_temp_file(self) -> None:
        fake_tty = _FakeTTY()
        captured: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            tmp_file = pathlib.Path(cmd[-1])
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            captured["tmp_file"] = tmp_file
            captured["tmp_dir"] = tmp_file.parent
            captured["exists_during_run"] = tmp_file.exists()
            captured["content"] = tmp_file.read_text(encoding="utf-8")
            captured["file_mode"] = stat.S_IMODE(tmp_file.stat().st_mode)
            captured["dir_mode"] = stat.S_IMODE(tmp_file.parent.stat().st_mode)
            return subprocess.CompletedProcess(cmd, 0)

        with (
            mock.patch.dict(
                os.environ,
                {
                    "VIMINIT": "source /tmp/evil.vim",
                    "EXINIT": "set all",
                    "MYVIMRC": "/tmp/evil.vim",
                    "NVIM_APPNAME": "custom",
                    "TERM": "xterm-256color",
                },
            ),
            mock.patch.object(diffview.shutil, "which", return_value="/usr/bin/nvim"),
            mock.patch("wranglr.diffview.open", create=True, return_value=fake_tty) as open_mock,
            mock.patch.object(diffview.subprocess, "run", side_effect=fake_run),
        ):
            diffview.open_nvim("diff --git a/x b/x\n+hello\n")

        open_mock.assert_called_once_with("/dev/tty", "r+b", buffering=0)
        self.assertTrue(fake_tty.closed)
        self.assertTrue(captured["exists_during_run"])
        self.assertEqual(captured["content"], "diff --git a/x b/x\n+hello\n")
        self.assertEqual(captured["file_mode"], 0o400)
        self.assertEqual(captured["dir_mode"], 0o700)

        tmp_file = captured["tmp_file"]
        tmp_dir = captured["tmp_dir"]
        assert isinstance(tmp_file, pathlib.Path) and isinstance(tmp_dir, pathlib.Path)
        self.assertFalse(tmp_file.exists())
        self.assertFalse(tmp_dir.exists())

        cmd = captured["cmd"]
        kwargs = captured["kwargs"]
        assert isinstance(cmd, list) and isinstance(kwargs, dict)
        self.assertEqual(cmd[0], "/usr/bin/nvim")
        self.assertIn("--clean", cmd)
        self.assertIn("--noplugin", cmd)
        self.assertIn("-n", cmd)
        self.assertIn("-R", cmd)
        self.assertIn("NONE", cmd)
        self.assertEqual(cmd[-2], "--")

        cmd_joined = " ".join(cmd)
        self.assertIn("nomodeline", cmd_joined)
        self.assertIn("modelines=0", cmd_joined)
        self.assertIn("noswapfile", cmd_joined)
        self.assertIn("filetype=diff", cmd_joined)
        self.assertIn("nomodifiable", cmd_joined)
        self.assertIn("buftype=nofile", cmd_joined)

        self.assertIs(kwargs["stdin"], fake_tty)
        self.assertIs(kwargs["stdout"], fake_tty)
        self.assertIs(kwargs["stderr"], fake_tty)
        self.assertFalse(kwargs["shell"])

        env = kwargs["env"]
        assert isinstance(env, dict)
        for stripped in ("VIMINIT", "EXINIT", "MYVIMRC", "NVIM_APPNAME"):
            self.assertNotIn(stripped, env)
        self.assertEqual(env.get("TERM"), "xterm-256color")

    def test_cleans_up_temp_file_on_launch_error(self) -> None:
        fake_tty = _FakeTTY()
        seen_paths: list[pathlib.Path] = []

        def failing_run(cmd, **kwargs):
            seen_paths.append(pathlib.Path(cmd[-1]))
            raise OSError("exec failed")

        with (
            mock.patch.object(diffview.shutil, "which", return_value="/usr/bin/nvim"),
            mock.patch("wranglr.diffview.open", create=True, return_value=fake_tty),
            mock.patch.object(diffview.subprocess, "run", side_effect=failing_run),
        ):
            with self.assertRaisesRegex(ValueError, "Failed to launch Neovim"):
                diffview.open_nvim("diff\n")

        self.assertTrue(fake_tty.closed)
        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].exists())
        self.assertFalse(seen_paths[0].parent.exists())

    def test_cleans_up_temp_file_on_keyboard_interrupt(self) -> None:
        fake_tty = _FakeTTY()
        seen_paths: list[pathlib.Path] = []

        def interrupted_run(cmd, **kwargs):
            seen_paths.append(pathlib.Path(cmd[-1]))
            raise KeyboardInterrupt

        with (
            mock.patch.object(diffview.shutil, "which", return_value="/usr/bin/nvim"),
            mock.patch("wranglr.diffview.open", create=True, return_value=fake_tty),
            mock.patch.object(diffview.subprocess, "run", side_effect=interrupted_run),
        ):
            with self.assertRaises(KeyboardInterrupt):
                diffview.open_nvim("diff\n")

        self.assertTrue(fake_tty.closed)
        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].exists())
        self.assertFalse(seen_paths[0].parent.exists())


if __name__ == "__main__":
    unittest.main()
