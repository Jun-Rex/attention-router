"""Regressions for missed decisions, bad producer batches, stale workers and owner feedback."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
import attention
import cards
import check_signal
import feedback
import feishu_reply
import locator
import workflow
from router import Router, configure
from test_cards import APP, IDENTITY, PERSON, RECEIPT, reply
from test_policy import HUMAN, NOON

T = NOON + 3600
ACCEPT = {"state": "accepted", "reason": "ok"}
ITEM = dict(HUMAN, source="selection", choices=["A", "B"])


def route(kind="feishu_card", **kwargs):
    cfg = {
        "sources": {
            "selection": {"label": "本机定稿", "allow_ab": True, "urgent": True, "batch_after": 60},
            "vm": {"label": "常规"},
            "mac1": {"label": "电脑", "batch_after": 120, "recheck_missed": True},
        },
        "routes": {"urgent": "bark", "digest": kind},
        "flows": {"selection": {"resume": "select_file", "verify": "select_file"}},
        "sync_feedback": True,
    }
    cfg.update(kwargs)
    return Router(":memory:", configure(cfg))


class Reliability(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ, {"ATTENTION_FEISHU_APP_ID": APP, "ATTENTION_FEISHU_OPEN_ID": PERSON}, clear=True
        )
        env.start()
        self.addCleanup(env.stop)
        self.r = route()
        self.addCleanup(self.r.db.close)

    def test_collector_conflict_not_public_emit(self):
        r = self.r
        r.ingest([HUMAN], T)
        conflict = dict(HUMAN, title="conflict")
        page = dict(ITEM, latest=T + 1)
        with self.assertRaises(ValueError):
            r.ingest([page, conflict], T)
        self.assertFalse(list(r.plan(T)))
        self.assertEqual(r.ingest_feed([page, conflict, dict(HUMAN, key="2")], T), 1)
        self.assertEqual(len(r.inbox(T)), 3)
        calls = []
        r.dispatch(T, lambda channel, *args: calls.append(channel) or ACCEPT)
        self.assertEqual(calls, ["bark"])

    def test_overflow_both_channels_and_priority(self):
        for channel, cap, module, name in (
            ("feishu_card", 3, cards, "send_card"),
            ("feishu_reply", 5, feishu_reply, "send_batch"),
        ):
            r = route(channel)
            self.addCleanup(r.db.close)
            r.ingest([dict(HUMAN, key=str(i)) for i in range(7)], NOON - 100)
            r.ingest([dict(ITEM, latest=T + 3600)], NOON - 1)
            processed = []

            def send(router, token, items, now, cap=cap, processed=processed):
                self.assertLessEqual(len(items), cap)
                processed.extend(x["ref"] for x in items)
                return ACCEPT

            with patch.object(module, name, side_effect=send):
                for i in range(4):
                    r.dispatch(T + i, lambda *_: self.fail())
                    self.assertEqual(len(processed), min((i + 1) * cap, 8))
                    self.assertEqual(
                        r.db.execute("SELECT count(*) FROM claims").fetchone()[0], len(processed)
                    )
            self.assertEqual(processed[0], "8.1")
            self.assertEqual(len(set(processed)), 8)

    def test_focus_sleep_then_expired_only_recheck_once(self):
        r = self.r
        wait = dict(HUMAN, source="mac1", expires=T + 900, wait_code="abc01234", wait_kind="permission")
        r.ingest([wait], T)
        with r.db:
            r.set("focus_until", T + 1800)
        self.assertFalse(list(r.plan(T + 950)))
        shown = r.inbox(T + 1801)[0]
        self.assertTrue(shown["missed"])
        self.assertNotIn("choices", shown)
        self.assertNotIn("latest", shown)
        with patch.object(cards, "send_card", return_value=ACCEPT) as sender:
            r.dispatch(T + 1801, None)
            r.dispatch(T + 1802, None)
            self.assertEqual(sender.call_count, 1)
            self.assertEqual(
                [i[3] for i in cards._card(r, sender.call_args.args[2], T + 1801)[1]], ["ack"]
            )
        r.act(shown["ref"], "ack", T + 1803)
        self.assertFalse(r.inbox(T + 1804))
        r.ingest([dict(wait, key="new")], T + 2000)
        self.assertFalse(r.inbox(T + 900 + 43200))

    def test_seen_before_expiry_does_not_bounce(self):
        r = self.r
        r.ingest(
            [dict(HUMAN, source="mac1", expires=T + 900, wait_code="abc01234", wait_kind="plan")], T
        )
        self.assertFalse(list(r.plan(T + 60)))
        with patch.object(cards, "send_card", return_value=ACCEPT):
            r.dispatch(T + 121, None)
        self.assertFalse(r.inbox(T + 1000))

    def test_reopen_recovers_reads_never_retries_superseded_write(self):
        event = dict(ITEM, state="blocked")
        for name in ("triage", "select_file"):
            r = route(flows={"selection": {"auto": [name]}})
            self.addCleanup(r.db.close)
            r.ingest([event], T)
            self.assertIsNotNone(workflow.acquire(r, T))
            r.ingest(
                [{"source": "selection", "key": ITEM["key"], "seq": 2, "state": "resolved"}], T + 1
            )
            r.ingest([dict(event, seq=3)], T + 2)
            self.assertIsNone(workflow.acquire(r, T + 5))
            new = workflow.acquire(r, T + 45)
            if name == "triage":
                self.assertEqual(new[1]["ref"], "1.3")
            else:
                self.assertIsNone(new)
                self.assertEqual(r.inbox(T + 46)[0]["phase"], "uncertain")
            self.assertEqual(
                r.db.execute("SELECT result FROM attempts WHERE ref='1.1'").fetchone()[0], "unknown"
            )

    def test_requires_new_healthy_console_sample(self):
        with (
            tempfile.TemporaryDirectory() as path,
            patch.dict(os.environ, {"ATTENTION_HOME": path}),
            patch("check_signal.time.time", return_value=T + 100),
        ):
            samples = Path(path) / "samples"
            (Path(path) / "config.json").write_text(
                json.dumps({"console": {"path": str(samples), "expected": ["svc/status"]}})
            )
            job = {"source": "console", "key": "svc:status", "stage": "auto", "initial_sample": T}
            for at, expect in [(T, "ask"), (T + 60, "done")]:
                samples.write_text(json.dumps({"svc/status": [{"ok": True, "at": at}]}))
                self.assertEqual(check_signal.check(job), expect)

    def test_terminal_letters_locate(self):
        for key, answer in [("A", "A"), ("a", "A"), ("b", "B"), ("K", None), ("2", "B")]:
            r = route(flows={})
            self.addCleanup(r.db.close)
            r.ingest([ITEM], T, comparison=["直接结束", "播放片尾"])
            with (
                patch.object(sys.stdin, "isatty", return_value=True),
                patch("builtins.input", return_value=key),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                attention.review(r, None)
            row = r.inbox(T + 1)[0]
            self.assertTrue(row["ack"])
            self.assertEqual(row["answer"], answer)
        with tempfile.TemporaryDirectory() as path, patch.dict(os.environ, {"CODEX_HOME": path}):
            (Path(path) / "session_index.jsonl").write_text(
                json.dumps({"id": "hidden", "thread_name": "项目会话"})
            )
            item = dict(HUMAN, source="mac1", wait_code=locator.code("hidden"), wait_kind="question")
            self.assertIn("项目会话", locator.local_hint(item))
            item["ref"] = "1.1"
            self.assertNotIn("项目会话", cards.heading(self.r, item, T))

    def send(self, kind="interactive"):
        r = self.r
        if kind == "text":
            r.cfg["routes"]["digest"] = "feishu_reply"
        with r.db:
            r.set(
                "cards_liveness" if kind == "interactive" else feishu_reply.HEARTBEAT,
                {"ready": True, "binding": cards._digest(APP, PERSON), "at": T},
            )
        r.ingest([ITEM], T - 300, comparison=["直接结束", "片尾总结"])
        with patch("cards.subprocess.run", side_effect=[reply(IDENTITY), reply(RECEIPT)]) as p:
            self.assertEqual(r.dispatch(T, None)[0]["state"], "accepted")
        return json.loads(p.call_args.kwargs["input"])

    def test_reply_callback_progress_then_verified_without_resend(self):
        r = self.r
        card = self.send()
        fields = card["body"]["elements"][0]["columns"][0]["elements"]
        self.assertEqual(fields[1]["elements"][0]["text"]["content"], "A · 直接结束\nB · 片尾总结")
        self.assertEqual(fields[2]["type"], fields[3]["type"])
        event = {
            "app_id": APP,
            "operator_id": PERSON,
            "type": cards.EVENT,
            "action_tag": "button",
            "host": "im_message",
            "action_value": fields[3]["behaviors"][0]["value"],
            "chat_id": "oc_private",
            "message_id": "om_test",
            "event_id": "e",
        }
        with (
            patch("feedback._edit", return_value=True) as edit,
            patch("cards.time.time", return_value=T + 1),
        ):
            for expected in ("recorded", "ignored"):
                self.assertEqual(
                    cards._receive(r, cards.EVENT, event, APP, PERSON, cards.apply_event)["state"],
                    expected,
                )
            self.assertEqual(edit.call_count, 1)
            self.assertIn("已选 B", str(edit.call_args.args[2]))
            self.assertNotIn("behaviors", str(edit.call_args.args[2]))

            def worker(_cfg, _home, name, job):
                self.assertEqual(job["answer"], "B")
                return {
                    "step_id": job["step_id"],
                    "result": "verified" if job["stage"] == "verify" else "done",
                }

            workflow.process(r, None, worker=worker, clock=lambda: T + 5)
            feedback.sync(r, T + 6)
            feedback.sync(r, T + 7)
            self.assertEqual(edit.call_count, 2)
            self.assertIn("已核验完成", str(edit.call_args.args[2]))
            self.assertEqual(edit.call_args.args[1]["message"], "om_test")
            self.assertFalse(list(r.plan(T + 8)))
            self.assertFalse(r.db.execute("SELECT 1 FROM views").fetchone())
            self.assertEqual(r.get("feedback")["updated"], 2)

    def test_unconfirmed_only_refreshes_original(self):
        r = self.r
        self.send()
        r.act("1.1", "reply", T + 1, "A")
        workflow.process(r, None, clock=lambda: T + 2, worker=lambda *_: {})
        self.assertFalse(list(r.plan(T + 200)))
        with patch("feedback._edit", side_effect=[False, True]) as edit:
            feedback.sync(r, T + 3)
            feedback.sync(r, T + 4)
            self.assertEqual(edit.call_count, 1)
            feedback.sync(r, T + 70)
            self.assertIn("结果未确认", str(edit.call_args.args[2]))
            self.assertFalse(list(r.plan(T + 100)))
            self.assertEqual(r.get("feedback")["failed"], 1)

    def test_private_text_update_and_owner_isolation(self):
        r = self.r
        self.send("text")
        r.act("1.1", "ack", T + 2)
        with patch("feedback._edit", return_value=True) as edit:
            with patch.dict(os.environ, {"ATTENTION_FEISHU_OPEN_ID": "ou_other"}):
                feedback.sync(r, T + 4)
            edit.assert_not_called()
            feedback.sync(r, T + 5)
            self.assertIn("已接手", edit.call_args.args[2]["text"])
            self.assertNotIn("unpublished", str(edit.call_args.args[2]))
            r.ingest(
                [{"source": "selection", "key": ITEM["key"], "seq": 2, "state": "resolved"}], T + 10
            )
            feedback.sync(r, T + 11)
            self.assertIn("已结束", edit.call_args.args[2]["text"])
