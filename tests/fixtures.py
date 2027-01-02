"""Test-only fixtures and helpers for seeded workspaces and apps."""

import time
from pathlib import Path
from unittest.mock import AsyncMock

from wranglr.providers import BUILTINS, Provider
from wranglr.state import Job, Project, Store, Todo, Turn
from wranglr.usage import Usage, Window

SAMPLE_MODELS = {
    "codex": "gpt-5.3-codex",
    "claude": "claude-sonnet-4",
    "agy": "gemini-2.5-pro",
}


def sample_data(root: Path | None = None):
    providers = {k: Provider(v.label, ("fake",), model=SAMPLE_MODELS[k]) for k, v in BUILTINS.items()}
    store = Store()
    store.save_global_todos([
        Todo("Review pull requests"),
        Todo("Prepare release notes"),
    ])
    base = root if root is not None else Path.home() / "Projects"
    for name, lead in [("field-notes", "agy"), ("beacon", "claude"), ("atlas", "codex")]:
        project_dir = base / name
        if root is not None:
            project_dir.mkdir(parents=True, exist_ok=True)
        store.visit(Project(project_dir, lead))
    usage = {
        "codex": Usage(Window(18), Window(62), "Codex"),
        "claude": Usage(Window(76), Window(48), "Claude"),
        "agy": Usage(Window(93), Window(85), "Agy"),
    }
    start = time.time() - 150
    project = store.projects()[0]
    project.todos = [Todo("Test row deletion"), Todo("Index edited rows"), Todo("Trace imports", True)]
    project.turns = [
        Turn("Where does Atlas build its search index?", "codex", start - 60, start - 56,
             "done", "In src/search/index.ts. The rebuild runs after each import.",
             model=SAMPLE_MODELS["codex"]),
        Turn("Have @claude lead the indexing review. Use @agy for coverage and @codex for queries.",
             "codex", start, start + 38, "done",
             "Imports rebuild the entire index. Updating only changed rows should fix the slowdown. "
             "The tests cover inserts but miss deletions.", [
                 Job("claude", "Indexing", "Coordinate a read-only review of the index rebuild.",
                     "done", "Each import rebuilds every row. Add deletion coverage before optimizing.",
                     start + 1, start + 36, role="lead", model=SAMPLE_MODELS["claude"], children=[
                         Job("agy", "Test coverage", "Check the import tests.", "done",
                             "Insert coverage exists. Add a deletion case.", start + 3, start + 17,
                             activity=[time.strftime("%H:%M:%S", time.localtime(start + 4)) + "  › Read · import.test.ts"],
                             model=SAMPLE_MODELS["agy"]),
                         Job("codex", "Slow queries", "Inspect the query plan.", "done",
                             "The rebuild reads all rows, even after small imports.", start + 3,
                             start + 35, activity=[time.strftime("%H:%M:%S", time.localtime(start + 5)) + "  › Read · index.ts"],
                             model=SAMPLE_MODELS["codex"]),
                     ]),
             ], model=SAMPLE_MODELS["codex"]),
    ]
    project.roster = {"codex": 1, "claude": 1, "agy": 1}
    store.visit(project)
    for turn in project.turns:
        store.save(project, turn)
    return store, providers, usage


def sample_app(*, runner=None, root: Path | None = None):
    from wranglr.app import Wranglr

    store, providers, usage = sample_data(root=root)
    app = Wranglr(store, providers, runner=runner or AsyncMock(return_value="Done."))
    app.engine.usage.update(usage)
    return app
