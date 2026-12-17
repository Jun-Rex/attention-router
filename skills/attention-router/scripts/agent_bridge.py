"""Observe explicitly delegated waits without answering or relaying raw input."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

CODEX_APPROVAL = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "mcpServer/elicitation/request",
}
CLAUDE_NOTIFICATIONS = {"permission_prompt", "elicitation_dialog", "elicitation_url_dialog"}


def identifier(value):
    return (
        isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and bool(value.strip())
    )


def codex_wait(data):
    """Correlate by server request, never by tool, turn, or broad thread status."""
    params = data.get("params")
    if not isinstance(params, dict) or not identifier(params.get("threadId")):
        return
    method = data.get("method")
    if method == "serverRequest/resolved":
        request = params.get("requestId")
        waiting = False
    elif method in CODEX_APPROVAL or (
        method == "item/tool/requestUserInput" and params.get("isBlocking") is True
    ):
        request = data.get("id")
        waiting = True
    else:
        return
    if type(request) is int or identifier(request):
        return params["threadId"], request, waiting


def claude_wait(data):
    """Claude Notification lacks request IDs. Track one session-level signal only."""
    if "hook_event_name" in data:
        session = data.get("session_id")
        hook = data["hook_event_name"]
        if hook == "Notification" and data.get("notification_type") in CLAUDE_NOTIFICATIONS:
            return session, None, True
        if hook == "SessionEnd":
            return session, None, False
        return
    session = data.get("sessionId")
    status, state, cause = data.get("status"), data.get("state"), data.get("waitingFor")
    if data.get("kind") not in ("background", "interactive"):
        return
    if (
        status == "waiting"
        and state in (None, "blocked")
        and cause in ("permission prompt", "sandbox request", "input needed")
    ):
        return session, None, True
    if cause is None and (
        (status == "busy" and state in (None, "working"))
        or (state == "done" and status in (None, "idle"))
    ):
        return session, None, False


def event_for(data, agent, source, instance, session, seq):
    if not isinstance(data, dict) or "role" in data or data.get("agent_id"):
        return
    match = (codex_wait if agent == "codex" else claude_wait)(data)
    if not match:
        return
    owner, request, waiting = match
    if not identifier(owner) or (session is not None and owner != session):
        return
    identity = json.dumps([source, instance, owner, request]).encode()
    key = agent + "-wait-" + hashlib.sha256(identity).hexdigest()[:32]
    event = {"source": source, "key": key, "seq": seq, "state": "resolved"}
    if waiting:
        label = "Claude Code" if agent == "claude" else "Codex"
        event.update(
            state="needs_human",
            wait_code=hashlib.sha256(owner.encode()).hexdigest()[:8],
            wait_kind="permission"
            if data.get("notification_type") == "permission_prompt"
            or data.get("method") in CODEX_APPROVAL
            or data.get("waitingFor") == "permission prompt"
            else "input",
            title=label + " 等待本人回应",
            action="回原会话检查待答问题或权限请求。",
            impact="当前步骤需要你回应。",
            expires=seq // 1_000_000_000 + 900,
        )
    return event


def spool(directory, event):
    """Only an existing private directory may be used. Publish complete snapshots."""
    import fcntl

    directory = directory.expanduser()
    if directory.is_symlink() or not directory.is_dir() or directory.stat().st_mode & 0o077:
        raise ValueError("private spool required")
    path = directory / (hashlib.sha256(event["key"].encode()).hexdigest() + ".json")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("unexpected link")
        if path.exists():
            saved = json.loads(path.read_bytes())
            if saved["source"] != event["source"] or saved["key"] != event["key"]:
                raise ValueError("source mismatch")
            if event["seq"] <= saved["seq"]:
                return
            if saved["state"] == "resolved" and event["key"].startswith("codex-"):
                return
        elif event["state"] == "resolved":
            return
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".wait-", delete=False) as tmp:
            tmp.write(json.dumps(event, ensure_ascii=False).encode())
        try:
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    finally:
        os.close(fd)


def local_router():
    # Import only on the trusted centre. Producers never load channel configuration.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from router import Router, configure

    home = Path(os.environ.get("ATTENTION_HOME") or "~/.local/state/attention-router").expanduser()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = home / "config.json"
    config = configure(json.loads(path.read_bytes()) if path.exists() else {})
    return Router(home / "inbox.sqlite3", config)


def emit(router, event):
    existing = router.db.execute(
        "SELECT payload FROM cases WHERE source=? AND key=?", (event["source"], event["key"])
    ).fetchone()
    if not existing and event["state"] == "resolved":
        return
    if (
        existing
        and event["key"].startswith("codex-")
        and json.loads(existing[0])["state"] == "resolved"
    ):
        return
    router.ingest([event], int(time.time()))


def inputs(agent):
    if agent == "claude":
        # Each command hook is a single JSON document, possibly pretty printed.
        blob = sys.stdin.buffer.read()
        if not blob.strip():
            return
        try:
            record = json.loads(blob)
        except ValueError:
            rows = blob.splitlines()
        else:
            yield record
            return
    else:
        rows = sys.stdin.buffer
    for raw in rows:
        if raw.strip():
            yield json.loads(raw)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # Hook exit 2 can block a tool. Avoid echoing arguments or attacker-controlled data.
        self.exit(1, "agent_bridge: invalid options\n")


def main():
    os.umask(0o077)
    parser = Parser(description=__doc__)
    parser.add_argument("agent", choices=("codex", "claude"))
    parser.add_argument("--source", required=True, help="Operator-assigned source")
    parser.add_argument("--instance", help="Unique alias for this Codex server lifetime")
    parser.add_argument("--session", help="Restrict to the specified thread or session")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--stdout", action="store_true", help="Write sanitized events to a trusted pipe"
    )
    target.add_argument("--spool", type=Path, help="Write into an existing private spool directory")
    target.add_argument("--emit", action="store_true", help="Ingest locally, leaving hook stdout empty")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", args.source):
        parser.error("source")
    if args.agent == "codex" and not identifier(args.instance):
        parser.error("instance")
    if args.spool and not re.fullmatch(r"vm[1-9][0-9]{0,7}", args.source):
        parser.error("vm source")
    with ExitStack() as stack:
        router = None
        for row in inputs(args.agent):
            event = event_for(row, args.agent, args.source, args.instance, args.session, time.time_ns())
            if not event:
                continue
            if args.stdout:
                print(json.dumps(event, ensure_ascii=False), flush=True)
            elif args.spool:
                spool(args.spool, event)
            else:
                if router is None:
                    router = local_router()
                    stack.callback(router.db.close)
                emit(router, event)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, ImportError, sqlite3.Error, RecursionError):
        sys.exit("agent_bridge: event unavailable")
