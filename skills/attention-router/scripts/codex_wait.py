"""Observe local Codex question lifetimes. Never return a hook decision or tool text."""

import json
import os
import sys

SOURCE = "mac1"
TTL = 900


def marker(data):
    if not isinstance(data, dict) or any(
        data.get(k)
        for k in ("agent_id", "agent_type", "subagent", "parent_session_id", "review_only", "role")
    ):
        return
    kind = data.get("hook_event_name")
    ids = [data.get("session_id"), data.get("turn_id")]
    if kind in ("PreToolUse", "PostToolUse"):
        if data.get("tool_name") != "request_user_input":
            return
        ids.append(data.get("tool_use_id"))
    elif kind not in ("Stop", "Interrupt"):
        return
    if not all(isinstance(v, str) and 0 < len(v) <= 256 and v.strip() for v in ids):
        return

    import hashlib

    def digest(values):
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:32]

    turn = "codex-hook-" + digest(ids[:2]) + "-"
    return (
        kind,
        turn,
        turn + digest(ids) if len(ids) == 3 else None,
        hashlib.sha256(ids[0].encode()).hexdigest()[:8],
    )


def record(router, observed, now):
    kind, turn, key, code = observed
    if kind in ("Stop", "Interrupt"):
        # Async command hooks can finish out of order. Keep only recent, hashed turn markers.
        with router.db:
            ends = {k: v for k, v in router.get("mac1.turn_ends", {}).items() if v > now}
            # A Stop hook may continue a turn. Suppress only a short reordering window.
            ends[turn] = max(ends.get(turn, 0), now + (15 if kind == "Stop" else TTL))
            router.set("mac1.turn_ends", ends)
        rows = router.db.execute(
            "SELECT key FROM cases WHERE source=? AND key GLOB ? AND seq=1", (SOURCE, turn + "*")
        )
        keys = [row[0] for row in rows]
    elif kind == "PreToolUse":
        if router.get("mac1.turn_ends", {}).get(turn, 0) > now:
            return
        if router.db.execute("SELECT 1 FROM cases WHERE source=? AND key=?", (SOURCE, key)).fetchone():
            return
        router.ingest(
            [
                {
                    "source": SOURCE,
                    "key": key,
                    "seq": 1,
                    "state": "needs_human",
                    "wait_code": code,
                    "wait_kind": "question",
                    "title": "Codex 等你回答",
                    "action": "回原会话核实问题是否仍需你回答。",
                    "impact": "暂未观察到对应回应，任务可能仍在继续。",
                    "expires": now + TTL,
                }
            ],
            now,
        )
        return
    else:
        # A post arriving before its pre must also prevent a late re-open.
        keys = [key]
    if keys:
        router.ingest([{"source": SOURCE, "key": k, "seq": 2, "state": "resolved"} for k in keys], now)


def observe(observed):
    import fcntl
    import time
    from contextlib import closing
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from router import Router, configure

    home = Path(os.environ.get("ATTENTION_HOME") or "~/.local/state/attention-router").expanduser()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # This source only records a short-lived question. Never run workers or send from a hook.
        router = Router(home / "inbox.sqlite3", configure({}))
        with closing(router.db):
            record(router, observed, int(time.time()))
    finally:
        os.close(fd)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        event = marker(json.load(sys.stdin.buffer))
        if event:
            observe(event)
    except Exception:  # noqa: BLE001 - never pass hook input, exception text, or an approval to the agent
        sys.exit(1)
