import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
from router import Router, configure

NOON = int(dt.datetime.fromisoformat("2026-12-14T12:00:00+08:00").timestamp())
CFG = configure(
    {
        "routes": {"digest": "feishu", "urgent": "bark"},
        "sources": {"vm": {"label": "个人项目", "urgent": True}, "ops": {"label": "运行检查"}},
    }
)
HUMAN = {
    "source": "vm",
    "key": "a",
    "seq": 1,
    "state": "needs_human",
    "title": "unpublished",
    "action": "请确认样片",
    "impact": "定时发布尚未安排",
}
DONE = {"source": "vm", "key": "a", "seq": 2, "state": "resolved"}


class Policy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.r = Router(self.path, CFG)
        self.messages = []

    def tearDown(self):
        self.r.db.close()
        self.tmp.cleanup()

    def sender(self, *args):
        self.messages.append(args)
        return {"state": "accepted", "reason": "ok"}

    def add(self, now=NOON - 100, **values):
        self.r.ingest([{**HUMAN, **values}], now)
        return self.r.inbox(now)

    def test_replay_conflict_and_order(self):
        ref = self.add()[0]["ref"]
        self.assertEqual(self.r.ingest([HUMAN], NOON)["duplicate"], 1)
        with self.assertRaises(ValueError):
            self.add(action="变动")
        self.r.ingest([DONE], NOON)
        self.assertEqual(self.r.ingest([HUMAN], NOON)["stale"], 1)
        self.assertFalse(self.r.inbox(NOON))
        self.add(seq=3)
        with self.assertRaises(ValueError):
            self.r.act(ref, "ack", NOON)

    def test_repeated_measurements_do_not_reopen_or_interrupt(self):
        ref = self.add()[0]["ref"]
        self.r.act(ref, "ack", NOON)
        for n in range(2, 101):
            self.add(seq=n, title=f"sample {n}")
        self.assertEqual(self.r.inbox(NOON)[0]["ref"], ref)
        self.assertTrue(self.r.inbox(NOON)[0]["ack"])
        self.assertFalse(self.r.dispatch(NOON, self.sender))

    def test_job_timeout_recovery_and_observation(self):
        self.assertEqual(self.add(state="watch", expect_by=NOON), [])
        self.r.ingest([dict(DONE, state="observed")], NOON - 10)
        self.assertEqual(len(self.r.inbox(NOON)), 1)
        self.r.ingest([DONE], NOON)
        self.assertFalse(self.r.inbox(NOON))

    def test_grace_can_be_renewed(self):
        self.add(state="watch", expect_by=NOON)
        self.add(state="watch", expect_by=NOON + 1000, seq=2)
        self.assertFalse(self.r.inbox(NOON))

    def test_focus_skips_digest_but_not_authorized_urgent(self):
        self.add(latest=NOON + 90)
        self.add(key="b")
        with self.r.db:
            self.r.set("focus_until", NOON + 100)
        self.assertFalse(self.r.dispatch(NOON, self.sender))
        self.r.dispatch(NOON + 90, self.sender)
        self.assertEqual([s[0] for s in self.messages], ["bark"])
        self.r.dispatch(NOON + 101, self.sender)
        self.assertEqual([s[0] for s in self.messages], ["bark", "feishu"])

    def test_digest_combines_sources_and_redacts_text(self):
        self.add()
        self.add(source="ops")
        self.assertFalse(self.r.dispatch(NOON - 1, self.sender))
        self.assertEqual(self.r.dispatch(NOON, self.sender)[0]["count"], 2)
        self.assertNotIn("unpublished", str(self.messages))
        self.assertNotIn("请确认样片", str(self.messages))
        self.assertEqual(len(self.messages), 1)
        self.r.db.close()
        self.r = Router(self.path, CFG)
        self.assertFalse(self.r.dispatch(NOON + 60, self.sender))

    def test_late_event_waits_until_next_slot(self):
        self.add(now=NOON + 1)
        self.assertFalse(list(self.r.plan(NOON + 10)))
        self.assertEqual(len(list(self.r.plan(NOON + 6 * 3600 + 1800))), 1)

    def test_evening_window_and_overnight(self):
        self.assertEqual(self.r.slots(NOON + 86400 - 10), (NOON + 23400, NOON + 86400))

    def test_untrusted_cannot_request_bark(self):
        self.add(source="unknown", latest=NOON)
        self.add(source="ops", latest=NOON)
        self.assertNotIn("bark", [a["channel"] for a in self.r.plan(NOON)])
        self.assertEqual(len(self.r.inbox(NOON)), 2)

    def test_ack_stops_escalation(self):
        ref = self.add(latest=NOON + 1600)[0]["ref"]
        self.r.dispatch(NOON, self.sender)
        self.r.act(ref, "ack", NOON + 1)
        self.assertFalse(self.r.dispatch(NOON + 1601, self.sender))

    def test_escalate_once(self):
        self.add(latest=NOON + 3600)
        for n in [0, 1, 3600, 3601, 86400]:
            self.r.dispatch(NOON + n, self.sender)
        self.assertEqual([s[0] for s in self.messages], ["feishu", "bark"])

    def test_snooze_rearms_and_rejects_missing_window(self):
        ref = self.add(latest=NOON + 1500)[0]["ref"]
        self.r.dispatch(NOON, self.sender)
        with self.assertRaises(ValueError):
            self.r.act(ref, "snooze", NOON, NOON + 1501)
        self.r.act(ref, "snooze", NOON, NOON + 300)
        self.assertFalse(self.r.dispatch(NOON + 299, self.sender))
        self.assertEqual(len(self.r.dispatch(NOON + 300, self.sender)), 1)

    def test_expiry_and_versioned_answer(self):
        ref = self.add(choices=["A", "B"], recommend="B", expires=NOON + 300)[0]["ref"]
        self.r.act(ref, "reply", NOON, "B")
        self.assertEqual(self.r.inbox(NOON)[0]["answer"], "B")
        with self.assertRaises(ValueError):
            self.r.act(ref, "reply", NOON, "A")
        self.assertFalse(self.r.inbox(NOON + 300))
        with self.assertRaises(ValueError):
            self.r.act(ref, "ack", NOON + 300)

    def test_reserved_before_send_prevents_reentry(self):
        self.add()

        def nested(*args):
            other = Router(self.path, CFG)
            self.assertFalse(other.dispatch(NOON, self.sender))
            other.db.close()
            return {"state": "unknown", "reason": "timeout"}

        self.r.dispatch(NOON, nested)
        self.assertFalse(self.r.dispatch(NOON + 60, self.sender))
        self.assertFalse(self.messages)

    def test_invalid_batch_rolls_back(self):
        for bad in [
            {"url": "untrusted"},
            {"action": ""},
            {"latest": NOON, "expires": NOON - 1},
            {"seq": True},
            {"title": "\033[2J"},
            {"choices": ["A", "A"]},
        ]:
            with self.assertRaises(ValueError):
                self.r.ingest([HUMAN, dict(HUMAN, **bad)], NOON)
            self.assertFalse(self.r.inbox(NOON))


if __name__ == "__main__":
    unittest.main()
