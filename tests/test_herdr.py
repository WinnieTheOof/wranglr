"""Herdr is optional. No real terminals or external sessions are started here."""

import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from wranglr import herdr
from wranglr.herdr import Status, attach


class HerdrTests(unittest.TestCase):
    def test_one_waiting_project_blocks_until_all_decisions_clear(self):
        with patch.dict(os.environ, HC_TERMINAL_ID="t4"), patch("os.isatty", return_value=True), \
                patch("os.write") as write:
            monitor = Status()
            monitor.start()
            monitor.start()
            with monitor.approval():
                with monitor.approval():
                    monitor.finish(True)
                self.assertEqual(monitor.last, "blocked")
            monitor.finish(False)
            monitor.start()
            monitor.finish(False)
        states = ("idle", "working", "blocked", "working", "error", "working", "done")
        self.assertEqual([c.args for c in write.call_args_list], [
            (2, f"\033]7501;state={state}:app=wranglr\033\\".encode()) for state in states])

    def test_no_terminal_escape_sequences_outside_herdr(self):
        with patch.dict(os.environ, HC_TERMINAL_ID=""), patch("os.write") as write:
            Status().start()
        write.assert_not_called()

    @staticmethod
    def output(text):
        return subprocess.CompletedProcess([], 0, stdout=text)

    def test_existing_terminal_is_reused(self):
        sessions = '{"terminals":[{"name":"wranglr","state":"live","address":"t4"}]}'
        with patch("shutil.which", return_value="/tools/herdr-core"), \
                patch("subprocess.run") as run, patch("os.execl") as launch:
            run.side_effect = [self.output("hc 0.1.23"), self.output(sessions)]
            attach(None, native=True)
            launch.assert_called_once_with("/tools/herdr-core", "/tools/herdr-core", "attach", "t4")
            self.assertIn("app=wranglr", run.call_args.args[0])
            run.side_effect = [self.output("hc 0.1.23"), self.output('{"terminals":[]}'), self.output('{"address":"t5"}')]
            attach(None, native=True)
            self.assertIn("wranglr", run.call_args.args[0])
            self.assertEqual(launch.call_args.args[-1], "t5")

    def test_missing_herdr_has_a_clear_error(self):
        with patch("shutil.which", return_value=None), self.assertRaisesRegex(ValueError, "Install Herdr"):
            attach(Path.cwd(), native=False)

    def test_native_launcher_uses_zipapp_archive_when_bundled(self):
        class FakeZipLoader:
            archive = "/usr/bin/wranglr"

        with patch.dict(herdr.__dict__, {"__loader__": FakeZipLoader()}):
            self.assertEqual(herdr._launcher(native=True), [str(Path("/usr/bin/wranglr").resolve())])
