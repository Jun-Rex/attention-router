import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts/attention.py"


class Roundtrip(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def invoke(self, *args, code=0):
        p = subprocess.run(
            [sys.executable, "-B", str(CLI), "--home", str(self.home), *args],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, code, p.stderr)
        return json.loads(p.stdout) if code == 0 else p.stderr

    def test_interactive_choice(self):
        cfg = {
            "sources": {"selection": {"label": "选片"}},
            "flows": {"selection": {"resume": "select_file", "verify": "select_file"}},
        }
        (self.home / "config.json").write_text(json.dumps(cfg))
        a, b, out = [self.home / k for k in ("a", "b", "out")]
        a.write_bytes(b"A")
        b.write_bytes(b"B")
        it = self.invoke(
            "select", "--a", str(a), "--b", str(b), "--dest", str(out), "--title", "最终选版"
        )
        self.assertFalse(out.exists())
        data = self.invoke("reply", it["ref"], "B")
        self.assertEqual([i["result"] for i in data["steps"]], ["done", "verified"])
        self.assertEqual(out.read_bytes(), b"B")
        self.assertEqual(self.invoke("inbox", "--json"), [])
        self.invoke("reply", it["ref"], "A", code=2)
        self.assertEqual(out.read_bytes(), b"B")

    def test_spool_problem_separate(self):
        cfg = {"sources": {"vm1": {"label": "测试"}}, "spools": {"vm1": str(self.home / "absent")}}
        (self.home / "config.json").write_text(json.dumps(cfg))
        self.assertIsNone(self.invoke("cycle")["sent"])
        self.assertEqual(self.invoke("status")["spools"]["vm1"]["status"], "unavailable")
        self.assertEqual(self.invoke("inbox", "--json")[0]["source"], "coverage")

    def test_observation_only(self):
        self.assertEqual(self.invoke("cycle")["steps"], [])
        self.assertFalse(self.invoke("status")["card_listener"])
