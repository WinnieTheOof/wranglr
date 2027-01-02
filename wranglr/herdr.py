"""Optional persistent terminal and status reporting through Herdr Core."""

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path


class Status:
    """Summarize concurrent project turns without transmitting project data."""

    def __init__(self):
        # Linux uses stdout for the private bridge. Both interfaces inherit the
        # terminal on stderr. Only send OSC records inside a Herdr terminal.
        self.enabled = bool(os.environ.get("HC_TERMINAL_ID")) and os.isatty(2)
        self.running = self.waiting = 0
        self.failed = False
        self.last = None
        self.report("idle")

    def report(self, state):
        if self.enabled and state != self.last:
            try:
                os.write(2, f"\033]7501;state={state}:app=wranglr\033\\".encode("ascii"))
            except OSError:
                self.enabled = False
            self.last = state

    def update(self):
        if self.waiting:
            self.report("blocked")
        elif self.running:
            self.report("working")
        else:
            self.report("error" if self.failed else "done")

    def start(self):
        if not self.running:
            self.failed = False
        self.running += 1
        self.update()

    def finish(self, failed):
        self.running -= 1
        self.failed |= failed
        self.update()

    @contextmanager
    def approval(self):
        self.waiting += 1
        self.update()
        try:
            yield
        finally:
            self.waiting -= 1
            self.update()


def _launcher(native):
    if native:
        archive = getattr(globals().get("__loader__"), "archive", None)
        if archive:
            return [str(Path(archive).resolve())]
        root = Path(__file__).resolve().parents[1]
        return [str(root / "build/wranglr")]
    root = Path(__file__).resolve().parents[1]
    if (root / "bin/wranglr").is_file() and (root / "pyproject.toml").is_file():
        return [str(root / "bin/wranglr")]
    return [sys.executable, "-P", "-m", "wranglr"]


def attach(project: Path | None, native: bool):
    """Reuse a named live terminal. Never attach to unrelated sessions."""
    hc = shutil.which("herdr-core") or shutil.which("hc")
    if not hc:
        raise ValueError("Install Herdr Core for --herdr, or run wranglr directly.")
    name = "wranglr"

    def run(*args):
        try:
            result = subprocess.run([hc, *args], capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Herdr Core did not respond within 15 seconds.") from exc
        if result.returncode:
            raise ValueError((result.stderr or result.stdout).strip()[-500:] or "Herdr Core failed.")
        return result.stdout

    if not run("--version").startswith("hc "):
        raise ValueError("The hc command on your PATH is not Herdr Core.")
    sessions = json.loads(run("ls", "--json", "--label", "app=wranglr"))["terminals"]
    address = next((t["address"] for t in sessions if t.get("name") == name and t["state"] == "live"), None)
    if not address:
        cmd = _launcher(native)
        if project:
            directory = project.expanduser().resolve()
            if not directory.is_dir():
                raise ValueError(f"Not a directory: {directory}")
            cmd.append(str(directory))
        address = json.loads(run("run", "--json", "--bg", "--name", name, "--label", "app=wranglr",
                                 "--no-parent", "--", *cmd))["address"]
    os.execl(hc, hc, "attach", address)
