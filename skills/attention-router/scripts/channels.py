"""Single-attempt delivery. The caller owns policy, redaction and durable claims."""

import http.client
import json
import os
import re
import ssl
import stat
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

_FEISHU = "open.feishu.cn"
_ERRORS = (OSError, http.client.HTTPException, ValueError, RecursionError)


def _post(host, path, data, bearer=None):
    context = ssl.create_default_context()
    if sys.platform == "darwin" and Path("/etc/ssl/cert.pem").is_file():
        context.load_verify_locations("/etc/ssl/cert.pem")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    # One HTTPS request. http.client never follows redirects or retries POST.
    conn = http.client.HTTPSConnection(host, timeout=5, context=context)
    try:
        conn.request("POST", path, json.dumps(data).encode(), headers)
        response = conn.getresponse()
        if response.status != 200:
            return response.status, {}
        result = json.loads(response.read(65536))
        return 200, result if isinstance(result, dict) else {}
    finally:
        conn.close()


def _bark_target():
    endpoint = os.getenv("ATTENTION_BARK_ENDPOINT")
    filename = os.getenv("ATTENTION_BARK_CONFIG")
    if bool(endpoint) == bool(filename):
        raise ValueError
    if filename:
        path = Path(filename).expanduser()
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or (
            os.name == "posix" and (st.st_mode & 0o077 or st.st_uid != os.geteuid())
        ):
            raise ValueError
        config = json.loads(path.read_text(encoding="utf-8"))
        endpoint = config.get("endpoint") if isinstance(config, dict) else None
    if not isinstance(endpoint, str):
        raise TypeError
    url = urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or url.port == 0
        or url.path == "/push"
        or not re.fullmatch(r"/[A-Za-z0-9_-]{1,256}", url.path)
    ):
        raise ValueError
    return url.netloc, url.path[1:]


def bark_ready():
    """Validate local settings without contacting the server or exposing the key."""
    try:
        _bark_target()
        return True
    except _ERRORS + (RuntimeError, TypeError):
        return False


def _result(status, reply, channel):
    if status != 200:
        rejected = 400 <= status < 500 and status != 408
        return {"state": "failed" if rejected else "unknown", "reason": f"http_{status}"}
    if type(reply.get("code")) is not int:
        return {"state": "unknown", "reason": "invalid_response"}
    if reply["code"] != (200 if channel == "bark" else 0):
        return {"state": "failed", "reason": "rejected"}
    result = {"state": "accepted", "reason": "ok"}
    if channel == "feishu":
        data = reply.get("data")
        receipt = data.get("message_id") if isinstance(data, dict) else None
        if not isinstance(receipt, str) or not re.fullmatch(r"om_[\w-]{1,128}", receipt):
            return {"state": "unknown", "reason": "missing_receipt"}
        result["receipt"] = receipt
    return result


def send(channel, token, title, body):
    """Send redacted text to the preverified personal destination, never a group."""
    if channel not in ("bark", "feishu") or not all(
        isinstance(s, str) and s.strip() for s in (token, title, body)
    ):
        return {"state": "failed", "reason": "invalid_input"}
    try:
        if str(UUID(token)) != token:
            raise ValueError
        if channel == "bark":
            host, key = _bark_target()
            path = "/push"
            bearer = None
            payload = {
                "device_key": key,
                "id": token,
                "level": "timeSensitive",
                "title": title,
                "body": body,
            }
        else:
            app_id = os.getenv("ATTENTION_FEISHU_APP_ID")
            secret = os.getenv("ATTENTION_FEISHU_APP_SECRET")
            person = os.getenv("ATTENTION_FEISHU_OPEN_ID", "")
            if not app_id or not secret or not re.fullmatch(r"ou_[a-zA-Z0-9_-]+", person):
                raise ValueError
            host = _FEISHU
            path = "/open-apis/im/v1/messages?receive_id_type=open_id"
            payload = {
                "receive_id": person,
                "msg_type": "text",
                "uuid": token,
                "content": json.dumps({"text": title + "\n" + body}, ensure_ascii=False),
            }
    except _ERRORS + (RuntimeError, TypeError):
        return {"state": "failed", "reason": "invalid_config_or_id"}

    if channel == "feishu":
        try:
            status, auth = _post(
                "accounts.feishu.cn",
                "/oauth/v3/token",
                {
                    "client_id": app_id,
                    "client_secret": secret,
                    "grant_type": "client_credentials",
                    "scope": "im:message:send_as_bot",
                },
            )
        except _ERRORS:
            return {"state": "failed", "reason": "auth_unavailable"}
        bearer = auth.get("access_token")
        if (
            status != 200
            or type(auth.get("code")) is not int
            or auth["code"] != 0
            or not isinstance(bearer, str)
            or not bearer
        ):
            return {"state": "failed", "reason": "auth_rejected"}

    try:
        status, reply = _post(host, path, payload, bearer)
        return _result(status, reply, channel)
    except _ERRORS:
        return {"state": "unknown", "reason": "unconfirmed"}
