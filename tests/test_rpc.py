"""Offline stdio protocol tests with local Python stand-ins for the CLIs."""

import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wranglr.acp import PermissionRequest, needs_interactive_permission
from wranglr.economics import parse_event
from wranglr.providers import (
    BUILTINS,
    PermissionPromptError,
    Provider,
    ProviderError,
    QuotaExceeded,
    Session,
    discover,
    interactive_argv,
    run_cli,
)
from wranglr.rpc import (
    ClaudeRPCConnection,
    CodexRPCConnection,
    parse_claude_permission,
    parse_codex_approval,
)

SCRIPT = r"""
import json, sys

def send(obj):
    print(json.dumps(obj), flush=True)

def recv():
    msg = json.loads(sys.stdin.readline())
    with open('messages', 'a') as log:
        print(json.dumps(msg), file=log)
    return msg

with open('argv', 'a') as log:
    print(json.dumps(sys.argv[1:]), file=log)
"""

CODEX = r"""
def notify(method, **params):
    send(dict(method=method, params=params))

init = recv()
assert init['method'] == 'initialize'
send({'id': 100, 'result': {}})
send({'id': init['id'], 'result': {}})
assert recv()['method'] == 'initialized'
thread = recv()
assert thread['method'] in ('thread/start', 'thread/resume')
if thread['method'] == 'thread/start':
    result = {'thread': {'id': 'new-thread'}, 'model': 'actual-model'}
else:
    result = {'threadId': thread['params']['threadId'], 'model': 'actual-model'}
send({'id': thread['id'], 'result': result})
for line in sys.stdin:
    turn = json.loads(line)
    with open('messages', 'a') as log:
        print(line.strip(), file=log)
    assert turn['method'] == 'turn/start'
    prompt = turn['params']['input'][0]['text']
    if prompt == 'rpc-error':
        send({'id': turn['id'], 'error': {'message': 'invalid request'}})
        continue
    send({'id': turn['id'], 'result': {'turn': {'id': 'turn-1'}}})
    if prompt == 'started':
        notify('turn/started', turn={'id': 'turn-1'})
        sys.exit('unrecognized arguments: --stdio')
    if prompt == 'approve':
        for i, method in enumerate((
            'item/commandExecution/requestApproval', 'item/fileChange/requestApproval',
            'item/permissions/requestApproval', 'execCommandApproval', 'applyPatchApproval',
            'unknown/method',
        )):
            rid = turn['id'] if not i else f'server-{i}'
            send({'id': rid, 'method': method, 'params': {
                'command': 'git push', 'changes': [{'path': 'a.py'}],
                'permissions': {'network': {'enabled': True}},
            }})
            assert recv()['id'] == rid
    if prompt == 'empty':
        notify('turn/completed', turn={'status': 'completed'})
        continue
    notify('item/reasoning/summaryTextDelta', delta='private')
    notify('item/reasoning/textDelta', delta='hidden')
    item = {'type': 'commandExecution', 'command': 'pytest --secret'}
    notify('item/started', item=item)
    notify('item/completed', item=dict(item, exitCode=0))
    notify('item/agentMessage/delta', delta='hello ')
    notify('item/agentMessage/delta', delta=prompt)
    if prompt == 'quota':
        notify('error', error={'message': 'usage limit reached'})
        continue
    if prompt == 'partial':
        sys.exit('unknown flag --stdio')
    if prompt == 'completed-item':
        notify('item/completed', item={'type': 'agentMessage', 'text': 'final'})
    for n in (1, 3):
        notify('thread/tokenUsage/updated', tokenUsage={
            'last': {'inputTokens': n, 'cachedInputTokens': 1, 'outputTokens': 2},
            'total': {'inputTokens': 100},
        })
    notify('account/rateLimits/updated', rateLimits={'primary': {'usedPercent': 30}})
    if prompt == 'failed':
        notify('turn/completed', turn={'status': 'failed', 'error': {'message': 'broken'}})
    elif prompt == 'interrupted':
        notify('turn/completed', turn={'status': 'interrupted'})
    else:
        notify('turn/completed', turn={'status': 'completed'})
"""

