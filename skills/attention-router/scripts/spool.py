"""Read VM wait snapshots through an isolated, read-only POSIX directory handle."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time

MAX_BYTES = 4096
WAIT_SECONDS = 900
SOURCE = re.compile(r"vm[1-9][0-9]{0,93}")
KEY = re.compile(r"(claude|codex)-wait-[0-9a-f]{32}")
BASE = {"source", "key", "seq", "state"}
DISPLAY = {"title", "action", "impact"}


def summary(status):
    return {"status": status, "accepted": 0, "rejected": 0, "expired": 0}


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def read_event(directory, name, source, now, include_missed=False):
    if not re.fullmatch(r"[a-f0-9]{64}\.json", name):
        raise ValueError
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or not 0 < info.st_size <= MAX_BYTES:
            raise ValueError
        raw = os.read(fd, MAX_BYTES + 1)
        if len(raw) != info.st_size:
            raise ValueError
    finally:
        os.close(fd)

    item = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(item, dict) or item.get("source") != source:
        raise ValueError
    key, seq, state = item.get("key"), item.get("seq"), item.get("state")
    agent = KEY.fullmatch(key) if isinstance(key, str) else None
    if not agent or hashlib.sha256(key.encode("ascii")).hexdigest() + ".json" != name:
        raise ValueError
    if type(seq) is not int or not 0 < seq < 2**63:
        raise ValueError
    issued = seq // 1_000_000_000
    if issued > now + 30:
        raise ValueError
    event = {"source": source, "key": key, "seq": seq, "state": state}
    if state == "resolved" and set(item) == BASE:
        return event if now < issued + 86400 else None
    short = {}
    if "wait_code" in item or "wait_kind" in item:
        if (
            not isinstance(item.get("wait_code"), str)
            or not re.fullmatch("[0-9a-f]{8}", item["wait_code"])
            or item.get("wait_kind")
            not in ("permission", "form", "question", "plan", "blocked", "input")
        ):
            raise ValueError
        short = {"wait_code": item["wait_code"], "wait_kind": item["wait_kind"]}
    if state != "needs_human" or set(item) != BASE | DISPLAY | {"expires"} | set(short):
        raise ValueError
    if not all(isinstance(item[k], str) for k in DISPLAY):
        raise ValueError
    expiry = issued + WAIT_SECONDS
    if type(item["expires"]) is not int or item["expires"] != expiry:
        raise ValueError
    if expiry <= now and not (include_missed and short and now < expiry + 43200):
        return None
    # Ignore every free-text field, even if the guest provided a valid snapshot.
    app = "Claude Code" if agent[1] == "claude" else "Codex"
    return dict(
        event,
        title=f"{app} 等待本人回应",
        action="回原会话检查待答问题或权限请求。",
        impact="当前步骤需要你回应。",
        expires=expiry,
        **short,
    )


def collect(path, source, now, include_missed=False):
    if not isinstance(source, str) or not SOURCE.fullmatch(source):
        return [], summary("invalid_source")
    if os.scandir not in os.supports_fd or os.open not in os.supports_dir_fd:
        return [], summary("unsupported")
    events, counts = [], summary("ok")
    try:
        path = os.path.normpath(os.path.expanduser(path))
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(".json"):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            raise ValueError
                        event = read_event(directory, entry.name, source, now, include_missed)
                    except (OSError, ValueError, RecursionError):
                        counts["status"] = "partial"
                        counts["rejected"] += 1
                        continue
                    if event:
                        events.append(event)
                    else:
                        counts["expired"] += 1
        finally:
            os.close(directory)
    except (OSError, ValueError):
        return [], summary("unavailable")
    counts["accepted"] = len(events)
    return events, counts


def read_bounded(path, source, now, timeout=4, *, include_missed=False):
    """All filesystem access to the shared path stays inside the disposable child."""
    argv = [
        sys.executable,
        "-I",
        "-B",
        os.path.abspath(__file__),
        "--path",
        os.fspath(path),
        "--source",
        source,
        "--now",
        str(now),
    ]
    if include_missed:
        argv.append("--include-missed")
    try:
        child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            data, _ = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            child.stdout.close()
            # A stalled network filesystem can defer process termination.
            try:
                child.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            return [], summary("timeout")
        if child.returncode == 0:
            payload = json.loads(data)
            return payload["events"], payload["summary"]
    except (OSError, ValueError):
        pass
    return [], summary("unavailable")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--now", type=int, default=int(time.time()))
    parser.add_argument("--include-missed", action="store_true")
    args = parser.parse_args()
    events, counts = collect(args.path, args.source, args.now, args.include_missed)
    print(json.dumps({"events": events, "summary": counts}))
