"""Verify the single-file Linux ELF+zipapp executable is self-contained and demo-free."""

import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / "build/wranglr"


class SingleExecutableTests(unittest.TestCase):
    def setUp(self):
        if not BINARY.is_file():
            self.skipTest("build/wranglr not built")

    def test_bundle_archive_contents_and_exclusions(self):
        data = BINARY.read_bytes()
        self.assertTrue(data.startswith(b"\x7fELF"), "build/wranglr must start with ELF header")
        with zipfile.ZipFile(BINARY) as zf:
            names = set(zf.namelist())
        self.assertIn("__main__.py", names)
        self.assertIn("bridge.py", names)
        self.assertIn("wranglr/__main__.py", names)
        self.assertIn("wranglr/engine.py", names)
        self.assertIn("wranglr/rpc.py", names)
        self.assertIn("wranglr/skills/brief-replies/SKILL.md", names)
        for forbidden in ("wranglr/demo.py", "wranglr/app.py", "wranglr/widgets.py", "wranglr/wranglr.tcss"):
            self.assertNotIn(forbidden, names)
        self.assertFalse(any("__pycache__" in name for name in names))

    def test_copied_binary_runs_standalone_without_demo_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            standalone = root / "wranglr"
            shutil.copy2(BINARY, standalone)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(root / "home"),
                "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_STATE_HOME": str(root / "state"),
                "LC_ALL": "C.UTF-8",
            }
            (root / "home").mkdir()

            help_res = subprocess.run([str(standalone), "--help"], capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(help_res.returncode, 0, help_res.stderr)
            self.assertIn("Wranglr", help_res.stdout)
            self.assertNotIn("--demo", help_res.stdout)

            demo_res = subprocess.run([str(standalone), "--demo"], capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(demo_res.returncode, 2)
            self.assertIn("unrecognized arguments: --demo", demo_res.stderr)

            doctor_res = subprocess.run([str(standalone), "--doctor"], capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(doctor_res.returncode, 0, doctor_res.stderr)
            self.assertIn("codex", doctor_res.stdout)


if __name__ == "__main__":
    unittest.main()
