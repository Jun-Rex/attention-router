"""CLI and event transport are simulated throughout. No credentials or live contacts."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
import cards
import feishu_reply
import workflow
from router import Router, configure

APP = "cli_synthetic"
PERSON = "ou_synthetic"
TOKEN = str(UUID(int=1, version=4))
NOW = 1800000000
OPEN = {
    "source": "studio",
    "key": "cut",
    "seq": 1,
    "state": "needs_human",
    "title": "选片",
    "choices": ["A", "B"],
    "action": "私有正文",
    "impact": "私有影响",
}
IDENTITY = {"identity": "bot", "appId": APP, "available": True}
RECEIPT = {"identity": "bot", "ok": True, "data": {"message_id": "om_test", "chat_id": "oc_private"}}


def reply(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data).encode(), b"")


class CardTest(unittest.TestCase):
    def setUp(self):
        self.r = Router(
            ":memory:", configure({"sources": {"studio": {"label": "样片", "card_public": True}}})
        )
        self.addCleanup(self.r.db.close)
        self.r.ingest([OPEN], NOW)
        for mock in (
            patch.dict(
                os.environ,
                {"ATTENTION_FEISHU_APP_ID": APP, "ATTENTION_FEISHU_OPEN_ID": PERSON},
                clear=True,
            ),
            patch("cards.subprocess.run"),
        ):
            self.cli = mock.start()
            self.addCleanup(mock.stop)
        with self.r.db:
            self.r.set(
                "cards_liveness", {"ready": True, "binding": cards._digest(APP, PERSON), "at": NOW}
            )

    def send(self):
        self.cli.side_effect = [reply(IDENTITY), reply(RECEIPT)]
        out = cards.send_card(self.r, TOKEN, self.r.inbox(NOW), NOW)
        self.assertEqual(out, {"state": "accepted", "reason": "ok", "receipt": "om_test"})
        cmd = self.cli.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--user-id") + 1], PERSON)
        self.assertEqual(cmd[cmd.index("--idempotency-key") + 1], TOKEN)
        self.assertEqual(cmd[cmd.index("--as") + 1], "bot")
        self.assertNotIn("--chat-id", cmd)
        self.assertEqual(cmd[cmd.index("--content") + 1], "-")
        self.card = json.loads(self.cli.call_args.kwargs["input"])
        self.assertEqual(self.card["schema"], "2.0")
        self.assertFalse(self.card["config"]["enable_forward"])
        self.assertNotIn("私有", json.dumps(self.card, ensure_ascii=False))
        self.blocks = self.card["body"]["elements"]
        self.buttons = [
            b["columns"][0]["elements"][1:] for b in self.blocks if b["tag"] == "column_set"
        ]
        for group in self.buttons:
            if group[0]["text"]["content"].startswith("我已接手"):
                self.assertEqual(group[0]["type"], "primary_filled")
            else:
                self.assertEqual({b["type"] for b in group}, {"default"})

    def event(self, button=0, group=0, **kwargs):
        key = self.buttons[group][button]["behaviors"][0]["value"]
        return dict(
            {
                "app_id": APP,
                "type": cards.EVENT,
                "event_id": "fixture",
                "operator_id": PERSON,
                "message_id": "om_test",
                "chat_id": "oc_private",
                "host": "im_message",
                "action_tag": "button",
                "action_value": json.dumps(key),
            },
            **kwargs,
        )

    def test_dispatch_reply_resume_and_verify(self):
        r = Router(
            ":memory:",
            configure(
                {
                    "sources": {"studio": {"label": "样片", "card_public": True, "urgent": True}},
                    "routes": {"urgent": "feishu_card"},
                    "flows": {"studio": {"resume": "select_file", "verify": "select_file"}},
                }
            ),
        )
        self.addCleanup(r.db.close)
        with r.db:
            r.set("cards_liveness", self.r.get("cards_liveness"))
        r.ingest([dict(OPEN, latest=NOW + 30)], NOW)
        self.cli.side_effect = [reply(IDENTITY), reply(RECEIPT)]
        result = r.dispatch(NOW, lambda *args: self.fail("unexpected transport"))
        self.assertEqual(result[0]["state"], "accepted")
        card = json.loads(self.cli.call_args.kwargs["input"])
        self.assertEqual(card["header"]["template"], "orange")
        fields = card["body"]["elements"][0]["columns"][0]["elements"]
        self.buttons = [fields[1:]]
        self.assertEqual(len(self.buttons[0]), 2)
        event = self.event(1)
        self.assertEqual(cards.apply_event(r, event, NOW + 1)["state"], "recorded")
        self.assertEqual(r.inbox(NOW + 1)[0]["phase"], "resume")
        self.assertEqual(cards.apply_event(r, event, NOW + 2)["state"], "ignored")

        def worker(_cfg, _home, name, job):
            self.assertEqual(name, "select_file")
            self.assertEqual(job["answer"], "B")
            result = "verified" if job["stage"] == "verify" else "done"
            return {"step_id": job["step_id"], "result": result}

        steps = workflow.process(r, None, clock=lambda: NOW + 3, worker=worker)
        self.assertEqual([step["stage"] for step in steps], ["resume", "verify"])
        self.assertFalse(r.inbox(NOW + 3))

    def test_reply_once(self):
        self.send()
        first = self.event(1)
        self.assertEqual(
            cards.apply_event(self.r, first, NOW + 1), {"state": "recorded", "reason": "reply"}
        )
        for event in [first, self.event(0), self.event(2)]:
            self.assertEqual(cards.apply_event(self.r, event, NOW + 2)["state"], "ignored")
        case = self.r.inbox(NOW + 2)[0]
        self.assertEqual(case["answer"], "B")
        self.assertTrue(case["ack"])

    def test_private_source_no_title_no_choice(self):
        del self.r.cfg["sources"]["studio"]["card_public"]
        self.send()
        self.assertNotIn("选片", json.dumps(self.card, ensure_ascii=False))
        self.assertEqual(
            [b["text"]["content"] for b in self.buttons[0]], ["我已接手，停止提醒", "30 分钟后再提醒"]
        )
        self.assertEqual(cards.apply_event(self.r, self.event(), NOW)["reason"], "ack")
        self.assertIsNone(self.r.inbox(NOW)[0]["answer"])

    def test_callback_rejects_forgery(self):
        self.send()
        for bad in [
            {"app_id": "cli_bad"},
            {"operator_id": "ou_bad"},
            {"message_id": "om_bad"},
            {"chat_id": "oc_wrong"},
            {"action_tag": "form"},
            {"type": "text"},
            {"form_value": "form"},
            {"host": "im_top_notice"},
            {"action_value": "{"},
            {"action_value": '{"attention":"tampered"}'},
            {"event_id": ""},
        ]:
            self.assertEqual(cards.apply_event(self.r, self.event(**bad), NOW)["state"], "ignored")
        self.assertFalse(self.r.inbox(NOW)[0]["ack"])
        self.assertEqual(cards.apply_event(self.r, self.event(), NOW + cards.TTL)["state"], "ignored")

    def test_snooze_invalidates_old_buttons(self):
        self.send()
        self.assertEqual(cards.apply_event(self.r, self.event(2), NOW)["reason"], "snooze")
        self.assertEqual(self.r.inbox(NOW)[0]["snooze"], NOW + 1800)
        self.assertEqual(cards.apply_event(self.r, self.event(1), NOW + 1900)["state"], "ignored")

    def test_latest_limits_snooze(self):
        self.r.ingest([dict(OPEN, seq=2, latest=NOW + 1801)], NOW)
        self.send()
        self.assertEqual(cards.apply_event(self.r, self.event(2), NOW + 2)["state"], "ignored")
        self.assertEqual(cards.apply_event(self.r, self.event(1), NOW + 3)["state"], "recorded")

    def test_terminal_and_changed_request(self):
        self.send()
        self.r.ingest([dict(OPEN, seq=2, choices=["B", "C"])], NOW)
        self.assertEqual(cards.apply_event(self.r, self.event(0), NOW)["state"], "ignored")
        self.send()
        self.r.ingest([{"source": "studio", "key": "cut", "seq": 3, "state": "resolved"}], NOW)
        self.assertEqual(cards.apply_event(self.r, self.event(0), NOW)["state"], "ignored")

    def test_new_card_replaces_prior_one(self):
        self.send()
        old = self.event()
        self.send()
        self.assertEqual(cards.apply_event(self.r, old, NOW)["state"], "ignored")
        self.assertEqual(cards.apply_event(self.r, self.event(), NOW)["state"], "recorded")

    def test_digest_separate_decisions(self):
        self.r.ingest([dict(OPEN, key=f"cut{i}") for i in range(5)], NOW)
        self.send()
        self.assertEqual(len(self.blocks), 4)
        self.assertIn("另有 3 项", self.blocks[-1]["text"]["content"])
        for i in range(3):
            e = self.event(1, i, event_id=str(i))
            self.assertEqual(cards.apply_event(self.r, e, NOW)["state"], "recorded")
        self.assertEqual(sum(i["ack"] for i in self.r.inbox(NOW)), 3)

    def test_fail_closed_when_unbound_or_offline(self):
        self.assertTrue(cards.available(self.r, NOW))
        for t in (NOW - 1, NOW + 46):
            self.assertEqual(
                cards.send_card(self.r, TOKEN, self.r.inbox(t), t)["reason"], "cards_offline"
            )
        self.cli.assert_not_called()
        self.cli.side_effect = [reply(dict(IDENTITY, appId="cli_other"))]
        self.assertEqual(cards.send_card(self.r, TOKEN, self.r.inbox(NOW), NOW)["state"], "failed")
        self.assertEqual(self.cli.call_count, 1)

    @patch("cards.time.time", return_value=NOW)
    @patch("cards.subprocess.Popen")
    def test_bound_listener(self, popen, clock):
        self.send()
        self.cli.side_effect = [reply(IDENTITY)]
        stop = threading.Event()

        def stderr():
            yield (cards.READY + "\n").encode()
            stop.wait(timeout=2)

        proc = popen.return_value.__enter__.return_value
        proc.stderr = stderr()
        data = self.event(1)
        del data["app_id"]
        proc.stdout = io.BytesIO(("invalid\n" + json.dumps(data) + "\n").encode())
        self.assertEqual(cards.listen(self.r), 1)
        stop.set()
        self.assertFalse(cards.available(self.r, NOW))
        self.assertEqual(self.r.inbox(NOW)[0]["answer"], "B")
        self.assertEqual(popen.call_args.args[0][-5:], ["event", "consume", cards.EVENT, "--as", "bot"])

    def test_definitive_rejection(self):
        error = json.dumps({"ok": False, "error": {"type": "authorization"}}).encode()
        self.cli.side_effect = [reply(IDENTITY), subprocess.CompletedProcess([], 1, b"", error)]
        self.assertEqual(cards.send_card(self.r, TOKEN, self.r.inbox(NOW), NOW)["state"], "failed")

    def test_ambiguous_receipt_is_not_retried(self):
        for response in [reply({}), subprocess.TimeoutExpired(["mock"], 1)]:
            self.cli.side_effect = [reply(IDENTITY), response]
            self.assertEqual(cards.send_card(self.r, TOKEN, self.r.inbox(NOW), NOW)["state"], "unknown")
            self.assertEqual(self.cli.call_count, 2)
            self.cli.reset_mock()

    def reserve(self, channel, at=NOW, state="unknown", reason="reserved"):
        with self.r.db:
            self.r.db.execute(
                "INSERT OR REPLACE INTO deliveries VALUES(?,?,?,?,?,?,NULL)",
                (TOKEN, at, "digest", channel, state, reason),
            )

    def receive(self, event, waiting=None):
        handler = cards.apply_event if event["type"] == cards.EVENT else feishu_reply.apply_event
        with patch("cards.time.time", return_value=NOW):
            return cards._receive(self.r, event["type"], event, APP, PERSON, handler, waiting)

    def text(self, **changes):
        return {
            "type": feishu_reply.EVENT,
            "sender_id": PERSON,
            "sender_type": "user",
            "chat_type": "p2p",
            "chat_id": "oc_private",
            "message_id": "om_private_reply",
            "message_type": "text",
            "create_time": str(NOW * 1000),
            "content": "B",
            "reply_to": "om_test",
            **changes,
        }

    def delay_receipt(self, is_card):
        self.reserve("feishu_card" if is_card else "feishu_reply")
        with self.r.db:
            buttons = self.r.db.execute("SELECT * FROM card_buttons").fetchall()
            self.r.db.execute("DELETE FROM card_buttons")
            if not is_card:
                self.r.db.execute("UPDATE reply_codes SET message=NULL")

        def finish_send():
            with self.r.db:
                self.r.db.executemany("INSERT INTO card_buttons VALUES(?,?,?,?,?,?,?,?,?)", buttons)
                if not is_card:
                    self.r.db.execute("UPDATE reply_codes SET message='om_test'")
                self.r.db.execute("UPDATE deliveries SET state='accepted', reason='ok'")

        return finish_send

    def race(self, event):
        is_card = event["type"] == cards.EVENT
        handler = cards.apply_event if is_card else feishu_reply.apply_event
        finish_send = self.delay_receipt(is_card)
        waiting = {}
        with patch("cards.time") as clock:
            clock.monotonic.return_value = 0
            self.assertEqual(self.receive(event, waiting)["state"], "ignored")
            self.assertEqual(self.receive(event, waiting)["state"], "ignored")
            self.assertEqual(len(waiting), 1)
            self.assertNotIn("content", repr(waiting))
            self.assertNotIn("#A35E B", repr(waiting))
            for tick in range(1, 7):
                clock.monotonic.return_value = tick / 2
                clock.time.return_value = NOW + tick / 2
                self.assertEqual(len(waiting), 1)
                if tick == 6:
                    finish_send()
                cards._recheck(self.r, event["type"], APP, PERSON, handler, waiting)
            self.assertFalse(waiting)
            self.assertEqual(self.receive(event, waiting)["state"], "ignored")
            clock.sleep.assert_not_called()
        self.assertEqual(self.r.inbox(NOW + 3)[0]["answer"], "B")
        self.assertEqual(self.cli.call_count, 2)
        self.assertNotIn("om_private_reply", "".join(self.r.db.iterdump()))

    def test_fast_card_before_receipt(self):
        self.send()
        self.race(self.event(1))

    def send_text(self):
        with self.r.db:
            self.r.set(feishu_reply.HEARTBEAT, self.r.get("cards_liveness"))
        self.cli.side_effect = [reply(IDENTITY), reply(RECEIPT)]
        with patch("feishu_reply._random_code", return_value="A35E"):
            sent = feishu_reply.send_batch(self.r, TOKEN, self.r.inbox(NOW), NOW)
        self.assertEqual(sent["state"], "accepted")

    def test_fast_quote_before_receipt(self):
        self.send_text()
        self.race(self.text())

    def test_fast_short_code_before_receipt(self):
        self.send_text()
        self.race(self.text(content="#A35E B", reply_to=None))

    @patch("cards.time.sleep")
    def test_only_enqueue_eligible_events(self, sleep):
        waiting = {}
        self.reserve("feishu_reply")
        for changes in [
            {"content": "普通消息"},
            {"reply_to": None},
            {"reply_to": None, "content": "#AAAA B"},
            {"sender_id": "ou_other"},
            {"app_id": "cli_other"},
            {"chat_type": "group"},
            {"create_time": str((NOW - 60) * 1000)},
        ]:
            self.assertEqual(self.receive(self.text(**changes), waiting)["state"], "ignored")
        for args in [
            ("feishu_card",),
            ("feishu_reply", NOW - 60),
            ("feishu_reply", NOW, "unknown", "card_unconfirmed"),
            ("feishu_reply", NOW, "failed"),
        ]:
            self.reserve(*args)
            self.assertEqual(self.receive(self.text(), waiting)["state"], "ignored")
        self.send()
        self.reserve("feishu_card")
        for change in [{"operator_id": "ou_other"}, {"action_value": "{}"}]:
            self.assertEqual(self.receive(self.event(**change), waiting)["state"], "ignored")
        self.assertFalse(waiting)
        self.reserve("feishu_reply")
        event = self.text(reply_to="om_unknown")
        self.assertEqual(self.receive(event, waiting)["state"], "ignored")
        self.assertEqual(len(waiting), 1)
        sleep.assert_not_called()
        self.assertFalse(self.r.inbox(NOW)[0]["ack"])

    def test_queue_is_bounded_and_new_reservations_do_not_extend_deadlines(self):
        waiting = {}
        self.reserve("feishu_reply", NOW - 18)
        with patch("cards.time") as clock:
            clock.monotonic.return_value = 100
            for index in range(cards._PENDING_LIMIT + 4):
                self.receive(self.text(message_id=f"om_msg_{index}"), waiting)
            self.assertEqual(len(waiting), cards._PENDING_LIMIT)
            self.assertIn("om_msg_0", waiting)
            self.reserve("feishu_reply", NOW + 1)
            for seconds in (1, 2):
                clock.monotonic.return_value = 100 + seconds
                clock.time.return_value = NOW + seconds
                cards._recheck(
                    self.r, feishu_reply.EVENT, APP, PERSON, feishu_reply.apply_event, waiting
                )
                self.assertEqual(bool(waiting), seconds < 2)
            clock.sleep.assert_not_called()
        self.assertFalse(self.r.inbox(NOW + 2)[0]["ack"])
        self.cli.assert_not_called()

    def test_listener_rechecks_without_blocking_messages_or_heartbeat(self):
        self.send_text()
        finish_send = self.delay_receipt(False)
        elapsed = 0
        handled = []
        messages = [
            self.text(content="#A35E B", reply_to=None),
            self.text(content="普通消息", message_id="om_other"),
        ]

        def read_line(timeout):
            nonlocal elapsed
            if messages:
                return json.dumps(messages.pop(0)).encode()
            self.assertGreaterEqual(timeout, 0.1)
            elapsed += timeout
            if elapsed == 16:
                status = self.r.get(feishu_reply.HEARTBEAT)
                self.assertEqual(status["at"], NOW + 15)
                self.assertTrue(status["ready"])
                finish_send()
            if elapsed > 16:
                return None
            raise cards.queue.Empty

        def handler(router, event, now):
            handled.append((event["message_id"], now))
            return feishu_reply.apply_event(router, event, now)

        self.cli.side_effect = [reply(IDENTITY)]
        with (
            patch("cards.time") as clock,
            patch("cards.queue.Queue") as queues,
            patch("cards.threading"),
            patch("cards.subprocess.Popen"),
        ):
            clock.time.side_effect = lambda: NOW + elapsed
            clock.monotonic.side_effect = lambda: elapsed
            queues.return_value.get.side_effect = read_line
            self.assertEqual(
                cards._listen(self.r, feishu_reply.EVENT, feishu_reply.HEARTBEAT, handler), 1
            )
            clock.sleep.assert_not_called()
            self.assertLess(queues.return_value.get.call_count, 40)
        self.assertEqual(
            handled,
            [
                ("om_private_reply", NOW),
                ("om_other", NOW),
                ("om_private_reply", NOW + 16),
            ],
        )
        self.assertEqual(self.r.inbox(NOW + 16)[0]["answer"], "B")
        self.assertFalse(self.r.get(feishu_reply.HEARTBEAT)["ready"])
        self.assertEqual(self.cli.call_count, 3)

    def test_receive_reloads_sources_and_rejects_invalid_config(self):
        self.send()
        with tempfile.TemporaryDirectory() as folder:
            self.r.config_path = Path(folder) / "config.json"
            self.r.config_path.write_text("{")
            self.assertEqual(self.receive(self.event())["state"], "ignored")
            self.assertFalse(self.r.inbox(NOW)[0]["ack"])
            self.r.config_path.write_text(json.dumps({"sources": self.r.cfg["sources"]}))
            self.r.cfg = configure({})
            self.assertEqual(self.receive(self.event())["state"], "recorded")
            self.assertEqual(self.r.inbox(NOW)[0]["answer"], "A")


if __name__ == "__main__":
    unittest.main()
