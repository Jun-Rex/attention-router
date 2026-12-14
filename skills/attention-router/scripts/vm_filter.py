"""Local-only filter for an existing personal Claude Code Bark hook."""

import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

MESSAGES = {
    "AskUserQuestion": "请回到虚拟机的原会话回答问题。",
    "ExitPlanMode": "请回到虚拟机的原会话核对方案。",
    "permission": "请回到虚拟机的原会话核对权限请求。",
    "blocked": "请回到虚拟机的原会话核实阻塞原因。",
}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def claim(session, tool, kind):
    root = Path.home() / ".local/state/attention-router-vm"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = digest(tool) if tool else kind
    ttl = 900 if tool else 90 if kind in ("permission", "blocked") else 20
    with closing(sqlite3.connect(root / "waits.sqlite3", timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        db.execute("CREATE TABLE IF NOT EXISTS sent(s,k,at,until,PRIMARY KEY(s,k))")
        db.execute("DELETE FROM sent WHERE until<=? OR at>?", (now, now))
        if kind == "SessionEnd":
            db.execute("DELETE FROM sent WHERE s=?", (session,))
            return False
        if kind in ("PostToolUse", "PostToolUseFailure"):
            db.execute("DELETE FROM sent WHERE s=? AND k=?", (session, key))
            return False
        # A later anonymous permission notification or Stop may describe the same question.
        if (
            kind in ("permission", "blocked")
            and not tool
            and db.execute("SELECT 1 FROM sent WHERE s=? AND at>?", (session, now - 20)).fetchone()
        ):
            return False
        row = db.execute("INSERT OR IGNORE INTO sent VALUES(?,?,?,?)", (session, key, now, now + ttl))
        return row.rowcount == 1


def main():
    data = json.load(sys.stdin)
    session = data.get("session_id")
    if data.get("agent_id") or not isinstance(session, str) or not session.strip():
        return
    session = digest(session)
    kind, tool = data.get("hook_event_name"), data.get("tool_use_id")
    tool = tool if isinstance(tool, str) and tool.strip() else None
    if kind == "SessionEnd" or (tool and kind in ("PostToolUse", "PostToolUseFailure")):
        claim(session, tool, kind)
        return
    if kind == "PreToolUse" and data.get("tool_name") in ("AskUserQuestion", "ExitPlanMode"):
        kind = data["tool_name"]
    elif kind == "Notification" and data.get("notification_type") == "permission_prompt":
        kind = "permission"
    elif kind != "Stop":
        return

    path = Path(sys.argv[1])
    if not path.is_absolute():
        return
    spec = importlib.util.spec_from_file_location("existing_bark", path)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    send = old.push
    if kind == "Stop":
        levels = []
        old.push = lambda title, body, level="active": levels.append(level)
        old.on_stop(data)
        if "timeSensitive" not in levels:
            return
        kind, tool = "blocked", None
    if claim(session, tool, kind):
        send("Claude Code 等待你处理", MESSAGES[kind], level="active")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            main()
    except (Exception, SystemExit):  # noqa: BLE001 - third-party hooks may exit 2 or leak user data
        sys.exit(1)
