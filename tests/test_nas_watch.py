"""No live SSH, no TLS connections and no real notifications."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
import nas_heartbeat as beat
import nas_watch as watch

T = 1800000000


class Pulse(unittest.TestCase):
    def test_only_read_back_heartbeat_and_fixed_incident_fields(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("nas_heartbeat.subprocess.run") as run,
            patch("nas_heartbeat.read_cycle", return_value=T),
        ):
            start = T - 900
            run.return_value.returncode = 0
            run.return_value.stdout = json.dumps(
                {
                    "last": T,
                    "private": "HIDDEN",
                    "outages": [
                        {"start": start, "end": T, "result": "accepted", "key": "HIDDEN"},
                        {"start": T, "result": "HIDDEN"},
                    ],
                }
            ).encode()
            home = Path(folder)
            self.assertEqual(beat.publish(home, "config", "fixture"), 0)
            self.assertEqual(
                json.loads((home / "nas-observed.json").read_bytes()),
                {"last": T, "outages": [{"start": start, "end": T, "result": "accepted"}]},
            )
            self.assertEqual(run.call_args.kwargs["input"], f"{T}\n".encode())

    def test_live_cycles_only_and_minimal_disclosure(self):
        with tempfile.TemporaryDirectory() as folder, patch("nas_heartbeat.subprocess.run") as run:
            base = Path(folder)
            with closing(sqlite3.connect(base / "inbox.sqlite3")) as db:
                db.execute("CREATE TABLE meta(name TEXT PRIMARY KEY,value TEXT)")
                for live, stamp in ((True, T - 151), (True, T + 1), (False, T), (True, T - 1)):
                    db.execute(
                        "INSERT OR REPLACE INTO meta VALUES ('cycle',?)",
                        (json.dumps({"at": stamp, "send": live, "message": "hidden"}),),
                    )
                    db.commit()
                    with patch("nas_heartbeat.time.time", return_value=T):
                        if live and stamp == T - 1:
                            beat.publish(base, "config", "testnas")
                        else:
                            with self.assertRaises(ValueError):
                                beat.publish(base, "config", "testnas")
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["input"], b"1799999999\n")
            self.assertNotIn("hidden", str(run.call_args))
            self.assertIn("-oStrictHostKeyChecking=yes", run.call_args.args[0])


@unittest.skipUnless(os.name == "posix", "NAS watch is POSIX")
class NasWatch(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.file = Path(root.name) / "watch.json"
        self.signal = Path(root.name) / "cycle"
        self.client = Mock()
        self.response = self.client.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"code":200}'
        self.dial = Mock(return_value=(self.client, "hidden"))

    def tick(self, delta, uptime=900):
        watch.tick(self.file, self.signal, uptime, clock=lambda: T + delta, dial=self.dial)
        return watch.previous(self.file)

    def pulse(self, delta):
        self.signal.write_text(str(T + delta))
        return self.tick(delta)

    def test_late_first_start_and_restart_grace(self):
        self.tick(0)
        self.signal.write_text("bad")
        self.tick(5)
        self.signal.write_text(str(T + 90))
        self.tick(6)
        self.assertEqual(self.tick(800), {})
        self.pulse(810)
        self.tick(1700, uptime=150)
        self.dial.assert_not_called()
        self.pulse(1710)
        self.assertFalse(self.tick(1800).get("alarm"))
        self.client.request.assert_not_called()

    def test_ten_minutes_one_alert_persisted_until_two_new_beats(self):
        self.pulse(0)
        self.tick(599)
        self.dial.assert_not_called()
        self.assertEqual(self.tick(600)["alarm"], "accepted")
        self.assertEqual(self.tick(3600, uptime=200)["alarm"], "accepted")
        self.pulse(3700)
        self.tick(3701)
        self.tick(4500)
        self.client.request.assert_called_once()
        self.pulse(4600)
        self.assertIn("alarm", self.tick(4601))
        settled = self.pulse(4660)
        self.assertNotIn("alarm", settled)
        self.assertEqual(
            settled["outages"], [{"start": T + 600, "result": "accepted", "end": T + 4660}]
        )
        self.tick(5260)
        self.assertEqual(self.client.request.call_count, 2)
        self.assertNotIn("hidden", self.file.read_text())

    def test_handshake_failure_can_recover_before_post(self):
        self.pulse(0)
        self.dial.side_effect = OSError
        self.assertNotIn("alarm", self.tick(601))
        self.dial.side_effect = lambda: self.signal.write_text(str(T + 615)) and (self.client, "hidden")
        self.assertEqual(
            self.tick(615),
            {"last": T + 615, "outages": [{"start": T + 600, "result": "unsent", "end": T + 615}]},
        )
        self.client.request.assert_not_called()

    def test_silence_survives_network_gap_then_one_post(self):
        self.pulse(0)
        self.dial.side_effect = OSError
        self.tick(601)
        self.dial.side_effect = None
        self.assertEqual(self.tick(620)["alarm"], "accepted")
        self.tick(700)
        self.client.request.assert_called_once()

    def test_ambiguous_http_not_replayed(self):
        self.pulse(0)
        self.client.getresponse.side_effect = TimeoutError
        self.assertEqual(self.tick(600)["alarm"], "unknown")
        self.tick(2000)
        self.client.request.assert_called_once()

    def test_crash_after_reservation(self):
        self.pulse(0)
        with patch("nas_watch.post", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.tick(601)
        self.assertEqual(self.tick(1800)["alarm"], "unknown")
        self.client.request.assert_not_called()

    def test_private_acceptance_only_once_separate_from_alarm(self):
        with patch("nas_watch.connect", self.dial):
            for _ in range(2):
                self.assertEqual(watch.trial(self.file), "accepted")
        self.client.request.assert_called_once()
        self.assertEqual(self.client.request.call_args.args[:2], ("POST", "/push"))
        body = json.loads(self.client.request.call_args.args[2])
        self.assertIn("验收", body["title"])
        self.assertNotIn("hidden", self.file.read_text())
        self.assertNotIn("hidden", body["body"])
        self.assertEqual(body["level"], "active")
