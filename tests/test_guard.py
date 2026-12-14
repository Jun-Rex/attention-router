import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"
sys.path.insert(0, str(SCRIPTS))
import guard
from router import Router, configure

NOW = 1_800_000_000
CASE = {
    "source": "test",
    "key": "cut",
    "seq": 1,
    "state": "needs_human",
    "title": "SECRET",
    "impact": "SECRET",
    "action": "SECRET",
}


class Guard(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.path = self.home / "inbox.sqlite3"
        self.summary = self.home / "guard.json"
        mock = patch.object(guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0))
        self.notify = mock.start()
        self.addCleanup(mock.stop)

    def create(self):
        self.router = Router(
            self.path,
            configure(
                {
                    "sources": {"test": {"label": "test", "urgent": True}},
                    "routes": {"digest": "mac", "urgent": "bark"},
                }
            ),
        )
        self.addCleanup(self.router.db.close)
        self.beat(0)

    def beat(self, offset):
        with self.router.db:
            self.router.set("cycle", {"at": NOW + offset, "send": True})

    def check(self, offset, send=True):
        summary = guard.check(self.home, NOW + offset, send)
        if send:
            self.assertEqual(summary, json.loads(self.summary.read_text()))
        self.assertNotIn("SECRET", str(summary) + str(self.notify.call_args_list))
        return summary

    def seed_gap(self, state="unknown", **extra):
        self.create()
        self.router.ingest([dict(CASE, latest=NOW, **extra)], NOW)
        self.router.dispatch(NOW, lambda *_: {"state": state, "reason": "SECRET"})

    def test_stale_recover_and_rearm(self):
        self.create()
        self.assertEqual(self.check(240)["center"], "ok")
        self.assertEqual(self.check(241)["misses"], 1)
        self.assertEqual(self.check(361)["center_alert"], "submitted")
        self.check(481)
        self.check(2000)
        self.check(2120)
        self.notify.assert_called_once()
        self.beat(2240)
        self.assertIsNone(self.check(2240)["center_alert"])
        self.check(2481)
        self.check(2601)
        self.assertEqual(self.notify.call_count, 2)

    def test_missing_corrupt_and_wake(self):
        self.assertEqual(self.check(0)["center"], "unreadable")
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b"bad-db")
        self.assertEqual(self.check(900)["misses"], 1)
        self.notify.assert_not_called()
        self.assertEqual(self.check(1020)["center_alert"], "submitted")
        self.assertEqual(self.path.read_bytes(), b"bad-db")

    def test_preview_never_claims_or_sends(self):
        self.seed_gap()
        self.assertEqual(self.check(120, False)["due"], "delivery")
        self.assertFalse(self.summary.exists())
        self.notify.assert_not_called()
        self.assertEqual(self.check(120)["delivery_alert"], "submitted")
        self.check(240)
        self.notify.assert_called_once()

    def test_unknown_grace_and_expiry(self):
        self.seed_gap(expires=NOW + 180)
        self.assertEqual(self.check(59)["delivery_gaps"], 0)
        self.assertEqual(self.check(60)["delivery_gaps"], 1)
        self.assertEqual(self.check(180)["delivery_gaps"], 0)
        self.notify.assert_called_once()

    def test_resolved_ack_and_superseded_never_alert(self):
        self.seed_gap("failed")
        self.router.act("1.1", "ack", NOW + 2)
        self.check(120)
        self.router.ingest([dict(CASE, seq=2, action="new")], NOW + 121)
        self.check(180)
        self.router.ingest([{"source": "test", "key": "cut", "seq": 3, "state": "resolved"}], NOW + 181)
        self.check(200)
        self.notify.assert_not_called()

    def test_focus_defers_digest_but_cannot_rearm_it(self):
        self.create()
        self.router.ingest([CASE], NOW - 5)
        slots = self.router.slots
        with patch.object(self.router, "slots", return_value=(NOW, slots(NOW)[1])):
            self.router.dispatch(NOW, lambda *_: {"state": "failed", "reason": "test"})
        with self.router.db:
            self.router.set("focus_until", NOW + 90)
        self.check(61)
        self.notify.assert_not_called()
        self.check(100)
        self.notify.assert_called_once()
        with self.router.db:
            self.router.set("focus_until", NOW + 180)
        self.check(150)
        self.check(220)
        self.notify.assert_called_once()

    def test_restart_with_unobserved_recovery(self):
        self.create()
        self.check(241)
        self.check(361)
        self.beat(500)
        self.check(900)
        self.notify.assert_called_once()
        self.check(1020)
        self.assertEqual(self.notify.call_count, 2)

    def test_old_records_do_not_alert(self):
        self.seed_gap("failed")
        self.beat(7200)
        self.assertEqual(self.check(7200)["delivery_gaps"], 0)
        self.notify.assert_not_called()

    def test_timeout_does_not_replay(self):
        self.seed_gap("failed")
        self.notify.side_effect = subprocess.TimeoutExpired("test", 6)
        self.assertEqual(self.check(120)["delivery_alert"], "unknown")
        self.check(240)
        self.notify.assert_called_once()

    def test_delivery_recovery_and_retry(self):
        self.seed_gap("failed")
        self.router.act("1.1", "retry", NOW + 1)
        self.router.dispatch(NOW + 2, lambda *_: {"state": "accepted", "reason": "ok"})
        self.check(120)
        self.notify.assert_not_called()

    def test_cli_preview_is_independent(self):
        # Isolated stdlib-only interpreter, no router import and no live notification switch.
        with subprocess.Popen(
            [sys.executable, "-IB", str(SCRIPTS / "guard.py")],
            stdout=subprocess.PIPE,
            env=dict(os.environ, ATTENTION_HOME=str(self.home)),
        ) as p:
            result = json.loads(p.communicate()[0])
        self.assertEqual(result["center"], "unreadable")
        self.assertFalse(self.summary.exists())
        self.notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
