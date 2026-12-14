import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"
sys.path.insert(0, str(SCRIPTS))
import local_agent

JOB = {
    "step_id": "step-1",
    "ref": "1.3",
    "source": "test",
    "key": "SENSITIVE",
    "title": "选择样片",
    "action": "比较两版",
    "impact": "仅 B 已通过质检",
    "choices": ["A", "B"],
    "answer": "SENSITIVE",
}


def response(**output):
    return {"done": True, "message": {"content": json.dumps(output)}}


class LocalAgent(unittest.TestCase):
    def run_job(self, *replies):
        text = io.TextIOWrapper(io.BytesIO(json.dumps(JOB).encode()))
        with (
            patch.object(sys, "argv", ["local_agent.py"]),
            patch.object(sys, "stdin", text),
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
            patch.object(sys, "stderr", new_callable=io.StringIO) as err,
            patch.object(local_agent, "post", side_effect=replies) as post,
        ):
            local_agent.main()
            self.assertNotIn("SENSITIVE", out.getvalue() + err.getvalue())
            self.assertEqual(len(out.getvalue().splitlines()), 1)
            return json.loads(out.getvalue()), post

    def test_suggest_only_indexed_option(self):
        result, post = self.run_job({"model_info": {"arch": "test"}}, response(route="review", pick=2))
        self.assertEqual(
            result, {"step_id": "step-1", "result": "handoff", "route": "review", "recommend": "B"}
        )
        path, body, timeout = post.call_args.args
        self.assertEqual(path, "/api/chat")
        self.assertLessEqual(timeout, 15)
        self.assertFalse(body["stream"])
        self.assertNotIn("tools", body)
        self.assertNotIn("SENSITIVE", str(body))

    def test_no_choice_can_be_authorized(self):
        with patch.object(
            local_agent,
            "post",
            side_effect=[{"model_info": {"arch": "test"}}, response(route="recheck", pick=0)],
        ):
            self.assertEqual(local_agent.triage(dict(JOB, choices=None)), {"route": "recheck"})

    def test_malformed_or_untrusted_response_falls_back(self):
        for answer in (
            response(route="review", pick=True),
            response(route="review", pick=3),
            response(route="review", pick=1, result="resolved"),
            response(route="execute", pick=1),
            {"done": True, "message": {"tool_calls": ["SENSITIVE"], "content": "{}"}},
            TimeoutError("SENSITIVE"),
            {},
        ):
            with self.subTest(answer=answer):
                result, _ = self.run_job({"model_info": {"arch": "test"}}, answer)
                self.assertEqual(
                    result,
                    {"step_id": "step-1", "result": "handoff", "route": "recheck", "fallback": True},
                )

    def test_loopback_rejects_redirect_and_remote_alias(self):
        with patch.object(local_agent.http.client, "HTTPConnection") as conn:
            reply = conn.return_value.getresponse.return_value
            for status, body in (
                (302, b"{}"),
                (200, b'{"remote_host":"remote","model_info":{"id":1}}'),
            ):
                reply.status = status
                reply.read.return_value = body
                with self.assertRaises(ValueError):
                    local_agent.triage(JOB)
                conn.assert_called_once_with("127.0.0.1", 11434, timeout=2)
                self.assertEqual(conn.return_value.request.call_args.args[1], "/api/show")
                conn.return_value.close.assert_called_once()
                conn.reset_mock()

    def test_cli_denies_cloud_before_request(self):
        args = [sys.executable, "-B", str(SCRIPTS / "local_agent.py"), "--model", "example:cloud"]
        proc = subprocess.run(args, input=json.dumps(JOB), text=True, capture_output=True, check=True)
        self.assertTrue(json.loads(proc.stdout)["fallback"])
        self.assertEqual(proc.stderr.strip(), "model_unavailable")
        proc = subprocess.run(args, input="SENSITIVE", text=True, capture_output=True, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr.strip(), "invalid_job")


if __name__ == "__main__":
    unittest.main()
