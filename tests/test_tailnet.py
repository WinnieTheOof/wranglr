"""Tests for OpenAI-compatible HTTP/HTTPS inference adapter and Tailscale tailnet discovery."""

import asyncio
import http.server
import json
import os
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wranglr import auth, openai_http, tailnet
from wranglr.control import Controller
from wranglr.engine import Engine
from wranglr.providers import Provider, ProviderError, Session, discover, run_cli
from wranglr.state import Project, Store, Turn


class _MockInferenceHandler(http.server.BaseHTTPRequestHandler):
    log: list[dict] = []
    mode: str = "stream"  # "stream", "json", "502", "ollama_tags"

    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.mode == "502":
            self.send_response(502)
            self.end_headers()
            return
        if self.mode == "401":
            self.send_response(401)
            self.end_headers()
            return
        if self.path == "/v1/models" and self.mode == "empty_models":
            body = json.dumps({"object": "list", "data": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/v1/models" and self.mode != "ollama_tags":
            body = json.dumps({"data": [{"id": "qwen2.5-coder:32b"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/tags" and self.mode != "empty_models":
            body = json.dumps({"models": [{"name": "llama3.3:70b"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length else b"{}"
        if self.mode == "502":
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = json.loads(raw_body.decode())
        self.__class__.log.append({"path": self.path, "auth": self.headers.get("Authorization"), "payload": payload})
        messages = payload.get("messages", [])
        last_user = messages[-1]["content"] if messages else ""
        reply_text = f"GPU[{payload.get('model')}]:{len(messages)}:{last_user[:40]}"

        if self.mode == "json":
            body = json.dumps({
                "model": payload.get("model", "gpu-model"),
                "choices": [{"message": {"role": "assistant", "content": reply_text}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 35,
                          "prompt_tokens_details": {"cached_tokens": 40}},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        half = len(reply_text) // 2
        events = [
            {"model": payload.get("model", "gpu-model"), "choices": [{"delta": {"content": reply_text[:half]}}]},
            {"model": payload.get("model", "gpu-model"), "choices": [{"delta": {"content": reply_text[half:]}}]},
            {"model": payload.get("model", "gpu-model"), "choices": [],
             "usage": {"prompt_tokens": 200, "completion_tokens": 50,
                       "prompt_tokens_details": {"cached_tokens": 80}}},
        ]
        for ev in events:
            self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class TailnetInferenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _MockInferenceHandler.log = []
        _MockInferenceHandler.mode = "stream"
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockInferenceHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 2.0)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f"http://127.0.0.1:{self.port}/v1"

    async def test_openai_streaming_model_autodetect_metrics_and_session_reuse(self):
        cfg = self.root / "providers.toml"
        cfg.write_text(f'''builtins = false
[providers.nalle]
label = "Nalle GPU"
protocol = "openai"
endpoint = "{self.endpoint}"
api_key_env = "NALLE_KEY"
''')
        with patch.dict(os.environ, {"NALLE_KEY": "secret-token"}):
            providers = discover(cfg)
            prov = providers["nalle"]
            self.assertTrue(prov.installed)
            self.assertEqual(0.0, prov.input_price)
            self.assertEqual(0.0, prov.output_price)
            self.assertTrue(prov.reusable("auto"))

            seen_models, seen_metrics, acts = [], [], []
            sess = Session()
            r1 = await run_cli(prov, "First check", self.root, activity=acts.append,
                               model=seen_models.append, metrics=seen_metrics.append, session=sess)
            self.assertIn("GPU[qwen2.5-coder:32b]:1:First check", r1)
            self.assertEqual(["qwen2.5-coder:32b"], seen_models)
            self.assertEqual([{"input_tokens": 200, "output_tokens": 50, "cached_tokens": 80}], seen_metrics)
            self.assertEqual("Bearer secret-token", _MockInferenceHandler.log[-1]["auth"])
            self.assertTrue(sess.alive)

            # Second turn on the same session retains prior user+assistant messages (3 messages total).
            r2 = await run_cli(prov, "Follow up", self.root, session=sess)
            self.assertIn("GPU[qwen2.5-coder:32b]:3:Follow up", r2)
            await sess.close()
            self.assertFalse(sess.alive)

    async def test_non_streaming_json_ollama_tags_and_502_hint(self):
        _MockInferenceHandler.mode = "ollama_tags"
        models = openai_http.list_models(self.endpoint)
        self.assertEqual(["llama3.3:70b"], models)

        _MockInferenceHandler.mode = "json"
        prov = Provider("Nalle", (), "openai", "llama3.3:70b", endpoint=self.endpoint)
        seen_metrics = []
        reply = await run_cli(prov, "Hello", self.root, metrics=seen_metrics.append)
        self.assertIn("GPU[llama3.3:70b]:1:Hello", reply)
        self.assertEqual(120, seen_metrics[0]["input_tokens"])
        self.assertEqual(40, seen_metrics[0]["cached_tokens"])

        _MockInferenceHandler.mode = "empty_models"
        self.assertEqual([], openai_http.list_models(self.endpoint))
        empty_prov = Provider("Nalle", (), "openai", "", endpoint=self.endpoint)
        with self.assertRaisesRegex(ProviderError, "no model is currently loaded"):
            await run_cli(empty_prov, "Hello", self.root)

        _MockInferenceHandler.mode = "502"
        with self.assertRaisesRegex(ProviderError, "HTTP 502 Bad Gateway"):
            await run_cli(prov, "Hello", self.root)

    async def test_orchestrator_delegates_to_tailnet_gpu_worker_and_hot_add(self):
        store = Store(self.root / "state")
        self.addCleanup(store.close)
        repo = self.root / "repo"
        repo.mkdir()
        config_path = self.root / "providers.toml"

        # Lead is a local fake script that delegates to @nalle!
        lead_script = self.root / "lead_cli"
        lead_script.write_text("""#!/usr/bin/env python3
import json, sys
prompt = sys.stdin.read()
data = json.loads(prompt.splitlines()[-1])
if not data.get("workers"):
    assert "Inference-only remote endpoints" in prompt and "nalle" in prompt
    print(json.dumps({"tasks": [["nalle", "GPU analysis", "Analyze this function: def add(a,b): return a+b"]]}))
else:
    print("Orchestrated result: " + data["workers"][0]["report"])
""")
        lead_script.chmod(0o700)
        providers = {"lead": Provider("Lead", (str(lead_script),), "plain")}
        engine = Engine(providers, lambda p, t: store.save(p, t), AsyncMock(return_value=True))
        project = Project(repo, "lead")
        store.visit(project)
        notices = []
        ctrl = Controller(engine, store, notify=notices.append, config_path=config_path)
        self.addAsyncCleanup(ctrl.close)

        # Hot-add @nalle via /tailnet add without restarting Wranglr.
        ctrl.submit(project, f"/tailnet add nalle {self.endpoint} qwen2.5-coder:32b")
        self.assertIn("nalle", engine.available)
        self.assertIn("nalle", project.slots)
        self.assertIn("[providers.nalle]", config_path.read_text())

        # Orchestrate a task to @nalle!
        ctrl.submit(project, "Have @nalle analyze add()")
        async with asyncio.timeout(5):
            while ctrl.tasks:
                await asyncio.sleep(0.01)

        turn = project.turns[-1]
        self.assertEqual("done", turn.status, turn.reply)
        self.assertEqual("nalle", turn.jobs[0].provider)
        self.assertIn("GPU[qwen2.5-coder:32b]", turn.reply)
        self.assertTrue(turn.jobs[0].calls)
        self.assertEqual(200, turn.jobs[0].calls[0]["input_tokens"])

    async def test_orchestrator_delegates_specific_local_model_over_http(self):
        store = Store(self.root / "state-multi")
        self.addCleanup(store.close)
        repo = self.root / "repo-multi"
        repo.mkdir()
        mdir = self.root / "models"
        mdir.mkdir()
        (mdir / "qwen2.5-coder.gguf").write_bytes(b"q")
        (mdir / "glimmer.gguf").write_bytes(b"g")

        lead_script = self.root / "lead_multi"
        lead_script.write_text("""#!/usr/bin/env python3
import json, sys
prompt = sys.stdin.read()
data = json.loads(prompt.splitlines()[-1])
if not data.get("workers"):
    assert "Local models by provider:" in prompt and "glimmer" in prompt
    print(json.dumps({"tasks": [{"provider": "nalle", "model": "glimmer", "title": "Glimmer pass", "task": "Check this"}]}))
else:
    print("Picked: " + data["workers"][0]["report"])
""")
        lead_script.chmod(0o700)
        providers = {
            "lead": Provider("Lead", (str(lead_script),), "plain"),
            "nalle": Provider("Nalle", (), "openai", "", endpoint=self.endpoint, key="nalle", models_dir=str(mdir)),
        }
        engine = Engine(providers, lambda p, t: store.save(p, t), AsyncMock(return_value=True))
        project = Project(repo, "lead", roster={"nalle": 1})
        store.visit(project)
        ctrl = Controller(engine, store, config_path=self.root / "providers.toml", auth_path=self.root / "auth.json")
        self.addAsyncCleanup(ctrl.close)

        with patch("wranglr.auth.default_auth_path", return_value=self.root / "auth.json"):
            ctrl.submit(project, "Pick best local model")
            async with asyncio.timeout(5):
                while ctrl.tasks:
                    await asyncio.sleep(0.01)

        turn = project.turns[-1]
        self.assertEqual("done", turn.status, turn.reply)
        self.assertIn("GPU[glimmer]", turn.reply)
        self.assertEqual("glimmer", turn.jobs[0].model)

    def test_tailnet_probe_and_describe_scan(self):
        peer = tailnet.TailnetPeer("Nalle", "127.0.0.1", ("127.0.0.1",), "windows", True)
        hit = tailnet.probe_route(peer, "http", self.port, "ollama", timeout=2.0)
        self.assertIsNotNone(hit)
        self.assertEqual("ready", hit.status)
        self.assertEqual(("qwen2.5-coder:32b",), hit.models)

        _MockInferenceHandler.mode = "401"
        auth = tailnet.probe_route(peer, "http", self.port, "strata", timeout=2.0)
        self.assertIsNotNone(auth)
        self.assertEqual("auth_required", auth.status)

        _MockInferenceHandler.mode = "502"
        down = tailnet.probe_route(peer, "http", self.port, "strata", timeout=2.0)
        self.assertIsNotNone(down)
        self.assertEqual("backend_down", down.status)

        text = tailnet.describe_scan([peer], [hit, auth, down])
        self.assertIn("Ready inference servers:", text)
        self.assertIn("/connect nalle", text)
        self.assertIn("<API_KEY_OR_ENV>", text)
        self.assertIn("qwen2.5-coder:32b", text)
        self.assertIn("HTTP 502", text)

    def test_endpoint_validation_rejects_unsafe_urls(self):
        for bad in ("file:///etc/passwd", "ftp://host/v1", "http://user:pass@host/v1", "not-a-url", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                openai_http.validate_endpoint(bad)

    async def test_connect_disconnect_and_private_auth_store(self):
        store = Store(self.root / "state")
        self.addCleanup(store.close)
        repo = self.root / "repo2"
        repo.mkdir()
        config_path = self.root / "providers.toml"
        auth_path = self.root / "auth.json"
        providers = {"codex": Provider("Codex", ("fake",), "plain")}
        engine = Engine(providers, lambda p, t: store.save(p, t), AsyncMock(return_value=True))
        project = Project(repo, "codex")
        store.visit(project)
        panels, notices = [], []
        ctrl = Controller(engine, store, panel=lambda t, b: panels.append((t, b)),
                          notify=notices.append, config_path=config_path, auth_path=auth_path)
        self.addAsyncCleanup(ctrl.close)

        ctrl.submit(project, "/connect")
        self.assertEqual("Connect inference", panels[-1][0])
        self.assertIn("openrouter", panels[-1][1])

        secret = "sk-test-never-in-providers-toml"
        ctrl.submit(project, f"/connect nalle {self.endpoint} - {secret}")
        self.assertIn("nalle", engine.available)
        self.assertNotIn(secret, config_path.read_text())
        self.assertEqual(secret, auth.get_key("nalle", auth_path=auth_path))
        self.assertEqual(0o600, auth_path.stat().st_mode & 0o777)

        # Using the saved key works automatically through run_cli with patched default_auth_path.
        with patch("wranglr.auth.default_auth_path", return_value=auth_path):
            reply = await run_cli(engine.providers["nalle"], "Ping Strata", repo)
        self.assertIn("GPU[qwen2.5-coder:32b]", reply)
        self.assertEqual(f"Bearer {secret}", _MockInferenceHandler.log[-1]["auth"])

        ctrl.submit(project, "/disconnect nalle")
        self.assertNotIn("nalle", engine.available)
        self.assertFalse(auth.has_key("nalle", auth_path=auth_path))
        self.assertNotIn("[providers.nalle]", config_path.read_text())

    def test_openai_http_json_ndjson_sse_and_error_robustness(self):
        # NDJSON response (Ollama-style line-delimited JSON without SSE `data:` prefix).
        ndjson = (
            '{"model":"llama3","message":{"content":"Hello "}}\n'
            '{"model":"llama3","message":{"content":"world"},"eval_count":12,"prompt_eval_count":5}\n'
        )
        text, metrics, model = openai_http._parse_json_or_ndjson(ndjson)
        self.assertEqual("Hello world", text)
        self.assertEqual("llama3", model)
        self.assertEqual({"input_tokens": 5, "output_tokens": 12}, metrics)

        # Structured error JSON and list-of-parts content.
        parts_json = '{"model":"m","choices":[{"message":{"content":[{"type":"text","text":"Hi"},{"type":"text","text":"!"}]}}]}'
        self.assertEqual(("Hi!", {}, "m"), openai_http._parse_json_or_ndjson(parts_json))
        with self.assertRaisesRegex(ValueError, "context length exceeded"):
            openai_http._parse_json_or_ndjson('{"error":{"message":"context length exceeded"}}')

        # Non-JSON HTML/plain body surfaces clear contextual error instead of raw JSONDecodeError.
        with self.assertRaisesRegex(ValueError, "Inference server returned invalid JSON: <html>502"):
            openai_http._parse_json_or_ndjson("<html>502 Bad Gateway</html>")

        # SSE with `event:` header before `data:` and multi-line `data:` frame (without text/event-stream CT).
        sse_lines = [
            b"event: message\n",
            b'data: {"choices":[{"delta":\n',
            b'data: {"content":"chunk1"}}]}\n',
            b"\n",
            b'data: {"choices":[{"delta":{"content":" chunk2"}}]}\n',
            b"data: [DONE]\n",
            b"",
        ]

        class FakeSSEResp:
            status = 200
            def __init__(self, lines):
                self._it = iter(lines)
            def getheader(self, _name):
                return "application/octet-stream"
            def readline(self, _n=-1):
                return next(self._it, b"")

        class FakeConn:
            def __init__(self, *_a, **_kw):
                self.sock = None
            def connect(self): pass
            def request(self, *_a, **_kw): pass
            def getresponse(self): return FakeSSEResp(sse_lines)
            def close(self): pass

        with patch("http.client.HTTPConnection", FakeConn):
            reply, _, _ = openai_http._post_chat(
                "http://local.test:47832/v1/chat/completions",
                {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                "", timeout=5, max_output=65536, on_progress=lambda _: None, cancel_state={},
            )
        self.assertEqual("chunk1 chunk2", reply)

        # In-stream SSE error event surfaces real error instead of empty-response error.
        err_lines = [b'data: {"error":{"message":"model unloaded"}}\n', b"data: [DONE]\n", b""]
        class FakeErrConn(FakeConn):
            def getresponse(self): return FakeSSEResp(err_lines)
        with patch("http.client.HTTPConnection", FakeErrConn):
            with self.assertRaisesRegex(ValueError, "model unloaded"):
                openai_http._post_chat(
                    "http://local.test:47832/v1/chat/completions",
                    {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                    "", timeout=5, max_output=65536, on_progress=lambda _: None, cancel_state={},
                )


if __name__ == "__main__":
    unittest.main()
