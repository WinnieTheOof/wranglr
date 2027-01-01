"""Tests for local model discovery, folder scanning, switching, and orchestrator selection."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wranglr import local_models, repo_config, tailnet
from wranglr.control import Controller, suggest_commands
from wranglr.engine import Engine, parse_plan, routing
from wranglr.providers import Provider, ProviderError, discover
from wranglr.state import Job, Project, Store


class LocalModelsUnitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_scan_models_dir_handles_gguf_shards_folders_and_ignores_junk(self):
        mdir = self.root / "models"
        mdir.mkdir()
        (mdir / "Qwen4-35B-A3B-Q4_K_M-00002-of-00003.gguf").write_bytes(b"2")
        (mdir / "Qwen4-35B-A3B-Q4_K_M-00001-of-00003.gguf").write_bytes(b"1")
        (mdir / "inkling-2-mini.gguf").write_bytes(b"x")
        glimmer_dir = mdir / "muse-glimmer-1.5"
        glimmer_dir.mkdir()
        (glimmer_dir / "config.json").write_text("{}")
        (mdir / ".DS_Store").write_bytes(b"junk")
        (mdir / "half-download.gguf.part").write_bytes(b"partial")
        (mdir / "README.md").write_text("notes")

        entries = local_models.scan_models_dir(str(mdir))
        ids = [e.id for e in entries]
        self.assertEqual(["inkling-2-mini", "muse-glimmer-1.5", "Qwen4-35B-A3B-Q4_K_M"], ids)

        catalog = local_models.ModelCatalog(entries=tuple(entries), loaded=("Qwen4-35B-A3B-Q4_K_M",))
        qwen = catalog.resolve("qwen")
        self.assertIsNotNone(qwen)
        self.assertEqual("Qwen4-35B-A3B-Q4_K_M", qwen.id)
        self.assertTrue(qwen.path.endswith("00001-of-00003.gguf"))

        glimmer = catalog.resolve("glimmer")
        self.assertIsNotNone(glimmer)
        self.assertEqual("muse-glimmer-1.5", glimmer.id)
        self.assertEqual(str(glimmer_dir), glimmer.path)

        inkling = catalog.resolve("inkling")
        self.assertIsNotNone(inkling)
        self.assertEqual("inkling-2-mini", inkling.id)

        summary = catalog.prompt_summary()
        self.assertEqual(
            {"loaded": ["Qwen4-35B-A3B-Q4_K_M"], "available": ["inkling-2-mini", "muse-glimmer-1.5", "Qwen4-35B-A3B-Q4_K_M"]},
            summary,
        )

    def test_parse_model_listing_supports_plain_windows_posix_and_json(self):
        posix = local_models.parse_model_listing(
            "qwen3.gguf\ninkling-2-mini.gguf\nmuse-glimmer-1.5/\nnotes.txt\n",
            base_dir="/mnt/models",
        )
        self.assertEqual(["qwen3", "inkling-2-mini", "muse-glimmer-1.5"], [e.id for e in posix])
        self.assertEqual("/mnt/models/qwen3.gguf", posix[0].path)

        win = local_models.parse_model_listing(
            "glimmer.gguf\r\ninkling.gguf\r\n",
            base_dir=r"D:\Models",
        )
        self.assertEqual(r"D:\Models\glimmer.gguf", win[0].path)

        from_json = local_models.parse_model_listing(
            json.dumps({"models": [{"id": "glimmer", "path": "glimmer.gguf"}, "inkling"]}),
            base_dir="/models",
        )
        self.assertEqual(["glimmer", "inkling"], [e.id for e in from_json])
        self.assertEqual("/models/glimmer.gguf", from_json[0].path)

    def test_validate_model_id_and_path_reject_injection(self):
        for bad in ("", "   ", "-rf", "qwen;rm -rf /", "a$(id)", "a`id`", "a|b", "a\nb", "a'b", 'a"b'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                local_models.validate_model_id(bad)
            with self.subTest(bad_path=bad), self.assertRaises(ValueError):
                local_models.validate_model_path(bad)
        self.assertEqual("qwen2.5-coder:32b", local_models.validate_model_id("qwen2.5-coder:32b"))
        self.assertEqual(r"D:\Models\muse-glimmer-1.5.gguf", local_models.validate_model_path(r"D:\Models\muse-glimmer-1.5.gguf"))

    def test_discover_and_save_provider_preserve_model_fields(self):
        cfg = self.root / "providers.toml"
        tailnet.save_provider(
            cfg,
            "nalle",
            "http://nalle.local:47832/v1",
            label="Nalle",
            model="qwen",
            models=["qwen", "inkling", "glimmer"],
            models_dir="/models",
            models_command=["ssh", "nalle", "ls", "-1", "/models"],
            switch_command=["ssh", "nalle", "strata", "load", "{model_path}"],
        )
        providers = discover(cfg)
        nalle = providers["nalle"]
        self.assertEqual(("qwen", "inkling", "glimmer"), nalle.models)
        self.assertEqual("/models", nalle.models_dir)
        self.assertEqual(("ssh", "nalle", "ls", "-1", "/models"), nalle.models_command)
        self.assertEqual(("ssh", "nalle", "strata", "load", "{model_path}"), nalle.switch_command)

        # Updating only the default model preserves folder/scan/switch settings.
        tailnet.save_provider(cfg, "nalle", "http://nalle.local:47832/v1", label="Nalle", model="glimmer")
        updated = discover(cfg)["nalle"]
        self.assertEqual("glimmer", updated.model)
        self.assertEqual("/models", updated.models_dir)
        self.assertEqual(("ssh", "nalle", "strata", "load", "{model_path}"), updated.switch_command)

        # Missing {model}/{model_path} in switch_command is rejected.
        bad_cfg = self.root / "bad.toml"
        bad_cfg.write_text('''builtins = false
[providers.nalle]
protocol = "openai"
endpoint = "http://127.0.0.1:47832/v1"
switch_command = ["echo", "fixed"]
''')
        with self.assertRaisesRegex(ValueError, "switch_command"):
            discover(bad_cfg)

    def test_parse_plan_and_job_load_model_selection(self):
        prompt = routing(
            {"nalle": 1},
            2,
            inference_only=("nalle",),
            local_model_map={"nalle": {"loaded": ["qwen"], "available": ["qwen", "inkling", "glimmer"]}},
        )
        self.assertIn("Local models by provider:", prompt)
        self.assertIn("glimmer", prompt)

        jobs = parse_plan(
            json.dumps({
                "tasks": [
                    {"provider": "nalle", "model": "glimmer", "title": "Code review", "task": "Inspect auth.py"},
                ]
            }),
            {"nalle": 1},
            2,
        )
        self.assertEqual(1, len(jobs))
        self.assertEqual("glimmer", jobs[0].requested_model)
        self.assertEqual("glimmer", jobs[0].model)

        # Backwards-compatible Job.load without requested_model key.
        loaded = Job.load({"provider": "nalle", "title": "Old", "task": "Hi", "model": "qwen"})
        self.assertEqual("qwen", loaded.model)
        self.assertEqual("", loaded.requested_model)

        with self.assertRaises(ProviderError):
            parse_plan(
                json.dumps({"tasks": [{"provider": "nalle", "model": "bad;rm", "title": "Bad", "task": "x"}]}),
                {"nalle": 1},
                2,
            )

    async def test_ensure_model_skips_if_loaded_and_switches_via_command(self):
        mdir = self.root / "models"
        mdir.mkdir()
        (mdir / "qwen4.gguf").write_bytes(b"q")
        (mdir / "muse-glimmer-1.5.gguf").write_bytes(b"g")

        state_file = self.root / "strata_state.json"
        state_file.write_text(json.dumps({"loaded": ["qwen4"], "calls": []}))
        switcher = self.root / "switch.py"
        switcher.write_text(f"""import json, sys
