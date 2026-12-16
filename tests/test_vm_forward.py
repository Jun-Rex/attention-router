import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"
sys.path.insert(0, str(SCRIPTS))
from spool import collect

if os.name == "posix":
    import vm_forward as guest

FAKE = """
import json
from pathlib import Path
def push(title,body,level="active"):
    with (Path.home()/"sink").open("a") as f:
        print(json.dumps([title,body,level]),file=f)
    print("PRIVATE")
    if (Path.home()/"timeout").exists():
        raise TimeoutError
def on_stop(d):
    push("PRIVATE",d.get("message"),level=d.get("stop_level","active"))
if __name__=="__main__":
    push("PRIVATE","PRIVATE")
"""
PRE = {
    "session_id": "PRIVATE-A",
    "tool_use_id": "PRIVATE-tool",
    "hook_event_name": "PreToolUse",
    "tool_name": "AskUserQuestion",
    "tool_input": {"command": "PRIVATE"},
    "message": "PRIVATE",
}
NOTIFY = {
    "session_id": "PRIVATE-A",
    "hook_event_name": "Notification",
    "notification_type": "permission_prompt",
}
POST = dict(PRE, hook_event_name="PostToolUse")
END = {"session_id": "PRIVATE-A", "hook_event_name": "SessionEnd"}
STOP = dict(END, hook_event_name="Stop")
# PermissionRequest carries no tool_use_id and also fires for calls denied without a prompt.
ASK = {
    "session_id": "PRIVATE-A",
    "hook_event_name": "PermissionRequest",
    "tool_name": "Bash",
    "tool_input": {"command": "PRIVATE rm"},
}
ASK_B = dict(ASK, tool_input={"command": "PRIVATE test"})
ASK_C = dict(ASK, tool_input={"command": "PRIVATE build"})


def ran(request, ident="PRIVATE-ran"):
    return dict(request, hook_event_name="PostToolUse", tool_use_id=ident)


