import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from .providers import ProviderError, discover, run_cli
from .state import Store
from .usage import save_claude_status


def data_dir(root: Path, filename: str) -> Path:
    """Keep existing checkouts on their original state until explicitly migrated."""
    old, new = root / "rookery", root / "wranglr"
    return old if (old / filename).exists() and not (new / filename).exists() else new


async def check_agy(provider):
    if not provider.command:
        raise ProviderError("Agy unavailable. Check that agy --help works on your PATH.")
    if not provider.streaming:
        raise ProviderError("A custom [providers.agy] command overrides the built-in adapter.")
    with tempfile.TemporaryDirectory() as workdir:
        try:
            async with asyncio.timeout(60):
                reply = await run_cli(provider, "Reply with exactly wranglr-ok. Use no tools, files or external actions.",
                                      Path(workdir))
                if "wranglr-ok" not in reply.lower():
                    raise ProviderError("Agy responded without the expected diagnostic text. Check agy in a terminal.")
        except TimeoutError as exc:
            raise ProviderError("Agy timed out after 60 seconds. Check your connection and agy login.") from exc


def main(native=None):
    parser = argparse.ArgumentParser(prog="wranglr", description="Wranglr · One orchestrator chat per project.")
    parser.add_argument("project", nargs="?", type=Path, help="directory to open")
    parser.add_argument("--herdr", action="store_true", help="start or reattach to a persistent Herdr Core terminal")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="open a simulated offline workspace")
    mode.add_argument("--doctor", nargs="?", const="all", choices=("all", "agy"),
                      help="list provider executables, or add agy to send one small diagnostic prompt")
    mode.add_argument("--claude-status", action="store_true", help="read Claude status-line quota JSON from stdin")
    args = parser.parse_args()
    if args.herdr:
        from .herdr import attach
        if args.doctor or args.claude_status or (args.project and args.demo):
            parser.error("--herdr takes a project directory or --demo")
        try:
            return attach(args.project, args.demo, native is not None)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            parser.exit(1, f"Could not open Herdr session: {exc}\n")
    state = data_dir(Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")), "chat.sqlite3")
    if args.claude_status:
        save_claude_status(state, json.load(sys.stdin))
        return
    if args.demo:
        if args.project:
            parser.error("--demo uses simulated projects")
        if native:
            from .demo import demo_data
            store, providers, usage = demo_data()
            return native(store, providers, None, usage)
        from .demo import demo_app
        app = demo_app()
    else:
        config = data_dir(Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")), "providers.toml")
        try:
            providers = discover(config / "providers.toml")
        except (ValueError, OSError) as exc:
            parser.error(f"Cannot load providers.toml: {exc}")
        if args.doctor == "agy":
            try:
                asyncio.run(check_agy(providers["agy"]))
            except ProviderError as exc:
                parser.exit(1, f"{exc}\n")
            print("Agy returned a response through Wranglr.")
            return
        if args.doctor:
            for name, provider in providers.items():
                print(f"{name:15} {provider.command[0] if provider.command else 'unavailable'}")
            return
        path = args.project.expanduser().resolve() if args.project else None
        if path and not path.is_dir():
            parser.error(f"Not a directory: {path}")
        if native:
            return native(Store(state), providers, path, None)
        from .app import Wranglr
        app = Wranglr(Store(state), providers, path)

    try:
        app.run()
    finally:
        app.store.close()


if __name__ == "__main__":
    main()
