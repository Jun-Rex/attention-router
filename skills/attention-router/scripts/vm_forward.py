"""Forward scoped guest waits to vm1. Never forward hook contents or answer a prompt."""

import fcntl
import importlib.util
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_bridge as bridge
import vm_filter as local


def legacy(path):
    spec = importlib.util.spec_from_file_location("existing_bark", path)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    return old


def classify(data, path):
    hook, tool = data.get("hook_event_name"), data.get("tool_use_id")
    if hook == "PermissionRequest":
        return hook, None
    if hook == "SessionEnd":
        return hook, None
    if hook in ("PostToolUse", "PostToolUseFailure") and bridge.identifier(tool):
        return hook, tool
    if hook == "PreToolUse" and data.get("tool_name") in ("AskUserQuestion", "ExitPlanMode"):
        return data["tool_name"], tool if bridge.identifier(tool) else None
    if hook == "Notification" and data.get("notification_type") in bridge.CLAUDE_NOTIFICATIONS:
        return (
            "permission" if data["notification_type"] == "permission_prompt" else "form"
        ), tool if bridge.identifier(tool) else None
    if hook == "Stop":
        old = legacy(path)
        levels = []
        old.push = lambda title, body, level="active": levels.append(level)
        old.on_stop(data)
        if "timeSensitive" in levels:
            return "blocked", None


def publish(folder, event):
    # Resolve ambiguous errors without replaying an accepted or uncertain delivery.
    try:
        if not folder.is_dir() or folder.is_symlink() or folder.stat().st_mode & 0o077:
            return False
    except OSError:
        return False
    try:
        bridge.spool(folder, event)
        return True
    except (OSError, ValueError, KeyError, TypeError):
        try:
            path = folder / (local.digest(event["key"]) + ".json")
            if path.is_symlink():
                return None
            current = json.loads(path.read_bytes())
            if (
                current["source"] != event["source"]
                or current["key"] != event["key"]
                or type(current["seq"]) is not int
            ):
                return None
            # Atomic replacement failed if the only visible snapshot is from an earlier wait.
            if current["seq"] < event["seq"]:
                return False
            return True if current == event or current["seq"] > event["seq"] else None
        except FileNotFoundError:
            return False if folder.is_dir() else None
        except (OSError, ValueError, TypeError, KeyError):
            return None


def flush(db, folder):
    # Record the original close version before trying the share. Replaying it is idempotent.
    pending = db.execute("SELECT s,k,at FROM active WHERE route='closing'").fetchall()
    for session, key, seq in pending:
        try:
            bridge.spool(folder, {"source": "vm1", "key": key, "seq": seq, "state": "resolved"})
        except (OSError, ValueError, KeyError, TypeError):
            continue
        db.execute("UPDATE active SET route='closed' WHERE s=? AND k=?", (session, key))


def wait_key(session, tool):
    return "claude-wait-" + local.digest(json.dumps([session, tool]))[:32]


def opened(db, session, ident, routes=("shared", "local", "closing", "closed")):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='active'").fetchone():
        return False
    row = db.execute(
        "SELECT route FROM active WHERE s=? AND k=?", (session, wait_key(session, ident))
    ).fetchone()
    return bool(row) and row[0] in routes


def forward(db, folder, session, kind, tool):
    now = time.time_ns()
    # A form is independent of a pending tool even when it has no tool_use_id.
    form_key = "claude-wait-" + local.digest(json.dumps([session, None, "form"]))[:32]
    key = form_key if kind == "form" else wait_key(session, tool)
    db.execute("CREATE TABLE IF NOT EXISTS active(s,k,at,route,PRIMARY KEY(s,k))")
    db.execute("DELETE FROM active WHERE at<=?", (now - 900_000_000_000,))
    if kind in ("SessionEnd", "PostToolUse", "PostToolUseFailure"):
        # Queue all closes in one commit, including parallel requests in the same session.
        db.execute(
            """UPDATE active SET route=CASE route WHEN 'local' THEN 'closed' ELSE 'closing' END,
                   at=max(at+1,?) WHERE s=? AND (k=? OR ?) AND route IN ('shared','local')""",
            (now, session, key, kind == "SessionEnd"),
        )
        if tool:
            # A late PreToolUse must not reopen a request whose post arrived first.
            db.execute("INSERT OR IGNORE INTO active VALUES(?,?,?,'closed')", (session, key, now))
        if kind == "SessionEnd":
            # Suppress late starts only briefly. A resumed session can reuse its ID.
            db.execute("INSERT OR REPLACE INTO active VALUES(?, '', ?, 'ended')", (session, now))
        local.claim(session, tool, kind)
        flush(db, folder)
        if db.execute("SELECT 1 FROM active WHERE s=? AND route='closing'", (session,)).fetchone():
            raise OSError
        return False
    flush(db, folder)
    if (
        not kind
        or db.execute(
            "SELECT 1 FROM active WHERE s=? AND route='ended' AND at>? AND at<=?",
            (session, now - 15_000_000_000, now),
        ).fetchone()
    ):
        return False
    rows = dict(db.execute("SELECT k,route FROM active WHERE s=?", (session,)))
    if key in rows and (tool or rows[key] != "closed"):
        return False
    if (
        not tool
        and kind != "form"
        and any(k != form_key and route in ("local", "shared") for k, route in rows.items())
    ):
        return False
    # Reserve durably before either route, including a process exit during publication.
    db.execute("INSERT OR REPLACE INTO active VALUES(?,?,?,'shared')", (session, key, now))
    import re

    code = session[:8] if re.fullmatch("[a-f0-9]{64}", session) else local.digest(session)[:8]
    event = {
        "wait_code": code,
        "wait_kind": {"AskUserQuestion": "question", "ExitPlanMode": "plan"}.get(kind, kind),
        "source": "vm1",
        "key": key,
        "seq": now,
        "state": "needs_human",
        "title": "Claude Code 等待本人回应",
        "action": "回原会话检查待答问题或权限请求。",
        "impact": "当前步骤需要你回应。",
        "expires": now // 1_000_000_000 + 900,
    }
    result = publish(folder, event)
    if result is None:
        raise OSError
    if result:
        return False
    if kind == "form":
        # No local delivery for forms. Only a confirmed miss may release the reservation.
        db.execute("DELETE FROM active WHERE s=? AND k=?", (session, key))
        raise OSError
    db.execute("UPDATE active SET route='local' WHERE s=? AND k=?", (session, key))
    return local.claim(session, tool, kind)


