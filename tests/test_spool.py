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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
import spool
from router import Router, configure

NOW = 1_800_000_000


def sample(agent="claude", state="needs_human", age=0):
    timestamp = NOW - age
    item = {
        "key": agent + "-wait-" + "1" * 32,
        "source": "vm1",
        "seq": timestamp * 1_000_000_000 + 42,
        "state": state,
    }
    if state == "needs_human":
        item.update(title="SECRET", action="SECRET", impact="SECRET", expires=timestamp + 900)
    return item


@unittest.skipUnless(
    os.scandir in os.supports_fd and os.open in os.supports_dir_fd, "POSIX descriptors"
)
class Spool(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "test spool"
        self.folder.mkdir(mode=0o700)

    def write(self, item):
        path = self.folder / (hashlib.sha256(item["key"].encode()).hexdigest() + ".json")
        path.write_text(json.dumps(item))
        return path

    def test_wait_redaction_renewal_replay_and_clear(self):
        waiting = sample(age=12)
        path = self.write(waiting)
        before = path.read_bytes()
        events, counts = spool.read_bounded(self.folder, "vm1", NOW)
        self.assertEqual(counts, {"status": "ok", "accepted": 1, "rejected": 0, "expired": 0})
        self.assertNotIn("SECRET", str(events))
        self.assertEqual(path.read_bytes(), before)
        router = Router(":memory:", configure({}))
        self.addCleanup(router.db.close)
        router.ingest(events, NOW)
        self.assertEqual(len(router.inbox(NOW)), 1)
        self.assertFalse(router.inbox(NOW + 888))
        self.write(sample(age=6))
        renewed, _ = spool.collect(self.folder, "vm1", NOW)
        router.ingest(renewed, NOW)
        self.assertEqual(len(router.inbox(NOW + 888)), 1)
        self.write(sample(state="resolved"))
        cleared, _ = spool.collect(self.folder, "vm1", NOW)
        router.ingest(cleared, NOW)
        router.ingest(events, NOW)
        self.assertFalse(router.inbox(NOW))

    def test_source_and_fields_are_bound(self):
        self.write(dict(sample("codex"), source="vm2"))
        for changes in (
            {"source": "vm2"},
            {"latest": NOW},
            {"choices": ["yes", "no"]},
            {"expires": NOW + 901},
            {"seq": True},
            {"state": "watch"},
            {"key": sample()["key"][:-1]},  # A truncated wait identifier.
            {"title": 1},
        ):
            path = self.write(dict(sample(), **changes))
            events, stats = spool.collect(self.folder, "vm1", NOW)
            self.assertEqual(events, [])
            self.assertEqual(stats["rejected"], 2)
            path.unlink()
        events, _ = spool.collect(self.folder, "vm2", NOW)
        self.assertEqual(events[0]["title"], "Codex 等待本人回应")
        for invalid in ("console", "jobs", "vm0", "vm1.other", "personal"):
            self.assertEqual(spool.collect(self.folder, invalid, NOW)[1]["status"], "invalid_source")

    def test_expired_and_future(self):
        self.write(sample(age=900))
        self.write(sample("codex", "resolved", age=86400))
        events, stats = spool.collect(self.folder, "vm1", NOW)
        self.assertEqual(events, [])
        self.assertEqual(stats["expired"], 2)
        self.write(sample(age=-100))
        self.assertEqual(spool.collect(self.folder, "vm1", NOW)[1]["rejected"], 1)

    def test_malformed_or_oversize_isolated(self):
        self.write(sample("codex"))
        path = self.write(sample())
        for blob in (
            b"not json",
            b'{"a":1,"a":2}',
            b"x" * (spool.MAX_BYTES + 1),
            json.dumps(sample("codex")).encode(),
            b"[]",
            b"[" * 1500 + b"]" * 1500,
        ):
            path.write_bytes(blob)
            events, stats = spool.collect(self.folder, "vm1", NOW)
            self.assertEqual((len(events), stats["status"], stats["rejected"]), (1, "partial", 1))

    def test_non_regular_files_never_followed(self):
        path = self.write(sample())
        outside = path.rename(self.folder.parent / "elsewhere")
        path.symlink_to(outside)
        self.assertEqual(spool.collect(self.folder, "vm1", NOW)[1]["rejected"], 1)
        path.unlink()
        os.link(outside, path)
        self.assertEqual(spool.collect(self.folder, "vm1", NOW)[1]["rejected"], 1)
        path.unlink()
        os.mkfifo(path)
        self.assertEqual(spool.read_bounded(self.folder, "vm1", NOW)[1]["rejected"], 1)
        link = self.folder.parent / "redirect"
        link.symlink_to(self.folder, target_is_directory=True)
        self.assertEqual(spool.collect(link, "vm1", NOW)[1]["status"], "unavailable")

    def test_bridge_cli_to_bounded_reader(self):
        bridge = Path(spool.__file__).with_name("agent_bridge.py")
        cmd = [
            sys.executable,
            "-I",
            "-B",
            str(bridge),
            "claude",
            "--source",
            "vm1",
            "--spool",
            str(self.folder),
        ]
        keys = []
        for kind, expected in (("Notification", "needs_human"), ("SessionEnd", "resolved")):
            data = {
                "hook_event_name": kind,
                "notification_type": "permission_prompt",
                "session_id": "secret-session",
                "message": "secret-text",
            }
            result = subprocess.run(
                cmd, check=True, input=json.dumps(data), capture_output=True, text=True
            )
            self.assertEqual(result.stdout, "")
            events, counts = spool.read_bounded(self.folder, "vm1", int(time.time()))
            self.assertEqual(counts["accepted"], 1)
            self.assertEqual(events[0]["state"], expected)
            self.assertNotIn("secret", str(events))
            keys.append(events[0]["key"])
        self.assertEqual(keys[0], keys[1])

    def test_missing_path_not_created(self):
        missing = self.folder / "absent"
        self.assertEqual(spool.read_bounded(missing, "vm1", NOW)[1]["status"], "unavailable")
        self.assertFalse(missing.exists())

    @patch.object(spool.subprocess, "Popen")
    def test_stalled_share_has_deadline(self, command):
        proc = command.return_value
        proc.communicate.side_effect = subprocess.TimeoutExpired("spool", 4)
        proc.wait.side_effect = subprocess.TimeoutExpired("spool", 0.2)
        self.assertEqual(spool.read_bounded(self.folder, "vm1", NOW)[1]["status"], "timeout")
        proc.kill.assert_called_once()
        proc.wait.assert_called_once_with(timeout=0.2)


if __name__ == "__main__":
    unittest.main()
