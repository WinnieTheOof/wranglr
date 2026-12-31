"""Tests for partial built-in provider overrides and per-repo .wranglr.toml configuration."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wranglr import journal, repo_config, specialists
from wranglr.control import Controller
from wranglr.engine import Engine
from wranglr.providers import Provider, discover
from wranglr.state import Project, Store


class ProviderOverrideTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_builtin_partial_override_preserves_command_resume_and_usage(self):
        config = self.root / "providers.toml"
        config.write_text('''
[providers.codex]
model = "gpt-5.4"
input_price = 2.5
output_price = 10.0

[providers.claude]
label = "Claude Pro"
model = "claude-opus-4"
input_price = 15.0
output_price = 75.0

[providers.agy]
input_price = 1.25
output_price = 5.0
''')
        fake_bins = {"codex": "/usr/local/bin/codex", "claude": "/usr/local/bin/claude", "agy": "/usr/local/bin/agy"}
        with patch("wranglr.providers.executable", side_effect=lambda name: fake_bins.get(name)):
            found = discover(config)

        codex = found["codex"]
        self.assertEqual("Codex", codex.label)
        self.assertEqual("jsonl", codex.protocol)
        self.assertEqual("codex", codex.usage_source)
        self.assertEqual("gpt-5.4", codex.model)
        self.assertEqual(2.5, codex.input_price)
        self.assertEqual(10.0, codex.output_price)
        self.assertIn("--model", codex.command)
        self.assertIn("gpt-5.4", codex.command)
        self.assertEqual("-", codex.command[-1])
        self.assertIn("--model", codex.disk_args)
        self.assertIn("--model", codex.resume_args)
        self.assertTrue(codex.resume_args.index("--model") < codex.resume_args.index("resume"))

        claude = found["claude"]
        self.assertEqual("Claude Pro", claude.label)
        self.assertEqual("claude-opus-4", claude.model)
        self.assertIn("--model", claude.command)
        self.assertIn("claude-opus-4", claude.resume_args)
        self.assertEqual("claude", claude.usage_source)

        agy = found["agy"]
        self.assertEqual("acp", agy.protocol)
        self.assertEqual("agy", agy.usage_source)
        self.assertEqual(1.25, agy.input_price)
        self.assertEqual(5.0, agy.output_price)
        self.assertEqual(("/usr/local/bin/agy", "acp", "--sandbox", "--stdio"), agy.command)

    def test_builtin_override_rejects_bad_prices_and_non_builtin_without_command(self):
        bad_price = self.root / "bad_price.toml"
        bad_price.write_text("[providers.codex]\ninput_price = -1\n")
        with patch("wranglr.providers.executable", return_value=None):
            with self.assertRaisesRegex(ValueError, "non-negative"):
                discover(bad_price)

        missing_cmd = self.root / "missing_cmd.toml"
        missing_cmd.write_text("[providers.custom]\nmodel = 'foo'\n")
        with patch("wranglr.providers.executable", return_value=None):
            with self.assertRaisesRegex(ValueError, "command array"):
                discover(missing_cmd)


class RepoConfigTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "proj"
        self.repo.mkdir()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)

    def test_load_merges_memory_team_and_review_and_handles_invalid_toml(self):
        (self.repo / ".wranglr.toml").write_text('''
review = true
permissions = "workspace"
memory = [
    "Keep C17 warning-free.",
    "Prefer stdlib on Linux.",
]

[team.architect]
provider = "claude"
role = "Architecture and API contracts"
''')
        project = Project(self.repo, "codex", memory=["Local note"],
                          team={"backend": {"provider": "codex", "role": "Database"}})
        cfg = repo_config.load(self.repo)
        self.assertEqual("", cfg.error)
        self.assertTrue(cfg.review)
        self.assertEqual("workspace", cfg.permissions)
        self.assertEqual("workspace", repo_config.effective_permissions(project))
        project.permissions = "auto"
        self.assertEqual("auto", repo_config.effective_permissions(project))
        project.permissions = None
        self.assertEqual(["Keep C17 warning-free.", "Prefer stdlib on Linux.", "Local note"],
                         repo_config.effective_memory(project))
        team = repo_config.effective_team(project)
        self.assertIn("architect", team)
        self.assertIn("backend", team)
        self.assertTrue(repo_config.effective_review(project))

        mem_text = journal.memory(project)
        self.assertIn("Repository notes (.wranglr.toml)", mem_text)
        self.assertIn("Keep C17 warning-free.", mem_text)
        self.assertIn("Local note", mem_text)

        team_text = specialists.describe(project)
        self.assertIn("architect [claude] (repo)", team_text)
        self.assertIn("backend [codex]: Database", team_text)

        # Invalid TOML degrades gracefully with an error notice rather than crashing.
        (self.repo / ".wranglr.toml").write_text("memory = [unclosed")
        broken = repo_config.load(self.repo)
        self.assertTrue(broken.error)
        self.assertEqual((), broken.memory)
        self.assertIn("Invalid .wranglr.toml", repo_config.describe(project))

    async def test_engine_and_controller_use_repo_config_specialists_and_review(self):
        (self.repo / ".wranglr.toml").write_text('''
review = true
memory = ["Follow PEP 8."]

[team.auditor]
provider = "claude"
role = "Security audit"
''')
        providers = {
            "codex": Provider("Codex", ("fake",), model="gpt-5.4", input_price=2.0, output_price=8.0),
            "claude": Provider("Claude", ("fake",), model="claude-sonnet-4"),
        }
        seen_prompts = []

        async def run(provider, prompt, cwd):
            seen_prompts.append((provider.label, prompt))
            if prompt.startswith("You are an independent peer reviewer"):
                return "Clean audit."
            if prompt.startswith("You are the auditor domain lead"):
                return "No vulnerabilities."
            data = json.loads(prompt.splitlines()[-1])
            if not data.get("workers"):
                return json.dumps({"tasks": [{"specialist": "auditor", "task": "Check auth"}]})
            return "All done."

        engine = Engine(providers, lambda p, t: self.store.save(p, t), AsyncMock(return_value=True), run)
        project = Project(self.repo, "codex", roster={"codex": 1, "claude": 1})
        self.store.visit(project)
        panels = []
        controller = Controller(engine, self.store, panel=lambda t, b: panels.append((t, b)))
        self.addAsyncCleanup(controller.close)

        controller.submit(project, "/config")
        self.assertEqual("Configuration", panels[-1][0])
        self.assertIn("Loaded .wranglr.toml", panels[-1][1])
        self.assertIn("$2/M in", panels[-1][1])

        controller.submit(project, "Check security")
        while controller.tasks:
            await __import__("asyncio").sleep(0.01)

        turn = project.turns[-1]
        self.assertEqual("done", turn.status, turn.reply)
        self.assertEqual("auditor", turn.jobs[0].specialist)
        self.assertIn("Clean audit.", turn.review_report)
        # Repo specialist was not needlessly copied into local project.team.
        self.assertEqual({}, project.team)
        lead_payload = json.loads(seen_prompts[0][1].splitlines()[-1])
        self.assertIn("Follow PEP 8.", lead_payload["memory"])
        self.assertIn("auditor", lead_payload["team"])

        # Local /review off overrides repo .wranglr.toml review = true and persists across reload.
        controller.submit(project, "/review off")
        self.assertFalse(project.review)
        self.assertFalse(repo_config.effective_review(project))
        reloaded = next(p for p in self.store.projects() if p.path == self.repo)
        self.assertFalse(reloaded.review)
        self.assertFalse(repo_config.effective_review(reloaded))


if __name__ == "__main__":
    unittest.main()
