import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"
sys.path.insert(0, str(SCRIPTS))
import codex_wait
from router import Router, configure

PRE = {
    "hook_event_name": "PreToolUse",
    "tool_name": "request_user_input",
    "session_id": "PRIVATE-session",
    "turn_id": "PRIVATE-turn",
    "tool_use_id": "PRIVATE-tool",
    "transcript_path": "PRIVATE-history",
    "tool_input": {"questions": [{"question": "PRIVATE"}]},
    "permission_mode": "default",
}
POST = dict(PRE, hook_event_name="PostToolUse", tool_response="PRIVATE-answer")
STOP = {
    "session_id": PRE["session_id"],
    "turn_id": PRE["turn_id"],
    "hook_event_name": "Stop",
    "last_assistant_message": "PRIVATE-summary",
}


class CodexWait(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "local"
        self.env = dict(os.environ, ATTENTION_HOME=str(self.home))
        self.script = str(SCRIPTS / "codex_wait.py")

    def run_hook(self, payload, rc=0):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        p = subprocess.run(
            [sys.executable, "-I", "-B", self.script],
            input=raw,
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )
        self.assertEqual((p.returncode, p.stdout, p.stderr), (rc, "", ""))

    def center(self):
        cfg = configure(
            {"sources": {"mac1": {"label": "待答", "batch_after": 120}}, "routes": {"digest": "mac"}}
        )
        r = Router(self.home / "inbox.sqlite3", cfg)
        self.addCleanup(r.db.close)
        return r

    def test_ignored_hooks_do_not_open_db(self):
        for payload in (
            dict(PRE, hook_event_name="PermissionRequest"),
            dict(PRE, tool_name="request_user_input_async"),
            dict(PRE, tool_name="send_message_to_user_async"),
            dict(PRE, agent_id="child"),
            dict(PRE, agent_type="explorer"),
            dict(PRE, turn_id=None),
            dict(PRE, tool_use_id=""),
            dict(PRE, role="assistant"),
            dict(STOP, hook_event_name="SubagentStop"),
            dict(STOP, agent_id="subagent"),
            {"hook_event_name": "Stop"},
            None,
        ):
            self.run_hook(payload)
        self.run_hook("{PRIVATE", rc=1)
        self.assertFalse(self.home.exists())

    @unittest.skipUnless(os.name == "posix", "Uses POSIX locking")
    def test_real_script_with_scoped_home(self):
        self.run_hook(PRE)
        r = self.center()
        now = int(time.time())
        rows = r.inbox(now)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "mac1")
        self.assertNotIn("latest", rows[0])
        self.assertRegex(rows[0]["key"], r"^codex-hook-[0-9a-f]{32}-[0-9a-f]{32}$")
        self.assertFalse(list(r.plan(rows[0]["opened"] - 1)))
        self.assertEqual(len(list(r.plan(now + 122))), 1)
        self.assertFalse(r.inbox(now + 901))
        self.run_hook(POST)
        self.run_hook(PRE)
        self.assertFalse(r.inbox(int(time.time())))
        for p in self.home.iterdir():
            self.assertNotIn(b"PRIVATE", p.read_bytes())

    def memory(self):
        r = Router(":memory:", configure({}))
        self.addCleanup(r.db.close)
        return r

    def test_parallel_tools_are_independent(self):
        r = self.memory()
        other_session = dict(PRE, session_id="PRIVATE-2")
        other_turn = dict(PRE, turn_id="PRIVATE-3")
        other_request = dict(PRE, tool_use_id="PRIVATE-4")
        for event in (PRE, PRE, other_request, other_turn, other_session):
            codex_wait.record(r, codex_wait.marker(event), 100)
        self.assertEqual(len(r.inbox(101)), 4)
        codex_wait.record(r, codex_wait.marker(POST), 102)
        self.assertEqual(len(r.inbox(102)), 3)
        codex_wait.record(r, codex_wait.marker(STOP), 103)
        self.assertEqual(len(r.inbox(103)), 2)
        codex_wait.record(
            r, codex_wait.marker(dict(STOP, turn_id="PRIVATE-3", hook_event_name="Interrupt")), 104
        )
        self.assertEqual([x["key"] for x in r.inbox(104)], [codex_wait.marker(other_session)[2]])

    def test_late_open_cannot_revive_finished_wait(self):
        for close in (POST, STOP, dict(STOP, hook_event_name="Interrupt")):
            r = self.memory()
            codex_wait.record(r, codex_wait.marker(close), 10)
            codex_wait.record(r, codex_wait.marker(PRE), 11)
            self.assertFalse(r.inbox(12))

    def test_duplicate_never_rearms_or_extends_an_old_question(self):
        r = self.memory()
        codex_wait.record(r, codex_wait.marker(PRE), 100)
        r.act(r.inbox(100)[0]["ref"], "ack", 102)
        codex_wait.record(r, codex_wait.marker(PRE), 110)
        self.assertTrue(r.inbox(110)[0]["ack"])
        self.assertFalse(r.inbox(1000))
        codex_wait.record(r, codex_wait.marker(PRE), 1001)
        self.assertFalse(r.inbox(1001))

    def test_stop_can_continue_but_old_request_stays_closed(self):
        r = self.memory()
        codex_wait.record(r, codex_wait.marker(PRE), 100)
        codex_wait.record(r, codex_wait.marker(STOP), 105)
        codex_wait.record(r, codex_wait.marker(PRE), 130)
        self.assertFalse(r.inbox(130))
        followup = codex_wait.marker(dict(PRE, tool_use_id="new"))
        codex_wait.record(r, followup, 130)
        self.assertEqual([row["key"] for row in r.inbox(130)], [followup[2]])


if __name__ == "__main__":
    unittest.main()
