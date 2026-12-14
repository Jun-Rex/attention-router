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
import vm_filter

FAKE = """
import json
import sys
from pathlib import Path

def push(title, body, level='active'):
    with (Path.home() / "fake.log").open("a") as f:
        print(json.dumps([title, body, level]), file=f)
    print("PRIVATE", file=sys.stderr)
    print("PRIVATE")
    if (Path.home() / "simulate-timeout").exists():
        raise TimeoutError("PRIVATE")

def on_stop(data):
    print("PRIVATE")
    if not data.get("active"):
        push("PRIVATE", data.get("message"), data.get("level", "active"))

if __name__ == "__main__":
    push("PRIVATE", "PRIVATE")
"""


class VMFilter(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sender = self.root / "legacy hook.py"
        self.sender.write_text(FAKE)
        self.log = self.root / "fake.log"
        self.folder = self.root / ".local/state/attention-router-vm"

    def launch(self, hook="PreToolUse", session="PRIVATE_1", tool="AskUserQuestion", **fields):
        payload = dict(
            hook_event_name=hook,
            session_id=session,
            tool_name=tool,
            message="PRIVATE",
            tool_input={"command": "PRIVATE"},
            **fields,
        )
        return subprocess.Popen(
            [sys.executable, "-I", "-B", str(SCRIPTS / "vm_filter.py"), str(self.sender)],
            env=dict(os.environ, HOME=str(self.root)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ), json.dumps(payload)

    def run_hook(self, *args, code=0, **kw):
        p, data = self.launch(*args, **kw)
        self.assertEqual(p.communicate(data), ("", ""))
        self.assertEqual(p.returncode, code)

    def messages(self):
        if not self.log.exists():
            return []
        text = self.log.read_text()
        self.assertNotIn("PRIVATE", text)
        rows = list(map(json.loads, text.splitlines()))
        for title, body, level in rows:
            self.assertEqual(title, "Claude Code 等待你处理")
            self.assertIn(body, vm_filter.MESSAGES.values())
            self.assertEqual(level, "active")
        return rows

    def test_nonblocking_events_have_no_side_effects(self):
        self.run_hook("Stop")
        self.run_hook("Stop", active=True, level="timeSensitive")
        self.run_hook("Stop", level="critical")
        self.run_hook("Notification", notification_type="idle_prompt")
        self.run_hook("PermissionRequest")
        self.run_hook(tool="Bash")
        self.run_hook(session="")
        self.run_hook(agent_id="PRIVATE")
        self.assertFalse(self.messages())
        self.assertFalse(self.folder.exists())

    def test_blocked_and_permission_are_redacted(self):
        self.run_hook("Stop", level="timeSensitive")
        self.run_hook("Stop", level="timeSensitive")
        self.run_hook("Notification", session="PRIVATE_2", notification_type="permission_prompt")
        self.run_hook("Notification", session="PRIVATE_2", notification_type="permission_prompt")
        self.assertEqual(len(self.messages()), 2)
        if os.name == "posix":
            self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        for p in self.folder.iterdir():
            self.assertNotIn(b"PRIVATE", p.read_bytes())

    def test_concurrent_duplicates_and_tool_completion(self):
        def send():
            self.run_hook(tool_use_id="PRIVATE_tool")

        procs = [self.launch(tool_use_id="PRIVATE_tool") for _ in range(4)]
        for p, data in procs:
            p.stdin.write(data)
            p.stdin.flush()
            p.stdin.close()
            p.stdin = None
        for p, _ in procs:
            self.assertEqual(p.communicate(), ("", ""))
            self.assertEqual(p.returncode, 0)
        self.run_hook("Notification", notification_type="permission_prompt")
        self.run_hook("Stop", level="timeSensitive")
        self.run_hook("PostToolUse", tool_use_id="PRIVATE_other")
        send()
        self.assertEqual(len(self.messages()), 1)
        self.run_hook("PostToolUse", tool_use_id="PRIVATE_tool")
        send()
        self.run_hook("PostToolUseFailure", tool_use_id="PRIVATE_tool")
        send()
        self.assertEqual(len(self.messages()), 3)
        self.run_hook("SessionEnd")
        send()
        self.assertEqual(len(self.messages()), 4)

    def test_short_unknown_tool_window(self):
        self.run_hook()
        self.run_hook()
        self.run_hook(tool="ExitPlanMode")
        self.run_hook(tool_use_id="PRIVATE_2")
        self.assertEqual(len(self.messages()), 3)
        with (
            patch.object(Path, "home", return_value=self.root),
            patch.object(vm_filter.time, "time") as clock,
        ):
            clock.return_value = 2_000_000_000
            self.assertTrue(vm_filter.claim("s", None, "AskUserQuestion"))
            self.assertTrue(vm_filter.claim("s", "t", "ExitPlanMode"))
            clock.return_value += 21
            self.assertTrue(vm_filter.claim("s", None, "AskUserQuestion"))
            self.assertFalse(vm_filter.claim("s", "t", "ExitPlanMode"))
            clock.return_value += 879
            self.assertTrue(vm_filter.claim("s", "t", "ExitPlanMode"))

    def test_uncertain_send_is_not_replayed(self):
        (self.root / "simulate-timeout").touch()
        self.run_hook(code=1)
        self.run_hook()
        self.assertEqual(len(self.messages()), 1)


if __name__ == "__main__":
    unittest.main()
