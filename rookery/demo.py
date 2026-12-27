"""A scripted, offline workspace. Never invokes a CLI or opens a state file."""

import asyncio
import json
import re
import time
from pathlib import Path

from .app import Rookery
from .providers import BUILTINS, Provider
from .state import Job, Project, Store, Turn


async def simulate(provider: Provider, prompt: str, cwd: Path) -> str:
    if prompt.startswith("You are a worker"):
        await asyncio.sleep({"Codex": 1.8, "Claude": 3.2, "Agy": 4.5}[provider.label])
        return f"{provider.label} finished the simulated assignment. No files were accessed."
    await asyncio.sleep(0.9)
    data = json.loads(prompt.splitlines()[-1])
    if data["workers"]:
        return "Demo complete. The workers reported back. No providers ran and no files changed."
    keys = re.findall(r"@(codex|claude|agy)\b", data["request"].lower())
    titles = ["Review changes", "Check tests", "Inspect docs", "Verify build"]
    return json.dumps({"tasks": [
        {"provider": key, "title": title, "task": f"{title} for this simulated request."}
        for key, title in zip(keys or [provider.label.lower()] * 2, titles)
    ]})


def demo_app() -> Rookery:
    providers = {k: Provider(v[0], ("demo",)) for k, v in BUILTINS.items()}
    store = Store()
    root = Path.home() / "Projects"
    for name, lead in [("field-notes", "agy"), ("beacon", "claude"), ("atlas", "codex")]:
        store.visit(Project(root / name, lead))
    app = Rookery(store, providers, runner=simulate, demo=True)
    start = time.time() - 150
    project = app.current
    project.turns = [
        Turn("Where does Atlas build its search index?", "codex", start - 60, start - 56,
             "done", "In src/search/index.ts. The rebuild runs after each import."),
        Turn("Have @claude review indexing, @agy check the tests, and @codex look for slow queries.",
             "codex", start, start + 38, "done",
             "Imports rebuild the entire index. Updating only changed rows should fix the slowdown. "
             "The tests cover inserts but miss deletions.", [
                 Job("claude", "Review indexing", "Inspect the index rebuild path.", "done",
                     "Each import rebuilds every row in src/search/index.ts.", start + 3, start + 29),
                 Job("agy", "Check test coverage", "Check the import tests.", "done",
                     "Insert coverage exists. Add a deletion case.", start + 3, start + 17),
                 Job("codex", "Find slow queries", "Inspect the query plan.", "done",
                     "The index rebuild reads all rows, even after small imports.", start + 3, start + 35),
             ]),
    ]
    for turn in project.turns:
        store.save(project, turn)
    return app
