"""Exercise the actual Linux UI on a pseudo-terminal, without provider accounts."""

import os
import pty
import re
import select
import signal
import sqlite3
import json
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path


class Terminal:
    def __init__(self, *args, root):
        self.fd, tty = pty.openpty()
        termios.tcsetwinsize(tty, (36, 128))
        env = dict(os.environ, TERM="xterm-256color", LC_ALL="C.UTF-8", HOME=str(root),
                   XDG_CONFIG_HOME=str(root), XDG_STATE_HOME=str(root))
        # Isolate discovery from any CLIs the person running the tests uses.
        tools = root / "tools"
        tools.mkdir(exist_ok=True)
        if not (tools / "python3").exists():
            (tools / "python3").symlink_to(sys.executable)
        env["PATH"] = str(tools)
        self.process = subprocess.Popen([sys.argv[1], *args], env=env, stdin=tty, stdout=tty, stderr=tty)
        os.close(tty)
        self.buffer = b""

    def send(self, data):
        os.write(self.fd, data.encode())

    def expect(self, token, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if token.encode() in self.buffer:
                self.buffer = self.buffer.split(token.encode(), 1)[1]
                return
            if select.select([self.fd], [], [], .1)[0]:
                try:
                    self.buffer += os.read(self.fd, 65536)
                except OSError:
                    break
        clean = re.sub(rb"\x1b\[[0-9;?]*[A-Za-z]", b"", self.buffer)
        raise AssertionError(f"Expected {token!r}, saw {clean[-1600:].decode(errors='replace')!r}")

    def resize(self, rows, columns):
        termios.tcsetwinsize(self.fd, (rows, columns))
        self.process.send_signal(signal.SIGWINCH)

    def quit(self):
        self.send("\x11")
        assert self.process.wait(timeout=10) == 0
        os.close(self.fd)


with tempfile.TemporaryDirectory() as home:
    root = Path(home)
    term = Terminal("--demo", root=root)
    term.expect("Wranglr")
    term.expect("Indexing")
    term.expect("18%")
    term.send("\tj\r")
    term.expect("Swarm activity")
    term.expect("Ask this lead")
    term.send("What next?\r")
    term.expect("touches every row")
    term.send("\x1b\x1b")
    term.expect("Tab Focus")
    term.send("\x1b[15~")  # F5
    term.expect("Refreshing usage")
    term.send("@codex: Check the index\r")
    term.expect("Permission required")
    term.expect("@agy")
    term.send("\x19")
    term.expect("Demo complete")
    term.resize(24, 80)
    term.expect("Message the orchestrator")
    term.send("\x12")
    term.expect("PROVIDERS")
    term.send("\x1b\x0f")
    term.expect("Switch project")
    term.send("j\r")
    term.expect("What should the team tackle?")
    term.send("\x1bOS")  # F4
    term.expect("Quota handoffs")
    term.send("\r")
    term.expect("Ask before switching")
    term.send("k\r")
    term.expect("Choose an enabled provider")
    term.quit()
    assert not (root / "wranglr/chat.sqlite3").exists()
    print("OK · demo, lead follow-up, quota handoff, resize and navigation")

    term = Terminal("--demo", root=root)
    term.expect("18%")
    term.send("\x1b[15~")
    term.expect("Refreshing usage")
    term.send("Test the reset flow\r")
    term.expect("Permission required")
    term.quit()
    print("OK · exit with a pending approval")

    config = root / "wranglr"
    config.mkdir(exist_ok=True)
    (config / "providers.toml").write_text(
        '[providers.local]\ncommand = ["/bin/sh", "-c", "read line; echo offline-report"]\n')
    term = Terminal(str(root), root=root)
    term.expect("Message the orchestrator")
    term.send("\x1b[200~check ünicode\nline two\x1b[201~")
    term.expect("line two")
    term.send("\r")
    term.expect("offline-report")
    term.quit()
    term = Terminal(str(root), root=root)
    term.expect("check ünicode")
    term.expect("line two")
    term.expect("offline-report")
    term.quit()
    print("OK · local provider, Unicode paste and restored chat")

    # Use the actual provider discovery + CLI adapter. One agent has already
    # answered here, so switching the lead exercises the persisted project too.
    agy = root / "tools/agy"
    agy.write_text("#!" + sys.executable + "\n" + r'''
import json
import sys
if "--help" in sys.argv:
    raise SystemExit(0)
if "usage" in sys.argv:
    print("{}")
    raise SystemExit(0)
if "--input-format" in sys.argv:
    prompt = json.loads(sys.stdin.readline())["message"]["content"]
else:
    prompt = sys.argv[-1]
request = json.loads(prompt.splitlines()[-1])
if request.get("request") != "Improve the experience" or not request["history"]:
    raise SystemExit("Expected project history and the current request")
print(json.dumps({"event":"init", "init":{}}))
print(json.dumps({"event":"step_update", "step_update":{
    "step_type":"tool", "step_index":2, "state":"DONE", "tool_name":"read_file"}}))
print(json.dumps({"event":"result", "result":{
    "status":"SUCCESS", "response":"Agy answered successfully", "num_turns":1}}))
''')
    agy.chmod(0o700)
    term = Terminal(str(root), root=root)
    term.expect("offline-report")
    term.send("\x10")
    term.expect("Choose orchestrator")
    term.send("j\r")
    term.expect("Agy ▾")
    term.send("Improve the experience\r")
    term.expect("Agy answered successfully")
    term.quit()
    print("OK · switching orchestrator to Agy and reading its final response")

    term = Terminal(str(root), root=root)
    term.expect("Agy answered successfully")
    term.send("draft stays\x14")
    term.expect("Add to-do")
    term.send("Check keyboard\r")
    term.expect("Check keyboard")
    term.send("\x1b[Zk ")  # Shift+Tab focuses the active project, k selects the to-do.
    term.expect("1/1")
    term.send("e")
    term.expect("Edit to-do")
    term.send("\x15Check arrows\r")
    term.expect("arrows")
    term.send("d")
    term.expect("Delete to-do?")
    term.send("\x1b\x1b")
    term.expect("Tab Focus")
    term.quit()
    with sqlite3.connect(config / "chat.sqlite3") as db:
        value, = db.execute("SELECT value FROM settings WHERE key=?", ("todos:" + str(root),)).fetchone()
        assert json.loads(value) == [{"text": "Check arrows", "done": True}]
    term = Terminal(str(root), root=root)
    term.expect("Check arrows")
    term.send("\x1b[Zkd")
    term.expect("Delete to-do?")
    term.send("j\r")
    term.expect("Add a to-do")
    term.quit()
    print("OK · editing, toggling, restoring and deleting a to-do")