CLAUDE = r"""
send({'type': 'system', 'subtype': 'init', 'session_id': 'claude-id', 'model': 'claude-actual'})
for line in sys.stdin:
    user = json.loads(line)
    with open('messages', 'a') as log:
        print(line.strip(), file=log)
    prompt = user['message']['content']
    for rid, subtype in (('tool', 'can_use_tool'), ('other', 'missing')):
        request = {'subtype': subtype, 'tool_name': 'Bash', 'input': {'command': 'git push'},
                   'permission_suggestions': [{'type': 'addRules'}]}
        send({'type': 'control_request', 'request_id': rid, 'request': request})
        if prompt == 'started':
            sys.exit('unknown option --permission-prompt-tool')
        assert recv()['response']['request_id'] == rid
    send({'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'git push'}},
        {'type': 'text', 'text': 'draft'},
    ]}})
    if prompt == 'truncated':
        break
    result = {'type': 'result', 'result': prompt, 'session_id': 'claude-id',
              'usage': {'input_tokens': 10, 'output_tokens': 2}, 'total_cost_usd': 0.01}
    if prompt == 'error':
        result.update(is_error=True, result='bad input')
    if prompt == 'quota':
        result.update(is_error=True, result='quota exceeded')
    send(result)
"""


class RPCTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = self.root / "agent"
        self.session = Session()
        self.addAsyncCleanup(self.session.close)
        self.enterContext(patch("wranglr.providers.TIMEOUT", 3))

    def install(self, script, name="codex"):
        self.cli.write_text(f"#!{sys.executable}\n" + SCRIPT + script)
        self.cli.chmod(0o700)
        base = BUILTINS[name]
        return replace(base, command=(str(self.cli), *base.command[1:]),
                       rpc_command=(str(self.cli), *base.rpc_command[1:]))

    def log(self, name="messages"):
        return [json.loads(line) for line in (self.root / name).read_text().splitlines()]

    async def test_codex_upgrade_reuse_activity_metrics_and_model(self):
        provider = self.install(CODEX)
        actions, usage, models, metrics = [], [], [], []
        callbacks = {"activity": actions.append, "usage": usage.append, "model": models.append,
                     "metrics": metrics.append, "permit": AsyncMock(), "session": self.session}
        reply = await run_cli(provider, "first", self.root, requested_model="chosen", **callbacks)
        self.assertEqual("hello first", reply)
        self.assertIsInstance(self.session.connection, CodexRPCConnection)
        self.assertTrue(self.session.alive)
        self.assertEqual("new-thread", self.session.active_session_id)
        self.assertEqual(["… Thinking", "› Run · pytest", "✓ Run · pytest", "✎ Drafting response"], actions)
        self.assertEqual([{"rateLimits": {"primary": {"usedPercent": 30}}}], usage)
        self.assertEqual([{"input_tokens": 3, "cached_tokens": 1, "output_tokens": 2}], metrics)
        self.assertEqual(["actual-model"], models)
        self.assertEqual("final", await run_cli(provider, "completed-item", self.root,
                                                permission_mode="workspace", **callbacks))
        self.assertEqual(["actual-model", "actual-model"], models)
        self.assertEqual([["app-server", "--stdio"]], self.log("argv"))
        init, ready, thread, first, second = self.log()
        self.assertEqual({"name": "wranglr", "title": "Wranglr", "version": "0.1.0"}, init["params"]["clientInfo"])
        self.assertEqual({"jsonrpc": "2.0", "method": "initialized", "params": {}}, ready)
        self.assertEqual({"cwd": str(self.root), "sandbox": "workspace-write", "ephemeral": False,
                          "approvalPolicy": "untrusted", "model": "chosen"}, thread["params"])
        self.assertEqual({"cwd": str(self.root), "threadId": "new-thread", "approvalPolicy": "untrusted",
                          "input": [{"type": "text", "text": "first"}], "model": "chosen"}, first["params"])
        self.assertEqual("on-request", second["params"]["approvalPolicy"])
        await self.session.close()
        self.assertFalse(self.session.alive)
        self.assertEqual("", self.session.active_session_id)

    async def test_codex_ephemeral_and_resume(self):
        provider = self.install(CODEX)
        await run_cli(provider, "one", self.root, permission_mode="auto", permit=AsyncMock())
        self.assertTrue(self.log()[2]["params"]["ephemeral"])
        self.assertEqual("never", self.log()[3]["params"]["approvalPolicy"])
        self.session.session_id = "previous"
        await run_cli(provider, "two", self.root, session=self.session, permit=AsyncMock())
        self.assertEqual("thread/resume", self.log()[6]["method"])
        self.assertEqual("previous", self.log()[6]["params"]["threadId"])
        self.assertEqual("previous", self.session.active_session_id)

    async def test_codex_approval_decisions(self):
        provider = self.install(CODEX)
        provider = replace(provider, protocol="codex-rpc", command=provider.rpc_command)
        rejected = {"denied": {"rejection": "Declined in Wranglr"}}
        permissions = {"network": {"enabled": True}}
        for decision, v2, legacy, granted, scope in (
            (True, "accept", "approved", permissions, "turn"),
            ("always", "acceptForSession", "approved_for_session", permissions, "session"),
            (False, "decline", rejected, {}, "turn"),
            (None, "decline", rejected, {}, "turn"),
        ):
            with self.subTest(decision=decision):
                permit = AsyncMock(return_value=decision) if decision is not None else None
                self.assertEqual("hello approve", await run_cli(provider, "approve", self.root, permit=permit))
                replies = self.log()[-6:]
                self.assertEqual([{"decision": v2}, {"decision": v2}, {"permissions": granted, "scope": scope},
                                  {"decision": legacy}, {"decision": legacy}], [msg["result"] for msg in replies[:5]])
                self.assertEqual(-32601, replies[-1]["error"]["code"])
                self.assertTrue(all(msg["jsonrpc"] == "2.0" for msg in replies))
                if permit:
                    self.assertEqual(5, permit.await_count)
                    self.assertEqual("git push", permit.await_args_list[0].args[0].command)
                    self.assertEqual(("a.py",), permit.await_args_list[1].args[0].paths)

    async def test_codex_failures_never_return_partial_or_retry(self):
        provider = self.install(CODEX)
        for prompt, error, match in (
            ("failed", ProviderError, "broken"), ("interrupted", ProviderError, "interrupted"),
            ("rpc-error", ProviderError, "invalid request"), ("empty", ProviderError, "no text"),
            ("quota", QuotaExceeded, "usage limit"), ("partial", ProviderError, "unknown flag"),
        ):
            with self.subTest(prompt=prompt), self.assertRaisesRegex(error, match):
                await run_cli(provider, prompt, self.root, session=self.session, permit=AsyncMock())
            self.assertIsNone(self.session.connection)
        self.assertEqual([["app-server", "--stdio"]] * 6, self.log("argv"))

    async def test_claude_control_and_reuse(self):
        provider = self.install(CLAUDE, "claude")
        metrics, actions, models = [], [], []
        callbacks = {"session": self.session, "metrics": metrics.append, "activity": actions.append,
                     "model": models.append}
        for decision, result in (
            ("once", {"behavior": "allow", "updatedInput": {"command": "git push"}}),
            ("always", {"behavior": "allow", "updatedInput": {"command": "git push"},
                        "updatedPermissions": [{"type": "addRules"}]}),
            ("deny", {"behavior": "deny", "message": "Declined in Wranglr"}),
            (None, {"behavior": "deny", "message": "Declined in Wranglr"}),
        ):
            with self.subTest(decision=decision):
                permit = AsyncMock(return_value=decision) if decision else None
                self.assertEqual("answer", await run_cli(provider, "answer", self.root, permit=permit, **callbacks))
                user, response, unknown = self.log()[-3:]
                self.assertEqual({"type": "user", "message": {"role": "user", "content": "answer"}}, user)
                self.assertEqual({"type": "control_response", "response": {
                    "subtype": "success", "request_id": "tool", "response": result}}, response)
                self.assertEqual("error", unknown["response"]["subtype"])
                if permit:
                    self.assertEqual("execute", permit.await_args.args[0].kind)
        self.assertEqual([list(provider.rpc_command[1:])], self.log("argv"))
        self.assertIsInstance(self.session.connection, ClaudeRPCConnection)
        self.assertEqual("claude-id", self.session.active_session_id)
        self.assertEqual(["claude-actual"] * 4, models)
        self.assertEqual([{"input_tokens": 10, "output_tokens": 2, "cost_usd": 0.01}] * 4, metrics)
        self.assertEqual(["› Bash · git", "✎ Drafting response"] * 4, actions)

    async def test_claude_errors_and_quota(self):
        provider = self.install(CLAUDE, "claude")
        provider = replace(provider, protocol="claude-rpc", command=provider.rpc_command)
        for prompt, error, match in (("error", ProviderError, "bad input"),
                                     ("quota", QuotaExceeded, "usage limit"),
                                     ("truncated", ProviderError, "No final response")):
            with self.subTest(prompt=prompt), self.assertRaisesRegex(error, match):
                await run_cli(provider, prompt, self.root)

    async def test_rpc_output_limits(self):
        for name, script in (("codex", CODEX), ("claude", CLAUDE)):
            provider = self.install(script, name)
            with self.subTest(name=name), patch("wranglr.providers.MAX_OUTPUT", 1024):
                with self.assertRaisesRegex(ProviderError, "exceeded"):
                    await run_cli(provider, "x" * 2048, self.root, permit=AsyncMock(), session=self.session)
                self.assertIsNone(self.session.connection)

    async def test_no_retry_after_turn_or_control_request(self):
        for name, script in (("codex", CODEX), ("claude", CLAUDE)):
            provider = self.install(script, name)
            with self.subTest(name=name), self.assertRaisesRegex(ProviderError, "exited"):
                await run_cli(provider, "started", self.root, permit=AsyncMock())
            self.assertEqual(list(provider.rpc_command[1:]), self.log("argv")[-1])

    async def test_fallback_only_for_unsupported_cli_before_output(self):
        for name, flag, channel in (("codex", "unrecognized subcommand 'app-server'", "stderr"),
                                    ("claude", "unknown option '--permission-prompt-tool'", "stdout")):
            with self.subTest(name=name):
                provider = self.install(f"""
if 'app-server' in sys.argv or '--input-format' in sys.argv:
    print({flag!r}, file=sys.{channel})
    sys.exit(2)
send({{'type': 'result', 'result': sys.stdin.read(), 'session_id': 'jsonl-id'}})
""", name)
                metrics = []
                self.assertEqual("legacy", await run_cli(provider, "legacy", self.root, permit=AsyncMock(),
                                                         metrics=metrics.append))
                self.assertEqual([{}], metrics)
                self.assertEqual([list(provider.rpc_command[1:]), list(provider.command[1:])], self.log("argv")[-2:])
                self.assertEqual("normal", await run_cli(provider, "normal", self.root))
                self.assertEqual(list(provider.command[1:]), self.log("argv")[-1])
                explicit = replace(provider, command=provider.rpc_command, protocol=provider.rpc_protocol)
                with self.assertRaisesRegex(ProviderError, flag):
                    await run_cli(explicit, "no fallback", self.root)
        for script in ("sys.exit('authentication failed')", "sys.exit('invalid argument: configuration')",
                       "print('unknown flag --stdio', file=sys.stderr)"):
            provider = self.install(script)
            with self.subTest(script=script), self.assertRaises(ProviderError):
                await run_cli(provider, "no fallback", self.root, permit=AsyncMock())
            self.assertEqual(["app-server", "--stdio"], self.log("argv")[-1])

    async def test_headless_permission_error_and_ordinary_failures(self):
        for protocol, script in (
            ("plain", "sys.exit('Approval required')"),
            ("jsonl", "print('Permission required')"),
            ("jsonl", "send({'type':'result', 'is_error':True, 'result':'Waiting for user approval'})"),
            ("jsonl", "send({'event':'result', 'result':{'status':'WAITING'}})"),
        ):
            with self.subTest(protocol=protocol), self.assertRaises(PermissionPromptError):
                await run_cli(replace(self.install(script), protocol=protocol), "task", self.root)
        provider = self.install("sys.exit('make: Permission denied')")
        with self.assertRaises(ProviderError) as error:
            await run_cli(provider, "task", self.root)
        self.assertNotIsInstance(error.exception, PermissionPromptError)
        provider = self.install("send({'type':'result', 'result':'Approval required'})")
        self.assertEqual("Approval required", await run_cli(provider, "task", self.root))

    async def test_rpc_tolerates_stray_non_json_lines_and_detects_permission_fallback(self):
        # Codex & Claude RPC survive stray non-JSON startup/interleaved lines.
        noisy_codex = "print('Codex CLI notice: update available', flush=True)\n" + CODEX
        provider = self.install(noisy_codex, "codex")
        self.assertEqual("hello ok", await run_cli(provider, "ok", self.root, permit=AsyncMock()))

        noisy_claude = "print('Starting Claude runtime...', flush=True)\n" + CLAUDE
        claude_prov = self.install(noisy_claude, "claude")
        self.assertEqual("ok", await run_cli(claude_prov, "ok", self.root, permit=AsyncMock()))

        # Runaway non-JSON stdout fails fast with readable output instead of hanging.
        flood = self.install("for i in range(80): print(f'noise {i}', flush=True)", "codex")
        with self.assertRaisesRegex(ProviderError, "noise"):
            await run_cli(flood, "ok", self.root, permit=AsyncMock())

        # Interactive permission prompt printed on RPC stdout triggers PermissionPromptError.
        prompt_rpc = self.install("print('Approval required', flush=True)\nsys.exit(1)", "codex")
        with self.assertRaises(PermissionPromptError):
            await run_cli(prompt_rpc, "ok", self.root, permit=AsyncMock())


