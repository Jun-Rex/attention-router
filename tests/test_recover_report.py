import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "examples/recover_report.py"


@unittest.skipUnless(os.name == "posix", "Private worker uses POSIX permissions")
class ReportRecovery(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.source = self.home / "builds.json"
        self.dest = self.home / "summary.json"

    def call(self, *args, **job):
        return json.loads(
            subprocess.check_output(
                [sys.executable, "-B", str(SCRIPT), *args],
                cwd=self.home,
                env={**os.environ, "ATTENTION_HOME": str(self.home)},
                input=json.dumps(job).encode(),
            )
        )

    def worker(self, role, expected, **overrides):
        job = {
            "stage": "verify" if role == "audit" else "auto",
            "source": "daily-report",
            "key": "builds",
            "step_id": "sample",
            **overrides,
        }
        self.assertEqual(self.call(role, **job), {"step_id": "sample", "result": expected})

    def test_no_human_required(self):
        demo = self.call("demo")
        self.assertEqual([s["result"] for s in demo["steps"]], ["handoff", "done", "verified"])
        self.assertEqual(demo["summary"], {"jobs": 3, "passed": 2, "seconds": 114})
        self.assertEqual((demo["pending"], demo["deliveries"]), (0, 0))

    def test_conflict_requires_human(self):
        demo = self.call("demo", "--conflict")
        self.assertEqual(demo["summary"], {"edited": True})
        self.assertEqual(demo["steps"][-1]["result"], "ask")
        self.assertEqual((demo["pending"], demo["deliveries"]), (1, 0))

    def test_reject_races_and_event_paths(self):
        self.source.write_text('[{"ok":true,"seconds":1}]')
        self.worker("inspect", "handoff")
        self.dest.symlink_to(self.source)
        self.worker("rebuild", "ask")
        self.assertTrue(self.dest.is_symlink())
        self.dest.unlink()
        self.worker("rebuild", "ask", source="foreign")
        self.worker("rebuild", "ask", stage="verify")
        self.worker("rebuild", "done", dest=str(self.home / "unbound"))
        self.assertFalse((self.home / "unbound").exists())
        self.worker("audit", "verified")
        self.source.write_text('[{"ok":false,"seconds":1}]')
        self.worker("audit", "ask")
        self.worker("rebuild", "ask")
        self.assertEqual(json.loads(self.dest.read_bytes())["passed"], 1)

    def test_invalid_source_cannot_become_a_report(self):
        self.source.write_text('[{"ok":1,"seconds":20}]')
        self.worker("inspect", "ask")
        self.worker("rebuild", "ask")
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