@unittest.skipUnless(os.name == "posix", "POSIX VM")
class Forward(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.module = self.home / "old sender.py"
        self.module.write_text(FAKE)
        self.folder = self.home / "private spool"
        self.sink = self.home / "sink"

    def call(self, data, code=0):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(SCRIPTS / "vm_forward.py"),
                str(self.module),
                str(self.folder),
            ],
            input=json.dumps(data),
            text=True,
            capture_output=True,
            env=dict(os.environ, HOME=str(self.home)),
            check=False,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (code, "", ""))

    def messages(self):
        data = self.sink.read_text() if self.sink.exists() else ""
        self.assertNotIn("PRIVATE", data)
        rows = list(map(json.loads, data.splitlines()))
        for title, body, level in rows:
            self.assertEqual(title, "Claude Code 等待你处理")
            self.assertIn(body, guest.local.MESSAGES.values())
            self.assertEqual(level, "active")
        return rows

    def status(self):
        items, stats = collect(self.folder, "vm1", int(time.time()))
        self.assertEqual(stats["status"], "ok")
        for p in self.home.rglob("*"):
            if p.is_file() and p != self.module:
                self.assertNotIn(b"PRIVATE", p.read_bytes())
        return sorted(x["state"] for x in items)

    def age(self, seconds, tables=("permissions",)):
        """Make remembered requests (and optionally waits) older, as if time had passed."""
        with closing(
            sqlite3.connect(
                self.home / ".local/state/attention-router-vm/forward.sqlite3", isolation_level=None
            )
        ) as db:
            for table in tables:
                db.execute(f"UPDATE {table} SET at=at-?", (seconds * 1_000_000_000,))

    def test_denied_without_prompt_is_not_reported(self):
        for shared in (True, False):
            with self.subTest(shared=shared):
                self.setUp()
                if shared:
                    self.folder.mkdir(mode=0o700)
                self.call(ASK)
                other = dict(PRE, tool_name="Bash", tool_input={"command": "PRIVATE ls"})
                self.call(other)
                self.call(ran(other))
                if shared:
                    self.assertFalse(self.status())
                self.assertFalse(self.messages())

    def test_denied_then_real_prompt(self):
        for gap in (2, 120):
            with self.subTest(gap=gap):
                self.setUp()
                self.folder.mkdir(mode=0o700)
                self.call(ASK)
                self.age(gap)
                self.call(ASK_B)
                self.age(6)
                self.call(NOTIFY)
                self.assertEqual(self.status(), ["needs_human"])
                self.call(ran(ASK_B))
                self.assertEqual(self.status(), ["resolved"])
                self.assertFalse(self.messages())

    def test_prompt_pairs_with_request_nearest_delay(self):
        # The real prompt was requested six seconds ago; a later call was denied silently.
        self.folder.mkdir(mode=0o700)
        self.call(ASK_B)
        self.age(5)
        self.call(ASK)
        self.age(1)
        self.call(NOTIFY)
        self.assertEqual(self.status(), ["needs_human"])
        self.call(ran(ASK_B))
        self.assertEqual(self.status(), ["resolved"])

    def test_pairing_outlives_wait_opened_late(self):
        self.folder.mkdir(mode=0o700)
        self.call(ASK_B)
        self.age(6)
        self.call(NOTIFY)
        # The wait opened six seconds after its request and has not expired yet.
        self.age(896, ("permissions", "active"))
        self.call(ran(ASK_B))
        self.assertEqual(self.status(), ["resolved"])

    def test_silent_denial_retries_interrupted_close(self):
        self.folder.mkdir(mode=0o700)
        self.call(ASK_B)
        self.age(6)
        self.call(NOTIFY)
        self.folder.chmod(0o755)
        self.call(ran(ASK_B), code=1)
        self.folder.chmod(0o700)
        self.call(ASK)
        self.assertEqual(self.status(), ["resolved"])
        self.assertFalse(self.messages())

    def test_parallel_prompts_close_separately(self):
        self.folder.mkdir(mode=0o700)
        self.call(ASK_B)
        self.call(ASK_C)
        self.age(6)
        self.call(NOTIFY)
        self.call(NOTIFY)
        self.assertEqual(self.status(), ["needs_human"] * 2)
        self.call(ran(ASK_B, "PRIVATE-b"))
        self.assertEqual(self.status(), ["needs_human", "resolved"])
        self.call(ran(ASK_C, "PRIVATE-c"))
        self.assertEqual(self.status(), ["resolved"] * 2)
        self.assertFalse(self.messages())

    def test_parallel_prompts_local_push_each_and_close(self):
        self.call(ASK_B)
        self.call(ASK_C)
        self.age(6)
        self.call(NOTIFY)
        self.call(NOTIFY)
        self.assertEqual(len(self.messages()), 2)
        self.call(ran(ASK_B, "PRIVATE-b"))
        self.call(ran(ASK_C, "PRIVATE-c"))
        with closing(
            sqlite3.connect(
                self.home / ".local/state/attention-router-vm/forward.sqlite3", isolation_level=None
            )
        ) as db:
            routes = [r for (r,) in db.execute("SELECT route FROM active WHERE k!=''")]
        self.assertEqual(sorted(routes), ["closed", "closed"])

    def test_same_command_retried_after_denial(self):
        for gap in (3, 120):
            with self.subTest(gap=gap):
                self.setUp()
                self.folder.mkdir(mode=0o700)
                self.call(ASK)
                self.age(gap)
                self.call(ASK)
                self.age(6)
                self.call(NOTIFY)
                self.assertEqual(self.status(), ["needs_human"])
                self.call(ran(ASK))
                self.assertEqual(self.status(), ["resolved"])
                self.assertFalse(self.messages())

    def test_session_end_filters_out_of_order_then_allows_resume(self):
        self.folder.mkdir(mode=0o700)
        self.call(END)
        self.call(PRE)
        self.call(NOTIFY)
        self.call(dict(NOTIFY, notification_type="elicitation_dialog"))
        self.assertFalse(self.status())
        self.call(dict(PRE, session_id="PRIVATE-B"))
        self.assertEqual(self.status(), ["needs_human"])
        with (
            closing(
                sqlite3.connect(
                    self.home / ".local/state/attention-router-vm/forward.sqlite3", isolation_level=None
                )
            ) as db,
            patch.object(guest.time, "time_ns", return_value=time.time_ns() + 20_000_000_000),
        ):
            guest.forward(db, self.folder, guest.local.digest(PRE["session_id"]), "permission", None)
        self.assertEqual(self.status(), ["needs_human", "needs_human"])
        self.assertFalse(self.messages())

    def test_session_end_replayed_notification_is_not_fresh(self):
        self.folder.mkdir(mode=0o700)
        self.call(NOTIFY)
        self.call(END)
        self.call(NOTIFY)
        self.assertEqual(self.status(), ["resolved"])
        self.assertFalse(self.messages())

    def test_form_is_independent_of_tool(self):
        self.folder.mkdir(mode=0o700)
        self.call(PRE)
        self.call(NOTIFY)
        form = dict(NOTIFY, notification_type="elicitation_dialog")
        self.call(form)
        self.call(form)
        self.call(POST)
        self.assertEqual(self.status(), ["needs_human", "resolved"])
        self.call(END)
        self.assertEqual(self.status(), ["resolved", "resolved"])
        self.assertFalse(self.messages())

    def test_undelivered_form_can_retry_without_suppressing_permission(self):
        form = dict(NOTIFY, notification_type="elicitation_url_dialog")
        self.call(form, code=1)
        self.assertFalse(self.messages())
        self.call(NOTIFY)
        self.assertEqual(len(self.messages()), 1)
        self.folder.mkdir(mode=0o700)
        self.call(form)
        self.call(form)
        self.call(NOTIFY)
        self.assertEqual(self.status(), ["needs_human"])
        self.assertEqual(len(self.messages()), 1)
        self.call(END)
        self.assertEqual(self.status(), ["resolved"])

    def test_existing_form_does_not_absorb_new_permission(self):
        self.folder.mkdir(mode=0o700)
        self.call(dict(NOTIFY, notification_type="elicitation_dialog"))
        self.call(NOTIFY)
        self.call(NOTIFY)
        self.assertEqual(self.status(), ["needs_human", "needs_human"])
        self.assertFalse(self.messages())

    def test_two_permissions_share_no_plaintext_and_close_separately(self):
        self.folder.mkdir(mode=0o700)
        trigger = dict(PRE, hook_event_name="PermissionRequest", tool_name="Edit")
        trigger.pop("tool_use_id")
        second = dict(trigger, tool_input={"text": "PRIVATE-two"})
        flag = self.home / ".local/state/attention-router-vm/permissions.pending"
        self.call(trigger)
        self.call(second)
        self.assertFalse(self.status())
        # Each prompt actually shown raises its own Notification; each opens one wait.
        self.call(NOTIFY)
        self.assertEqual(self.status(), ["needs_human"])
        self.call(NOTIFY)
        self.assertTrue(flag.exists())
        self.assertEqual(self.status(), ["needs_human"] * 2)
        self.call(dict(POST, tool_name="Read"))
        self.assertEqual(self.status(), ["needs_human"] * 2)
        self.call(dict(second, hook_event_name="PostToolUse", tool_use_id="PRIVATE-B"))
        self.assertEqual(self.status(), ["needs_human", "resolved"])
        self.call(dict(trigger, hook_event_name="PostToolUseFailure", tool_use_id="PRIVATE-A"))
        self.assertEqual(self.status(), ["resolved", "resolved"])
        self.assertFalse(flag.exists())
        self.assertFalse(self.messages())

    def test_parallel_scope_and_replay(self):
        self.folder.mkdir(mode=0o700)
        self.call(PRE)
        self.call(PRE)
        self.call(NOTIFY)
        self.assertEqual(self.status(), ["needs_human"])
        self.call(dict(PRE, tool_name="ExitPlanMode", tool_use_id="PRIVATE-2"))
        self.call(dict(PRE, session_id="PRIVATE-B"))
        self.call(dict(POST, tool_use_id="PRIVATE-none"))
        self.assertEqual(self.status(), ["needs_human"] * 3)
        self.call(POST)
        self.assertEqual(self.status(), ["needs_human", "needs_human", "resolved"])
        self.call(PRE)
        self.assertEqual(self.status(), ["needs_human", "needs_human", "resolved"])
        self.call(dict(POST, hook_event_name="PostToolUseFailure", tool_use_id="PRIVATE-2"))
        self.assertEqual(self.status(), ["needs_human", "resolved", "resolved"])
        self.call(dict(END, session_id="PRIVATE-B"))
        self.assertEqual(self.status(), ["resolved"] * 3)
        self.assertFalse(self.messages())

    def test_session_and_stop(self):
        self.folder.mkdir(mode=0o700)
        for event in [
            STOP,
            dict(NOTIFY, notification_type="idle_prompt"),
            dict(PRE, agent_id="PRIVATE"),
            dict(PRE, tool_name="Bash"),
        ]:
            self.call(event)
        self.assertFalse(self.status())
        self.call(dict(STOP, stop_level="timeSensitive"))
        self.call(NOTIFY)
        self.call(dict(NOTIFY, session_id="PRIVATE-B", notification_type="elicitation_dialog"))
        self.assertEqual(self.status(), ["needs_human", "needs_human"])
        self.call(END)
        self.assertEqual(self.status(), ["needs_human", "resolved"])
        self.assertFalse(self.messages())

    def test_missing_share_once_and_no_double_when_recovered(self):
        self.call(PRE)
        self.call(PRE)
        self.call(NOTIFY)
        self.assertEqual(len(self.messages()), 1)
        self.folder.mkdir(mode=0o700)
        self.call(PRE)
        self.assertFalse(self.status())
        self.call(POST)
        self.call(dict(PRE, tool_use_id="PRIVATE-new"))
        self.assertEqual(self.status(), ["needs_human"])
        self.folder.chmod(0o755)
        self.call(dict(PRE, tool_use_id="PRIVATE-new"))
        self.assertEqual(len(self.messages()), 1)

    def test_ambiguous_bark_not_retried(self):
        (self.home / "timeout").touch()
        self.call(NOTIFY, code=1)
        self.call(NOTIFY)
        self.assertEqual(len(self.messages()), 1)

    def test_previous_closed_snapshot_does_not_hide_new_form(self):
        self.folder.mkdir(mode=0o700)
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            guest.forward(db, self.folder, "session", "form", None)
            snapshot = next(self.folder.glob("*.json"))
            previous = json.loads(snapshot.read_bytes())
            guest.bridge.spool(
                self.folder,
                {
                    "source": "vm1",
                    "key": previous["key"],
                    "state": "resolved",
                    "seq": previous["seq"] + 1,
                },
            )
            db.execute("UPDATE active SET route='closed'")
            with (
                patch.object(guest.bridge, "spool", side_effect=OSError("read-only")),
                self.assertRaises(OSError),
            ):
                guest.forward(db, self.folder, "session", "form", None)
            self.assertEqual(self.status(), ["resolved"])
            self.assertFalse(guest.forward(db, self.folder, "session", "form", None))
            self.assertEqual(self.status(), ["needs_human"])
            self.assertFalse(self.messages())

    def test_ambiguous_spool_no_duplicate(self):
        self.folder.mkdir(mode=0o700)
        publish = guest.bridge.spool

        def late(folder, event):
            publish(folder, event)
            raise TimeoutError

        with (
            closing(sqlite3.connect(":memory:", isolation_level=None)) as db,
            patch.object(guest.bridge, "spool", late),
        ):
            self.assertFalse(guest.forward(db, self.folder, "session", "AskUserQuestion", "tool"))
            self.assertEqual(self.status(), ["needs_human"])

    def test_late_pre_and_local_replay_do_not_reopen(self):
        self.call(POST)
        self.call(PRE)
        self.assertFalse(self.messages())
        self.call(dict(PRE, tool_use_id="PRIVATE-local"))
        self.call(dict(POST, tool_use_id="PRIVATE-local"))
        self.folder.mkdir(mode=0o700)
        self.call(dict(PRE, tool_use_id="PRIVATE-local"))
        self.assertEqual(len(self.messages()), 1)
        self.assertFalse(self.status())

    def test_interrupted_session_end_flush_on_idle_other_session(self):
        self.folder.mkdir(mode=0o700)
        self.call(PRE)
        self.call(dict(PRE, tool_use_id="PRIVATE-2"))
        self.folder.chmod(0o755)
        self.call(END, code=1)
        self.folder.chmod(0o700)
        self.call(dict(NOTIFY, session_id="PRIVATE-B", notification_type="idle_prompt"))
        self.assertEqual(self.status(), ["resolved", "resolved"])
        self.call(PRE)
        self.assertEqual(self.status(), ["resolved", "resolved"])
        self.assertFalse(self.messages())

    def test_repeated_close_same_version_after_late_error(self):
        self.folder.mkdir(mode=0o700)
        self.call(PRE)
        spool = guest.bridge.spool
        seen = []

        def late(folder, event):
            seen.append(event["seq"])
            spool(folder, event)
            raise TimeoutError

        with patch.object(guest.bridge, "spool", late):
            self.call_local_forward_close()
        self.assertEqual(self.status(), ["resolved"])
        self.call(POST)
        row = json.loads(next(self.folder.glob("*.json")).read_bytes())
        self.assertEqual(seen, [row["seq"]])

    def call_local_forward_close(self):
        db_path = self.home / ".local/state/attention-router-vm/forward.sqlite3"
        with (
            closing(sqlite3.connect(db_path, isolation_level=None)) as db,
            patch.object(Path, "home", return_value=self.home),
            self.assertRaises(OSError),
        ):
            guest.forward(
                db,
                self.folder,
                guest.local.digest(PRE["session_id"]),
                "PostToolUse",
                PRE["tool_use_id"],
            )

    def test_recover_interrupted_close(self):
        self.folder.mkdir(mode=0o700)
        self.call(PRE)
        self.folder.chmod(0o755)
        self.call(POST, code=1)
        self.folder.chmod(0o700)
        self.call(dict(PRE, tool_use_id="PRIVATE-new"))
        self.assertEqual(self.status(), ["needs_human", "resolved"])
        self.assertFalse(self.messages())


if __name__ == "__main__":
    unittest.main()