state_path = {str(state_file)!r}
model_id, model_path = sys.argv[1], sys.argv[2]
state = json.loads(open(state_path).read())
state["calls"].append([model_id, model_path])
# Simulate Strata registering a slightly different internal API model ID.
state["loaded"] = ["strata:" + model_id]
open(state_path, "w").write(json.dumps(state))
""")

        prov = Provider(
            "Nalle", (), "openai", "",
            endpoint="http://nalle.local:47832/v1",
            key="nalle",
            models_dir=str(mdir),
            switch_command=(sys.executable, str(switcher), "{model}", "{model_path}"),
        )

        def fake_list_models(endpoint, *, api_key="", timeout=4.0):
            return json.loads(state_file.read_text())["loaded"]

        acts = []
        with patch("wranglr.openai_http.list_models", side_effect=fake_list_models):
            # Already loaded: zero switch calls.
            chosen = await local_models.ensure_model(prov, "qwen4", provider_key="nalle", activity=acts.append)
            self.assertEqual("qwen4", chosen)
            self.assertEqual([], json.loads(state_file.read_text())["calls"])

            # Different model: resolves fuzzy 'glimmer' -> runs switch_command -> returns Strata live ID.
            chosen2 = await local_models.ensure_model(
                prov, "glimmer", provider_key="nalle", activity=acts.append, poll_interval=0.01
            )
            self.assertEqual("strata:muse-glimmer-1.5", chosen2)
            calls = json.loads(state_file.read_text())["calls"]
            self.assertEqual(1, len(calls))
            self.assertEqual("muse-glimmer-1.5", calls[0][0])
            self.assertEqual(str(mdir / "muse-glimmer-1.5.gguf"), calls[0][1])
            self.assertTrue(any("Switching model → muse-glimmer-1.5" in a for a in acts))

    async def test_orchestrator_selects_local_models_and_isolates_sessions_on_switch(self):
        mdir = self.root / "models"
        mdir.mkdir()
        (mdir / "qwen4.gguf").write_bytes(b"q")
        (mdir / "inkling-2-mini.gguf").write_bytes(b"i")
        (mdir / "muse-glimmer-1.5.gguf").write_bytes(b"g")

        state_file = self.root / "strata_state.json"
        state_file.write_text(json.dumps({"loaded": ["qwen4"], "switches": []}))
        switcher = self.root / "switch.py"
        switcher.write_text(f"""import json, sys