def correlate(db, folder, session, data, kind, tool):
    # PermissionRequest has no request id. Keep only one-way digests in the guest.
    # Match only a unique request; never close every wait in a parallel session.
    now = time.time_ns()
    db.execute("CREATE TABLE IF NOT EXISTS permissions(s,k,at,id PRIMARY KEY)")
    # A wait opens up to 90 s after its request and then lives 900 s. Keep the pairing as long.
    db.execute("DELETE FROM permissions WHERE at<=?", (now - 990_000_000_000,))
    if kind == "SessionEnd":
        db.execute("DELETE FROM permissions WHERE s=?", (session,))
    if kind == "PermissionRequest" or kind in ("PostToolUse", "PostToolUseFailure"):
        if (
            data.get("tool_name") not in ("AskUserQuestion", "ExitPlanMode")
            and data.get("tool_input") is not None
        ):
            match = local.digest(
                json.dumps([session, data.get("tool_name"), data["tool_input"]], sort_keys=True)
            )
            if kind == "PermissionRequest":
                token = local.digest(match + str(now))
                db.execute("INSERT INTO permissions VALUES(?,?,?,?)", (session, match, now, token))
                # Only remember it for pairing. PermissionRequest also fires for calls that
                # are denied without a prompt; the wait opens on the permission_prompt
                # Notification, which comes only while a person is actually being asked.
            else:
                rows = db.execute(
                    "SELECT id FROM permissions WHERE s=? AND k=?", (session, match)
                ).fetchall()
                if len(rows) > 1:
                    # A call denied without a prompt leaves an identical entry that never opened.
                    rows = [r for r in rows if opened(db, session, r[0], ("shared", "local"))] or rows
                if len(rows) == 1:
                    forward(db, folder, session, kind, rows[0][0])
                    db.execute("DELETE FROM permissions WHERE id=?", rows[0])
        if kind == "PermissionRequest":
            # Still deliver a close that an earlier failed write left behind.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='active'").fetchone():
                flush(db, folder)
            return False
        if data.get("tool_name") not in ("AskUserQuestion", "ExitPlanMode"):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='active'").fetchone():
                return False
            if not db.execute(
                "SELECT 1 FROM active WHERE s=? AND k=?", (session, wait_key(session, tool))
            ).fetchone():
                flush(db, folder)
                return False
    if kind == "permission" and not tool:
        # Every prompt actually shown raises its own permission_prompt about six seconds
        # after its PermissionRequest; a request denied without a prompt never does. Bind to
        # the request not yet paired whose age is nearest that delay.
        rows = db.execute(
            "SELECT id,at FROM permissions WHERE s=? AND at>=?", (session, now - 90_000_000_000)
        ).fetchall()
        free = sorted(
            (abs(now - at - 6_000_000_000), ident)
            for ident, at in rows
            if not opened(db, session, ident)
        )
        if free:
            tool = free[0][1]
    return forward(db, folder, session, kind, tool)


def main():
    old, folder = map(Path, sys.argv[1:])
    data = json.load(sys.stdin)
    if not old.is_absolute() or not folder.is_absolute():
        raise ValueError
    if data.get("agent_id") or "role" in data or not bridge.identifier(data.get("session_id")):
        return
    entry = classify(data, old)
    root = Path.home() / ".local/state/attention-router-vm"
    if not entry and not (root / "forward.sqlite3").exists():
        return
    kind, tool = entry or (None, None)
    session = local.digest(data["session_id"])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with closing(sqlite3.connect(root / "forward.sqlite3", isolation_level=None)) as db:
            pending = root / "permissions.pending"
            if kind == "PermissionRequest":
                pending.touch(mode=0o600)
            fallback = correlate(db, folder, session, data, kind, tool)
            if not db.execute("SELECT 1 FROM permissions LIMIT 1").fetchone():
                pending.unlink(missing_ok=True)
    finally:
        os.close(fd)
    if fallback:
        legacy(old).push("Claude Code 等待你处理", local.MESSAGES[kind], level="active")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            main()
    except (Exception, SystemExit):  # noqa: BLE001 - do not pass an external hook's decision to the caller
        sys.exit(1)
