"""Normalize one pre-correlated, current agent wait. Never execute a tool."""

import argparse
import json
import re
import sys


def codex(data):
    if "method" in data:
        params = data.get("params")
        if not isinstance(params, dict):
            return
        if not isinstance(params.get("threadId"), str) or not params["threadId"]:
            return
        if data["method"] == "serverRequest/resolved":
            req = params.get("requestId")
            if type(req) is int or (isinstance(req, str) and req):
                return "resolved"
            return
        if data["method"] != "thread/status/changed":
            return
        data = params
    elif "result" in data:
        result = data["result"]
        data = result.get("thread") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            return
    status = data.get("status", data)
    if not isinstance(status, dict) or status.get("type") != "active":
        return
    flags = status.get("activeFlags")
    if flags == ["waitingOnApproval"]:
        return "permission"
    if flags == ["waitingOnUserInput"]:
        return "input"
    if flags == []:
        return "resolved"


def claude(data):
    if (
        "method" in data
        or "type" in data
        or data.get("kind") not in (None, "background", "interactive")
    ):
        return
    state, status, reason = data.get("state"), data.get("status"), data.get("waitingFor")
    if status == "waiting" and state in (None, "blocked"):
        if reason in ("permission prompt", "sandbox request"):
            return "permission"
        if reason == "input needed":
            return "input"
    if reason is None:
        if state == "working" and status in (None, "busy", "idle"):
            return "resolved"
        if state is None and status == "busy":
            return "resolved"
        if state == "done" and status in (None, "idle"):
            return "resolved"


def normalize(agent, data, source, key, seq):
    if not isinstance(data, dict) or "hook_event_name" in data or "role" in data:
        return
    if "type" in data and data["type"] != "active":
        return
    decision = (codex if agent == "codex" else claude)(data)
    if not decision:
        return
    event = {"source": source, "key": key, "seq": seq}
    if decision == "resolved":
        return dict(event, state="resolved")
    app = "Codex" if agent == "codex" else "Claude Code"
    if decision == "permission":
        title, action = "等待权限决定", "回到原会话核对操作范围，决定允许或拒绝。"
    else:
        title, action = "需要补充信息", "回到原会话查看问题，补充所需信息或取消请求。"
    return dict(
        event,
        state="needs_human",
        title=f"{app} {title}",
        action=action,
        impact="这一步正在等待你的回应。",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", choices=("codex", "claude"))
    parser.add_argument("--source", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--seq", type=int, required=True)
    args = parser.parse_args()
    if args.seq < 1 or not all(
        re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", v) for v in (args.source, args.key)
    ):
        parser.error("invalid source, key or sequence")
    raw = sys.stdin.buffer.read()
    if not raw.strip():
        return
    try:
        data = json.loads(raw)
    except ValueError:
        parser.error("expected one JSON object")
    event = normalize(args.agent, data, args.source, args.key, args.seq)
    if event:
        print(json.dumps(event, ensure_ascii=False))


if __name__ == "__main__":
    main()
