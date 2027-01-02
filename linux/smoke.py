"""Exercise the actual Linux UI on a pseudo-terminal, without provider accounts."""

import os
import pty
import re
import select
import shutil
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
    clip_root = root / "clip"
    clip_proj = clip_root / "proj"
    clip_proj.mkdir(parents=True)
    clip_tools = clip_root / "tools"
    clip_tools.mkdir(exist_ok=True)
    copied = clip_root / "clipboard-copy.txt"
    wl_paste = clip_tools / "wl-paste"
    wl_paste.write_text("#!/bin/sh\nprintf 'clipboard line one\\nclipboard line two'\n")
    wl_paste.chmod(0o700)
    wl_copy = clip_tools / "wl-copy"
    wl_copy.write_text("#!/bin/sh\n/usr/bin/cat > '" + str(copied) + "'\n")
    wl_copy.chmod(0o700)
    clip_config = clip_root / "wranglr"
    clip_config.mkdir(exist_ok=True)
    (clip_config / "providers.toml").write_text(
        'builtins = false\n'
        '[providers.alpha]\nlabel = "Alpha"\nmodel = "alpha-model-1"\n'
        'command = ["/bin/sh", "-c", "read line; echo alpha-ok"]\n'
        '[providers.beta]\nlabel = "Beta"\nmodel = "beta-model-1"\n'
        'command = ["/bin/sh", "-c", "read line; echo beta-ok"]\n'
    )
    term = Terminal(str(clip_proj), root=clip_root)
    term.expect("TODAY")
    term.expect("Message the orchestrator")
    term.expect("WRANGLR")
    term.send("\x16")  # Ctrl+V reads the clipboard into the composer.
    term.expect("clipboard line two")
    term.send("\x03")  # Ctrl+C copies the active draft.
    deadline = time.monotonic() + 2
    while not copied.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert copied.read_text() == "clipboard line one\nclipboard line two"
    term.send("\x15")  # Clear the draft before continuing.
    term.send("\x10")
    term.expect("Choose orchestrator")
    term.expect("alpha-model-1")
    term.expect("beta-model-1")
    term.send("\x1b")
    term.expect("Message the orchestrator")
    term.send("\x1b[15~")  # F5
    term.expect("Refreshing usage")
    term.resize(24, 80)
    term.expect("Message the orchestrator")
    term.send("\x12")
    term.expect("PROVIDERS")
    term.send("\x1b\x0f")
    term.expect("Switch project")
    term.send("\x1b")
    term.send("\x1bOS")  # F4
    term.expect("Quota handoffs")
    term.send("\r")
    term.expect("Ask before switching")
    term.send("k\r")
    term.expect("Choose an enabled provider")
    term.quit()
    assert not (root / "wranglr/chat.sqlite3").exists()
    print("OK · clipboard, models in picker, quota handoff, resize and navigation")

    tools = root / "tools"
    tools.mkdir(exist_ok=True)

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

    # Use the actual provider discovery + ACP CLI adapter. One agent has already
    # answered here, so switching the lead exercises the persisted project and
    # live tool permission relay (Ctrl+Y allow / Esc decline) in the native modal.
    agy = root / "tools/agy"
    agy.write_text("#!" + sys.executable + "\n" + r'''
import json
import sys
if "--help" in sys.argv:
    raise SystemExit(0)
if "usage" in sys.argv:
    print("{}")
    raise SystemExit(0)
assert sys.argv[1] == "acp" and "--sandbox" in sys.argv and "--stdio" in sys.argv
def send(obj):
    print(json.dumps(obj), flush=True)
def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None
init = recv()
send({"jsonrpc": "2.0", "id": init["id"], "result": {"protocolVersion": 1}})
sess = recv()
send({"jsonrpc": "2.0", "id": sess["id"], "result": {
    "sessionId": "smoke-sess",
    "configOptions": [{"id": "model", "category": "model", "currentValue": "models/gemini-2.5-pro"}],
}})
while req := recv():
    assert req["method"] == "session/prompt" and req["params"]["sessionId"] == "smoke-sess"
    prompt = req["params"]["prompt"][0]["text"]
    request = json.loads(prompt.splitlines()[-1])
    if request.get("request") == "Improve the experience":
        if not request["history"]:
            raise SystemExit("Expected project history and the current request")
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "smoke-sess", "update": {
            "sessionUpdate": "tool_call", "toolCallId": "t1", "kind": "read", "status": "completed",
            "locations": [{"path": "README.md"}],
        }}})
        send({"jsonrpc": "2.0", "id": 7, "method": "session/request_permission", "params": {
            "sessionId": "smoke-sess",
            "toolCall": {
                "toolCallId": "t2",
                "title": "Run command",
                "kind": "execute",
                "rawInput": {"CommandLine": "git push origin main"},
            },
            "options": [
                {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                {"optionId": "reject_once", "kind": "reject_once", "name": "Deny"},
            ],
        }})
        perm = recv()
        choice = perm["result"]["outcome"]["optionId"]
        text = "Agy answered successfully" if choice == "allow_once" else "Agy tool declined"
    elif request.get("request") == "Decline this tool":
        assert req["id"] > 3 and "history" not in request
        send({"jsonrpc": "2.0", "id": 8, "method": "session/request_permission", "params": {
            "sessionId": "smoke-sess",
            "toolCall": {
                "toolCallId": "t3",
                "title": "Delete file",
                "kind": "delete",
                "locations": [{"path": "danger.txt"}],
            },
            "options": [
                {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                {"optionId": "reject_once", "kind": "reject_once", "name": "Deny"},
            ],
        }})
        perm = recv()
        choice = perm["result"]["outcome"]["optionId"]
        text = "Agy declined cleanly" if choice == "reject_once" else "Unexpected allow"
    else:
        text = "Agy fallback"
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "smoke-sess", "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text},
    }}})
    send({"jsonrpc": "2.0", "id": req["id"], "result": {"stopReason": "end_turn"}})
''')
    agy.chmod(0o700)
    term = Terminal(str(root), root=root)
    term.expect("offline-report")
    term.send("\x10")
    term.expect("Choose orchestrator")
    term.send("j\r")
    term.expect("Agy ▾")
    term.send("Improve the experience\r")
    term.expect("Permission required")
    term.expect("git push origin main")
    term.expect("Enter  Allow once")
    term.expect("^A  Allow session")
    term.send("\r")  # Default Enter allows tool permission inline.
    term.expect("Agy answered successfully")
    term.send("\x10")
    term.expect("gemini-2.5-pro")
    term.send("\x1b")
    # Change allow key to Space via F4 -> Allow key (last item in Settings).
    term.send("\x1bOS")
    term.expect("Allow key")
    term.send("k\r")
    term.expect("Fast default")
    term.send("j\r")
    term.expect("Allow key · Space")
    term.send("Decline this tool\r")
    term.expect("Permission required")
    term.expect("danger.txt")
    term.expect("Space  Allow once")
    term.send("\r")  # Enter is ignored now that Space is configured.
    term.send("\x1b")  # Esc declines tool permission inline.
    term.expect("Agy declined cleanly")
    # Switch allow key via /allowkey and verify both F4 label and SQLite persistence.
    term.send("/allowkey y\r")
    term.expect("Message the orchestrator…")
    term.send("\x1bOS")
    term.expect("Agent sessions")
    term.expect("Allow key            y")
    term.send("kkkkk")
    term.expect("Disk also saves Codex transcripts")
    term.send("\r")
    term.expect("off")
    term.quit()
    with sqlite3.connect(config / "chat.sqlite3") as db:
        value, = db.execute("SELECT value FROM settings WHERE key=?", ("allow_key",)).fetchone()
        assert json.loads(value) == "y", value
    term = Terminal(str(root), root=root)
    term.expect("Agy declined cleanly")
    term.send("/allowkey\r")
    term.expect("Allow key: y")
    term.send("/allowkey enter\r")
    term.expect(" · Enter")
    term.quit()
    print("OK · Agy ACP adapter, model extraction, configurable allow key (Enter/F4/slash) and Esc decline")

    term = Terminal(str(root), root=root)
    term.expect("Agy answered successfully")
    # Verify Ctrl+T chord hint, Esc cancel, and global TODAY add/toggle/edit/delete/helper.
    term.send("draft stays\x14")
    term.expect("^T: t Project to-dos · a Add project · g Add Today · h Helper · q Queue · Esc Cancel")
    term.send("\x1b")
    term.expect("Tab Focus")
    term.send("\x14g")
    term.expect("Add Today item")
    term.send("Ship release\r")
    term.expect("Ship release")
    term.send("\x1b[Zk ")  # Shift+Tab focuses Projects, k selects the global Today item, Space toggles.
    term.expect("1/1")
    term.send("e")
    term.expect("Edit Today item")
    term.send("\x15Ship v2\r")
    term.expect("v2")
    term.send("a")  # Draft personal-helper prompt for selected Today item and focus chat.
    term.expect("Help me tackle this Today item:")
    term.expect("Drafted Today helper prompt")
    term.send("\x15\x1b[Zkd")
    term.expect("Delete Today item?")
    term.send("\x1b\x1b")
    term.expect("Tab Focus")
    term.send("\x14h")  # Ctrl+T h drafts Today helper prompt and focuses chat.
    term.expect("Drafted Today helper prompt")
    term.quit()
    with sqlite3.connect(config / "chat.sqlite3") as db:
        value, = db.execute("SELECT value FROM settings WHERE key=?", ("global_todos",)).fetchone()
        assert json.loads(value) == [{"text": "Ship v2", "done": True}]
    term = Terminal(str(root), root=root)
    term.expect("Ship v2")
    term.send("\x1b[Zkd")
    term.expect("Delete Today item?")
    term.send("j\r")
    term.expect("Add Today item")
    term.quit()
    print("OK · Ctrl+T chord, global TODAY CRUD, persistence and personal helper")

    # Bottom PROJECT TO-DO drawer (Ctrl+T a/t, F6, CRUD, and agent wranglr-todos update).
    todo_bot = root / "tools/todo-bot"
    todo_bot.write_text("#!" + sys.executable + "\n" + r'''
import json, sys
prompt = sys.stdin.read()
print("Updated your project to-dos.\n\n```wranglr-todos\n"
      + json.dumps([{"action": "done", "index": 0}, {"action": "add", "text": "Agent follow-up"}])
      + "\n```")
''')
    todo_bot.chmod(0o700)
    (config / "providers.toml").write_text(
        '[providers.local]\ncommand = ["/bin/sh", "-c", "read line; echo offline-report"]\n'
        '[providers.todobot]\nlabel = "TodoBot"\nmodel = "todo-model-1"\n'
        f'command = ["{todo_bot}"]\n'
    )
    term = Terminal(str(root), root=root)
    term.expect("Agy answered successfully")
    term.send("keep draft\x14a")
    term.expect("Add project to-do")
    term.send("Check keyboard\r")
    term.expect("PROJECT TO-DO")
    term.expect("Check keyboard")
    # Focus bottom PROJECT TO-DO drawer via Tab from chat, toggle/edit/delete/add.
    term.send("\t ")
    term.expect("1/1")
    term.send("e")
    term.expect("Edit project to-do")
    term.send("\x15Check arrows\r")
    term.expect("arrows")
    term.send(" ")  # Uncheck so agent can mark it done.
    term.expect("0/1")
    term.send("\x1b[17~")  # F6 hides bottom PROJECT TO-DO drawer and returns to chat.
    term.expect("Tab Focus")
    term.send("\x14\x14")  # Ctrl+T Ctrl+T re-opens and focuses bottom PROJECT TO-DO drawer.
    term.expect("PROJECT TO-DO")
    term.send("\x1b")  # Esc returns to chat.
    # Switch lead to TodoBot (rank 3, index 2 after agy and local) and verify wranglr-todos updates drawer + sqlite.
    term.send("\x10")
    term.expect("Choose orchestrator")
    term.expect("todo-model-1")
    term.send("jj\r")
    term.expect("TodoBot ▾")
    term.send("\x15Run todo update\r")
    term.expect("Updated your project to-dos.")
    term.expect("1/2")
    term.expect("Agent follow-up")
    term.quit()
    with sqlite3.connect(config / "chat.sqlite3") as db:
        value, = db.execute("SELECT value FROM settings WHERE key=?", ("todos:" + str(root),)).fetchone()
        assert json.loads(value) == [
            {"text": "Check arrows", "done": True},
            {"text": "Agent follow-up", "done": False},
        ], value
    print("OK · bottom PROJECT TO-DO drawer, F6/Ctrl+T toggle, CRUD and agent wranglr-todos updates")

    # Growing prompt box + Up/Down line movement + message queueing (Queue ↵, strip, QUEUE dialog, auto-dequeue, cancel).
    gate1 = root / "gate1"
    gate2 = root / "gate2"
    started1 = root / "started1"
    started2 = root / "started2"
    qlog = root / "qbot.log"
    qbot = root / "tools/qbot"
    qbot.write_text("#!" + sys.executable + "\n" + f'''
import json, pathlib, sys, time
prompt = sys.stdin.read()
req = json.loads(prompt.splitlines()[-1])["request"]
with open({str(qlog)!r}, "a", encoding="utf-8") as fh:
    fh.write(req + "\\n")
if "FIRST_TASK" in req:
    pathlib.Path({str(started1)!r}).write_text("1")
    while not pathlib.Path({str(gate1)!r}).exists():
        time.sleep(0.05)
    print("DONE_FIRST")
elif "CANCEL_TASK" in req:
    pathlib.Path({str(started2)!r}).write_text("1")
    while not pathlib.Path({str(gate2)!r}).exists():
        time.sleep(0.05)
    print("DONE_CANCEL")
else:
    print("ECHO:" + req.replace("\\n", "|"))
''')
    qbot.chmod(0o700)
    qproj = root / "qproj"
    qproj.mkdir()
    (config / "providers.toml").write_text(
        f'[providers.qbot]\nlabel = "QBot"\nmodel = "qbot-v1"\ncommand = ["{qbot}"]\n'
    )
    term = Terminal(str(qproj), root=root)
    term.expect("Message the orchestrator")
    term.send("\x10j\r")
    term.expect("QBot ▾")
    # Multi-line growing prompt: bracketed paste of 5 lines must show row1..row5 simultaneously (would clip at height <= 3).
    term.send("\x1b[200~row1\nrow2\nrow3\nrow4\nrow5\x1b[201~")
    term.expect("row1")
    term.expect("row5")
    # Ctrl+J newline + Up/Down line movement in multi-line draft.
    term.send("\nrow6\x1bOA\x1bOA\x1bOA-mid\x1bOB-end\r")  # Up 3x to row3, insert -mid, Down to row4, insert -end, Enter send.
    term.expect("ECHO:row1|row2|row3-mid|row4-end|row5|row6")

    # Queueing while busy: Queue ↵, Queued (N) strip, QUEUE dialog delete, auto-dequeue on completion.
    term.send("FIRST_TASK\r")
    end = time.monotonic() + 10
    while not started1.exists() and time.monotonic() < end:
        time.sleep(0.05)
    assert started1.exists(), "First task did not start"
    term.expect("Stop ^X")
    term.send("SECOND_TASK")
    term.expect("Queue ↵")
    term.send("\r")
    term.expect("Queued (1)")
    term.expect(" · SECOND_TASK")
    term.send("DROP_ME")
    term.expect("DROP_ME")
    term.send("\r")
    term.expect("Message the orchestrator…")
    term.send("THIRD_TASK")
    term.expect("THIRD_TASK")
    term.send("\r")
    term.expect("Message the orchestrator…")
    term.send("\x14q")  # Open QUEUE dialog.
    term.expect("Queued messages")
    term.expect("SECOND_TASK")
    term.expect("DROP_ME")
    term.expect("THIRD_TASK")
    term.send("jd")  # Select second item (DROP_ME) and delete it.
    term.expect("THIRD_TASK")
    term.send("\x1b")  # Close QUEUE dialog.
    gate1.write_text("go")
    term.expect("DONE_FIRST")
    term.expect("ECHO:THIRD_TASK")
    executed = qlog.read_text().splitlines()
    assert "SECOND_TASK" in executed and "THIRD_TASK" in executed and "DROP_ME" not in executed, executed

    # Cancel via Ctrl+X must NOT auto-run queued item; Enter in QUEUE dialog runs it when idle.
    term.send("CANCEL_TASK\r")
    end = time.monotonic() + 10
    while not started2.exists() and time.monotonic() < end:
        time.sleep(0.05)
    assert started2.exists(), "Cancel task did not start"
    term.expect("Stop ^X")
    term.send("AFTER_STOP")
    term.expect("AFTER_STOP")
    term.send("\r")
    term.expect("Queued (1)")
    term.expect(" · AFTER_STOP")
    term.send("\x18")  # Ctrl+X cancels active run.
    term.expect("Stopped.")
    term.send("\x14q")  # Open QUEUE dialog while idle; AFTER_STOP must still be queued.
    term.expect("Idle · Enter runs the next queued message")
    term.expect("AFTER_STOP")
    term.send("\r")  # Run AFTER_STOP.
    term.expect("ECHO:AFTER_STOP")

    # Verify QUEUE dialog clear (c).
    started2.unlink()
    term.send("CANCEL_TASK\r")
    end = time.monotonic() + 10
    while not started2.exists() and time.monotonic() < end:
        time.sleep(0.05)
    assert started2.exists(), "Second cancel task did not start"
    term.expect("Stop ^X")
    term.send("CLEAR_A")
    term.expect("CLEAR_A")
    term.send("\r")
    term.expect("Queued (1)")
    term.expect(" · CLEAR_A")
    term.send("CLEAR_B")
    term.expect("CLEAR_B")
    term.send("\r")
    term.expect("Message the orchestrator…")
    term.send("\x18")
    term.expect("Stopped.")
    term.send("\x14qc")  # Open QUEUE dialog and clear all items.
    term.expect("No queued messages.")
    term.send("\x1b")

    # Slash commands: inline hint + Tab completion, Ctrl+K palette, /help, /remember, /memory, /stats, /search, /export.
    term.send("/help\r")
    term.expect("Wranglr commands")
    term.expect("/also task")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    term.send("/dev")
    term.expect("Tab ↹")
    term.send("\t")
    term.expect("log")
    term.send("\r")
    term.expect("Devlog")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    term.send("/remember Keep native terminal fast.\r")
    term.expect("Pinned to project memory.")
    term.send("/memory\r")
    term.expect("Project memory")
    term.expect("Keep native terminal fast.")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    term.send("/stats\r")
    term.expect("Agent usage")
    term.expect("qbot:")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    term.send("/search native fast\r")
    term.expect("Memory #1")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    term.send("\x0b")  # Ctrl+K Command Palette
    term.expect("Commands")
    term.send("\x1b[6~\x1b[5~")  # PgDn / PgUp scroll in command palette
    term.send("config\r")
    term.expect("Configuration")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    term.quit()
    print("OK · growing prompt, Up/Down movement, message queueing, QUEUE dialog, auto-dequeue, Tab completion and Ctrl+K palette")

    # End-to-end native test of clarification questions, /also parallel runs, /focus, /steer!, /hire, /diff (F7), and /checkpoint.
    git_bin = shutil.which("git")
    assert git_bin, "git binary required for smoke test"
    if not (root / "tools/git").exists():
        (root / "tools/git").symlink_to(git_bin)
    gitproj = root / "gitproj"
    gitproj.mkdir()
    git_env = dict(os.environ, GIT_AUTHOR_NAME="Smoke", GIT_AUTHOR_EMAIL="smoke@local",
                   GIT_COMMITTER_NAME="Smoke", GIT_COMMITTER_EMAIL="smoke@local")
    subprocess.run(["git", "init", "-b", "main"], cwd=gitproj, env=git_env, check=True, stdout=subprocess.DEVNULL)
    (gitproj / "hello.txt").write_text("line1\n")
    (gitproj / ".wranglr.toml").write_text('memory = ["Repo smoke note."]\n')
    subprocess.run(["git", "add", "hello.txt", ".wranglr.toml"], cwd=gitproj, env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=gitproj, env=git_env, check=True, stdout=subprocess.DEVNULL)
    (gitproj / "hello.txt").write_text("line1\nline2 added\n")

    gate_also = root / "gate_also"
    gate_steer = root / "gate_steer"
    steer_started = root / "steer_started"
    wbot = root / "tools/wbot"
    wbot.write_text("#!" + sys.executable + "\n" + f'''
import json, pathlib, sys, time
prompt = sys.stdin.read()
data = json.loads(prompt.splitlines()[-1])
req = data.get("request", "")
if req == "ASK_Q":
    if not data.get("clarifications"):
        print(json.dumps({{"question": "Pick SQLite or Postgres?"}}))
    else:
        print("CHOSEN:" + data["clarifications"][-1]["answer"])
elif req == "PARALLEL_JOB":
    while not pathlib.Path({str(gate_also)!r}).exists():
        time.sleep(0.05)
    print("PARALLEL_OK")
elif req == "STEER_JOB":
    if not data.get("recovery"):
        pathlib.Path({str(steer_started)!r}).write_text("1")
        while not pathlib.Path({str(gate_steer)!r}).exists():
            time.sleep(0.05)
        print("OLD_PATH")
    else:
        print("REPLAN:" + ";".join(data["recovery"].get("steering", [])))
else:
    print("OK:" + req)
''')
    wbot.chmod(0o700)
    (config / "providers.toml").write_text(
        f'[providers.wbot]\nlabel = "WBot"\ncommand = ["{wbot}"]\n'
    )
    term = Terminal(str(gitproj), root=root)
    term.expect("Message the orchestrator")
    term.send("\x10j\r")
    term.expect("WBot ▾")
    # F7 opens syntax-colored Git diff.
    term.send("\x1b[18~")  # F7
    term.expect("Diff · gitproj")
    term.expect("+line2 added")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    # /checkpoint + /checkpoints
    term.send("/checkpoint smoke-snap\r")
    term.expect("Saved checkpoint")
    term.send("/checkpoints\r")
    term.expect("Safety checkpoints")
    term.expect("smoke-snap")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    # /hire + /team + /fire
    term.send("/hire api wbot Backend API\r")
    term.expect("api [wbot]: Backend API")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    term.send("/fire api\r")
    term.expect("No specialists hired")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    # Clarification question + concurrent /also + /focus + plain answer.
    term.send("ASK_Q\r")
    term.expect("Pick SQLite or Postgres?")
    with sqlite3.connect(config / "chat.sqlite3") as db:
        ask_id, = db.execute("SELECT MAX(id) FROM turns WHERE project=?", (str(gitproj),)).fetchone()
    term.send("/also PARALLEL_JOB\r")
    term.expect("2 active")
    term.send(f"/focus #{ask_id}\r")
    term.expect("Answer the orchestrator…")
    term.send("Postgres\r")
    term.expect("CHOSEN:Postgres")
    gate_also.write_text("go")
    term.expect("PARALLEL_OK")
    # /steer! immediate replan.
    term.send("STEER_JOB\r")
    end = time.monotonic() + 10
    while not steer_started.exists() and time.monotonic() < end:
        time.sleep(0.05)
    assert steer_started.exists(), "STEER_JOB did not start"
    term.send("/steer! Use minimal diff\r")
    term.expect("REPLAN:Use minimal diff")
    # F4 Peer review toggle (index 6) and Tool permissions toggle (index 8).
    term.send("\x1bOS")  # F4
    term.expect("Peer review")
    term.send("jjjjjj\r")
    term.expect("Independent review on")
    term.send("jj\r")
    term.expect("Tool permissions: workspace")
    term.send("\x1b")
    term.expect("Tab Focus")
    term.send("/permissions auto\r")
    term.expect("Tool permissions: auto")
    term.send("/permissions ask\r")
    term.expect("Message the orchestrator…")
    term.send("/config\r")
    term.expect("Tool permissions: ask")
    term.send("\x1b")
    term.expect("Message the orchestrator…")
    term.quit()
    print("OK · F7 diff, checkpoints, specialists, clarification + /also parallel runs, /steer!, F4 peer review & permissions")

    # End-to-end native test of /goal audit loop, Ctrl+A session allow, and workspace/auto tool permissions.
    gproj = root / "goalproj"
    gproj.mkdir()
    goal_agy = root / "tools/goal-agy"
    goal_agy.write_text("#!" + sys.executable + "\n" + r'''
import json, sys
def send(o): print(json.dumps(o), flush=True)
def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None
init = recv()
send({"jsonrpc": "2.0", "id": init["id"], "result": {"protocolVersion": 1}})
sess = recv()
send({"jsonrpc": "2.0", "id": sess["id"], "result": {"sessionId": "g-sess"}})
while req := recv():
    text = req["params"]["prompt"][0]["text"]
    data = json.loads(text.splitlines()[-1])
    if data.get("request") == "SESSION_ALLOW":
        out = []
        for idx, name in ((1, "a.py"), (2, "b.py")):
            send({"jsonrpc": "2.0", "id": idx, "method": "session/request_permission", "params": {
                "sessionId": "g-sess",
                "toolCall": {"toolCallId": f"t{idx}", "title": f"Edit {name}", "kind": "edit", "locations": [{"path": name}]},
                "options": [
                    {"optionId": "allow_once", "kind": "allow_once"},
                    {"optionId": "allow_always", "kind": "allow_always"},
                    {"optionId": "reject_once", "kind": "reject_once"},
                ],
            }})
            out.append(recv()["result"]["outcome"]["optionId"])
        reply = "ALLOWS:" + ",".join(out)
    elif "goal_audit" in data:
        reply = "GOAL_VERIFIED_OK\n<!-- GOAL_COMPLETE -->"
    else:
        # First goal turn requests workspace edit + safe test command; both must auto-approve without modal!
        out = []
        for idx, tc in (
            (3, {"toolCallId": "g1", "title": "Edit main.py", "kind": "edit", "locations": [{"path": "main.py"}]}),
            (4, {"toolCallId": "g2", "title": "Run pytest", "kind": "execute", "rawInput": {"CommandLine": "pytest -q"}}),
        ):
            send({"jsonrpc": "2.0", "id": idx, "method": "session/request_permission", "params": {
                "sessionId": "g-sess",
                "toolCall": tc,
                "options": [
                    {"optionId": "allow_once", "kind": "allow_once"},
                    {"optionId": "reject_once", "kind": "reject_once"},
                ],
            }})
            out.append(recv()["result"]["outcome"]["optionId"])
        # Deliberately omit GOAL_COMPLETE to verify Wranglr runs an automatic goal audit round.
        reply = "GOAL_DRAFT:" + ",".join(out)
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "g-sess", "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply},
    }}})
    send({"jsonrpc": "2.0", "id": req["id"], "result": {"stopReason": "end_turn"}})
''')
    goal_agy.chmod(0o700)
    (config / "providers.toml").write_text(
        f'builtins = false\n[providers.gagy]\nlabel = "GoalAgy"\nprotocol = "acp"\ncommand = ["{goal_agy}"]\n'
    )
    term = Terminal(str(gproj), root=root)
    term.expect("Message the orchestrator")
    # Ctrl+A allows first edit for the whole session; second edit proceeds without a second modal.
    term.send("SESSION_ALLOW\r")
    term.expect("Permission required")
    term.expect("Edit a.py")
    term.expect("^A  Allow session")
    term.send("\x01")
    term.expect("ALLOWS:allow_always,allow_always")
    # Reset back to ask, then start /goal: workspace edit & pytest auto-allow and audit completes cleanly.
    term.send("/permissions ask\r")
    term.expect("Tool permissions: ask")
    term.send("/goal Build and verify everything\r")
    term.expect("◎ Goal")
    term.expect("GOAL_VERIFIED_OK")
    term.quit()
    print("OK · /goal autonomous audit loop, workspace auto-permissions and Ctrl+A session allow")

    # End-to-end native test of structured Codex RPC permission relay + ^S suspend + headless fallback + /suspend.
    sproj = root / "suspend-proj"
    sproj.mkdir()
    suspend_log = sproj / "suspend.log"
    trust_flag = sproj / "trusted"
    interactive_cli = root / "tools/fake-interactive"
    interactive_cli.write_text(f"#!{sys.executable}\n" + f'''
import sys
from pathlib import Path
Path({str(suspend_log)!r}).open("a").write(" ".join(sys.argv[1:]) + "\\n")
Path({str(trust_flag)!r}).write_text("ok")
print("INTERACTIVE_CLI_RAN", flush=True)
''')
    interactive_cli.chmod(0o700)
    codex_rpc_cli = root / "tools/fake-codex-rpc"
    codex_rpc_cli.write_text("#!" + sys.executable + "\n" + r'''
import json, sys
def send(o): print(json.dumps(o), flush=True)
def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None
init = recv()
send({"jsonrpc": "2.0", "id": init["id"], "result": {}})
assert recv()["method"] == "initialized"
th = recv()
send({"jsonrpc": "2.0", "id": th["id"], "result": {"thread": {"id": "thr-99"}}})
while turn := recv():
    send({"jsonrpc": "2.0", "id": turn["id"], "result": {"turn": {"id": "t-1"}}})
    send({"jsonrpc": "2.0", "id": "srv-1", "method": "item/commandExecution/requestApproval",
          "params": {"threadId": "thr-99", "command": "git push origin main", "cwd": "."}})
    dec = recv()["result"]["decision"]
    send({"jsonrpc": "2.0", "method": "item/agentMessage/delta",
          "params": {"turnId": "t-1", "delta": "CODEX_RPC:" + dec}})
    send({"jsonrpc": "2.0", "method": "turn/completed",
          "params": {"turn": {"id": "t-1", "status": "completed"}}})
''')
    codex_rpc_cli.chmod(0o700)
    plain_cli = root / "tools/fake-plain-prompt"
    plain_cli.write_text(f"#!{sys.executable}\n" + f'''
import sys
from pathlib import Path
if not Path({str(trust_flag)!r}).exists():
    print("Approval required in interactive terminal", file=sys.stderr, flush=True)
    sys.exit(1)
print("FALLBACK_RETRY_OK", flush=True)
''')
    plain_cli.chmod(0o700)
    (config / "providers.toml").write_text(
        'builtins = false\n'
        f'[providers.rcodex]\nlabel = "RpcCodex"\nprotocol = "codex-rpc"\n'
        f'command = ["{codex_rpc_cli}"]\n'
        f'interactive_command = ["{interactive_cli}", "rpc", "{{session}}"]\n'
        f'[providers.pcli]\nlabel = "PlainCLI"\nprotocol = "plain"\n'
        f'command = ["{plain_cli}"]\n'
        f'interactive_command = ["{interactive_cli}", "plain"]\n'
    )
    term = Terminal(str(sproj), root=root)
    term.expect("Message the orchestrator")
    # 1) Codex RPC permission modal -> ^S suspends TUI -> interactive CLI runs -> re-prompts -> Enter accepts.
    term.send("Trigger RPC approval\r")
    term.expect("Permission required")
    term.expect("^S  Suspend")
    term.send("\x13")  # Ctrl+S
    term.expect("Permission required")  # Re-prompted after terminal restored!
    term.send("\r")
    term.expect("CODEX_RPC:accept")
    assert "rpc thr-99" in suspend_log.read_text(), suspend_log.read_text()

    # 2) Direct /suspend command runs interactive CLI and restores TUI cleanly.
    term.send("/suspend rcodex\r")
    term.expect("Returned from @rcodex (exit 0)")

    # 3) Switch lead to PlainCLI, clear trust marker, send prompt -> headless fallback modal -> Enter -> retry succeeds.
    trust_flag.unlink()
    term.send("\x10")  # Ctrl+P
    term.expect("Choose orchestrator")
    term.send("j\r")
    term.expect("PlainCLI")
    term.send("Need trust\r")
    term.expect("Interactive permission fallback")
    term.expect("Suspend TUI")
    term.send("\r")
    term.expect("FALLBACK_RETRY_OK")
    assert "plain" in suspend_log.read_text(), suspend_log.read_text()
    term.quit()
    print("OK · structured Codex RPC relay, ^S suspend, headless fallback retry and /suspend")

    # Live progress streaming in the orchestrator view (even with the Swarm sidebar hidden).
    pproj = root / "progress-proj"
    pproj.mkdir()
    w1_ready = pproj / "w1_ready"
    w1_gate = pproj / "release_w1"
    w2_gate = pproj / "release_w2"
    prog_agy = root / "prog-agy"
    prog_agy.write_text(f'''#!{sys.executable}
import json, sys, time
from pathlib import Path
def send(obj):
    print(json.dumps(obj), flush=True)
def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None
init = recv()
send({{"jsonrpc": "2.0", "id": init["id"], "result": {{"protocolVersion": 1}}}})
sess = recv()
send({{"jsonrpc": "2.0", "id": sess["id"], "result": {{"sessionId": "p-sess"}}}})
while req := recv():
    text = req["params"]["prompt"][0]["text"]
    if "You are a worker." in text:
        if "TASK_ONE" in text:
            send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "p-sess", "update": {{
                "sessionUpdate": "tool_call", "toolCallId": "pw1", "kind": "execute", "status": "in_progress",
                "title": "Run pytest", "rawInput": {{"CommandLine": "pytest -q"}},
            }}}}}})
            Path({str(w1_ready)!r}).write_text("1")
            deadline = time.monotonic() + 12
            while not Path({str(w1_gate)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            reply = "W1_OK"
        else:
            deadline = time.monotonic() + 12
            while not Path({str(w1_ready)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.15)
            send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "p-sess", "update": {{
                "sessionUpdate": "agent_thought_chunk", "content": {{"type": "text", "text": "private"}},
            }}}}}})
            send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "p-sess", "update": {{
                "sessionUpdate": "tool_call", "toolCallId": "pw2", "kind": "read", "status": "in_progress",
                "title": "Read file", "rawInput": {{"path": "engine.py"}},
            }}}}}})
            deadline = time.monotonic() + 12
            while not Path({str(w2_gate)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            reply = "W2_OK"
    else:
        data = json.loads(text.splitlines()[-1])
        if data.get("workers"):
            reply = "PROGRESS_STREAM_DONE"
        else:
            reply = json.dumps({{"tasks": [
                ["pagy", "Build parser", "TASK_ONE"],
                ["pagy", "Audit engine", "TASK_TWO"],
            ]}})
    send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "p-sess", "update": {{
        "sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": reply}},
    }}}}}})
    send({{"jsonrpc": "2.0", "id": req["id"], "result": {{"stopReason": "end_turn"}}}})
''')
    prog_agy.chmod(0o700)
    (config / "providers.toml").write_text(
        f'builtins = false\n[providers.pagy]\nlabel = "ProgAgy"\nprotocol = "acp"\ncommand = ["{prog_agy}"]\n'
    )
    term = Terminal(str(pproj), root=root)
    term.expect("Message the orchestrator")
    # Hide the right Swarm sidebar (F3) to confirm live progress is visible directly in the orchestrator view.
    term.send("\x1bOR")
    term.send("Run live progress check\r")
    term.expect("Build parser")
    term.expect("Audit engine")
    term.expect("0/2 tasks")
    term.expect("Read · engine.py")
    # Release worker 1 and confirm live completion flips to 1/2 tasks while worker 2 is still running.
    w1_gate.write_text("go")
    term.expect("✓ @pagy · Build parser")
    term.expect("1/2 tasks")
    # Release worker 2 and confirm final reply completes cleanly.
    w2_gate.write_text("go")
    term.expect("PROGRESS_STREAM_DONE")
    term.quit()
    print("OK · live orchestrator progress board and per-agent streaming updates")

    workspace = root / "picker"
    first = workspace / "first"
    second = workspace / "Projects/bluejay-kitchen"
    blocker = workspace / "not-a-dir"
    first.mkdir(parents=True)
    (second / ".git").mkdir(parents=True)
    blocker.write_text("file")
    picker_tools = workspace / "tools"
    picker_tools.mkdir(exist_ok=True)
    git_bin = shutil.which("git")
    if git_bin and not (picker_tools / "git").exists():
        (picker_tools / "git").symlink_to(git_bin)
    term = Terminal(str(first), root=workspace)
    term.expect("No tasks yet")
    term.send("first draft\x0e")
    term.expect("Open project")
    term.send("bljk")
    term.expect("bluejay-kitchen")
    term.expect("~/Projects/bluejay-kitchen")
    term.send("\r")
    term.expect("bluejay-kitchen  ▾")
    term.send("second draft\x0e")
    term.expect("Open project")
    term.send("~/not-a-dir\r")
    term.expect("Choose an existing project directory.")
    term.send("\x15frst")
    term.expect("~/first")
    term.send("\r")
    term.expect("first draft")
    print("OK · fuzzy discovery, opening and retry after an invalid directory")

    # Native project creation from Ctrl+N: cancel leaves disk untouched; confirm creates + git init; folder-only skips git.
    created_git = workspace / "nova-git-app"
    created_plain = workspace / "Projects" / "plain-folder-app"
    term.send("\x0e")
    term.expect("Open project")
    term.send("nova-git-app")
    term.expect("new")
    term.expect("nova-git-app")
    term.send("\r")
    term.expect("Create project?")
    term.expect("Create & initialize Git")
    term.expect("Create folder only")
    # Esc returns to Open project without creating anything.
    term.send("\x1b")
    term.expect("Open project")
    assert not created_git.exists()
    # Enter -> Enter creates directory and initializes Git.
    term.send("\r")
    term.expect("Create project?")
    term.send("\r")
    term.expect("nova-git-app  ▾")
    assert created_git.is_dir() and (not git_bin or (created_git / ".git").exists())
    # Create folder only (without git init) at an explicit ~/Projects/... path.
    term.send("\x0e")
    term.expect("Open project")
    term.send("~/Projects/plain-folder-app")
    term.expect("plain-folder-app")
    term.send("\r")
    term.expect("Create project?")
    term.send("j\r")
    term.expect("plain-folder-app  ▾")
    assert created_plain.is_dir() and not (created_plain / ".git").exists()
    print("OK · native Ctrl+N project creation (cancel, git init, and folder-only)")

    term.send("\x0f")
    term.expect("Switch project")
    term.send("bljk\r")
    term.expect("second draft")
    term.send("\x1b[Zkd")  # Focus Projects (selected=bluejay-kitchen at index 1), move up to first (index 0), remove it.
    term.expect("Remove project?")
    term.send("j\r")
    term.expect("bluejay-kitchen")  # Wait for sidebar to shift after removal.
    term.send("\x1b\x01keep ")
    term.expect("keep second draft")
    term.send("\x0f")
    term.expect("Switch project")
    term.send("frst")
    term.expect("+ Open project")
    term.send("\x1b")
    term.quit()
    assert first.is_dir()
    print("OK · fuzzy switching, removing an inactive project and retaining its neighbor's draft")

    env = dict(os.environ, HOME=str(workspace), XDG_STATE_HOME=str(workspace))
    for flag in ("-l", "--list"):
        listing = subprocess.check_output([sys.argv[1], flag], env=env, text=True)
        assert "~/Projects/bluejay-kitchen" in listing and "~/nova-git-app" in listing and "~/Projects/plain-folder-app" in listing, listing
    print("OK · -l and --list")
