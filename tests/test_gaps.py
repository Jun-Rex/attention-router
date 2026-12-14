import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_policy import CFG, HUMAN, NOON, Router, configure

SCRIPT = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts/attention.py"


class Gaps(unittest.TestCase):
    def setUp(self):
        self.r = Router(":memory:", CFG)
        self.addCleanup(self.r.db.close)

    def test_unrouted_has_no_promise_of_push(self):
        local = Router(":memory:", configure({}))
        self.addCleanup(local.db.close)
        local.ingest([HUMAN], NOON - 100)
        self.assertIn("仅收件箱", local.inbox(NOON - 99)[0]["reason"])

    def test_generic_wait_cannot_erase_answer(self):
        self.r.ingest([dict(HUMAN, choices=["A", "B"])], NOON - 100)
        ref = self.r.inbox(NOON)[0]["ref"]
        self.r.act(ref, "reply", NOON, "B")
        with self.assertRaises(ValueError):
            self.r.ingest([dict(HUMAN, seq=2)], NOON + 1)
        self.assertEqual(self.r.inbox(NOON + 1)[0]["answer"], "B")

    def test_denied_urgent_still_in_digest(self):
        self.r.ingest([dict(HUMAN, source="ops", latest=NOON - 1)], NOON - 100)
        self.assertEqual([x["channel"] for x in self.r.plan(NOON)], ["feishu"])

    def test_tick_budget(self):
        self.r.ingest([dict(HUMAN, latest=NOON + 10, expires=NOON + 30)], NOON - 5)
        self.assertEqual([x["channel"] for x in self.r.plan(NOON)], ["bark"])

    def test_failed_can_be_explicitly_released(self):
        self.r.ingest([dict(HUMAN, latest=NOON)], NOON - 5)
        self.r.dispatch(NOON, lambda *args: {"state": "failed", "reason": "test"})
        ref = self.r.inbox(NOON)[0]["ref"]
        self.assertFalse(list(self.r.plan(NOON)))
        self.r.act(ref, "retry", NOON + 5)
        self.assertEqual([x["channel"] for x in self.r.plan(NOON + 60)], ["bark"])

    def test_run_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--home",
                tmp,
                "run",
                "--minutes",
                "1",
                "--title",
                "probe",
                "--",
                sys.executable,
                "-c",
                "import os,sys;sys.exit(int('ATTENTION_BARK_ENDPOINT' in os.environ))",
            ]
            result = subprocess.run(
                args, check=False, env=dict(os.environ, ATTENTION_BARK_ENDPOINT="test")
            )
            self.assertEqual(result.returncode, 0)

    def test_later_deadline_does_not_reset_ack(self):
        self.r.ingest([dict(HUMAN, latest=NOON + 500)], NOON - 5)
        ref = self.r.inbox(NOON)[0]["ref"]
        self.r.act(ref, "ack", NOON)
        self.r.ingest([dict(HUMAN, seq=2, latest=NOON + 600)], NOON + 1)
        self.assertTrue(self.r.inbox(NOON + 1)[0]["ack"])


if __name__ == "__main__":
    unittest.main()
