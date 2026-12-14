import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
import channels

TOKEN = str(UUID(int=3, version=4))
BARK = {"ATTENTION_BARK_ENDPOINT": "https://notify.invalid:8443/key_fixture"}
FEISHU = {
    "ATTENTION_FEISHU_APP_ID": "cli_fixture",
    "ATTENTION_FEISHU_APP_SECRET": "fixture_only",
    "ATTENTION_FEISHU_OPEN_ID": "ou_my_fixture",
}
AUTH = {"code": 0, "access_token": "fake_bearer", "expires_in": 100, "token_type": "Bearer"}


class Channels(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        mock = patch.object(channels.http.client, "HTTPSConnection")
        self.https = mock.start()
        self.addCleanup(mock.stop)
        self.conn = self.https.return_value

    def queue(self, *items):
        replies = []
        for item in items:
            if isinstance(item, BaseException):
                replies.append(item)
            else:
                code, data = item
                response = MagicMock(status=code)
                response.read.return_value = (
                    data if isinstance(data, bytes) else json.dumps(data).encode()
                )
                replies.append(response)
        self.conn.getresponse.side_effect = replies

    def test_no_configuration_no_network(self):
        for channel in ("bark", "feishu", "email"):
            self.assertEqual(channels.send(channel, TOKEN, "标题", "内容")["state"], "failed")
        self.https.assert_not_called()

    def test_bark_stable_device_and_id(self):
        os.environ.update(BARK)
        self.queue((200, {"code": 200}))
        result = channels.send("bark", TOKEN, "请处理", "即将到期")
        self.assertEqual(result, {"state": "accepted", "reason": "ok"})
        self.assertEqual(self.https.call_args.args[0], "notify.invalid:8443")
        self.assertTrue(self.https.call_args.kwargs["context"].check_hostname)
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/push"))
        self.assertNotIn("Authorization", headers)
        self.assertEqual(
            json.loads(body),
            {
                "title": "请处理",
                "body": "即将到期",
                "level": "timeSensitive",
                "id": TOKEN,
                "device_key": "key_fixture",
            },
        )

    def test_bark_explicit_config(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
            path = Path(temp) / "fixture.json"
            path.write_text(json.dumps({"endpoint": BARK["ATTENTION_BARK_ENDPOINT"]}))
            path.chmod(0o600)
            os.environ["ATTENTION_BARK_CONFIG"] = str(path)
            self.queue((200, {"code": 200}))
            self.assertEqual(channels.send("bark", TOKEN, "标题", "内容")["state"], "accepted")
            os.environ.update(BARK)
            self.assertEqual(channels.send("bark", TOKEN, "标题", "内容")["state"], "failed")
            self.assertEqual(self.conn.request.call_count, 1)

    def test_invalid_input_no_network(self):
        for endpoint in (
            "http://notify.invalid/key_fixture",
            "https://notify.invalid/push",
            "https://bad@notify.invalid/key_fixture",
            "https://notify.invalid/key_fixture/test",
            "https://notify.invalid/key_fixture?x=1",
        ):
            os.environ["ATTENTION_BARK_ENDPOINT"] = endpoint
            self.assertEqual(channels.send("bark", TOKEN, "标题", "内容")["state"], "failed")
        os.environ.update(BARK)
        self.assertEqual(channels.send("bark", "not_an_id", "主题", "内容")["state"], "failed")
        os.environ.update(FEISHU)
        os.environ["ATTENTION_FEISHU_OPEN_ID"] = "oc_fixture"
        self.assertEqual(channels.send("feishu", TOKEN, "主题", "内容")["state"], "failed")
        self.https.assert_not_called()

    def test_feishu_private_text(self):
        os.environ.update(FEISHU)
        self.queue((200, AUTH), (200, {"code": 0, "data": {"message_id": "om_fixture"}}))
        result = channels.send("feishu", TOKEN, "待办", "处理两项")
        self.assertEqual(result, {"state": "accepted", "reason": "ok", "receipt": "om_fixture"})
        self.assertEqual(
            [c.args[0] for c in self.https.call_args_list], ["accounts.feishu.cn", "open.feishu.cn"]
        )
        auth, pending = [c.args for c in self.conn.request.call_args_list]
        self.assertEqual(auth[1], "/oauth/v3/token")
        self.assertEqual(
            json.loads(auth[2]),
            {
                "client_id": "cli_fixture",
                "client_secret": "fixture_only",
                "grant_type": "client_credentials",
                "scope": "im:message:send_as_bot",
            },
        )
        self.assertNotIn("Authorization", auth[3])
        self.assertEqual(pending[1], "/open-apis/im/v1/messages?receive_id_type=open_id")
        self.assertEqual(pending[3]["Authorization"], "Bearer fake_bearer")
        message = json.loads(pending[2])
        self.assertEqual(json.loads(message.pop("content")), {"text": "待办\n处理两项"})
        self.assertEqual(message, {"receive_id": "ou_my_fixture", "uuid": TOKEN, "msg_type": "text"})

    def test_auth_failure_skips_send(self):
        os.environ.update(FEISHU)
        for item in [(302, {}), (401, {}), (200, {"code": 2}), (200, {}), TimeoutError("fixture_only")]:
            with self.subTest(item=item):
                self.conn.reset_mock()
                self.queue(item)
                result = channels.send("feishu", TOKEN, "主题", "内容")
                self.assertEqual(result["state"], "failed")
                self.assertNotIn("fixture_only", str(result))
                self.assertEqual(self.conn.request.call_count, 1)

    def test_ambiguous_or_rejected_no_retry(self):
        os.environ.update(BARK)
        for item, state in [
            ((301, {}), "unknown"),
            ((307, {}), "unknown"),
            ((403, {}), "failed"),
            ((408, {}), "unknown"),
            ((500, {}), "unknown"),
            ((200, b"bad"), "unknown"),
            ((200, []), "unknown"),
            ((200, {"code": 400, "message": "key_fixture"}), "failed"),
            (TimeoutError("key_fixture"), "unknown"),
        ]:
            with self.subTest(item=item):
                self.conn.reset_mock()
                self.queue(item)
                result = channels.send("bark", TOKEN, "标题", "内容")
                self.assertEqual(result["state"], state)
                self.assertNotIn("key_fixture", str(result))
                self.assertEqual(self.conn.request.call_count, 1)
                self.conn.close.assert_called_once()

    def test_feishu_malformed_success_not_accepted(self):
        os.environ.update(FEISHU)
        self.queue((200, AUTH), (200, {"code": 0, "data": {}}))
        self.assertEqual(channels.send("feishu", TOKEN, "标题", "内容")["state"], "unknown")
        self.assertEqual(self.conn.request.call_count, 2)
