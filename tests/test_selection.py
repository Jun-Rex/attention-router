import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"
sys.path.insert(0, str(SCRIPTS))
import selection


@unittest.skipUnless(os.name == "posix", "Local media worker requires POSIX directory descriptors")
class Selection(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a, self.b = self.root / "private-a", self.root / "private-b"
        self.a.write_bytes(b"first")
        self.b.write_bytes(b"second")
        self.folder = self.root / "out"
        self.folder.mkdir()
        self.dest = self.folder / "private-final"
        self.home = self.root / "app"

    def register(self):
        self.event = selection.register(
            self.home, self.a, self.b, self.dest, "样片", latest=1_900_000_000
        )
        self.manifest = next((self.home / "selections").iterdir())
        self.job = {
            "source": "selection",
            "key": self.event["key"],
            "answer": "B",
            "ref": "12.1",
            "step_id": "demo",
        }

    def call(self, stage, expected, **overrides):
        job = {**self.job, "stage": stage, **overrides}
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "selection.py")],
            env={**os.environ, "ATTENTION_HOME": str(self.home)},
            input=json.dumps(job),
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(proc.stderr, "")
        self.assertEqual(json.loads(proc.stdout), {"step_id": "demo", "result": expected})

    def test_registered_choice_publishes_once_and_verifies(self):
        self.register()
        self.assertEqual(self.event["choices"], ["A", "B"])
        self.assertEqual(self.event["state"], "blocked")
        self.assertEqual(self.event["latest"], 1_900_000_000)
        self.assertNotIn("private", json.dumps(self.event))
        self.assertEqual(self.manifest.stat().st_mode & 0o077, 0)
        self.assertFalse(self.dest.exists())
        self.call("verify", "ask")
        self.call("resume", "done", dest=str(self.a))
        self.assertEqual(self.dest.read_bytes(), b"second")
        self.assertEqual(self.a.read_bytes(), b"first")
        self.assertEqual(self.b.read_bytes(), b"second")
        self.call("verify", "verified")
        self.call("resume", "done")
        self.call("resume", "ask", answer="A")
        self.call("verify", "ask", answer="A")
        self.call("verify", "ask", ref="13.1")
        self.dest.write_bytes(b"edited")
        self.call("verify", "ask")
        self.call("resume", "ask")
        self.assertEqual(self.dest.read_bytes(), b"edited")

    def test_decline_existing_files_links_and_nonregular_inputs(self):
        link = self.root / "symlink"
        link.symlink_to(self.a)
        broken = self.root / "dangling"
        broken.symlink_to(self.root / "gone")
        for a, b, dest in [
            (self.a, self.a, self.dest),
            (self.a, link, self.dest),
            (self.a, self.folder, self.dest),
            (self.a, self.b, broken),
            (self.a, self.b, self.folder),
            (self.a, self.b, self.b),
            (self.a, self.b, self.root / "missing" / "file"),
        ]:
            with self.assertRaises(ValueError):
                selection.register(self.home, a, b, dest, "样片")
        self.assertEqual(self.b.read_bytes(), b"second")

    def test_mismatched_identity_and_invalid_choice(self):
        self.register()
        for override in (
            {"source": "jobs"},
            {"ref": "12.2"},
            {"answer": "C"},
            {"answer": None},
            {"key": "../bad"},
            {"key": "f" * 32},
        ):
            self.call("resume", "ask", **override)
        self.assertFalse(self.dest.exists())

    def test_changed_sources_or_links(self):
        self.register()
        self.b.write_bytes(b"tamper")
        self.call("resume", "ask")
        self.b.write_bytes(b"second")
        self.a.write_bytes(b"other")
        self.call("resume", "ask")
        self.a.unlink()
        self.a.symlink_to(self.b)
        self.call("resume", "ask")
        self.assertFalse(list(self.folder.iterdir()))

    def test_concurrent_file_or_symlink_cannot_be_claimed(self):
        self.register()
        self.dest.write_bytes(b"second")
        self.call("resume", "ask")
        self.call("verify", "ask")
        self.assertEqual(self.dest.read_bytes(), b"second")
        self.dest.unlink()
        self.dest.symlink_to(self.a)
        self.call("resume", "ask")
        self.assertEqual(self.a.read_bytes(), b"first")
        self.assertTrue(self.dest.is_symlink())

    def test_directory_swap_and_manifest_swap(self):
        self.register()
        self.folder.rename(self.root / "moved")
        self.folder.mkdir()
        self.call("resume", "ask")
        self.assertFalse(list(self.folder.iterdir()))
        self.manifest.unlink()
        self.manifest.symlink_to(self.a)
        self.call("resume", "ask")
        self.assertEqual(self.a.read_bytes(), b"first")

    def test_changed_registration_cannot_redirect_output(self):
        self.register()
        self.manifest.write_text(self.manifest.read_text().replace("private-final", "other"))
        self.call("resume", "ask")
        self.assertFalse(list(self.folder.iterdir()))


if __name__ == "__main__":
    unittest.main()
