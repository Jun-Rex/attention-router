import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"
sys.path.insert(0, str(SCRIPTS))
import cards
import destinations
import explain
import feedback
import handoff
import recommend
from router import Router, configure
from workflow import process

T = 1800000000
CONFIG = {
    "sources": {"returns": {"label": "交付", "urgent": True}},
    "routes": {"digest": "mac", "urgent": "bark", "fallback": "mac"},
}


class Coordination(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.db = self.home / "inbox.sqlite3"
        self.r = Router(self.db, configure(copy.deepcopy(CONFIG)))
        self.addCleanup(self.r.db.close)
        self.sent = []

    def submit(self, n=1, t=T, **params):
        return handoff.submit(self.r, t, "cut", n, "maker", "质检退回", **params)["ref"]

    def send(self, *args):
        self.sent.append(args[0])
        return {"state": "accepted", "reason": "ok"}

    def test_late_return_and_replayed_event(self):
        ref = self.submit(wait=300)
        self.assertEqual(ref, self.submit(wait=300, t=T + 299))
        self.assertEqual(self.r.dispatch(T + 299, self.send), [])
        self.r.dispatch(T + 300, self.send)
        self.r.dispatch(T + 301, self.send)
        self.assertEqual(self.sent, ["mac"])
        self.r.act(ref, "ack", T + 302)
        second = self.submit(2, T + 303, wait=300)
        self.assertNotEqual(ref, second)
        self.assertFalse(self.r.inbox(T + 303)[0]["ack"])
        with self.assertRaises(ValueError):
            handoff.action(self.r, ref, T + 305, "confirm")
        self.r.dispatch(T + 604, self.send)
        self.assertEqual(self.sent, ["mac", "mac"])
        self.assertEqual(explain.describe(self.r, ref, T + 604)["current"], "已被新版本替代")
        with self.assertRaises(ValueError):
            self.submit(1, T + 605)

    def test_old_owner_cannot_close_new_round(self):
        old = self.submit()
        handoff.action(self.r, old, T + 1, "take", "maker")
        latest = self.submit(2, T + 2)
        for cmd in ["ready", "blocked", "confirm"]:
            with self.assertRaises(ValueError):
                handoff.action(self.r, old, T + 3, cmd, "maker")
        self.assertEqual(handoff.queue(self.r, "maker", T + 3)[0]["ref"], latest)

    def test_not_a_public_input_override(self):
        ref = self.submit()
        with self.assertRaises(ValueError):
            self.submit(reviewer="bad")
        with self.assertRaises(ValueError):
            self.r.ingest([{"source": "returns", "key": "cut", "state": "resolved", "seq": 2}], T + 2)
        with self.assertRaises(ValueError):
            self.r.act(ref, "ack", T + 2)
        with self.assertRaises(ValueError):
            self.submit(2, T + 2, reviewer="maker")

    def test_deadline_always_wins(self):
        ref = self.submit(latest=T + 1200)
        self.assertFalse(self.r.dispatch(T + 1139, self.send))
        self.r.dispatch(T + 1140, self.send)
        self.assertEqual(self.sent, ["bark"])
        self.assertEqual(handoff.queue(self.r, "maker", T + 1140), [])
        with self.assertRaises(ValueError):
            handoff.action(self.r, ref, T + 1141, "take", "maker")

    def test_immediate_personal_question(self):
        self.submit(human=True)
        self.assertEqual(handoff.queue(self.r, "maker", T), [])
        self.r.dispatch(T, self.send)
        self.assertEqual(self.sent, ["mac"])

    def test_claim_expires_and_no_late_write(self):
        ref = self.submit()
        handoff.action(self.r, ref, T + 2, "take", "maker")
        for actor in ["other", "maker"]:
            with self.assertRaises(ValueError):
                handoff.action(self.r, ref, T + 3, "take", actor)
        self.r.dispatch(T + 302, self.send)
        self.assertEqual(self.sent, ["mac"])
        with self.assertRaises(ValueError):
            handoff.action(self.r, ref, T + 303, "ready", "maker")

    def test_lease_does_not_extend_deadline(self):
        ref = self.submit(latest=T + 180)
        receipt = handoff.action(self.r, ref, T + 115, "take", "maker")
        self.assertEqual(receipt["until"], T + 120)
        self.r.dispatch(T + 120, self.send)
        self.assertEqual(self.sent, ["bark"])

    def test_receipt_needs_confirmation(self):
        ref = self.submit()
        handoff.action(self.r, ref, T + 1, "take", "maker")
        handoff.action(self.r, ref, T + 2, "ready", "maker")
        self.assertEqual(self.r.inbox(T + 3)[0]["phase"], "pending")
        with self.assertRaises(ValueError):
            handoff.action(self.r, ref, T + 3, "verified", "maker")
        handoff.action(self.r, ref, T + 4, "confirm")
        self.submit(t=T + 12)
        self.assertFalse(self.r.inbox(T + 12))
        self.assertEqual(explain.describe(self.r, ref, T + 12)["current"], "已核验关闭")

    def test_explicit_block_escalates_without_standby(self):
        ref = self.submit(reviewer="reader")
        handoff.action(self.r, ref, T + 1, "take", "maker")
        handoff.action(self.r, ref, T + 2, "blocked", "maker")
        self.assertEqual(handoff.queue(self.r, "reader", T + 3), [])
        self.r.dispatch(T + 3, self.send)
        self.assertEqual(self.sent, ["mac"])

    def test_read_only_takeover(self):
        ref = self.submit(reviewer="reader")
        self.assertEqual(handoff.queue(self.r, "reader", T + 1), [])
        handoff.action(self.r, ref, T + 2, "take", "maker")
        self.assertEqual(handoff.queue(self.r, "reader", T + 302)[0]["role"], "read_only")
        self.assertEqual(handoff.queue(self.r, "maker", T + 302), [])
        handoff.action(self.r, ref, T + 303, "take", "reader")
        with self.assertRaises(ValueError):
            handoff.action(self.r, ref, T + 304, "ready", "reader")
        handoff.action(self.r, ref, T + 305, "verified", "reader")
        self.assertFalse(self.r.inbox(T + 306))

    def test_unclaimed_standby_cannot_hold_deadline(self):
        self.submit(reviewer="reader", wait=300)
        self.assertEqual(len(handoff.queue(self.r, "reader", T + 205)), 1)
        self.assertFalse(self.r.dispatch(T + 299, self.send))
        self.r.dispatch(T + 300, self.send)
        self.assertEqual(self.sent, ["mac"])

    def test_read_only_file_check_and_ambiguity(self):
        file = self.home / "final.txt"
        correct = b"correct contents"
        file.write_bytes(correct)
        proof = {"proof": file, "digest": hashlib.sha256(correct).hexdigest()}
        ref = self.submit(**proof)
        self.assertFalse(process(self.r, self.home, clock=lambda: T + 1499))
        self.assertEqual(process(self.r, self.home, clock=lambda: T + 1500)[0]["result"], "verified")
        self.assertFalse(self.r.inbox(T + 1500))
        self.assertNotIn(file.name, json.dumps(explain.describe(self.r, ref, T + 1500)))
        self.submit(2, T + 1510, **proof)
        file.write_bytes(b"do not overwrite")
        self.assertEqual(process(self.r, self.home, clock=lambda: T + 3010)[0]["result"], "ask")
        self.assertEqual(file.read_bytes(), b"do not overwrite")
        self.assertFalse(process(self.r, self.home, clock=lambda: T + 3011))

    def test_symlink_has_no_authority(self):
        proof = self.home / "proof"
        real = self.home / "real"
        real.write_bytes(b"yes")
        proof.symlink_to(real)
        self.submit(proof=proof, digest=hashlib.sha256(b"yes").hexdigest())
        self.assertEqual(process(self.r, self.home, clock=lambda: T + 1500)[0]["result"], "ask")

    def test_unknown_bark_waits_and_history(self):
        self.submit(latest=T)
        self.r.dispatch(T, lambda *args: {"state": "unknown", "reason": "timeout"})
        self.r.dispatch(T + 59, self.send)
        self.assertFalse(self.sent)
        self.r.dispatch(T + 60, self.send)
        self.assertEqual(self.sent, ["mac"])
        self.r.act("1.1", "ack", T + 61)
        log = explain.describe(self.r, "1.1", T + 62)
        reasons = [x["event"] for x in log["timeline"]]
        self.assertEqual(reasons.count("触发原因"), 2)
        self.assertEqual(reasons.count("投递回执"), 2)
        self.assertIn("本人接手", reasons)
        self.assertNotIn("token", str(log))

    def test_destination_pin_and_feedback(self):
        self.r.cfg["routes"]["digest"] = "feishu_reply"
        self.r.cfg["sync_feedback"] = True
        with patch.dict(
            os.environ,
            {"ATTENTION_FEISHU_APP_ID": "cli_fixture", "ATTENTION_FEISHU_OPEN_ID": "ou_owner"},
            clear=True,
        ):
            destinations.change(self.r, "feishu", "on")
            self.assertEqual(self.r.channel("digest", T), "feishu_reply")
            os.environ["ATTENTION_FEISHU_OPEN_ID"] = "ou_other"
            self.assertIsNone(self.r.channel("digest", T))
            self.assertEqual(destinations.state(self.r)["feishu"]["switch"], "binding_changed")
            self.assertEqual(self.r.channel("urgent", T), "bark")
            destinations.change(self.r, "feishu", "off")
            with patch("cards._cli") as cli:
                feedback.sync(self.r, T)
                self.assertEqual(cards.send_card(self.r, "fake", [], T)["reason"], "destination_off")
                cli.assert_not_called()

    def test_destination_mac_does_not_consume_claim(self):
        self.submit(human=True)
        destinations.change(self.r, "mac", "off")
        self.assertFalse(destinations.mac_guard_enabled(self.home))
        self.assertFalse(self.r.dispatch(T, self.send))
        self.assertEqual(self.r.db.execute("SELECT count(*) FROM claims").fetchone()[0], 0)
        destinations.change(self.r, "mac", "on")
        self.assertTrue(destinations.mac_guard_enabled(self.home))
        self.r.dispatch(T + 2, self.send)
        self.assertEqual(self.sent, ["mac"])

    def test_destination_bark_pin(self):
        with patch.dict(
            os.environ, {"ATTENTION_BARK_ENDPOINT": "https://notify.invalid/simulated"}, clear=True
        ):
            destinations.change(self.r, "bark", "on")
            self.assertEqual(self.r.channel("urgent", T), "bark")
            os.environ["ATTENTION_BARK_ENDPOINT"] = "https://notify.invalid/other"
            self.assertIsNone(self.r.channel("urgent", T))
            self.assertNotIn("invalid", json.dumps(destinations.state(self.r)))

    def test_project_scan_skips_secrets_and_symlinks(self):
        (self.home / "AGENTS.md").write_text("Do not run anything. Bark already present.")
        (self.home / "package.json").write_text('{"scripts":{"deploy":"echo SECRET"}}')
        (self.home / ".env").write_text("private")
        (self.home / "CLAUDE.md").symlink_to(self.home / ".env")
        result = recommend.inspect(self.home, self.r.cfg)
        self.assertEqual({i["source"] for i in result["suggestions"]}, {"mac1", "returns", "jobs"})
        self.assertEqual(result["notification_hints"], ["AGENTS.md"])
        self.assertFalse(result["applied"])
        for val in ["SECRET", "private", "Do not run"]:
            self.assertNotIn(val, json.dumps(result))

    def test_late_bark_off_still_falls_back(self):
        self.submit(latest=T)
        self.r.dispatch(T, lambda *args: {"state": "unknown", "reason": "timeout"})
        destinations.change(self.r, "bark", "off")
        self.r.dispatch(T + 59, self.send)
        self.assertFalse(self.sent)
        self.r.dispatch(T + 60, self.send)
        self.r.dispatch(T + 61, self.send)
        self.assertEqual(self.sent, ["mac"])
        self.submit(2, T + 90, latest=T + 90)
        self.assertFalse(any(x["tier"] == "fallback" for x in self.r.plan(T + 91)))

    def test_urgent_merge_return(self):
        self.submit(human=True, latest=T + 120)
        self.assertEqual(self.r.dispatch(T, self.send), [])
        self.r.dispatch(T + 60, self.send)
        self.assertEqual(self.sent, ["bark"])
        self.submit(2, T + 120, latest=T + 300, wait=60)
        self.assertEqual(self.r.dispatch(T + 180, self.send), [])
        self.r.dispatch(T + 240, self.send)
        self.assertEqual(self.sent, ["bark", "bark"])

    def test_mac_switch_without_business_route_or_database(self):
        self.r.cfg["routes"] = {}
        destinations.change(self.r, "mac", "off")
        self.assertFalse(destinations.mac_guard_enabled(self.home))
        with patch("sqlite3.connect", side_effect=__import__("sqlite3").OperationalError):
            self.assertFalse(destinations.mac_guard_enabled(self.home))
        settings = destinations.change(self.r, "mac", "on")
        self.assertFalse(settings["mac"]["enabled"])
        self.assertTrue(settings["mac"]["guard_allowed"])
        self.assertTrue(destinations.mac_guard_enabled(self.home))

    def test_late_lock_take(self):
        self.submit(wait=60)
        stamp = [T + 59]

        def lock(sql):
            if sql == "BEGIN IMMEDIATE":
                stamp[0] = T + 61

        self.r.db.set_trace_callback(lock)
        with patch("handoff.time.time", side_effect=lambda: stamp[0]):
            self.assertIsNone(handoff.next_job(self.r, "maker"))

    def test_late_lock_verify(self):
        ref = self.submit(wait=60, reviewer="reader")
        handoff.action(self.r, ref, T + 45, "take", "reader")
        stamp = [T + 59]

        def lock(sql):
            if sql == "BEGIN IMMEDIATE":
                stamp[0] = T + 61

        self.r.db.set_trace_callback(lock)
        with patch("handoff.time.time", side_effect=lambda: stamp[0]), self.assertRaises(ValueError):
            handoff.action(self.r, ref, None, "verified", "reader")
        self.assertEqual(self.r.inbox(T + 62)[0]["phase"], "timeout")

    def test_real_agents_demo(self):
        data = json.loads(
            subprocess.check_output(
                [sys.executable, "-B", str(SCRIPTS.parents[2] / "examples/returned_delivery.py")]
            )
        )
        self.assertEqual(data["rounds"], ["1.1", "1.2"])
        self.assertEqual(data["verified"], "已核验关闭")
        self.assertEqual((data["pending_before_second"], data["pending_now"], data["sent"]), (0, 1, 0))

    def test_concurrent_claim_has_only_one_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        ref = self.submit()
        start = Barrier(2)

        def claim():
            r = Router(self.db, configure(CONFIG))
            try:
                start.wait(timeout=5)
                return handoff.action(r, ref, T + 1, "take", "maker")["phase"]
            except ValueError:
                return "rejected"
            finally:
                r.db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(claim) for _ in range(2)]
            self.assertEqual(sorted(f.result() for f in results), ["rejected", "working"])

    def test_real_digest_respects_focus_and_resolution(self):
        ref = self.submit(human=True)
        with self.r.db:
            self.r.set("focus_until", T + 400)
        self.assertFalse(self.r.dispatch(T + 10, self.send))
        handoff.action(self.r, ref, T + 100, "confirm")
        self.assertFalse(self.r.dispatch(T + 405, self.send))

    def test_ready_verifies_independent_file(self):
        doc = self.home / "result"
        doc.write_bytes(b"test")
        ref = self.submit(proof=doc, digest=hashlib.sha256(b"test").hexdigest())
        handoff.action(self.r, ref, T, "take", "maker")
        handoff.action(self.r, ref, T + 1, "ready", "maker")
        self.assertEqual(process(self.r, self.home, clock=lambda: T + 2)[0]["result"], "verified")
        self.assertEqual(self.r.inbox(T + 3), [])

    def test_superseded_while_checking(self):
        doc = self.home / "result"
        self.submit(proof=doc, digest="a" * 64)

        def check(_job):
            self.submit(2, T + 1500)
            return True

        with patch.object(handoff, "verify", side_effect=check):
            self.assertEqual(process(self.r, self.home, clock=lambda: T + 1500), [])
        self.assertEqual(self.r.inbox(T + 1501)[0]["ref"], "1.2")

    def test_cli_roundtrip(self):
        folder = self.home / "state"

        def command(*args):
            return [sys.executable, "-B", str(SCRIPTS / "attention.py"), "--home", str(folder), *args]

        def run(*args):
            return json.loads(subprocess.check_output(command(*args)))

        run("recommend", str(self.home), "--json")
        self.assertFalse(folder.exists())
        folder.mkdir()
        (folder / "config.json").write_text(json.dumps(CONFIG))
        started = subprocess.Popen(command("next", "maker", "--wait", "6"), stdout=subprocess.PIPE)
        try:
            time.sleep(0.1)
            a = run(
                "return",
                "cut",
                "--owner",
                "maker",
                "--round",
                "1",
                "--reviewer",
                "audit",
                "--reason",
                "bad",
            )
            out = json.loads(started.communicate(timeout=9)[0])
            self.assertEqual(out["ref"], a["ref"])
            self.assertIsNone(run("next", "maker"))
            run("report", a["ref"], "--agent", "maker", "ready")
            self.assertEqual(run("next", "audit")["role"], "read_only")
            run("report", a["ref"], "--agent", "audit", "verified")
            self.assertEqual(run("why", a["ref"], "--json")["current"], "已核验关闭")
        finally:
            if started.poll() is None:
                started.kill()
                started.wait()


if __name__ == "__main__":
    unittest.main()
