import json
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts/agent_event.py"


def run(agent, payload, source="vm1", key="job1", seq=1):
    return subprocess.run(
        [sys.executable, str(SCRIPT), agent, "--source", source, "--key", key, "--seq", str(seq)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )


class AgentEventTests(unittest.TestCase):
    def event(self, agent, payload, seq=1):
        result = run(agent, payload, seq=seq)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("SECRET", result.stdout + result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        item = json.loads(result.stdout)
        self.assertEqual((item["source"], item["key"], item["seq"]), ("vm1", "job1", seq))
        return item

    def skip(self, agent, cases):
        for payload in cases:
            with self.subTest(payload=payload):
                result = run(agent, payload)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_codex_status(self):
        for flag in ("waitingOnApproval", "waitingOnUserInput"):
            status = {"type": "active", "activeFlags": [flag]}
            for data in (
                status,
                {"result": {"thread": {"status": status, "preview": "SECRET"}}},
                {"method": "thread/status/changed", "params": {"threadId": "SECRET", "status": status}},
            ):
                event = self.event("codex", data)
                self.assertEqual(event["state"], "needs_human")
                self.assertIn("原会话", event["action"])

    def test_codex_resumed(self):
        for data in (
            {"type": "active", "activeFlags": []},
            {"method": "serverRequest/resolved", "params": {"threadId": "SECRET", "requestId": 0}},
        ):
            self.assertEqual(
                self.event("codex", data, 2),
                {"source": "vm1", "key": "job1", "seq": 2, "state": "resolved"},
            )

    def test_codex_skip(self):
        self.skip(
            "codex",
            [
                {"type": "active"},
                {"type": "active", "activeFlags": ["unknown"]},
                {"type": "active", "activeFlags": ["waitingOnApproval", "waitingOnUserInput"]},
                {"method": "serverRequest/resolved", "params": {"threadId": "x"}},
                {"method": "turn/completed", "params": {"status": "completed"}},
                {"method": "item/tool/requestUserInput", "id": 40},
                {"type": "idle"},
                {"type": "notLoaded"},
                {"type": "systemError"},
                {"result": None},
                {"method": "thread/status/changed", "params": {}},
            ],
        )

    def test_claude_waits(self):
        for reason in ("permission prompt", "sandbox request", "input needed"):
            for fields in ({"kind": "background", "state": "blocked"}, {"kind": "interactive"}):
                item = self.event(
                    "claude",
                    dict(
                        fields,
                        status="waiting",
                        waitingFor=reason,
                        cwd="SECRET",
                        name="SECRET",
                        sessionId="SECRET",
                    ),
                )
                self.assertEqual(item["state"], "needs_human")
                self.assertIn("原会话", item["action"])

    def test_claude_resumed(self):
        for data in ({"state": "working"}, {"state": "done"}, {"status": "busy"}):
            self.assertEqual(
                self.event("claude", data, 3),
                {"source": "vm1", "key": "job1", "seq": 3, "state": "resolved"},
            )

    def test_claude_skip(self):
        self.skip(
            "claude",
            [
                {"state": "blocked"},
                {"state": "stopped"},
                {"state": "failed"},
                {"status": "idle"},
                {"status": "waiting", "waitingFor": "dialog open"},
                {"state": "working", "status": "waiting", "waitingFor": "input needed"},
                {"status": "busy", "waitingFor": "input needed"},
                {"hook_event_name": "Notification", "notification_type": "permission_prompt"},
                {"hook_event_name": "Notification", "notification_type": "idle_prompt"},
                {"type": "message", "status": "busy"},
                [{"state": "working"}],
            ],
        )

    def test_empty_and_hooks(self):
        for agent in ("codex", "claude"):
            self.skip(
                agent,
                [
                    "",
                    "  ",
                    "null",
                    {},
                    {"role": "assistant", "status": "busy"},
                    {"hook_event_name": "Stop", "last_assistant_message": "SECRET"},
                    {"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
                ],
            )

    def test_invalid_input(self):
        for kwargs in ({"key": "bad name"}, {"source": "v" * 97}, {"seq": 0}, {"seq": -1}):
            self.assertNotEqual(run("claude", {"state": "working"}, **kwargs).returncode, 0)
        result = run("codex", "SECRET")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("SECRET", result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
