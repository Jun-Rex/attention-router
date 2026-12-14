import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
import operations
import workflow
from router import Router, configure
from test_policy import HUMAN, NOON


class Operations(unittest.TestCase):
    def setUp(self):
        self.r = Router(
            ":memory:",
            configure(
                {
                    "routes": {"urgent": "mac"},
                    "sources": {"vm": {"label": "公开", "urgent": True}},
                    "operations": True,
                }
            ),
        )
        self.addCleanup(self.r.db.close)
        operations.begin(self.r, NOON)

    def test_first_action_dedup_quiet_and_failed(self):
        r = self.r
        action = dict(HUMAN, key="private", latest=NOON + 10)
        r.ingest([action, action, HUMAN], NOON)
        r.ingest_feed([action], NOON + 3)
        r.dispatch(NOON + 4, lambda *_: {"state": "failed", "reason": "offline"})
        r.act("1.1", "ack", NOON + 10)
        r.act("1.1", "ack", NOON + 15)
        r.ingest(
            [{"source": "vm", "key": k, "state": "resolved", "seq": 2} for k in ["private", "a"]],
            NOON + 20,
        )
        data = operations.snapshot(r, NOON + 22)
        row = data["days"][0]
        self.assertNotIn("private", json.dumps(data))
        self.assertNotIn("unpublished", json.dumps(data))
        self.assertEqual((row["new"], row["repeats"], row["failed"], row["accepted"]), (2, 1, 1, 0))
        self.assertEqual((row["touched"], row["elapsed"], row["closed"], row["quiet"]), (1, 10, 2, 1))

    def test_expiry_overwrite_and_corrupt_batch_not_success(self):
        r = self.r
        r.ingest([dict(HUMAN, expires=NOON + 10)], NOON)
        with self.assertRaises(ValueError):
            r.ingest([HUMAN, dict(HUMAN, title="conflict")], NOON + 1)
        r.ingest([{"source": "vm", "key": "a", "seq": 2, "state": "resolved"}], NOON + 12)
        data = operations.snapshot(r, NOON + 60)
        self.assertEqual(
            (data["days"][0]["quiet"], data["days"][0]["closed"], data["days"][0]["repeats"]), (0, 0, 0)
        )

    def test_after_answer_and_automatic_verification(self):
        r = self.r
        r.cfg["flows"] = {"vm": {"auto": ["recheck"], "resume": "select_file", "verify": "recheck"}}
        r.ingest([dict(HUMAN, choices=["A", "B"]), dict(HUMAN, key="auto", state="blocked")], NOON)
        r.act("1.1", "reply", NOON + 10, "B")

        def worker(cfg, home, name, job):
            return {
                "step_id": job["step_id"],
                "result": "verified" if job["stage"] == "verify" else "done",
            }

        workflow.process(r, None, worker=worker, clock=lambda: NOON + 65)
        stats = operations.snapshot(r, NOON + 66)["days"][0]
        self.assertEqual(
            (stats["executed"], stats["verified"], stats["automatic"], stats["quiet"]), (1, 2, 1, 1)
        )

    def test_missing_days_and_private_export(self):
        with tempfile.TemporaryDirectory() as root:
            r = self.r
            self.assertTrue(operations.publish(r, root, NOON))
            self.assertTrue(operations.publish(r, root, NOON + 172800))
            f = Path(root) / "operations.json"
            self.assertEqual(len(json.loads(f.read_bytes())["days"]), 2)
            self.assertTrue(operations.publish(r, root, NOON + 90 * 86400))
            self.assertEqual(len(json.loads(f.read_bytes())["days"]), 2)
