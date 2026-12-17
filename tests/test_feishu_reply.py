"""Exercise direct-message replies without starting a Feishu client."""

import io
import json
import os
import re
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
import cards
import feishu_reply as replies
import workflow
from router import Router, configure

APP = "cli_localfixture"
USER = "ou_fixture"
NOW = 1800000000
TOKEN = str(UUID(int=2, version=4))
ITEM = {
    "source": "studio",
    "key": "film",
    "seq": 1,
    "state": "needs_human",
    "title": "请选片段",
    "action": "私有操作",
    "impact": "私有影响",
    "choices": ["远景", "近景"],
}
APP_INFO = {"identity": "bot", "appId": APP, "available": True}


def result(obj):
    return subprocess.CompletedProcess([], 0, json.dumps(obj).encode(), b"")


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.r = Router(
            ":memory:",
            configure({"sources": {"studio": {"label": "剪辑", "card_public": True, "urgent": True}}}),
        )
        self.addCleanup(self.r.db.close)
        self.r.ingest([ITEM], NOW)
        env = patch.dict(
            os.environ, {"ATTENTION_FEISHU_APP_ID": APP, "ATTENTION_FEISHU_OPEN_ID": USER}, clear=True
        )
        env.start()
        self.addCleanup(env.stop)
        cli = patch("cards.subprocess.run")
        self.cli = cli.start()
        self.addCleanup(cli.stop)
        with self.r.db:
            self.r.set(
                replies.HEARTBEAT, {"at": NOW, "ready": True, "binding": cards._digest(APP, USER)}
            )

    def mock_receipt(self, original):
        self.cli.side_effect = [
            result(APP_INFO),
            result(
                {
                    "ok": True,
                    "identity": "bot",
                    "data": {"message_id": original, "chat_id": "oc_private"},
                }
            ),
        ]

    def send(self, original="om_initial"):
        self.mock_receipt(original)
        sent = replies.send_batch(self.r, TOKEN, self.r.inbox(NOW), NOW)
        self.assertEqual(sent["state"], "accepted")
        self.assertEqual(sent["receipt"], original)
        cmd = self.cli.call_args.args[0]
        for key, value in {
            "--msg-type": "text",
            "--content": "-",
            "--as": "bot",
            "--user-id": USER,
            "--idempotency-key": TOKEN,
        }.items():
            self.assertEqual(cmd[cmd.index(key) + 1], value)
        self.assertNotIn("--chat-id", cmd)
        body = json.loads(self.cli.call_args.kwargs["input"])["text"]
        self.assertNotIn("私有", body)
        return body

    def event(self, command, **changes):
        return {
            "app_id": APP,
            "type": replies.EVENT,
            "sender_type": "user",
            "sender_id": USER,
            "chat_type": "p2p",
            "chat_id": "oc_private",
            "message_type": "text",
            "content": command,
            "reply_to": "om_initial",
            "message_id": "om_usersecret",
            "event_id": "delivery",
            "create_time": str(NOW * 1000),
            **changes,
        }

    def process(self, command, now=NOW, **changes):
        return replies.apply_event(self.r, self.event(command, **changes), now)["state"]

    @staticmethod
    def code(body):
        return re.search(r"#[2-9A-HJ-NP-Z]{4}\b", body)[0]

    def test_no_quote_private_and_single_use(self):
        del self.r.cfg["sources"]["studio"]["card_public"]
        tag = self.code(self.send())
        for text in [
            "接手",
            tag + "接手",
            tag + " 接手。",
            tag + " 1A",
            tag + " 接手\n",
            tag + " 1 接手 1 推迟",
        ]:
            self.assertEqual(self.process(text, reply_to=None), "ignored")
        event = self.event(tag + " 接手")
        del event["reply_to"]
        self.assertEqual(replies.apply_event(self.r, event, NOW)["state"], "recorded")
        self.assertTrue(self.r.inbox(NOW)[0]["ack"])
        self.assertEqual(self.process(tag + " 推迟", reply_to="", message_id="om_second"), "ignored")
        dump = "".join(self.r.db.iterdump())
        self.assertNotIn(tag, dump)
        self.assertNotIn("om_usersecret", dump)

    def test_no_quote_challenge_bound_to_sender_and_chat(self):
        tag = self.code(self.send())
        for extra in (
            {"chat_id": "oc_other"},
            {"sender_id": "ou_other"},
            {"app_id": "cli_bad"},
            {"chat_type": "group"},
            {"sender_type": "bot"},
            {"update_time": "1"},
            {"reply_to": "om_elsewhere"},
            {"root_id": "om_other"},
            {"mentions": [{"key": "somebody"}]},
        ):
            self.assertEqual(self.process(tag + " B", **{"reply_to": None, **extra}), "ignored")
        self.assertEqual(self.process(tag + " B", reply_to="om_initial"), "ignored")
        self.assertEqual(self.process(tag.lower() + " b", reply_to=""), "recorded")
        self.assertEqual(self.r.inbox(NOW)[0]["answer"], "近景")

    def test_code_batch_and_native_reply_share_single_use(self):
        self.r.ingest([dict(ITEM, key="two")], NOW)
        tag = self.code(self.send())
        self.assertEqual(self.process(tag + " B", reply_to=None), "ignored")
        self.assertEqual(self.process(tag + " 1B", reply_to=None), "recorded")
        self.assertEqual(self.process("1A", message_id="om_next"), "ignored")
        self.assertEqual(self.process(tag + " 2B", reply_to=None), "ignored")
        self.assertEqual(self.process("2A", message_id="om_next"), "recorded")
        self.assertEqual([e["answer"] for e in self.r.inbox(NOW)], ["近景", "远景"])

    def test_code_collision_expiration_and_stale_reply(self):
        with patch.object(replies, "_random_code", side_effect=["A35E", "A35E", "CAFE"]):
            tag = self.code(self.send())
            fresh = self.code(self.send("om_new"))
        self.assertEqual(tag, "#A35E")
        self.assertEqual(fresh, "#CAFE")
        self.assertEqual(self.process(tag + " B", reply_to=None), "ignored")
        self.assertEqual(self.process("B"), "ignored")
        self.assertEqual(self.process(fresh + " B", NOW + cards.TTL, reply_to=None), "ignored")
        self.assertEqual(self.process(fresh + " A", reply_to=None), "recorded")

    def test_stale_version_and_shortcode(self):
        tag = self.code(self.send())
        self.r.ingest([dict(ITEM, seq=2, title="改版")], NOW + 1)
        self.assertEqual(self.process(tag + " B", NOW + 1, reply_to=None), "ignored")
        self.assertIsNone(self.r.inbox(NOW + 1)[0]["answer"])

    def test_malformed_early_and_future_times(self):
        self.send()
        for t in (
            None,
            0,
            "0",
            "abc",
            "1799999900000",
            "1800000090000",
            "18000000000000",
            "180000000000a",
        ):
            self.assertEqual(self.process("A", create_time=t), "ignored")
        self.assertEqual(self.process("A", create_time=str((NOW - 1) * 1000)), "recorded")

    def test_shortcut_and_single_use(self):
        body = self.send()
        self.assertIn("A · 远景", body)
        self.assertIn("B · 近景", body)
        self.assertEqual(self.process("b"), "recorded")
        self.assertEqual(self.process("1A", message_id="om_new"), "ignored")
        self.assertEqual(self.r.inbox(NOW)[0]["answer"], "近景")
        dump = "".join(self.r.db.iterdump())
        self.assertNotIn("om_usersecret", dump)
        self.assertNotIn(USER, dump)

    def test_reject_other_messages(self):
        self.send()
        for bad in (
            {"app_id": "cli_wrong"},
            {"reply_to": None, "root_id": "om_initial"},
            {"reply_to": "om_not_ours"},
            {"message_type": "post"},
            {"sender_type": "bot"},
            {"chat_type": "group"},
            {"sender_id": "ou_bad"},
            {"chat_id": "oc_wrong"},
            {"update_time": "1"},
            {"mentions": [{"key": "someone"}]},
            {"type": "card.action.trigger"},
            {"message_id": "om_initial"},
            {"message_id": None},
        ):
            self.assertEqual(self.process("B", **bad), "ignored")
        for text in (
            "",
            None,
            "1A\n2B",
            "A。",
            "A now",
            "1A 私有对话",
            "1",
            "继续",
            "推迟 30",
            "1C",
            "2A",
            "B\n",
            "接手",
        ):
            self.assertEqual(self.process(text), "ignored")
        self.assertNotIn("私有对话", "".join(self.r.db.iterdump()))
        self.assertFalse(self.r.inbox(NOW)[0]["ack"])

    def test_private_source_ack_and_snooze(self):
        del self.r.cfg["sources"]["studio"]["card_public"]
        body = self.send()
        for private in ("请选片段", "近景", "远景"):
            self.assertNotIn(private, body)
        self.assertIn("接手会停止本次提醒", body)
        self.assertIn("剪辑", body)
        self.assertEqual(self.process("A"), "ignored")
        self.assertEqual(self.process("推迟"), "recorded")
        self.assertEqual(self.r.inbox(NOW)[0]["snooze"], NOW + 1800)
        self.assertEqual(self.process("接手", NOW + 1801, message_id="om_later"), "ignored")

    def test_batch_requires_number_and_dedups_incoming_message(self):
        self.r.ingest([dict(ITEM, key="other")], NOW)
        body = self.send()
        self.assertIn("1A", body)
        self.assertIn("2B", body)
        self.assertEqual(self.process("B"), "ignored")
        self.assertEqual(self.process("1 A"), "recorded")
        self.assertEqual(self.process("2B", event_id="different"), "ignored")
        self.assertEqual(self.process("2B", message_id="om_other"), "recorded")
        self.assertEqual([e["answer"] for e in self.r.inbox(NOW + 3)], ["远景", "近景"])

    def test_batch_private_aliases_and_limit(self):
        del self.r.cfg["sources"]["studio"]["card_public"]
        self.r.ingest([dict(ITEM, key=str(i)) for i in range(5)], NOW)
        body = self.send()
        self.assertIn("另有 1 项", body)
        self.assertIn("1 接手", body)
        self.assertEqual(self.process("6推迟"), "ignored")
        self.assertEqual(self.process("接手"), "ignored")
        self.assertEqual(self.process("1 接手"), "recorded")
        self.assertEqual(self.process("2 推迟", message_id="om_two"), "recorded")
        self.assertEqual(sum(e["ack"] for e in self.r.inbox(NOW)), 1)

    def test_supersession(self):
        self.send()
        self.send("om_replace")
        self.assertEqual(self.process("B"), "ignored")
        self.r.ingest([dict(ITEM, seq=2, choices=["选项1", "选项2"])], NOW + 1)
        self.assertEqual(self.process("B", NOW + 1, reply_to="om_replace"), "ignored")
        self.assertFalse(self.r.inbox(NOW + 1)[0]["ack"])

    def test_removed_expired_and_delayed(self):
        self.r.ingest([dict(ITEM, seq=2, latest=NOW + 1810, expires=NOW + 2000)], NOW)
        self.send()
        self.assertEqual(self.process("推迟", NOW + 15), "ignored")
        self.assertEqual(self.process("A", NOW + 2000), "ignored")
        self.r.ingest([{"source": "studio", "key": "film", "seq": 3, "state": "resolved"}], NOW + 10)
        self.assertEqual(self.process("A", NOW + 11), "ignored")

    def test_listener_binding_and_ttl(self):
        self.assertTrue(replies.available(self.r, NOW))
        self.assertFalse(cards.available(self.r, NOW))
        self.assertEqual(
            replies.send_batch(self.r, TOKEN, self.r.inbox(NOW), NOW + 46)["state"], "failed"
        )
        self.cli.assert_not_called()
        self.send()
        self.assertEqual(self.process("A", NOW + cards.TTL), "ignored")

    @patch("cards.time.time", return_value=NOW)
    @patch("cards.subprocess.Popen")
    def test_bound_cli_filters(self, popen, clock):
        self.send()
        self.cli.side_effect = [result(APP_INFO)]
        stop = threading.Event()

        def stderr():
            yield f"[event] ready event_key={replies.EVENT}\n".encode()
            stop.wait(timeout=2)

        proc = popen.return_value.__enter__.return_value
        proc.stderr = stderr()
        data = self.event("B")
        del data["app_id"]
        proc.stdout = io.BytesIO((json.dumps(data) + "\n").encode())
        self.assertEqual(replies.listen(self.r), 1)
        stop.set()
        cmd = popen.call_args.args[0]
        self.assertIn(replies.EVENT, cmd)
        self.assertIn("reply_to", cmd[cmd.index("--jq") + 1])
        self.assertFalse(replies.available(self.r, NOW))
        self.assertEqual(self.r.inbox(NOW)[0]["answer"], "近景")

    def test_dispatch_resume_and_verify(self):
        self.r.cfg["routes"] = {"urgent": "feishu_reply"}
        self.r.cfg["flows"] = {"studio": {"resume": "select_file", "verify": "select_file"}}
        self.r.ingest([dict(ITEM, seq=2, latest=NOW + 20)], NOW)
        self.mock_receipt("om_initial")
        sent = self.r.dispatch(NOW, lambda *args: self.fail("transport mismatch"))
        self.assertEqual(sent[0]["state"], "accepted")
        self.assertEqual(self.process("B"), "recorded")
        self.assertEqual(self.process("A"), "ignored")

        def worker(cfg, home, name, job):
            self.assertEqual(job["answer"], "近景")
            return {
                "step_id": job["step_id"],
                "result": "verified" if job["stage"] == "verify" else "done",
            }

        steps = workflow.process(self.r, None, clock=lambda: NOW + 2, worker=worker)
        self.assertEqual([step["stage"] for step in steps], ["resume", "verify"])
        self.assertFalse(self.r.inbox(NOW + 3))


if __name__ == "__main__":
    unittest.main()
