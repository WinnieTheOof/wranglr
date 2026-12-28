import argparse
import json
import os
import sys
from pathlib import Path

from .providers import discover
from .state import Store
from .usage import save_claude_status


def data_dir(root: Path, filename: str) -> Path:
    """Keep existing checkouts on their original state until explicitly migrated."""
    old, new = root / "rookery", root / "wranglr"
    return old if (old / filename).exists() and not (new / filename).exists() else new


def main(native=None):
    parser = argparse.ArgumentParser(prog="wranglr", description="Wranglr · One orchestrator chat per project.")
    parser.add_argument("project", nargs="?", type=Path, help="directory to open")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="open a simulated offline workspace")
    mode.add_argument("--doctor", action="store_true", help="show detected provider executables")
    mode.add_argument("--claude-status", action="store_true", help="read Claude status-line quota JSON from stdin")
    args = parser.parse_args()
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
