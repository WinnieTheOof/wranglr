import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from . import tailnet
from .projects import create_project_directory
from .providers import ProviderError, discover, run_cli
from .state import Store
from .usage import save_claude_status


def data_dir(root: Path, filename: str) -> Path:
    """Keep existing checkouts on their original state until explicitly migrated."""
    old, new = root / "rookery", root / "wranglr"
    return old if (old / filename).exists() and not (new / filename).exists() else new


async def check_provider(provider):
    if not provider.installed:
        raise ProviderError(f"{provider.label} unavailable. Check your PATH or providers.toml.")
    with tempfile.TemporaryDirectory() as workdir:
        try:
            async with asyncio.timeout(60):
                reply = await run_cli(provider, "Reply with exactly wranglr-ok. Use no tools, files or external actions.",
                                      Path(workdir))
                if "wranglr-ok" not in reply.lower():
                    raise ProviderError(f"{provider.label} responded without the expected diagnostic text.")
        except TimeoutError as exc:
            raise ProviderError(f"{provider.label} timed out after 60 seconds.") from exc


COMMON_PROJECT_DIRS = ("Projects", "projects", "src", "code", "dev", "work", "repos", "workspace")
MAX_AMBIGUOUS_CANDIDATES = 5


class ProjectLookupError(ValueError):
    """Raised when a CLI project argument cannot be resolved to one directory."""


def shorten_path(path: Path) -> str:
    for home in (Path.home(), Path.home().resolve()):
        if path == home:
            return "~"
        if path.is_relative_to(home):
            return "~/" + str(path.relative_to(home))
    return str(path)


def _is_subsequence(needle: str, haystack: str) -> bool:
    it = iter(haystack)
    return all(ch in it for ch in needle)


def _format_ambiguous(query: str, paths: list[Path]) -> str:
    shown = paths[:MAX_AMBIGUOUS_CANDIDATES]
    names = [p.name or str(p) for p in shown]
    width = max(len(name) for name in names)
    header = f"Multiple projects match '{query}'"
    if len(paths) > MAX_AMBIGUOUS_CANDIDATES:
        header += f" ({len(paths)} matches, showing first {MAX_AMBIGUOUS_CANDIDATES})"
    lines = [f"{header}:"]
    for name, path in zip(names, shown):
        lines.append(f"  {name:<{width}}  {shorten_path(path)}")
    return "\n".join(lines)


def format_projects(projects) -> str:
    if not projects:
        return "No saved projects yet."
    names = [p.name for p in projects]
    leads = [p.lead or "-" for p in projects]
    name_w = max(len(name) for name in names)
    lead_w = max(len(lead) for lead in leads)
    return "\n".join(
        f"{name:<{name_w}}  {lead:<{lead_w}}  {shorten_path(project.path)}"
        for project, name, lead in zip(projects, names, leads)
    )


def resolve_project(project: Path, store: Store) -> Path:
    expanded = project.expanduser()
    if expanded.is_dir():
        return expanded.resolve()

    raw = str(project)
    needle = raw.strip().lower()
    if needle:
        saved: list[tuple[str, Path]] = []
        seen: set[Path] = set()
        for item in store.projects():
            if not item.path.is_dir():
                continue
            resolved = item.path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            saved.append((item.name or str(resolved), resolved))

        if saved:
            matchers = [
                lambda: [p for name, p in saved if name.lower() == needle],
                lambda: [p for name, p in saved if needle in name.lower()],
                lambda: [p for _, p in saved if needle in shorten_path(p).lower() or needle in str(p).lower()],
                lambda: [p for name, p in saved if _is_subsequence(needle, name.lower())],
            ]
            if "/" in needle or os.sep in needle:
                matchers.append(lambda: [
                    p for _, p in saved
                    if _is_subsequence(needle, shorten_path(p).lower()) or _is_subsequence(needle, str(p).lower())
                ])
            for matcher in matchers:
                matches = matcher()
                if len(matches) == 1:
                    return matches[0]
                if len(matches) > 1:
                    raise ProjectLookupError(_format_ambiguous(raw, matches))

        if not project.is_absolute() and not raw.startswith("~") and ".." not in project.parts:
            home = Path.home()
            candidates: list[Path] = []
            for candidate in (home / project, *(home / folder / project for folder in COMMON_PROJECT_DIRS)):
                if candidate.is_dir() and not any(candidate.samefile(p) for p in candidates):
                    candidates.append(candidate.resolve())
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1:
                raise ProjectLookupError(_format_ambiguous(raw, candidates))

    raise ProjectLookupError(f"Not a directory: {expanded.resolve()}")