class PermissionTests(unittest.TestCase):
    def test_normalize_codex_requests(self):
        command = parse_codex_approval("execCommandApproval", {"command": ["git", "push"], "cwd": "/repo"})
        self.assertEqual(("execute", "git push", ("/repo",)), (command.kind, command.command, command.paths))
        edit = parse_codex_approval("applyPatchApproval", {"fileChanges": {"a": {}, "b": {}}, "reason": "fix"})
        self.assertEqual(("a", "b"), edit.paths)
        self.assertIn("fix", edit.detail)
        grant = parse_codex_approval("item/permissions/requestApproval", {"permissions": {"fileSystem": {
            "read": ["/src"], "write": ["/tmp"],
        }}})
        self.assertEqual(("/src", "/tmp"), grant.paths)
        self.assertFalse(PermissionRequest("Tool").can_suspend)

    def test_normalize_claude_tools(self):
        for kind, tools in (("execute", ("Bash", "Shell")), ("edit", ("Edit", "Write", "MultiEdit", "NotebookEdit")),
                            ("read", ("Read", "Glob", "Grep", "LS")), ("fetch", ("WebFetch", "WebSearch"))):
            for tool in tools:
                with self.subTest(tool=tool):
                    request = parse_claude_permission({"tool_name": tool, "input": {"file_path": "/repo/a"}})
                    self.assertEqual(kind, request.kind)
                    self.assertEqual(("/repo/a",), request.paths)
        bash = parse_claude_permission({"tool_name": "Bash", "input": {"command": "pytest", "description": "test"}})
        self.assertEqual("pytest", bash.command)
        self.assertIn("test", bash.detail)
        fetch = parse_claude_permission({"tool_name": "WebFetch", "input": {"url": "https://example.test"}})
        self.assertIn("https://example.test", fetch.detail)

    def test_prompt_detection(self):
        for message in ("WAITING FOR INPUT", "Open agy in this project", "Approval required", "requires approval",
                        "Permission required", "Tool permission", "waiting for user approval", "Interactive approval",
                        "requires confirmation", "cannot prompt in non-interactive mode", "Trust this directory?",
                        "Press y to continue", "Approve this action?"):
            with self.subTest(message=message):
                self.assertTrue(needs_interactive_permission(message))
        for message in ("", "make: Permission denied", "OSError: operation not permitted", "test failed",
                        "write permission required to build", "trust store directory missing",
                        "waiting for build to finish", "command failed", "directory not found", "authentication required"):
            with self.subTest(message=message):
                self.assertFalse(needs_interactive_permission(message))

    def test_token_usage_last_and_total(self):
        event = {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {
            "last": {"inputTokens": 1}, "total": {"inputTokens": 9, "outputTokens": 5},
        }}}
        self.assertEqual({"input_tokens": 1}, parse_event(event))
        del event["params"]["tokenUsage"]["last"]
        self.assertEqual({"input_tokens": 9, "output_tokens": 5}, parse_event(event))

    def test_interactive_argv_and_reusability(self):
        codex, claude, agy = (BUILTINS[name] for name in ("codex", "claude", "agy"))
        cwd = Path("/repo dir")
        self.assertEqual(("codex", "-C", str(cwd)), interactive_argv(codex, cwd))
        self.assertEqual(("codex", "resume", "id", "--model", "m"),
                         interactive_argv(codex, cwd, session_id="id", model="m"))
        self.assertEqual(("claude",), interactive_argv(claude, cwd))
        self.assertEqual(("claude", "--resume", "id", "--model", "m"),
                         interactive_argv(claude, cwd, session_id="id", model="m"))
        self.assertEqual(("agy",), interactive_argv(agy, cwd, session_id="id", model="m"))
        custom = Provider("Custom", ("agent", "ask"))
        self.assertEqual(("agent",), interactive_argv(custom, cwd))
        custom = replace(custom, interactive_command=("agent", "--dir={cwd}", "{session}"))
        self.assertEqual(("agent", "--dir=/repo dir", "id"), interactive_argv(custom, cwd, session_id="id"))
        self.assertEqual((), interactive_argv(Provider("Remote", protocol="openai"), cwd))
        for protocol in ("codex-rpc", "claude-rpc"):
            provider = replace(custom, protocol=protocol)
            self.assertTrue(provider.reusable("auto"))
            self.assertFalse(provider.reusable("off"))
        self.assertFalse(replace(codex, protocol="codex-rpc").reusable("auto"))
        self.assertTrue(replace(codex, protocol="codex-rpc").reusable("disk"))

    def test_discover_builtin_overrides_and_custom_protocols(self):
        config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "providers.toml"
        config.write_text("""
[providers.claude]
model = "opus"
[providers.my_codex]
protocol = "codex-rpc"
command = ["/bin/echo", "app-server"]
interactive_command = ["/bin/echo", "{session}"]
[providers.my_claude]
protocol = "claude-rpc"
command = ["/bin/echo", "--print"]
""")
        with patch("wranglr.providers.executable", side_effect=lambda name: "/opt/" + name):
            found = discover(config)
        self.assertEqual(("/opt/codex", "app-server", "--stdio"), found["codex"].rpc_command)
        self.assertEqual(("/opt/agy",), found["agy"].interactive_command)
        self.assertEqual(("/opt/claude",), found["claude"].interactive_command)
        self.assertEqual(("--model", "opus"), found["claude"].rpc_command[-2:])
        self.assertEqual("jsonl", found["codex"].protocol)
        self.assertEqual("jsonl", found["claude"].protocol)
        self.assertEqual(("/bin/echo", "id"),
                         interactive_argv(found["my_codex"], config.parent, session_id="id"))
        self.assertEqual("claude-rpc", found["my_claude"].protocol)
        for protocol in ("codex-rpc", "claude-rpc"):
            config.write_text(f'builtins=false\n[providers.test]\nprotocol="{protocol}"\n'
                              'command=["/bin/echo", "{prompt}"]\n')
            with self.subTest(protocol=protocol), self.assertRaisesRegex(ValueError, "prompt"):
                discover(config)
