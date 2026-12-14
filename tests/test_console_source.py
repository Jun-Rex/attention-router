import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "attention-router" / "scripts"))
from console_source import collect

NOW = 1_800_000_000
NAME = "finance/process"


def point(age, ok=False):
    return {"at": NOW - age, "ok": ok, "ms": 0}


class ConsoleSourceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "snapshot.json"

    def read(self, snapshot, expected=None):
        self.path.write_text(json.dumps(snapshot), encoding="utf-8")
        before = self.path.read_bytes()
        events, summary = collect(self.path, NOW, expected)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertTrue(all(type(n) is int for n in summary.values()))
        return events, summary

    def test_sustained_then_recovered(self):
        samples = [point(121), point(61), point(1)]
        events, counts = self.read({NAME: samples})
        self.assertEqual(counts["needs_human"], 1)
        self.assertEqual(events[0]["key"], "finance:process")
        self.assertEqual(events[0]["seq"], NOW - 1)
        self.assertEqual(events[0]["state"], "needs_human")
        self.assertTrue(all(events[0][k] for k in ["title", "action", "impact"]))
        self.assertEqual(events[-1]["state"], "resolved")
        events, counts = self.read({NAME: samples + [point(0, True)]})
        self.assertEqual(
            events[0], {"source": "console", "key": "finance:process", "seq": NOW, "state": "resolved"}
        )
        self.assertEqual(counts["resolved"], 1)

    def test_noise_does_not_change_business_state(self):
        for items in ([point(1)], [point(60), point(0)], [point(120), point(60, True), point(0)]):
            events, counts = self.read({NAME: items})
            self.assertEqual(
                events, [{"source": "coverage", "key": "console", "seq": NOW, "state": "resolved"}]
            )
            self.assertEqual(counts["pending"], 1)

    def test_bad_samples_never_open_or_clear_business(self):
        for samples in (
            [],
            None,
            [point(166, True)],
            [point(-1, True)],
            [point(0, 1)],
            [{"at": True, "ok": True}],
            [point(1), point(0), point(0, True)],
            [point(2), point(1), point(0)],
            [point(200), point(60), point(0)],
        ):
            with self.subTest(samples=samples):
                events, counts = self.read({NAME: samples})
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["source"], "coverage")
                self.assertEqual(events[0]["state"], "needs_human")
                self.assertEqual(counts["gaps"], 1)

    def test_allowlist_and_merged_coverage(self):
        snapshot = {"a/b": [point(0, True)], NAME: [point(200, True)], "other/key": [point(0, True)]}
        expected = ["a/b", NAME, "absent/key", "a/b"]
        events, summary = self.read(snapshot, expected)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["gaps"], 2)
        self.assertEqual([e["key"] for e in events], ["a:b", "console"])
        self.assertEqual(events[-1]["state"], "needs_human")
        snapshot[NAME] = snapshot["absent/key"] = [point(0, True)]
        events, _ = self.read(snapshot, expected)
        self.assertEqual(events[-1]["state"], "resolved")

    def test_invalid_ids_are_not_exposed(self):
        events, counts = self.read({"private/value/extra": [point(0, True)], "a:b": [point(0, True)]})
        self.assertEqual(counts["gaps"], 2)
        self.assertNotIn("private", json.dumps(events))
        self.assertEqual(len(events), 1)

    def test_unavailable_snapshot(self):
        for data in (None, b"not-json", b"[]", b"{}"):
            if data is not None:
                self.path.write_bytes(data)
            events, _ = collect(self.path, NOW)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["state"], "needs_human")
            self.assertEqual(events[0]["source"], "coverage")


if __name__ == "__main__":
    unittest.main()
