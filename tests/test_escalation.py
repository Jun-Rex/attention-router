"""Offline checks for the transition from a routine digest to a single urgent page."""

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
import cards
import channels
import feishu_reply
import guard
from router import Router, configure
from test_policy import HUMAN, NOON

T = NOON + 7200
TARGET = T + 75 * 60
OPEN = dict(HUMAN, source="personal", latest=TARGET, expires=TARGET + 900)
CFG = {
    "routes": {"digest": "feishu_reply", "urgent": "bark", "fallback": "mac"},
    "sources": {
        "personal": {"label": "核对交付", "urgent": True},
        "mac1": {"label": "待答", "batch_after": 120},
        "ops": {"label": "巡检"},
    },
    "prefer_cards": True,
}
OK = {"state": "accepted", "reason": "ok"}


class Escalation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.r = Router(self.home / "inbox.sqlite3", configure(CFG))
        self.addCleanup(self.r.db.close)
        self.r.ingest([OPEN], T)
        self.out = []
        self.ack = None
        self.resp = OK
        mock = patch.object(feishu_reply, "send_batch", return_value=OK)
        self.chat = mock.start()
        self.addCleanup(mock.stop)
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def send(self, channel, token, title, body):
        self.out.append((channel, title, body))
        if self.ack:
            self.r.act("1.1", "ack", self.ack)
        return self.resp if channel == "bark" else OK

    def tick(self, t):
        return [it["channel"] for it in self.r.dispatch(t, self.send)]

    def test_deadline_before_next_digest(self):
        self.assertEqual(self.tick(T + 119), [])
        self.assertEqual(self.tick(T + 120), ["feishu_reply"])
        self.assertEqual(self.tick(TARGET - 61), [])
        self.assertEqual(self.tick(TARGET - 60), ["bark"])
        self.assertEqual(self.tick(TARGET + 60), [])
        self.assertEqual(len(self.out), 1)
        self.assertIn("1.1", self.out[0][2])
        self.assertNotIn(OPEN["title"], str(self.out))
        self.assertNotIn(OPEN["action"], str(self.out))

    def test_digest_accepted_is_not_ack(self):
        self.tick(T + 120)
        self.assertFalse(self.r.inbox(T + 120)[0]["ack"])
        self.r.act("1.1", "ack", T + 125)
        self.assertEqual(self.tick(TARGET), [])

    def test_snooze_cannot_hide_deadline(self):
        self.tick(T + 120)
        with self.assertRaises(ValueError):
            self.r.act("1.1", "snooze", T + 130, TARGET + 1)
        self.r.act("1.1", "snooze", T + 130, TARGET)
        self.assertEqual(self.tick(TARGET - 1), [])
        self.assertEqual(self.tick(TARGET), ["bark"])

    def test_no_page_for_stale_or_recovered(self):
        self.tick(T + 120)
        self.r.ingest([{"source": "personal", "key": "a", "state": "resolved", "seq": 2}], T + 121)
        self.assertEqual(self.tick(TARGET), [])
        self.r.ingest([dict(OPEN, seq=3)], TARGET + 1)
        self.assertEqual(self.tick(TARGET + 901), [])

    def test_cross_channel_focus_and_dedup(self):
        self.r.ingest([dict(OPEN, seq=2), dict(OPEN, key="other")], T + 10)
        with self.r.db:
            self.r.set("focus_until", TARGET + 100)
        self.assertEqual(self.tick(T + 120), [])
        self.assertEqual(self.tick(TARGET), ["bark"])
        self.assertIn("2 项", self.out[0][1])
        self.assertEqual(self.tick(TARGET + 101), [])

    def test_guests_and_health_cannot_page(self):
        self.r.ingest(
            [dict(HUMAN, source="mac1", expires=T + 900), dict(HUMAN, source="ops", latest=T)], T
        )
        self.r.act("1.1", "ack", T)
        self.assertEqual(self.tick(T + 120), ["feishu_reply"])
        self.assertEqual(self.tick(T + 850), [])
        self.assertEqual(self.tick(T + 901), [])
        self.assertEqual(self.out, [])
        self.assertEqual(self.r.inbox(T + 901)[0]["priority"], "P2")

    def test_failed_bark_mac_once(self):
        self.resp = {"state": "failed", "reason": "rejected"}
        self.assertEqual(self.tick(TARGET), ["bark", "mac"])
        self.assertEqual(self.tick(TARGET + 200), [])
        self.assertEqual([a[0] for a in self.out], ["bark", "mac"])
        with self.r.db:
            self.r.set("cycle", {"at": TARGET, "send": True})
        self.assertEqual(guard.inspect(self.home, TARGET + 120)[2], 0)

    def test_unknown_bark_respects_grace_and_ack(self):
        self.resp = {"state": "unknown", "reason": "unconfirmed"}
        self.assertEqual(self.tick(TARGET), ["bark"])
        self.assertEqual(self.tick(TARGET + 59), [])
        self.r.act("1.1", "ack", TARGET + 59)
        self.assertEqual(self.tick(TARGET + 60), [])

    def test_unknown_bark_after_grace_no_retry(self):
        self.resp = {"state": "unknown", "reason": "unconfirmed"}
        self.assertEqual(self.tick(TARGET), ["bark"])
        self.assertEqual(self.tick(TARGET + 60), ["mac"])
        self.assertEqual(self.tick(TARGET + 120), [])
        with self.assertRaises(ValueError):
            self.r.act("1.1", "retry", TARGET + 121)

    def test_recheck_after_reservation(self):
        real = self.r._send_notice

        def race(*args):
            self.r.act("1.1", "ack", TARGET)
            return real(*args)

        with patch.object(self.r, "_send_notice", side_effect=race):
            self.tick(TARGET)
        self.assertFalse(self.out)
        self.assertEqual(self.tick(TARGET + 61), [])

    def test_recheck_between_channels(self):
        self.resp = {"state": "failed", "reason": "rejected"}
        self.ack = TARGET
        self.assertEqual(self.tick(TARGET), ["bark"])
        self.assertEqual(self.tick(TARGET + 60), [])

    def test_reply_wins_real_adapter_binding(self):
        self.chat.stop()
        os.environ.update(ATTENTION_FEISHU_APP_ID="cli_example", ATTENTION_FEISHU_OPEN_ID="ou_example")
        binding = cards._digest("cli_example", "ou_example")
        with self.r.db:
            self.r.set("cards_liveness", {"at": T + 120, "ready": True, "binding": binding})
            self.r.set("card_preflight", {"at": T + 120, "state": "ready", "binding": binding})
        receipt = {
            "identity": "bot",
            "ok": True,
            "data": {"message_id": "om_sample", "chat_id": "oc_sample"},
        }
        with (
            patch.object(cards, "_cli", return_value=["fake"]),
            patch.object(
                cards.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps(receipt).encode(), b""),
            ) as cli,
        ):
            self.assertEqual(self.tick(T + 120), ["feishu_card"])
        form = json.loads(cli.call_args.kwargs["input"])
        row = form["body"]["elements"][0]["columns"][0]["elements"]
        value = row[1]["behaviors"][0]["value"]
        ev = {
            "type": cards.EVENT,
            "app_id": "cli_example",
            "operator_id": "ou_example",
            "event_id": "mock",
            "message_id": "om_sample",
            "chat_id": "oc_sample",
            "host": "im_message",
            "action_tag": "button",
            "action_value": json.dumps(value),
        }
        self.assertEqual(cards.apply_event(self.r, ev, T + 180)["state"], "recorded")
        self.assertEqual(self.tick(TARGET), [])

    def test_fallback_failure_stays_visible_without_a_third_alert(self):
        def down(channel, *args):
            return {"state": "failed", "reason": "down"}

        self.assertEqual(len(self.r.dispatch(TARGET, down)), 2)
        with self.r.db:
            self.r.set("cycle", {"at": TARGET, "send": True, "fallback": "mac"})
        self.assertEqual(guard.inspect(self.home, TARGET + 120)[2:], (1, 1))
        self.assertEqual(self.tick(TARGET + 120), [])

    def test_real_command_retains_opt_in_deadline_on_failure(self):
        import time

        latest = int(time.time()) + 600
        command = [sys.executable, "-B", str(SCRIPTS / "attention.py"), "--home", str(self.home)]
        args = [
            *command,
            "run",
            "--minutes",
            "1",
            "--title",
            "example",
            "--latest",
            str(latest),
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(3)",
        ]
        result = subprocess.run(args, capture_output=True, check=False)
        self.assertEqual(result.returncode, 3)
        items = json.loads(subprocess.check_output([*command, "inbox", "--json"]))
        self.assertEqual([i["latest"] for i in items if i["source"] == "jobs"], [latest])

    def test_recovery_after_page_does_not_send_late_mac(self):
        self.resp = {"state": "unknown", "reason": "timeout"}
        self.assertEqual(self.tick(TARGET), ["bark"])
        self.r.ingest([{"source": "personal", "key": "a", "seq": 2, "state": "resolved"}], TARGET + 10)
        self.assertEqual(self.tick(TARGET + 90), [])

    def test_unconfirmed_continuation_never_reuses_original_page(self):
        from workflow import process

        cfg = configure(
            dict(CFG, flows={"personal": {"resume": "select_file", "verify": "select_file"}})
        )
        for expires in [T + 1, T + 180]:
            with self.subTest(expires=expires):
                r = Router(":memory:", cfg)
                self.addCleanup(r.db.close)
                r.ingest([dict(OPEN, choices=["A", "B"], latest=T, expires=expires)], T)
                self.assertEqual(r.dispatch(T, self.send)[0]["channel"], "bark")
                r.act("1.1", "reply", T, "B")
                process(
                    r,
                    None,
                    clock=lambda: T + 2,
                    worker=lambda *args: {"result": "ask", "step_id": args[-1]["step_id"]},
                )
                case = r.inbox(T + 3)[0]
                self.assertEqual(case["phase"], "uncertain")
                self.assertEqual(case["tier"], "digest")
                self.assertEqual(case["priority"], "P1")
                self.assertNotIn("choices", case)
                self.assertEqual(r.dispatch(T + 3, self.send)[0]["channel"], "feishu_reply")
                self.assertFalse(r.dispatch(T + 60, self.send))
        self.assertEqual([a[0] for a in self.out], ["bark", "bark"])

    def test_no_unsafe_target_or_second_transport(self):
        p = self.home / "device.json"
        p.write_text(json.dumps({"endpoint": "https://example.invalid/example"}))
        p.chmod(0o644)
        os.environ["ATTENTION_BARK_CONFIG"] = str(p)
        self.assertFalse(channels.bark_ready())
        p.chmod(0o600)
        self.assertTrue(channels.bark_ready())
        link = self.home / "link"
        link.symlink_to(p)
        os.environ["ATTENTION_BARK_CONFIG"] = str(link)
        self.assertFalse(channels.bark_ready())
        with self.assertRaises(ValueError):
            configure({"routes": {"urgent": "mac", "fallback": "bark"}})


if __name__ == "__main__":
    unittest.main()
