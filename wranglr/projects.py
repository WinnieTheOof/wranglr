"""Discover project directories and rank them for the project picker."""

import os
from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from itertools import chain
from pathlib import Path

DEV_FOLDERS = ("Projects", "projects", "src", "code", "dev", "work", "repos",
               "workspace", "git", "github")
SKIP = {"node_modules", "target", "build", "dist", "__pycache__", "venv", "vendor",
        "pkg", "Downloads", "Pictures", "Videos", "Music", "Desktop"}


def shorten_path(path: Path) -> str:
    home = Path.home()
    if path == home:
        return "~"
    if path.is_relative_to(home):
        return f"~/{path.relative_to(home)}"
    return str(path)


def fuzzy_score(query: str, text: str) -> int | None:
    """Score each word's best subsequence independently, allowing any word order."""
    words = query.split()
    if not words:
        return 0
    # Fold characters individually to keep positions aligned even for "İ".
    folded = [char.lower() for char in text]
    start = text.rfind("/") + 1
    full = text.lower()
    basename = text[start:].lower()
    boundaries = []
    for i, char in enumerate(text):
        if i == 0 or text[i - 1] == "/":
            boundaries.append(14)
        elif not text[i - 1].isalnum() or (char.isupper() and text[i - 1].islower()):
            boundaries.append(8)
        else:
            boundaries.append(0)

    total = -len(text)
    for word in words:
        token = word.lower()
        smart_case = word != token
        scores = {}
        for offset, original in enumerate(word):
            letter = original.lower()
            # Keep the best earlier match adjusted for the cost of skipped characters.
            best = None
            matches = {}
            for i, char in enumerate(folded):
                previous = scores.get(i - 1)
                if previous is not None:
                    best = max(best, previous + i) if best is not None else previous + i
                if char != letter or (offset and best is None):
                    continue
                score = best - i if offset else -i
                if previous is not None:
                    score = max(score, previous + 10)
                score += 12 + boundaries[i]
                if i >= start:
                    score += 4
                if smart_case and text[i] == original:
                    score += 3
                matches[i] = score
            if not matches:
                return None
            scores = matches
        total += max(scores.values())
        if token in (full, basename):
            total += 40
        elif full.startswith(token) or basename.startswith(token):
            total += 20
    return total


def _directory(path: Path) -> Path | None:
    try:
        resolved = path.expanduser().resolve(strict=True)
        return resolved if resolved.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _locations(query: str, current: Path | None) -> Iterator[Path]:
    path = Path(query)
    if query == "~" or query.startswith("~/"):
        yield Path.home() / path.relative_to("~")
    elif path.is_absolute() or query.startswith("~"):
        yield path
    else:
        if current is not None:
            yield current.parent / path
        yield Path.home() / path


def resolve_directory(query: str, current: Path | None = None) -> Path | None:
    query = query.strip()
    if not query:
        return None
    for path in _locations(query, current):
        if directory := _directory(path):
            return directory
    if not query.startswith("~") and not Path(query).is_absolute():
        return _directory(Path.cwd() / query)
    return None


def _entry(path: Path, opened: bool = False) -> dict:
    git = path / ".git"
    try:
        is_git = git.is_dir() or git.is_file()
    except OSError:
        is_git = False
    return {"path": str(path), "name": path.name or str(path), "display": shorten_path(path),
            "git": is_git, "open": opened}


def _children(parent: Path, *, discover: bool = False) -> Iterator[Path]:
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if discover and (entry.name.startswith(".") or entry.name in SKIP):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=not discover):
                        yield parent / entry.name
                except OSError:
                    continue
    except OSError:
        return


def discover_projects(current: Path | None = None, known: Iterable[Path] = (),
                      max_depth: int = 3, limit: int = 400) -> list[dict]:
    if limit <= 0:
        return []
    projects = {}
    roots = []
    for path in chain((current,), known):
        if path is not None and (directory := _directory(path)) and directory not in projects:
            projects[directory] = _entry(directory, opened=True)
            roots.append(directory.parent)
            if len(projects) == limit:
                return list(projects.values())

    home = Path.home()
    for name in (*DEV_FOLDERS, "."):
        if directory := _directory(home / name):
            roots.append(directory)
    # Breadth first so a deep tree can't crowd out nearby projects.
    queue = deque((root, 0) for root in roots)
    scanned = set()
    while queue:
        parent, depth = queue.popleft()
        if depth >= max_depth or parent in scanned:
            continue
        scanned.add(parent)
        for path in _children(parent, discover=True):
            if path not in projects:
                projects[path] = _entry(path)
                if len(projects) == limit:
                    return list(projects.values())
            queue.append((path, depth + 1))
    return list(projects.values())


def _browse(query: str, current: Path | None) -> dict[Path, int]:
    parent, slash, fragment = query.rpartition("/")
    if query in ("~", ".", ".."):
        parent, fragment = query, ""
    elif not parent:
        parent = "/" if slash else "."

    matches = {}
    scanned = set()
    for location in _locations(parent, current):
        directory = _directory(location)
        if directory is None or directory in scanned:
            continue
        scanned.add(directory)
        for child in _children(directory):
            if child.name.startswith(".") and not fragment.startswith("."):
                continue
            score = fuzzy_score(fragment, child.name)
            if score is not None and (path := _directory(child)):
                matches[path] = max(score, matches.get(path, score))
    return matches


def search_projects(query: str, candidates: Sequence[dict], current: Path | None = None,
                    limit: int = 30) -> list[dict]:
    if limit <= 0:
        return []
    query = query.strip()
    projects = {}
    for candidate in candidates:
        path = Path(candidate["path"])
        if path not in projects or candidate["open"]:
            projects[path] = candidate

    if not query:
        def priority(path: Path):
            item = projects[path]
            return item["open"], item["git"], current is not None and path.parent == current.parent

        paths = sorted(projects, key=priority, reverse=True)
        return [projects[path] for path in paths[:limit]]

    exact = None
    matches = {}
    if "/" in query or query.startswith(("~", ".")):
        exact = resolve_directory(query, current)
        if exact is not None and exact not in projects:
            projects[exact] = _entry(exact)
        matches = _browse(query, current)
        for path in matches:
            if path not in projects:
                projects[path] = _entry(path)

    ranked = []
    for path, item in projects.items():
        if path == exact:
            ranked.append((2, 0, item))
            continue
        if path in matches:
            ranked.append((1, matches[path] + 8 * item["git"], item))
            continue
        score = fuzzy_score(query, item["name"])
        if score is None:
            score = fuzzy_score(query, item["path"] if query.startswith("/") else item["display"])
        else:
            score += 20
        if score is not None:
            ranked.append((0, score + 8 * item["git"], item))
    ranked.sort(key=lambda result: result[:2], reverse=True)
    return [item for _, _, item in ranked[:limit]]
