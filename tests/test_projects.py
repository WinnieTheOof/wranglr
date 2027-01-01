import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wranglr.projects import (
    create_project_directory,
    default_project_root,
    discover_projects,
    fuzzy_score,
    resolve_directory,
    resolve_new_project_path,
    search_projects,
    shorten_path,
)
from wranglr.state import Project, Store, Todo, Turn


class FuzzyScoreTests(unittest.TestCase):
    def test_subsequences_and_all_tokens_in_any_order(self):
        name = "waypoint-browser"
        self.assertIsInstance(fuzzy_score("waypt", name), int)
        self.assertIsInstance(fuzzy_score("BRW  waypt", name), int)
        self.assertIsNone(fuzzy_score("waypt missing", name))
        self.assertIsNone(fuzzy_score("ptway", name))
        self.assertIsNone(fuzzy_score("a", ""))
        self.assertEqual(0, fuzzy_score("  ", name))

    def test_ranking(self):
        for query, better, worse in [
            ("way", "way", "waypoint"),
            ("way", "waypoint", "subway"),
            ("br", "xy-browser", "xyzbrowser"),
            ("br", "xy/browser", "xyzbrowser"),
            ("br", "browser", "b-router"),
            ("app", "dev/app", "app/dev"),
            ("way", "waypoint", "waypoint-browser"),
            ("Way", "WayPoint", "wayPoint"),
            ("abc", "a-abc", "a-bxc"),
        ]:
            with self.subTest(query=query, better=better, worse=worse):
                self.assertGreater(fuzzy_score(query, better), fuzzy_score(query, worse))
        self.assertEqual(fuzzy_score("way", "Way"), fuzzy_score("way", "way"))

    def test_unicode_case_matching(self):
        self.assertIsInstance(fuzzy_score("ä", "Ä"), int)
        self.assertIsInstance(fuzzy_score("x", "İx"), int)


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.mkdir("home")
        self.current = self.mkdir("work/current")
        self.cwd = self.mkdir("cwd")
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch.object(Path, "cwd", return_value=self.cwd))

    def mkdir(self, path):
        directory = self.root / path
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def test_shorten_path(self):
        self.assertEqual("~", shorten_path(self.home))
        self.assertEqual("~/work/app", shorten_path(self.home / "work/app"))
        outside = self.root / "home-other/app"
        self.assertEqual(str(outside), shorten_path(outside))

    def test_discovery_roots_git_and_open_flags(self):
        known = self.mkdir("other/open")
        sibling = self.mkdir("other/sibling")
        repo = self.mkdir("work/waypoint-browser")
        self.mkdir(repo / ".git/objects")
        worktree = self.mkdir("home/Projects/checkout")
        (worktree / ".git").write_text("gitdir: /somewhere")
        deep = self.mkdir("home/src/one/two/three")
        alias = self.home / "alias"
        alias.symlink_to(known, target_is_directory=True)
        entries = discover_projects(self.current, iter([known, alias, self.current]))
        projects = {p["path"]: p for p in entries}
        self.assertEqual(len(projects), len(entries))
        self.assertEqual({str(known), str(self.current)}, {p["path"] for p in entries if p["open"]})
        self.assertIn(str(sibling), projects)
        self.assertIn(str(deep), projects)
        self.assertTrue(projects[str(repo)]["git"])
        self.assertEqual(projects[str(worktree)], {
            "path": str(worktree), "name": "checkout", "display": "~/Projects/checkout",
            "open": False, "git": True,
        })
        self.assertFalse(projects[str(sibling)]["git"])
        self.assertNotIn(str(alias), projects)

    def test_discovery_prunes_trees_and_ignores_files(self):
        blocked = (".hidden", ".git", "node_modules", "target", "build", "dist", "__pycache__",
                   ".venv", "venv", ".cache", "vendor", ".cargo", ".local", "pkg", ".npm",
                   ".rustup", "Downloads", "Pictures", "Videos", "Music", "Desktop")
        for name in blocked:
            self.mkdir(self.home / name / "nested")
        self.mkdir("home/visible")
        (self.home / "file").touch()
        self.assertEqual(["visible"], [p["name"] for p in discover_projects()])

    def test_discovery_bounds_and_unreadable_roots(self):
        self.mkdir("home/first/second/third")
        self.mkdir("work/neighbor")
        self.assertEqual(["first"], [p["name"] for p in discover_projects(max_depth=1)])
        self.assertEqual([], discover_projects(max_depth=0))
        self.assertEqual([], discover_projects(self.current, limit=0))
        self.assertEqual(["current", "neighbor"],
                         [p["name"] for p in discover_projects(self.current, limit=2)])
        with patch("wranglr.projects.os.scandir", side_effect=PermissionError):
            self.assertEqual(["current"], [p["name"] for p in discover_projects(self.current)])

    def test_resolve_directory_precedence_and_invalid_paths(self):
        sibling = self.mkdir("work/shared")
        self.mkdir("home/shared")
        self.mkdir("cwd/shared")
        home_only = self.mkdir("home/with spaces")
        cwd_only = self.mkdir("cwd/fallback")
        (self.home / "alias").symlink_to(sibling)
        (self.home / "file").touch()
        self.assertEqual(sibling, resolve_directory("shared", self.current))
        self.assertEqual(sibling, resolve_directory("./shared", self.current))
        self.assertEqual(sibling, resolve_directory("~/alias"))
        self.assertEqual(self.home, resolve_directory("~"))
        self.assertEqual(home_only, resolve_directory("with spaces", self.current))
        self.assertEqual(cwd_only, resolve_directory("fallback"))
        self.assertEqual(self.root, resolve_directory("..", self.current))
        self.assertEqual(self.current, resolve_directory(str(self.current)))
        for query in ("", "  ", "missing", "~/file", "~/missing", "bad\x00path"):
            self.assertIsNone(resolve_directory(query, self.current))

    def test_empty_search_priority_deduplication_and_limit(self):
        sibling = self.mkdir("work/sibling")
        repo = self.mkdir("home/repo")
        self.mkdir(repo / ".git")
        self.mkdir("home/other")
        candidates = discover_projects(self.current)
        results = search_projects("  ", candidates + candidates, self.current, limit=3)
        self.assertEqual([str(self.current), str(repo), str(sibling)], [p["path"] for p in results])
        self.assertEqual([], search_projects("", candidates, limit=0))

    def test_search_ranks_basename_git_and_multi_token_matches(self):
        repo = self.mkdir("home/dev/waypoint-browser")
        self.mkdir(repo / ".git")
        plain = self.mkdir("home/src/waypoint-browser")
        self.mkdir("home/waypoint-browser/docs")
        candidates = discover_projects()
        matches = search_projects("waypt", candidates)
        self.assertEqual([str(repo), str(plain)], [p["path"] for p in matches[:2]])
        self.assertEqual([str(repo)], [p["path"] for p in search_projects("dev brw waypt", candidates)])
        self.assertEqual([], search_projects("waypt absent", candidates))
        self.assertEqual(matches[:1], search_projects("waypt", candidates, limit=1))

    def test_path_browsing_outside_discovery(self):
        repo = self.mkdir("home/Projects/team/waypoint-browser")
        self.mkdir(repo / ".git")
        (repo.parent / "waypoint-file").touch()
        self.mkdir(repo.parent / "unrelated")
        for query in ("~/Projects/team/waypt", "Projects/team/waypt", str(repo.parent / "waypt")):
            with self.subTest(query=query):
                results = search_projects(query, [], self.current)
                self.assertEqual([str(repo)], [p["path"] for p in results])
                self.assertTrue(results[0]["git"])
        self.assertEqual(str(repo.parent), search_projects("~/Projects/team/", [])[0]["path"])
        self.assertEqual(str(repo), search_projects("~/Projects/team/", [])[1]["path"])
        sibling = self.mkdir("work/waypoint-browser")
        self.assertEqual(str(sibling), search_projects("./waypt", [], self.current)[0]["path"])
        self.assertEqual(str(repo), search_projects("../home/Projects/team/waypt", [], self.current)[0]["path"])

    def test_exact_path_precedes_git_and_preserves_open_entry(self):
        exact = self.mkdir("work/app")
        self.mkdir("work/app-repo/.git")
        candidates = discover_projects(self.current, [exact])
        results = search_projects("./app", candidates, self.current)
        self.assertEqual(["app", "app-repo"], [p["name"] for p in results])
        self.assertTrue(results[0]["open"])
        self.assertEqual([results[0]], search_projects(str(exact), candidates, limit=1))

    def test_browsing_symlinks_and_hidden_directories(self):
        project = self.mkdir("work/project")
        for alias in ("shortcut", "shortcut-two"):
            (self.home / alias).symlink_to(project, target_is_directory=True)
        hidden = self.mkdir("home/.private")
        candidates = discover_projects(self.current, [project])
        matches = search_projects("~/shcut", candidates)
        self.assertEqual([str(project)], [p["path"] for p in matches])
        self.assertTrue(matches[0]["open"])
        self.assertEqual(str(hidden), search_projects("~/.pri", [])[0]["path"])
        self.assertNotIn(str(hidden), [p["path"] for p in search_projects("~/", [])])

    def test_resolve_new_project_path_and_default_root(self):
        self.assertEqual(self.current.parent, default_project_root(self.current))
        projects_dir = self.mkdir("home/Projects")
        self.assertEqual(projects_dir, default_project_root(None))

        # Bare name uses current.parent; explicit paths resolve directly.
        self.assertEqual(self.current.parent / "fresh-app",
                         resolve_new_project_path("fresh-app", self.current))
        self.assertEqual(projects_dir / "new-tool",
                         resolve_new_project_path("~/Projects/new-tool/", self.current))
        self.assertEqual(self.root / "abs-proj",
                         resolve_new_project_path(str(self.root / "abs-proj"), self.current))

        # Existing dirs, files, children of files, and invalid names are rejected.
        blocker = self.home / "blocker"
        blocker.write_text("file")
        for query in ("", "  ", ".", "..", "~", "/", "current", "~/blocker", "~/blocker/sub", "bad\x00name"):
            with self.subTest(query=query):
                self.assertIsNone(resolve_new_project_path(query, self.current))

    def test_search_projects_include_create_option(self):
        repo = self.mkdir("work/app-existing")
        (self.home / "afile").write_text("x")
        candidates = discover_projects(self.current)

        # Non-existent query appends create candidate after existing fuzzy matches.
        results = search_projects("app", candidates, self.current, include_create=True)
        self.assertEqual(str(repo), results[0]["path"])
        self.assertTrue(results[-1].get("create"))
        self.assertEqual(str(self.current.parent / "app"), results[-1]["path"])

        # Exact existing path or file path does not offer create.
        exact_results = search_projects("./app-existing", candidates, self.current, include_create=True)
        self.assertFalse(any(item.get("create") for item in exact_results))
        file_results = search_projects("~/afile", candidates, self.current, include_create=True)
        self.assertEqual([], file_results)
        # Empty query does not offer create.
        self.assertFalse(any(item.get("create") for item in search_projects("", candidates, self.current, include_create=True)))

    def test_create_project_directory_with_and_without_git(self):
        with_git = self.home / "Projects" / "alpha-new"
        created, git_ok = create_project_directory(with_git, init_git=True)
        self.assertEqual(with_git.resolve(), created)
        self.assertTrue(created.is_dir())
        if git_ok:
            self.assertTrue((created / ".git").exists())

        # Re-running on an existing directory is idempotent and does not re-init.
        same, git_again = create_project_directory(with_git, init_git=True)
        self.assertEqual(created, same)
        self.assertFalse(git_again)

        # Folder-only skips git init.
        plain = self.home / "Projects" / "plain-new"
        created_plain, plain_git = create_project_directory(plain, init_git=False)
        self.assertEqual(plain.resolve(), created_plain)
        self.assertFalse(plain_git)
        self.assertFalse((created_plain / ".git").exists())

        # Rejects existing file and child of file.
        blocker = self.home / "file.txt"
        blocker.write_text("hi")
        with self.assertRaises(ValueError):
            create_project_directory(blocker)
        with self.assertRaises(ValueError):
            create_project_directory(blocker / "nested")


class RemoveProjectTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.addCleanup(self.store.close)
        self.project = Project(Path("/work/one"), "codex", roster={"codex": 1},
                               handoff="auto", isolate=True, todos=[Todo("keep")])
        self.store.visit(self.project)
        for request in ("first", "second"):
            self.store.save(self.project, Turn(request, "codex", ended=1))

    def test_removal_is_scoped_and_repeatable(self):
        other = Project(self.project.path / "child", "codex", todos=[Todo("other")])
        self.store.visit(other)
        self.store.save(other, Turn("other", "codex", ended=1))
        self.store.configure("global", "keep")
        self.assertTrue(self.store.remove_project(self.project.path))
        self.assertFalse(self.store.remove_project(self.project.path))
        restored, = self.store.projects()
        self.assertEqual(other.path, restored.path)
        self.assertEqual(["other"], [t.request for t in restored.turns])
        self.assertEqual(other.todos, restored.todos)
        self.assertEqual([(str(other.path),)], self.store.db.execute("SELECT project FROM turns").fetchall())
        self.assertEqual("keep", self.store.setting("global"))
        for key in ("handoff", "roster", "isolate", "todos"):
            self.assertIsNone(self.store.setting(f"{key}:{self.project.path}"))

    def test_failed_delete_rolls_back_everything(self):
        self.store.db.execute("""
            CREATE TRIGGER fail_delete BEFORE DELETE ON settings
            WHEN OLD.key LIKE 'todos:%'
            BEGIN SELECT RAISE(ABORT, 'delete failed'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.remove_project(self.project.path)
        restored, = self.store.projects()
        self.assertEqual(self.project.path, restored.path)
        self.assertEqual(2, len(restored.turns))
        self.assertEqual(self.project.roster, restored.roster)
        self.assertEqual(self.project.handoff, restored.handoff)
        self.assertEqual(self.project.isolate, restored.isolate)
        self.assertEqual(self.project.todos, restored.todos)