p = {str(state_file)!r}
st = json.loads(open(p).read())
st["switches"].append(sys.argv[1])
st["loaded"] = [sys.argv[1]]
open(p, "w").write(json.dumps(st))
""")

        lead_script = self.root / "lead_cli"
        lead_script.write_text("""#!/usr/bin/env python3
import json, sys
prompt = sys.stdin.read()
data = json.loads(prompt.splitlines()[-1])
workers = data.get("workers") or []
if not workers:
    assert "Local models by provider:" in prompt
    assert "muse-glimmer-1.5" in prompt and "inkling-2-mini" in prompt
    print(json.dumps({"tasks": [
        {"provider": "nalle", "model": "glimmer", "session": "gpu", "title": "Deep analysis", "task": "Analyze architecture"}
    ]}))
elif len(workers) == 1:
    print(json.dumps({"tasks": [
        {"provider": "nalle", "model": "inkling", "session": "gpu", "title": "Quick summary", "task": "Summarize fast"}
    ]}))
else:
    print(" | ".join(w["report"] for w in workers))
""")
        lead_script.chmod(0o700)

        posted = []

        def fake_list_models(endpoint, *, api_key="", timeout=4.0):
            return json.loads(state_file.read_text())["loaded"]

        def fake_post_chat(url, payload, api_key, *, timeout, max_output, on_progress, cancel_state):
            posted.append(payload)
            return f"MODEL={payload['model']}:MSGS={len(payload['messages'])}", {"input_tokens": 10, "output_tokens": 5}, payload["model"]

        store = Store(self.root / "state")
        self.addCleanup(store.close)
        repo = self.root / "repo"
        repo.mkdir()
        providers = {
            "lead": Provider("Lead", (str(lead_script),), "plain"),
            "nalle": Provider(
                "Nalle", (), "openai", "",
                endpoint="http://nalle.local:47832/v1",
                key="nalle",
                models_dir=str(mdir),
                switch_command=(sys.executable, str(switcher), "{model}"),
            ),
        }
        engine = Engine(providers, lambda p, t: store.save(p, t), AsyncMock(return_value=True))
        project = Project(repo, "lead", roster={"nalle": 1})
        store.visit(project)
        ctrl = Controller(engine, store, config_path=self.root / "providers.toml", auth_path=self.root / "auth.json")
        self.addAsyncCleanup(ctrl.close)

        with (
            patch("wranglr.openai_http.list_models", side_effect=fake_list_models),
            patch("wranglr.openai_http._post_chat", side_effect=fake_post_chat),
            patch("wranglr.auth.default_auth_path", return_value=self.root / "auth.json"),
        ):
            ctrl.submit(project, "Use best local model for each step")
            async with asyncio.timeout(5):
                while ctrl.tasks:
                    await asyncio.sleep(0.01)

        turn = project.turns[-1]
        self.assertEqual("done", turn.status, turn.reply)
        self.assertIn("MODEL=muse-glimmer-1.5:MSGS=1", turn.reply)
        # Session 'gpu' must NOT reuse glimmer's chat history when switching to inkling (MSGS=1, not 3).
        self.assertIn("MODEL=inkling-2-mini:MSGS=1", turn.reply)
        self.assertEqual(["muse-glimmer-1.5", "inkling-2-mini"], json.loads(state_file.read_text())["switches"])
        self.assertEqual("muse-glimmer-1.5", turn.jobs[0].model)
        self.assertEqual("inkling-2-mini", turn.jobs[1].model)

    async def test_controller_models_and_model_slash_commands(self):
        mdir = self.root / "models"
        mdir.mkdir()
        (mdir / "qwen.gguf").write_bytes(b"q")
        (mdir / "inkling.gguf").write_bytes(b"i")
        (mdir / "glimmer.gguf").write_bytes(b"g")

        store = Store(self.root / "state")
        self.addCleanup(store.close)
        repo = self.root / "repo"
        repo.mkdir()
        cfg = self.root / "providers.toml"
        auth_path = self.root / "auth.json"
        providers = {
            "codex": Provider("Codex", ("fake",), "plain"),
            "nalle": Provider("Nalle", (), "openai", "", endpoint="http://nalle.local:47832/v1", key="nalle"),
        }
        engine = Engine(providers, lambda p, t: store.save(p, t), AsyncMock(return_value=True))
        project = Project(repo, "codex")
        store.visit(project)
        panels, notices = [], []
        ctrl = Controller(
            engine, store,
            panel=lambda t, b: panels.append((t, b)),
            notify=notices.append,
            config_path=cfg,
            auth_path=auth_path,
        )
        self.addAsyncCleanup(ctrl.close)

        # Tab suggestions include /models and /model.
        sugs = suggest_commands("/mod", project, engine.available)
        cmds = [s["cmd"] for s in sugs]
        self.assertIn("/models", cmds)
        self.assertIn("/model", cmds)

        loaded_state = self.root / "ctrl_loaded.txt"
        loaded_state.write_text("qwen")
        ctrl_switch = self.root / "ctrl_switch.py"
        ctrl_switch.write_text(f"""import pathlib, sys
