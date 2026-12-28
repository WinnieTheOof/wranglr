"""A scripted, offline workspace. Never invokes a CLI or opens a state file."""

import asyncio
import json
import re
import time
from pathlib import Path

from .providers import BUILTINS, Provider
from .state import Job, Project, Store, Todo, Turn
from .usage import Usage, Window


async def simulate(provider: Provider, prompt: str, cwd: Path) -> str:
    if prompt.startswith("Handoff from @"):
        prompt = prompt.split("\n", 1)[1]
    if prompt.startswith("You are a worker"):
        await asyncio.sleep({"Codex": 1.8, "Claude": 3.2, "Agy": 4.5}[provider.label])
        return f"{provider.label} finished the simulated assignment. No files were accessed."
    await asyncio.sleep(0.9)
    data = json.loads(prompt.splitlines()[-1])
    if "question" in data:
        return ("The demo index rebuild touches every row. The next check is a deletion test."
                if "index" in data["scope"].lower() else
                "I coordinated the checks in this simulated branch. No files were accessed.")
    if "scope" in data:
        if "workers" in data:
            return "The simulated worker checks finished. No files were accessed."
        return json.dumps({"tasks": [[provider.label.lower(), "Check coverage", "Review coverage."]]})
    if data["workers"]:
        return "Demo complete. The workers reported back. No providers ran and no files changed."
    keys = re.findall(r"@(codex|claude|agy)\b", data["request"].lower())
    slots = re.search(r"Available worker IDs and concurrency: (\{.*?\})", prompt)
    if not slots:
        return "Demo complete. The orchestrator worked alone."
    if re.search(r"\b(lead|coordinate|backend|frontend|team)\b", data["request"], re.I):
        key = (keys or list(json.loads(slots[1])))[0]
        return json.dumps({"tasks": [[key, "Review lead", "Coordinate the simulated review.", "lead"]]})
    titles = ["Review changes", "Check tests", "Inspect docs", "Verify build"]
    return json.dumps({"tasks": [
        {"provider": key, "title": title, "task": f"{title} for this simulated request."}
        for key, title in zip(keys or list(json.loads(slots[1])), titles)
    ]})


DEMO_MODELS = {
    "codex": "gpt-5.3-codex",
    "claude": "claude-sonnet-4",
    "agy": "gemini-2.5-pro",
}


def demo_data():
    providers = {k: Provider(v.label, ("demo",), model=DEMO_MODELS[k]) for k, v in BUILTINS.items()}
    store = Store()
    store.save_global_todos([
        Todo("Review pull requests"),
        Todo("Prepare release notes"),
    ])
    root = Path.home() / "Projects"
    for name, lead in [("field-notes", "agy"), ("beacon", "claude"), ("atlas", "codex")]:
        store.visit(Project(root / name, lead))
    usage = {
        "codex": Usage(Window(18), Window(62), "Simulated Codex"),
        "claude": Usage(Window(76), Window(48), "Simulated Claude"),
        "agy": Usage(Window(93), Window(85), "Simulated Agy"),
    }
    start = time.time() - 150
    project = store.projects()[0]
    project.todos = [Todo("Test row deletion"), Todo("Index edited rows"), Todo("Trace imports", True)]
    project.turns = [
        Turn("Where does Atlas build its search index?", "codex", start - 60, start - 56,
             "done", "In src/search/index.ts. The rebuild runs after each import.",
             model=DEMO_MODELS["codex"]),
        Turn("Have @claude lead the indexing review. Use @agy for coverage and @codex for queries.",
             "codex", start, start + 38, "done",
             "Imports rebuild the entire index. Updating only changed rows should fix the slowdown. "
             "The tests cover inserts but miss deletions.", [
                 Job("claude", "Indexing", "Coordinate a read-only review of the index rebuild.",
                     "done", "Each import rebuilds every row. Add deletion coverage before optimizing.",
                     start + 1, start + 36, role="lead", model=DEMO_MODELS["claude"], children=[
                         Job("agy", "Test coverage", "Check the import tests.", "done",
                             "Insert coverage exists. Add a deletion case.", start + 3, start + 17,
                             activity=[time.strftime("%H:%M:%S", time.localtime(start+4)) + "  › Read · import.test.ts"],
                             model=DEMO_MODELS["agy"]),
                         Job("codex", "Slow queries", "Inspect the query plan.", "done",
                             "The rebuild reads all rows, even after small imports.", start + 3,
                             start + 35, activity=[time.strftime("%H:%M:%S", time.localtime(start+5)) + "  › Read · index.ts"],
                             model=DEMO_MODELS["codex"]),
                     ]),
             ], model=DEMO_MODELS["codex"]),
    ]
    project.roster = {"codex": 1, "claude": 1, "agy": 1}
    store.visit(project)
    for turn in project.turns:
        store.save(project, turn)
    return store, providers, usage


def demo_app():
    from .app import Wranglr

    store, providers, usage = demo_data()
    app = Wranglr(store, providers, runner=simulate, demo=True)
    app.engine.usage.update(usage)
    return app
