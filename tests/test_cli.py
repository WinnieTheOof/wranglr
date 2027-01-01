"""CLI project listing, lookup ergonomics, and lifecycle tests (offline, no external CLIs)."""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from wranglr import __main__ as cli
from wranglr.providers import Provider
from wranglr.state import Project, Store


class CLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_home = self.tmp / "state"
        self.config_home = self.tmp / "config"
        self.cwd = self.tmp / "cwd"
        self.cwd.mkdir()

        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.state_home),
            "XDG_CONFIG_HOME": str(self.config_home),
        }))
        self.old_cwd = Path.cwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, self.old_cwd)

        self.fake_providers = {
            "claude": Provider("Claude", ("/fake/claude",)),
            "codex": Provider("Codex", ()),
            "agy": Provider("Agy", ("/fake/agy",), protocol="acp"),
        }

    def _state_dir(self) -> Path:
        return self.state_home / "wranglr"

    def _seed_projects(self, entries: list[tuple[Path, str, float]]) -> None:
        store = Store(self._state_dir())
        try:
            for path, lead, visited in entries:
                with patch("wranglr.state.time.time", return_value=visited):
                    store.visit(Project(path, lead))
        finally:
            store.close()

    def _run_cli(self, argv: list[str], *, native=None, discover_providers=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        code = 0
        patches = []
        if discover_providers:
            patches.append(patch("wranglr.__main__.discover", return_value=self.fake_providers))
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                if patches:
                    with patches[0]:
                        cli.main(native=native, argv=argv)
                else:
                    cli.main(native=native, argv=argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    def test_list_empty_prints_message_and_closes_store(self):
        opened: list[Store] = []
        real_store = Store

        def tracking_store(directory=None):
            store = real_store(directory)
            opened.append(store)
            return store

        with patch("wranglr.__main__.Store", side_effect=tracking_store):
            code, out, err = self._run_cli(["--list"], discover_providers=False)
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "No saved projects yet.")
            code_short, out_short, err_short = self._run_cli(["-l"], discover_providers=False)
            self.assertEqual(code_short, 0, err_short)
            self.assertEqual(out_short.strip(), "No saved projects yet.")

        self.assertEqual(len(opened), 2)
        for store in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                store.db.execute("SELECT 1")

    def test_list_populated_orders_recent_first_shortens_home_and_shows_lead(self):
        older = self.home / "Projects" / "alpha"
        newer = self.tmp / "external" / "beta"
        middle = self.home / "work" / "gamma"
        for d in (older, newer, middle):
            d.mkdir(parents=True)
        self._seed_projects([
            (older, "codex", 100.0),
            (middle, "agy", 200.0),
            (newer, "claude", 300.0),
        ])

        code, out, err = self._run_cli(["--list"], discover_providers=False)
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("beta", lines[0])
        self.assertIn("claude", lines[0])
        self.assertIn(str(newer), lines[0])
        self.assertIn("gamma", lines[1])
        self.assertIn("agy", lines[1])
        self.assertIn("~/work/gamma", lines[1])
        self.assertIn("alpha", lines[2])
        self.assertIn("codex", lines[2])
        self.assertIn("~/Projects/alpha", lines[2])

    def test_list_mutually_exclusive_and_rejects_project_arg(self):
        for argv in (
            ["--list", "--demo"],
            ["-l", "--doctor"],
            ["--list", "--claude-status"],
            ["--herdr", "--list"],
            ["--list", "someproj"],
        ):
            code, _, err = self._run_cli(argv, discover_providers=False)
            self.assertNotEqual(code, 0, f"expected failure for {argv}")
            self.assertTrue(err)

    def test_exact_saved_project_jump_is_case_insensitive_and_beats_substring(self):
        exact_dir = self.home / "work" / "Api"
        sub_dir = self.home / "work" / "api-gateway"
        exact_dir.mkdir(parents=True)
        sub_dir.mkdir(parents=True)
        self._seed_projects([
            (exact_dir, "claude", 100.0),
            (sub_dir, "codex", 200.0),
        ])

        launched = []

        def fake_native(store, providers, path, usage):
            # Store must be open during callback.
            store.db.execute("SELECT 1").fetchone()
            launched.append((store, path))

        code, _, err = self._run_cli(["api"], native=fake_native)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(launched), 1)
        store, path = launched[0]
        self.assertEqual(path, exact_dir)
        with self.assertRaises(sqlite3.ProgrammingError):
            store.db.execute("SELECT 1")

    def test_substring_and_subsequence_saved_project_jump_skips_deleted(self):
        wranglr_dir = self.home / "Projects" / "wranglr"
        client_dir = self.home / "client-x" / "service"
        deleted_dir = self.home / "Projects" / "wranglr-old"
        wranglr_dir.mkdir(parents=True)
        client_dir.mkdir(parents=True)
        deleted_dir.mkdir(parents=True)
        self._seed_projects([
            (wranglr_dir, "claude", 100.0),
            (client_dir, "codex", 200.0),
            (deleted_dir, "agy", 300.0),
        ])
        deleted_dir.rmdir()

        for query, expected in (
            ("RANGL", wranglr_dir),     # case-insensitive substring on name (deleted wranglr-old ignored)
            ("client-x", client_dir),   # substring on path
            ("wgl", wranglr_dir),       # subsequence on name
            ("cx/svc", client_dir),     # subsequence on path
        ):
            seen = []
            code, _, err = self._run_cli([query], native=lambda s, p, path, u: seen.append(path))
            self.assertEqual(code, 0, f"query={query!r} err={err}")
            self.assertEqual(seen, [expected], f"query={query!r}")

    def test_ambiguous_saved_project_error_lists_up_to_five_candidates_and_closes_store(self):
        dirs = []
        for idx in range(1, 8):
            d = self.home / "Projects" / f"demo-{idx}"
            d.mkdir(parents=True)
            dirs.append((d, "claude", float(idx * 10)))
        self._seed_projects(dirs)

        opened: list[Store] = []
        real_store = Store

        def tracking_store(directory=None):
            store = real_store(directory)
            opened.append(store)
            return store

        with patch("wranglr.__main__.Store", side_effect=tracking_store):
            code, _, err = self._run_cli(["demo"], native=lambda *a: self.fail("should not launch"))

        self.assertNotEqual(code, 0)
        self.assertIn("Multiple projects match 'demo'", err)
        # Most recently visited 5 are demo-7 down to demo-3.
        for idx in (7, 6, 5, 4, 3):
            self.assertIn(f"demo-{idx}", err)
            self.assertIn(f"~/Projects/demo-{idx}", err)
        self.assertNotIn("demo-2", err)
        self.assertNotIn("demo-1", err)
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].db.execute("SELECT 1")

    def test_home_and_common_dev_folders_lookup(self):
        proj_dir = self.home / "Projects" / "fresh-repo"
        work_dir = self.home / "work" / "ops-tool"
        home_dir = self.home / "direct-folder"
        dup_a = self.home / "Projects" / "shared-name"
        dup_b = self.home / "code" / "shared-name"
        for d in (proj_dir, work_dir, home_dir, dup_a, dup_b):
            d.mkdir(parents=True)
        # Symlink ~/projects -> ~/Projects should deduplicate to a single match.
        if not (self.home / "projects").exists():  # Already aliases Projects on case-insensitive filesystems.
            (self.home / "projects").symlink_to(self.home / "Projects")

        for query, expected in (
            ("fresh-repo", proj_dir),
            ("ops-tool", work_dir),
            ("direct-folder", home_dir),
        ):
            seen = []
            code, _, err = self._run_cli([query], native=lambda s, p, path, u: seen.append(path))
            self.assertEqual(code, 0, f"query={query!r} err={err}")
            self.assertEqual(seen, [expected], f"query={query!r}")

        # Multiple distinct dev-folder matches exit cleanly with candidates.
        code, _, err = self._run_cli(["shared-name"], native=lambda *a: self.fail("should not launch"))
        self.assertNotEqual(code, 0)
        self.assertIn("~/Projects/shared-name", err)
        self.assertIn("~/code/shared-name", err)

    def test_missing_path_error_and_store_closed(self):
        opened: list[Store] = []
        real_store = Store

        def tracking_store(directory=None):
            store = real_store(directory)
            opened.append(store)
            return store

        with patch("wranglr.__main__.Store", side_effect=tracking_store):
            code, _, err = self._run_cli(["does-not-exist"], native=lambda *a: self.fail("should not launch"))

        self.assertNotEqual(code, 0)
        self.assertIn("Not a directory:", err)
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].db.execute("SELECT 1")

    def test_literal_directory_and_existing_modes_preserved(self):
        literal_dir = self.cwd / "local-proj"
        literal_dir.mkdir()
        saved_same = self.home / "Projects" / "local-proj"
        saved_same.mkdir(parents=True)
        self._seed_projects([(saved_same, "claude", 100.0)])

        # Literal existing directory beats saved-project lookup.
        seen = []
        code, _, err = self._run_cli(["local-proj"], native=lambda s, p, path, u: seen.append(path))
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, [literal_dir])

        # No project argument launches with path=None.
        seen.clear()
        code, _, err = self._run_cli([], native=lambda s, p, path, u: seen.append(path))
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, [None])

        # --doctor prints discovered providers.
        code, out, err = self._run_cli(["--doctor"])
        self.assertEqual(code, 0, err)
        self.assertIn("/fake/claude", out)
        self.assertIn("unavailable", out)

        # --doctor agy runs check_provider.
        async def ok_check(_provider):
            return None

        with patch("wranglr.__main__.check_provider", side_effect=ok_check):
            code, out, err = self._run_cli(["--doctor", "agy"])
        self.assertEqual(code, 0, err)
        self.assertIn("Agy returned a response", out)
        with patch("wranglr.__main__.check_provider", side_effect=ok_check):
            code, out, err = self._run_cli(["--doctor", "claude"])
        self.assertEqual(code, 0, err)
        self.assertIn("Claude returned a response", out)

        # --demo with native closes its in-memory store cleanly.
        demo_stores = []
        code, _, err = self._run_cli(
            ["--demo"],
            native=lambda s, p, path, u: demo_stores.append((s, path, u)),
            discover_providers=False,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(demo_stores), 1)
        self.assertIsNone(demo_stores[0][1])
        self.assertIsNotNone(demo_stores[0][2])
        with self.assertRaises(sqlite3.ProgrammingError):
            demo_stores[0][0].db.execute("SELECT 1")

        # --claude-status persists JSON from stdin.
        payload = {"rate_limits": {"five_hour": {"used_percentage": 25}}}
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            code, _, err = self._run_cli(["--claude-status"], discover_providers=False)
        self.assertEqual(code, 0, err)
        self.assertTrue((self._state_dir() / "claude-usage.json").is_file())

        # --herdr forwards to herdr.attach unchanged.
        with patch("wranglr.herdr.attach") as attach:
            code, _, err = self._run_cli(["--herdr", str(literal_dir)], native=lambda *a: None, discover_providers=False)
        self.assertEqual(code, 0, err)
        attach.assert_called_once_with(literal_dir, False, True)

    def test_new_project_cli_flags(self):
        seen = []
        code, _, err = self._run_cli(["--new", "brand-new"], native=lambda s, p, path, u: seen.append(path))
        self.assertEqual(code, 0, err)
        expected = (self.cwd / "brand-new").resolve()
        self.assertEqual([expected], seen)
        self.assertTrue(expected.is_dir())
        self.assertTrue((expected / ".git").exists())

        seen.clear()
        code, _, err = self._run_cli(
            ["-n", "~/Projects/no-git-app", "--no-git"],
            native=lambda s, p, path, u: seen.append(path),
        )
        self.assertEqual(code, 0, err)
        expected_plain = (self.home / "Projects" / "no-git-app").resolve()
        self.assertEqual([expected_plain], seen)
        self.assertTrue(expected_plain.is_dir())
        self.assertFalse((expected_plain / ".git").exists())

        # Validation errors for invalid combinations and blocking files.
        blocker = self.cwd / "existing-file"
        blocker.write_text("file")
        for argv in (
            ["--new"],
            ["--no-git", "some-app"],
            ["--new", "--demo", "some-app"],
            ["--new", "--list", "some-app"],
            ["--new", str(blocker)],
        ):
            code, _, err = self._run_cli(argv, native=lambda *a: self.fail("should not launch"))
            self.assertNotEqual(code, 0, f"expected failure for {argv}")
            self.assertTrue(err)


if __name__ == "__main__":
    unittest.main()