def main(native=None, argv=None):
    parser = argparse.ArgumentParser(prog="wranglr", description="Wranglr · One orchestrator chat per project.")
    parser.add_argument("project", nargs="?", type=Path, help="directory or saved project name to open")
    parser.add_argument("-n", "--new", action="store_true",
                        help="create the project directory (with git init) if it does not exist")
    parser.add_argument("--no-git", action="store_true",
                        help="skip git init when creating a project with --new")
    parser.add_argument("--herdr", action="store_true", help="start or reattach to a persistent Herdr Core terminal")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="open a simulated offline workspace")
    mode.add_argument("--doctor", nargs="?", const="all", metavar="PROVIDER",
                      help="list provider executables/endpoints, or specify an ID to send one small diagnostic prompt")
    mode.add_argument("--tailnet", action="store_true",
                      help="scan online Tailscale peers for local OpenAI/Ollama inference servers")
    mode.add_argument("--claude-status", action="store_true", help="read Claude status-line quota JSON from stdin")
    mode.add_argument("-l", "--list", action="store_true", help="list saved projects")
    args = parser.parse_args(argv)
    if args.no_git and not args.new:
        parser.error("--no-git requires --new")
    if args.new:
        if not args.project:
            parser.error("--new requires a project path or name")
        if args.demo or args.doctor or args.tailnet or args.claude_status or args.list:
            parser.error("--new takes a project directory")
    if args.herdr:
        from .herdr import attach
        if args.doctor or args.tailnet or args.claude_status or args.list or (args.project and args.demo):
            parser.error("--herdr takes a project directory or --demo")
        target = args.project
        if args.new:
            try:
                target, _ = create_project_directory(args.project, init_git=not args.no_git, base=Path.cwd())
            except ValueError as exc:
                parser.error(str(exc))
        try:
            return attach(target, args.demo, native is not None)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            parser.exit(1, f"Could not open Herdr session: {exc}\n")
    if args.tailnet:
        if args.project:
            parser.error("--tailnet does not take a project argument")
        try:
            peers, endpoints = tailnet.scan()
        except ValueError as exc:
            parser.exit(1, f"{exc}\n")
        print(tailnet.describe_scan(peers, endpoints))
        return
    state = data_dir(Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"), "chat.sqlite3")
    if args.claude_status:
        save_claude_status(state, json.load(sys.stdin))
        return
    if args.list:
        if args.project:
            parser.error("--list does not take a project argument")
        store = Store(state)
        try:
            print(format_projects(store.projects()))
        finally:
            store.close()
        return
    if args.demo:
        if args.project:
            parser.error("--demo uses simulated projects")
        if native:
            from .demo import demo_data
            store, providers, usage = demo_data()
            try:
                return native(store, providers, None, usage)
            finally:
                store.close()
        from .demo import demo_app
        app = demo_app()
    else:
        config = data_dir(Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"), "providers.toml")
        try:
            providers = discover(config / "providers.toml")
        except (ValueError, OSError) as exc:
            parser.error(f"Cannot load providers.toml: {exc}")
        if args.doctor and args.doctor != "all":
            if args.doctor not in providers:
                parser.error(f"Unknown provider {args.doctor!r}. Run wranglr --doctor to list providers.")
            provider = providers[args.doctor]
            try:
                asyncio.run(check_provider(provider))
            except ProviderError as exc:
                parser.exit(1, f"{exc}\n")
            print(f"{provider.label} returned a response through Wranglr.")
            return
        if args.doctor:
            for name, provider in providers.items():
                target = provider.endpoint or (provider.command[0] if provider.command else "unavailable")
                print(f"{name:15} {target}")
            return
        store = Store(state)
        try:
            if args.new:
                path, _ = create_project_directory(args.project, init_git=not args.no_git, base=Path.cwd())
            else:
                path = resolve_project(args.project, store) if args.project else None
        except (ProjectLookupError, ValueError) as exc:
            store.close()
            parser.error(str(exc))
        except BaseException:
            store.close()
            raise
        if native:
            try:
                return native(store, providers, path, None)
            finally:
                store.close()
        try:
            from .app import Wranglr
            app = Wranglr(store, providers, path)
        except BaseException:
            store.close()
            raise

    try:
        app.run()
    finally:
        app.store.close()


if __name__ == "__main__":
    main()
