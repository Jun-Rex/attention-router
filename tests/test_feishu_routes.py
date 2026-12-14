import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
import cards
import feishu_reply
from router import Router, configure

NOW = 1800000000
APP = "cli_test"
USER = "ou_test"


class Routes(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ, {"ATTENTION_FEISHU_APP_ID": APP, "ATTENTION_FEISHU_OPEN_ID": USER}, clear=True
        )
        env.start()
        self.addCleanup(env.stop)
        cfg = configure(
            {
                "prefer_cards": True,
                "routes": {"digest": "feishu_reply", "urgent": "mac"},
                "sources": {"selection": {"label": "本机选片", "allow_ab": True, "batch_after": 60}},
            }
        )
        self.r = Router(":memory:", cfg)
        self.addCleanup(self.r.db.close)
        self.r.ingest(
            [
                {
                    "source": "selection",
                    "key": "cut1",
                    "seq": 1,
                    "state": "needs_human",
                    "title": "PRIVATE",
                    "action": "PRIVATE",
                    "impact": "PRIVATE",
                    "choices": ["A", "B"],
                }
            ],
            NOW - 200,
        )

    def test_channel_follows_matching_listener_without_duplicate(self):
        self.assertEqual(next(iter(self.r.plan(NOW)))["channel"], "feishu_reply")
        self.r.set("cards_liveness", {"ready": True, "binding": cards._digest(APP, USER), "at": NOW})
        self.assertEqual(self.r.channel("digest", NOW), "feishu_reply")
        self.r.set("card_preflight", {"at": NOW, "state": "ready", "binding": cards._digest(APP, USER)})
        self.assertEqual(next(iter(self.r.plan(NOW)))["channel"], "feishu_card")
        self.assertEqual(self.r.channel("urgent", NOW), "mac")
        self.assertEqual(self.r.channel("digest", NOW + 46), "feishu_reply")
        self.r.db.commit()
        with patch.object(cards, "send_card", return_value={"state": "accepted", "reason": "ok"}):
            self.assertEqual(len(self.r.dispatch(NOW, None)), 1)
        self.assertEqual(self.r.dispatch(NOW + 90, None), [])

    def online(self):
        stamp = {"at": NOW, "ready": True, "binding": cards._digest(APP, USER)}
        with self.r.db:
            self.r.set("cards_liveness", stamp)
            self.r.set(feishu_reply.HEARTBEAT, stamp)
            self.r.set("card_preflight", dict(stamp, state="ready"))

    def test_subscription_expired_blocked_or_other_person(self):
        self.online()
        for changes in ({"state": "not_subscribed"}, {"at": NOW - 900}, {"binding": "other"}):
            with self.r.db:
                self.r.set(
                    "card_preflight",
                    {"at": NOW, "binding": cards._digest(APP, USER), "state": "ready", **changes},
                )
            self.assertEqual(self.r.channel("digest", NOW), "feishu_reply")
        with patch.object(cards, "preflight") as check:
            cards.refresh_subscription(self.r, NOW)
            check.assert_called_once_with(self.r, NOW)

    def test_cold_start_then_recovered(self):
        self.assertEqual(self.r.dispatch(NOW, None)[0]["reason"], "cards_offline")
        self.assertEqual(self.r.dispatch(NOW + 5, None), [])
        self.online()
        with patch.object(
            cards, "send_card", return_value={"state": "accepted", "reason": "ok"}
        ) as deliver:
            self.assertEqual(self.r.dispatch(NOW + 1, None)[0]["channel"], "feishu_card")
            self.assertEqual(self.r.dispatch(NOW + 10, None), [])
            deliver.assert_called_once()

    def test_card_definitely_not_sent_can_change_format_once(self):
        self.online()
        with (
            patch.object(
                cards, "send_card", return_value={"state": "failed", "reason": "cards_invalid"}
            ) as card,
            patch.object(
                feishu_reply, "send_batch", return_value={"state": "accepted", "reason": "ok"}
            ) as reply,
        ):
            self.assertEqual(self.r.dispatch(NOW, None)[0]["channel"], "feishu_reply")
            self.assertEqual(card.call_args.args[1], reply.call_args.args[1])
            self.assertEqual(self.r.dispatch(NOW + 1, None), [])
            self.assertEqual(
                self.r.db.execute("SELECT channel FROM deliveries").fetchall()[0][0], "feishu_reply"
            )
            reply.assert_called_once()

    def test_card_rejected_while_text_offline(self):
        self.online()
        with self.r.db:
            self.r.set(feishu_reply.HEARTBEAT, {})
        with (
            patch.object(
                cards, "send_card", return_value={"state": "failed", "reason": "cards_invalid"}
            ) as card,
            patch.object(
                feishu_reply, "send_batch", return_value={"state": "accepted", "reason": "ok"}
            ) as reply,
        ):
            self.assertEqual(self.r.dispatch(NOW, None)[0]["reason"], "cards_invalid")
            self.assertEqual(self.r.dispatch(NOW + 1, None), [])
            self.online()
            self.assertEqual(self.r.dispatch(NOW + 2, None)[0]["channel"], "feishu_reply")
            self.assertEqual(self.r.dispatch(NOW + 3, None), [])
            card.assert_called_once()
            reply.assert_called_once()

    def test_reply_reservation_clock_restarts_after_rejected_card(self):
        self.online()
        elapsed = 0

        def reject(*args):
            nonlocal elapsed
            elapsed = 10
            return {"state": "failed", "reason": "cards_invalid"}

        def submit(*args):
            self.assertEqual(args[-1], NOW + 10)
            self.assertEqual(self.r.db.execute("SELECT at FROM deliveries").fetchone()[0], NOW + 10)
            return {"state": "accepted", "reason": "ok"}

        with (
            patch("router.time.monotonic", side_effect=lambda: elapsed),
            patch.object(cards, "send_card", side_effect=reject),
            patch.object(feishu_reply, "send_batch", side_effect=submit),
        ):
            self.assertEqual(self.r.dispatch(NOW, None)[0]["state"], "accepted")

    def test_unknown_never_changes_format(self):
        self.online()
        with (
            patch.object(
                cards, "send_card", return_value={"state": "unknown", "reason": "card_unconfirmed"}
            ),
            patch.object(feishu_reply, "send_batch") as reply,
        ):
            self.assertEqual(self.r.dispatch(NOW, None)[0]["state"], "unknown")
            self.assertEqual(self.r.dispatch(NOW + 1, None), [])
            reply.assert_not_called()

    def test_optional_binding_isolated_from_mac(self):
        program = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts/attention.py"
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "feishu.json"
            (Path(root) / "config.json").write_text(json.dumps({"routes": {"urgent": "mac"}}))
            for content, mode in (("{}", 0o644), ("{}", 0o600), ("bad", 0o600)):
                path.write_text(content)
                path.chmod(mode)
                for command in (["cycle", "--send"], ["status"], ["dispatch"]):
                    response = subprocess.run(
                        [sys.executable, "-B", str(program), "--home", root, *command],
                        capture_output=True,
                        check=True,
                        env={"HOME": root},
                    )
                    if command == ["status"]:
                        result = json.loads(response.stdout)
                        self.assertIs(result["feishu_binding_valid"], False)
                        self.assertTrue(result["cycle"]["send"])
                        self.assertEqual(result["routes"]["urgent"], "mac")
            self.assertFalse(cards.bind_identity(self.r, path))
            self.assertNotIn("ATTENTION_FEISHU_OPEN_ID", os.environ)

    def test_identity_replaced_during_listener(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "feishu.json"
            values = {"app_id": APP, "open_id": USER, "profile": "bound", "cli": "test-cli"}
            path.write_text(json.dumps(values))
            path.chmod(0o600)
            self.assertTrue(cards.bind_identity(self.r, path))
            self.assertTrue(cards.binding_current(self.r))
            path.write_text(json.dumps(dict(values, open_id="ou_another")))
            result = cards._receive(
                self.r, cards.EVENT, {}, APP, USER, lambda *args: self.fail("prior identity")
            )
            self.assertEqual(result["reason"], "binding_changed")
            path.unlink()
            self.assertFalse(cards.binding_current(self.r))

    def test_private_ab_only(self):
        data = self.r.inbox(NOW)
        msg, buttons = feishu_reply._text(self.r, data, NOW, "XY98")
        card, choices = cards._card(self.r, data, NOW)
        self.assertNotIn("PRIVATE", json.dumps([msg, card]))
        self.assertNotIn("reply", [v[3] for v in choices + buttons])
        self.assertIn("本机核对", msg["text"])
        data[0]["comparison"] = ["保留结尾", "直接结束"]
        msg, buttons = feishu_reply._text(self.r, data, NOW, "XY98")
        card, choices = cards._card(self.r, data, NOW)
        self.assertNotIn("PRIVATE", json.dumps([msg, card]))
        self.assertIn("A · 保留结尾", msg["text"])
        self.assertNotIn("A · A", msg["text"])
        self.assertIn("#XY98 A", msg["text"])
        self.assertEqual([v[3] for v in choices][:2], ["reply", "reply"])
        self.assertEqual(buttons[0][3], "reply")
        data[0]["choices"] = ["A", "private"]
        msg, _ = feishu_reply._text(self.r, data, NOW, "XY98")
        self.assertNotIn("private", msg["text"])
        self.assertIn("#XY98 接手", msg["text"])
        with self.assertRaises(ValueError):
            configure({"sources": {"other": {"label": "other", "allow_ab": True}}})

    def test_preflight_requires_published_subscription(self):
        with (
            patch.object(cards, "_cli", return_value=["lark-cli"]),
            patch("cards.subprocess.run") as run,
        ):
            for available in (False, True):
                decision = {
                    "event_key": cards.EVENT,
                    "status": "ready" if available else "blocked",
                    "preconditions": [
                        {"name": "console_event_published", "status": "ok" if available else "blocked"}
                    ],
                }
                payload = {"ok": True, "dry_run": True, "data": {"decision": decision}}
                run.return_value = CompletedProcess([], 0, json.dumps(payload).encode(), b"")
                self.assertEqual(cards.preflight(self.r, NOW), available)
                self.assertIn("--dry-run", run.call_args.args[0])
            run.return_value = CompletedProcess([], 1, b"", b"")
            self.assertFalse(cards.preflight(self.r, NOW))
            self.assertEqual(self.r.channel("digest", NOW), "feishu_reply")


if __name__ == "__main__":
    unittest.main()
