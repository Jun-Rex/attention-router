import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/attention-router/scripts"))
from router import Router, configure
from workflow import acquire, finish, process

NOW = 1_800_000_000
K = {"source": "test", "key": "item"}
REQ = dict(K, seq=1, state="blocked", title="选版", action="选 A、B", impact="交片", choices=["A", "B"])
WORKERS = {v: [sys.executable] for v in ("alpha", "beta", "check", "continue")}
FLOW = {"auto": ["alpha", "beta"], "resume": "continue", "verify": "check"}


def outcome(job, result, **extra):
    return dict(step_id=job["step_id"], result=result, **extra)


class Handoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = {
            "routes": {"digest": "mac", "urgent": "mac"},
            "sources": {"test": {"label": "测试", "urgent": True}},
            "flows": {"test": FLOW},
            "workers": WORKERS,
        }
        self.r = Router(self.home / "db", configure(self.config))
        self.addCleanup(self.r.db.close)
        self.names = []

    def put(self, at=NOW, **patch):
        self.r.ingest([{**REQ, **patch}], at)

    def work(self, results, at=NOW):
        def worker(cfg, home, name, job):
            self.names.append(name)
            return outcome(job, results.pop(0))

        return process(self.r, self.home, clock=lambda: at, worker=worker)

    def test_auto_handoff_without_human(self):
        self.put()
        self.assertFalse(list(self.r.plan(NOW)))
        self.work(["handoff", "done", "verified"])
        self.assertEqual(self.names, ["alpha", "beta", "check"])
        self.assertFalse(self.r.inbox(NOW + 1))
        self.put()
        self.assertFalse(acquire(self.r, NOW + 2))

    def test_reply_survives_restart_and_verification_required(self):
        self.put()
        self.work(["ask"])
        self.r.act("1.1", "reply", NOW, "B")
        self.r.act("1.1", "reply", NOW, "B")
        other = Router(self.home / "db", configure(self.config))
        self.addCleanup(other.db.close)
        name, job = acquire(other, NOW + 1)
        self.assertEqual((name, job["answer"]), ("continue", "B"))
        self.assertIsNone(acquire(self.r, NOW + 2))
        finish(other, name, job, outcome(job, "done"), NOW + 2)
        self.assertTrue(other.inbox(NOW + 3)[0]["ongoing"])
        self.work(["verified"])
        self.assertEqual(self.names, ["alpha", "check"])
        self.assertFalse(self.r.inbox(NOW + 4))

    def test_decision_text_changed_invalidates_answer(self):
        self.put(state="needs_human")
        self.r.act("1.1", "reply", NOW, "B")
        self.put(seq=2, state="needs_human", title="另一项决定")
        self.assertIsNone(acquire(self.r, NOW + 5))
        self.assertIsNone(self.r.inbox(NOW + 5)[0]["answer"])

    def test_late_reply_no_write_but_visible(self):
        self.put(state="needs_human", expires=NOW + 2)
        self.r.act("1.1", "reply", NOW, "B")
        self.assertIsNone(acquire(self.r, NOW + 3))
        item = self.r.inbox(NOW + 3)[0]
        self.assertEqual(item["phase"], "uncertain")
        self.assertFalse(item["ack"])
        self.assertNotIn("choices", item)

    def test_config_change(self):
        self.put(state="needs_human")
        self.r.cfg["flows"] = {}
        with self.assertRaises(ValueError):
            self.r.act("1.1", "reply", NOW, "B")
        self.assertFalse(self.r.inbox(NOW)[0]["ack"])

    def test_uncertain_no_repeating_writes(self):
        self.put()
        self.work(["ask"])
        self.r.act("1.1", "reply", NOW, "A")
        self.work(["unknown", "ask"])
        row = self.r.inbox(NOW + 1)[0]
        self.assertEqual(row["phase"], "uncertain")
        with self.assertRaises(ValueError):
            self.r.act("1.1", "reply", NOW, "A")
        self.assertFalse(acquire(self.r, NOW + 2))

    def test_orphaned_lease(self):
        self.put()
        acquire(self.r, NOW)
        self.assertFalse(acquire(self.r, NOW + 45))
        self.assertEqual(self.r.inbox(NOW + 45)[0]["phase"], "uncertain")

    def test_repeat_episode_not_polling(self):
        self.put()
        self.put(seq=2)
        self.assertEqual(self.r.inbox(NOW + 1)[0]["occurrences"], 1)
        for i in (3, 5):
            self.r.ingest([dict(K, seq=i, state="resolved")], NOW + i)
            self.put(at=NOW + i + 1, seq=i + 1)
        self.assertEqual(self.r.inbox(NOW + 8)[0]["occurrences"], 3)
        self.assertIsNone(acquire(self.r, NOW + 8))
        self.assertEqual(self.r.inbox(NOW + 8)[0]["tier"], "digest")

    def test_deadline_priority(self):
        self.put(latest=NOW + 40)
        self.assertIsNone(acquire(self.r, NOW))
        self.assertEqual(self.r.inbox(NOW)[0]["tier"], "urgent")

    def test_untrusted_cannot_choose_worker(self):
        with self.assertRaises(ValueError):
            self.put(command=["untrusted"])
        self.put(source="other")
        self.assertIsNone(acquire(self.r, NOW))

    def test_invalid_identity_cannot_finish(self):
        self.put()
        name, job = acquire(self.r, NOW)
        finish(self.r, name, job, {"step_id": "impostor", "result": "done"}, NOW)
        self.work(["unknown"])
        self.assertTrue(self.r.inbox(NOW))

    def test_model_outage_never_jumps_to_arbitrary_handler(self):
        self.r.cfg["flows"] = {"test": dict(FLOW, auto=["triage", "beta"])}
        self.put()
        name, j = acquire(self.r, NOW)
        finish(self.r, name, j, outcome(j, "handoff", route="recheck", fallback=True), NOW)
        self.assertIsNone(acquire(self.r, NOW + 1))

    def test_live_step_superseded(self):
        self.put()
        w, j = acquire(self.r, NOW)
        self.put(at=NOW + 1, seq=2, action="新的动作")
        self.assertIsNone(acquire(self.r, NOW + 2))
        self.assertEqual(finish(self.r, w, j, outcome(j, "done"), NOW + 3), "superseded")
        self.assertFalse(acquire(self.r, NOW + 4))

    def test_malformed_state_never_executes(self):
        with self.assertRaises(ValueError):
            self.r.ingest([dict(REQ, seq=0)], NOW)


if __name__ == "__main__":
    unittest.main()
