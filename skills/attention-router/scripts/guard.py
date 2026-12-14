"""Independent Mac watchdog. Inspect the router read-only, never replay a delivery."""

import argparse
import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

STALE = 240
NOTICES = {
    "center": "通知中心连续两轮没有有效心跳。请检查本机服务，待办可能未提醒。",
    "delivery": "有待办的投递失败或回执不明。请在本机查看 attention inbox。",
}


def inspect(home, now):
    try:
        uri = (home / "inbox.sqlite3").absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            db.execute("BEGIN")

            def meta(name, default=None):
                row = db.execute("SELECT value FROM meta WHERE name=?", (name,)).fetchone()
                return json.loads(row[0]) if row else default

            stamp = meta("cycle", {}).get("at")
            if type(stamp) is not int or stamp > now + 60:
                return "unreadable", None, None, 0
            age = now - stamp
            if age > STALE:
                return "stale", age, None, 0

            # Claims must still point to the current decision. Allow active sends time to finish.
            rows = db.execute(
                """SELECT c.ref, c.tier, d.at, d.state, a.payload, d.channel
                   FROM deliveries d JOIN claims c USING(token,tier)
                   JOIN cases a ON c.ref = a.id || '.' || a.revision
                   WHERE d.at BETWEEN ? AND ? AND a.ack=0 AND a.snooze<=?
                   ORDER BY d.at DESC, d.rowid DESC""",
                (now - 3600, now, now),
            )
            focus_until = meta("focus_until", 0)
            seen = set()
            gaps = muted = 0
            managed = meta("cycle", {}).get("fallback") == "mac"
            for ref, tier, at, state, raw, channel in rows:
                if ref in seen:
                    continue
                seen.add(ref)
                # The router holds the durable, one-shot Mac fallback claim for Bark.
                fallback_owned = tier == "fallback" or (
                    managed and tier == "urgent" and channel == "bark"
                )
                if state not in ("failed", "unknown") or now - at < 60:
                    continue
                case = json.loads(raw)
                if case["state"] != "resolved" and now < case.get("expires", float("inf")):
                    gaps += 1
                    muted += int(fallback_owned or (tier == "digest" and now < focus_until))
            return "ok", age, gaps, muted
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError):
        return "unreadable", None, None, 0


def notify(kind):
    script = f'display notification "{NOTICES[kind]}" with title "个人通知检查"'
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", script], capture_output=True, timeout=6, check=False
        )
    except subprocess.TimeoutExpired:
        return "unknown"
    except OSError:
        return "failed"
    return "submitted" if result.returncode == 0 else "failed"


def check(home, now, send=False):
    # launchd schedules a single instance. Serialise any concurrent manual --send checks too.
    if not send:
        return evaluate(home, now, False)
    import fcntl

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (home / "guard.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return evaluate(home, now, True)


def evaluate(home, now, send):
    path = home / "guard.json"
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(old, dict) or type(old.get("at")) is not int:
            old = {}
    except (OSError, ValueError):
        old = {}
    center, age, gaps, muted = inspect(home, now)
    misses = 0
    center_alert = None
    delivery_alert = old.get("delivery_alert") if gaps != 0 else None
    due = None
    if center != "ok":
        # A gap in guard runs (sleep or reboot) requires a fresh confirmation.
        elapsed = now - old.get("at", now)
        recovered = age is not None and age < elapsed
        consecutive = old.get("misses") and 60 <= elapsed <= STALE and not recovered
        misses = 2 if consecutive else 1
        center_alert = None if recovered else old.get("center_alert")
        if misses == 2 and not center_alert:
            due = "center"
    elif gaps > muted and not delivery_alert:
        due = "delivery"
    summary = {
        "at": now,
        "send": send,
        "center": center,
        "cycle_age_s": age,
        "misses": misses,
        "delivery_gaps": gaps,
        "center_alert": center_alert,
        "delivery_alert": delivery_alert,
        "due": due,
    }

    def save():
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(summary), encoding="utf-8")
        temp.replace(path)

    if send:
        from destinations import mac_guard_enabled

        if due and mac_guard_enabled(home):
            # Reserve before calling the system. After an interrupted submission never auto-retry.
            key = due + "_alert"
            summary[key] = "reserved"
            summary["due"] = None
            save()
            summary[key] = notify(due)
        save()
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true", help="启用本机降级提示")
    args = parser.parse_args()
    os.umask(0o077)
    home = Path(os.getenv("ATTENTION_HOME") or "~/.local/state/attention-router").expanduser()
    print(json.dumps(check(home, int(time.time()), args.send)))


if __name__ == "__main__":
    main()
