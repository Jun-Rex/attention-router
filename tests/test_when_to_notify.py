import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DEMO = Path(__file__).resolve().parents[1] / "examples/when_to_notify.py"


class Demo(unittest.TestCase):
    def test_public_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(DEMO)],
                cwd=folder,
                env={"HOME": folder, "ATTENTION_HOME": folder},
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertEqual(
            [" ".join(line.split()) for line in result.stdout.splitlines()[1:]],
            [
                "Resolved at 11:50 quiet",
                "Claimed at 12:05 12:00 digest",
                "Still waiting 12:00 digest, 15:14 urgent",
                "Focus until 16:00 15:14 urgent",
                "Urgent disabled 12:00 digest",
            ],
        )


if __name__ == "__main__":
    unittest.main()
