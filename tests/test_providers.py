import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wranglr.providers import Provider, ProviderError, QuotaExceeded, discover, executable, run_cli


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
            "import time,os; open('pid','w').write(str(os.getpid())); time.sleep(20)"))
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
        with patch("wranglr.providers.TIMEOUT", 0.1), self.assertRaisesRegex(ProviderError, "timed out"):
            await run_cli(Provider("delay", ("/bin/sleep", "5")), "", self.root)
        noisy = Provider("noisy", (sys.executable, "-c", "print('x' * 3000000)"))
        async with asyncio.timeout(3):
            with self.assertRaisesRegex(ProviderError, "2 MiB"):
                await run_cli(noisy, "", self.root)

    def agy(self, *events):
        binary = self.root / "agy"
        stream = "\n".join(map(json.dumps, events))
        binary.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
assert '--sandbox' in sys.argv and '--disable-slash-commands' in sys.argv
assert '--print' not in sys.argv and '--dangerously-skip-permissions' not in sys.argv
for flag in ('--input-format', '--output-format'):
    assert sys.argv[sys.argv.index(flag)+1] == 'stream-json'
Path('request.json').write_text(sys.stdin.read())
print({stream!r})
""")
        binary.chmod(0o700)
        with patch("wranglr.providers.executable", return_value=str(binary)):
            return discover(self.root / "providers.toml")["agy"]

    async def test_agy_prompt_and_final_result(self):
        plan = '{"tasks":[["codex","Index","Read only"]]}'
        provider = self.agy(
            {"event": "init", "init": {}},
            {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "working"}},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE",
             "tool_info": {"name": "run_command", "parameters": {"CommandLine": "echo secret"}, "output": "private"}}},
            {"event": "result", "result": {"status": "SUCCESS", "response": plan + "\n"}},
        )
        prompt = 'Review "index"\n' + 'ä' * 70000
        actions = []
        self.assertEqual(await run_cli(provider, prompt, self.root, activity=actions.append), plan)
        self.assertEqual(actions, ["✓ Run command"])
        self.assertEqual(json.loads((self.root / "request.json").read_text()),
                         {"event": "user", "message": {"content": prompt}})

    async def test_agy_failed_or_truncated_result_never_returns_partial_text(self):
        partial = {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "draft"}}
        with self.assertRaisesRegex(ProviderError, "No final response"):
            await run_cli(self.agy(partial), "check", self.root)
        for error, kind, hint in [
            ("Authentication required", ProviderError, "agy login"),
            ("Failed to initialize sandbox", ProviderError, "agy --sandbox"),
            ("Individual quota reached", QuotaExceeded, "usage limit"),
        ]:
            result = {"event": "result", "result": {"status": "ERROR", "response": "partial", "error": error}}
            with self.subTest(error=error), self.assertRaisesRegex(kind, hint):
                await run_cli(self.agy(partial, result), "check", self.root)
