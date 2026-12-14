import hashlib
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
import agent_bridge
from router import validate

PROMPT = {
    "session_id": "PRIVATE_1",
    "hook_event_name": "Notification",
    "notification_type": "permission_prompt",
    "message": "PRIVATE",
    "cwd": "PRIVATE",
    "tool_input": {"command": "PRIVATE"},
}
END = {"session_id": "PRIVATE_1", "hook_event_name": "SessionEnd", "reason": "other"}


def ask(rid, thread="PRIVATE"):
    return {
        "method": "item/tool/requestUserInput",
        "id": rid,
        "params": {
            "threadId": thread,
            "itemId": "PRIVATE",
            "questions": [{"question": "PRIVATE"}],
            "isBlocking": True,
        },
    }


def clear(rid, thread="PRIVATE"):
    return {"method": "serverRequest/resolved", "params": {"requestId": rid, "threadId": thread}}


class Bridge(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = dict(os.environ, ATTENTION_HOME=str(self.root / "state"))
        self.spool = self.root / "private folder"
        self.spool.mkdir(mode=0o700)

    def call(self, *opts, data=(), agent="claude", code=0):
        if not isinstance(data, str):
            data = "\n".join(json.dumps(row) for row in data)
        reply = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(SCRIPTS / "agent_bridge.py"),
                agent,
                "--source",
                "vm1",
                *opts,
            ],
            input=data,
            text=True,
            env=self.env,
            capture_output=True,
            check=False,
        )
        self.assertEqual(reply.returncode, code, reply.stderr)
        self.assertNotIn("PRIVATE", reply.stderr + reply.stdout)
        if "--stdout" not in opts:
            self.assertEqual(reply.stdout, "")
        return list(map(json.loads, reply.stdout.splitlines()))

    def inbox(self):
        data = subprocess.check_output(
            [sys.executable, "-B", str(SCRIPTS / "attention.py"), "inbox", "--json"],
            text=True,
            env=self.env,
        )
        return json.loads(data)

    def test_simple_hook_and_delegated_session(self):
        data = self.call(
            "--stdout",
            "--session",
            "PRIVATE_1",
            data=[
                dict(PROMPT, session_id="PRIVATE_2"),
                dict(PROMPT, agent_id="PRIVATE"),
                dict(PROMPT, source="admin", latest=42, choices=["PRIVATE", "x"]),
                END,
            ],
        )
        self.assertEqual([v["state"] for v in data], ["needs_human", "resolved"])
        for event in data:
            validate(event)
            self.assertEqual(event["source"], "vm1")
            self.assertNotIn("latest", event)
            self.assertNotIn("choices", event)
            self.assertRegex(event["key"], "^claude-wait-[a-f0-9]{32}$")
        self.assertEqual(data[0]["key"], data[1]["key"])
        self.assertEqual(data[0]["expires"], data[0]["seq"] // 1_000_000_000 + 900)
        self.assertLess(data[0]["seq"], data[1]["seq"])
        self.assertFalse((self.root / "state").exists())

    def test_pretty_hook_json(self):
        data = self.call("--stdout", data=json.dumps(PROMPT, indent=2))
        self.assertEqual(len(data), 1)

    def test_skip_idle_progress_and_unknown(self):
        cases = [
            dict(PROMPT, notification_type=t)
            for t in ("idle_prompt", "agent_completed", "agent_needs_input")
        ]
        cases.extend(
            dict(PROMPT, hook_event_name=t)
            for t in (
                "Stop",
                "PostToolUse",
                "PermissionRequest",
                "UserPromptSubmit",
                "PreToolUse",
                "SessionStart",
            )
        )
        cases += [
            dict(PROMPT, session_id=""),
            {"kind": "interactive", "status": "idle", "sessionId": "PRIVATE"},
            dict(PROMPT, role="user"),
            None,
            {},
            [],
        ]
        self.assertFalse(self.call("--stdout", data=cases))

    def test_session_wait_resume_and_matching(self):
        self.call(
            "--emit",
            data=[PROMPT, dict(PROMPT, session_id="PRIVATE_2", notification_type="elicitation_dialog")],
        )
        self.assertEqual(len(self.inbox()), 2)
        self.call(
            "--emit",
            data=[
                {"kind": "interactive", "sessionId": "PRIVATE_1", "status": "busy"},
                dict(PROMPT, hook_event_name="PostToolUse", session_id="PRIVATE_2"),
            ],
        )
        self.assertEqual(len(self.inbox()), 1)
        self.call("--emit", data=[dict(END, session_id="PRIVATE_2")])
        self.assertEqual(self.inbox(), [])

    def test_codex_correlates_request_not_thread(self):
        args = ["--emit", "--instance", "server1"]
        self.call(*args, agent="codex", data=[ask(0), ask(0), ask("0"), ask(0, "PRIVATE_2")])
        self.assertEqual(len(self.inbox()), 3)
        self.call(*args, agent="codex", data=[clear("0"), clear("0"), ask("0"), clear(3)])
        self.assertEqual(len(self.inbox()), 2)
        self.call("--emit", "--instance", "server2", agent="codex", data=[clear(0)])
        self.assertEqual(len(self.inbox()), 2)
        self.call(*args, agent="codex", data=[clear(0, "PRIVATE_2"), clear(0)])
        self.assertFalse(self.inbox())

    def test_codex_ignores_nonblocking_and_raw_hooks(self):
        data = [
            dict(ask(1), params={"threadId": "PRIVATE", "isBlocking": False}),
            dict(ask(1), params={"threadId": "PRIVATE"}),
            ask(True),
            ask(""),
            {"hook_event_name": "PermissionRequest", "session_id": "PRIVATE", "tool_name": "Bash"},
            {
                "method": "thread/status/changed",
                "params": {"threadId": "PRIVATE", "status": {"type": "idle"}},
            },
        ]
        self.assertFalse(self.call("--stdout", "--instance", "srv", agent="codex", data=data))
        methods = [
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "item/permissions/requestApproval",
            "mcpServer/elicitation/request",
        ]
        events = self.call(
            "--stdout",
            "--instance",
            "srv",
            agent="codex",
            data=[dict(ask(i), method=m) for i, m in enumerate(methods)],
        )
        self.assertEqual(len({e["key"] for e in events}), 4)

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_private_spool_accepted_by_host(self):
        from spool import collect

        args = ["--spool", str(self.spool)]
        self.call(*args, data=[END])
        self.assertFalse(list(self.spool.iterdir()))
        self.call(*args, data=[PROMPT, PROMPT])
        files = list(self.spool.iterdir())
        self.assertEqual(len(files), 1)
        item = json.loads(files[0].read_bytes())
        self.assertEqual(files[0].name, hashlib.sha256(item["key"].encode()).hexdigest() + ".json")
        self.assertEqual(files[0].stat().st_mode & 0o077, 0)
        self.assertNotIn("PRIVATE", files[0].read_text())
        self.assertLess(files[0].stat().st_size, 1024)
        self.assertEqual(collect(self.spool, "vm1", int(time.time()))[0], [item])
        self.call(*args, data=[END])
        after = collect(self.spool, "vm1", int(time.time()))[0]
        self.assertEqual(after[0]["state"], "resolved")
        agent_bridge.spool(self.spool, item)
        self.assertEqual(collect(self.spool, "vm1", int(time.time()))[0], after)
        self.assertEqual(list(self.spool.iterdir()), files)

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_spool_unsafe_target(self):
        self.call("--spool", str(self.spool / "absent"), data=[PROMPT], code=1)
        link = self.root / "link"
        link.symlink_to(self.spool)
        self.call("--spool", str(link), data=[PROMPT], code=1)
        self.spool.chmod(0o755)
        self.call("--spool", str(self.spool), data=[PROMPT], code=1)
        self.assertFalse(list(self.spool.iterdir()))

    def test_errors_never_request_blocking(self):
        self.call("--emit", data="{PRIVATE", code=1)
        self.call("--stdout", "--emit", data=[PROMPT], code=1)
        self.call("--stdout", agent="codex", data=[ask(0)], code=1)
        self.call("--source", "PRIVATE?", "--stdout", data=[PROMPT], code=1)


if __name__ == "__main__":
    unittest.main()