pathlib.Path({str(loaded_state)!r}).write_text(sys.argv[1])
""")

        def fake_list(_endpoint, *, api_key="", timeout=4.0):
            return [loaded_state.read_text().strip()]

        with (
            patch("wranglr.openai_http.list_models", side_effect=fake_list),
            patch("wranglr.auth.default_auth_path", return_value=auth_path),
        ):
            ctrl.submit(project, f"/models folder nalle {mdir}")
            async with asyncio.timeout(5):
                while ctrl._bg_tasks:
                    await asyncio.sleep(0.01)

            self.assertEqual(str(mdir), engine.providers["nalle"].models_dir)
            self.assertTrue(panels)
            self.assertEqual("Models · @nalle", panels[-1][0])
            self.assertIn("glimmer", panels[-1][1])
            self.assertIn("inkling", panels[-1][1])
            self.assertIn("● qwen  [loaded]", panels[-1][1])

            ctrl.submit(project, f"/models switch nalle {sys.executable} {ctrl_switch} {{model}}")
            self.assertEqual((sys.executable, str(ctrl_switch), "{model}"), engine.providers["nalle"].switch_command)

            # /config shows models_dir and switch_command.
            cfg_text = repo_config.describe(project, engine.providers)
            self.assertIn("models_dir:", cfg_text)
            self.assertIn("switch_command:", cfg_text)

            # /model nalle glimmer triggers switch_command and persists model.
            ctrl.submit(project, "/model nalle glimmer")
            async with asyncio.timeout(5):
                while ctrl._bg_tasks:
                    await asyncio.sleep(0.01)
            self.assertEqual("glimmer", engine.providers["nalle"].model)
            self.assertEqual("glimmer", loaded_state.read_text().strip())

            # /model nalle auto clears pinned default so orchestrator chooses per task.
            ctrl.submit(project, "/model nalle auto")
            self.assertEqual("", engine.providers["nalle"].model)
            self.assertIn("auto model selection", notices[-1])


if __name__ == "__main__":
    unittest.main()
