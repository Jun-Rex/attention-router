import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"


class CLI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def call(self, *args, text="", code=0):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "attention.py"), "--home", str(self.home), *args],
            input=text,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout

    def test_run_exit_and_watch(self):
        self.call("run", "--minutes", "2", "--title", "demo", "--", sys.executable, "-c", "pass")
        self.assertEqual(json.loads(self.call("inbox", "--json")), [])
        self.call(
            "run",
            "--minutes",
            "2",
            "--title",
            "demo",
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(4)",
            code=4,
        )
        entries = json.loads(self.call("inbox", "--json"))
        self.assertEqual(entries[0]["state"], "needs_human")
        self.assertIn("4", entries[0]["impact"])

    def test_agent_pipeline(self):
        for seq, state, count in [
            (1, {"status": "idle"}, 0),
            (2, {"status": "waiting", "waitingFor": "input needed"}, 1),
            (3, {"status": "busy"}, 0),
        ]:
            raw = subprocess.check_output(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS / "agent_event.py"),
                    "claude",
                    "--source",
                    "vm",
                    "--key",
                    "abc",
                    "--seq",
                    str(seq),
                ],
                text=True,
                input=json.dumps(state),
            )
            self.call("emit", "--source", "vm", text=raw)
            self.assertEqual(len(json.loads(self.call("inbox", "--json"))), count)

    def test_mismatched_source_rejected(self):
        self.call(
            "emit",
            "--source",
            "vm",
            text='{"source":"ops","key":"a","state":"resolved","seq":1}',
            code=2,
        )
        self.assertFalse(json.loads(self.call("inbox", "--json")))

    def test_console_cycle_silent_then_recover(self):
        path = self.home / "signals.json"
        now = int(time.time())
        cfg = {"console": {"path": str(path), "expected": ["jobs/io"]}}
        (self.home / "config.json").write_text(json.dumps(cfg))
        path.write_text(json.dumps({"jobs/io": [{"at": now - n, "ok": False} for n in (135, 75, 15)]}))
        self.assertEqual(json.loads(self.call("cycle"))["console"]["needs_human"], 1)
        self.assertEqual(json.loads(self.call("status"))["unclaimed"], 1)
        path.write_text(json.dumps({"jobs/io": [{"at": now, "ok": True}]}))
        self.assertEqual(json.loads(self.call("cycle"))["console"]["resolved"], 1)
        self.assertEqual(json.loads(self.call("status"))["open"], 0)
        if os.name == "posix":
            self.assertFalse((self.home / "inbox.sqlite3").stat().st_mode & 0o077)


if __name__ == "__main__":
    unittest.main()
