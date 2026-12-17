"""Independent silence monitor. Never reads the router database, runs jobs or receives callbacks."""

import argparse
import http.client
import json
import os
import ssl
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import channels

LIMIT = 600
FRESH = 210
GRACE = 180
STATE = Path("/state/watch.json")
SIGNAL = Path("/inbox/cycle")
HEALTH = Path("/tmp/watch-alive")
TEST = Path("/state/bark-test.json")


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(data, sort_keys=True).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def previous(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def sample(path, now):
    try:
        stamp = int(path.read_bytes()[:32])
    except (OSError, ValueError):
        return 0
    return stamp if now - FRESH <= stamp <= now + 60 else 0


def observe(prev, stamp, now):
    """One outage stays latched across restart and a single brief reconnection."""
    last = prev.get("last", 0)
    state = prev.copy()
    outages = [dict(v) for v in prev.get("outages", []) if v.get("end", now) >= now - 90 * 86400]
    if outages:
        state["outages"] = outages
    else:
        state.pop("outages", None)
    if stamp > last:
        state["last"] = stamp
        if "alarm" not in state and outages and "end" not in outages[-1]:
            outages[-1]["end"] = stamp
        if "alarm" in state:
            if not state.get("recovering") or stamp - last > FRESH:
                state["recovering"] = stamp
            elif stamp - state["recovering"] >= 30:
                if outages and "end" not in outages[-1]:
                    outages[-1]["end"] = stamp
                state = {"last": stamp, "outages": outages}
    if now - state.get("last", 0) > FRESH:
        state.pop("recovering", None)
    return state


def due(state, now, uptime):
    return bool(
        state.get("last")
        and not state.get("alarm")
        and uptime >= GRACE
        and now - state["last"] >= LIMIT
    )


def connect():
    host, key = channels._bark_target()
    client = http.client.HTTPSConnection(host, context=ssl.create_default_context(), timeout=6)
    client.connect()
    return client, key


def post(client, key, trial=False):
    if trial:
        title, body = "NAS 通知验收", "这是一次独立通道测试。无需处理。"
    else:
        title, body = (
            "通知中心已失联",
            "NAS 已连续 10 分钟未收到新心跳。请检查 Mac 电源、网络和通知服务。",
        )
    data = {
        "device_key": key,
        "id": str(uuid.uuid4()),
        "level": "active" if trial else "timeSensitive",
        "title": title,
        "body": body,
    }
    try:
        client.request("POST", "/push", json.dumps(data).encode(), {"Content-Type": "application/json"})
        response = client.getresponse()
        obj = json.loads(response.read(65536)) if response.status == 200 else {}
        return channels._result(response.status, obj if isinstance(obj, dict) else {}, "bark")["state"]
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return "unknown"


def tick(path, signal, uptime, *, clock=time.time, dial=connect):
    now = int(clock())
    prev = previous(path)
    state = observe(prev, sample(signal, now), now)
    if state != prev:
        save(path, state)
    if not due(state, now, uptime):
        return
    outages = state.setdefault("outages", [])
    if not outages or "end" in outages[-1]:
        outages.append({"start": state["last"] + LIMIT, "result": "unsent"})
        save(path, state)
    # A failed TLS connection has not sent a notification. Check again on the next poll.
    try:
        client, key = dial()
    except (OSError, http.client.HTTPException):
        return
    try:
        now = int(clock())
        refreshed = observe(state, sample(signal, now), now)
        if not due(refreshed, now, uptime):
            refreshed["outages"][-1]["end"] = refreshed["last"]
            save(path, refreshed)
            return
        # Reserve after the handshake but before sending. A crash cannot replay a POST.
        state.update(alarm="unknown", attempted=now)
        outages[-1]["result"] = "unknown"
        save(path, state)
        state["alarm"] = post(client, key)
        outages[-1]["result"] = state["alarm"]
        save(path, state)
    finally:
        client.close()


def trial(path):
    if path.exists():
        return previous(path)["result"]
    client, key = connect()
    try:
        with path.open("x") as f:
            json.dump({"result": "unknown"}, f)
            f.flush()
            os.fsync(f.fileno())
        save(path, {"result": "unknown"})
        result = post(client, key, trial=True)
        save(path, {"result": result, "at": int(time.time())})
        return result
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["run", "health", "status", "test-once"])
    mode = parser.parse_args().mode
    os.umask(0o077)
    os.environ["ATTENTION_BARK_CONFIG"] = "/secret/bark.json"
    if mode == "health":
        return int(
            not channels.bark_ready()
            or not HEALTH.exists()
            or abs(time.time() - HEALTH.stat().st_mtime) > 75
        )
    if mode == "status":
        state = previous(STATE)
        print(
            json.dumps(
                {
                    "age_s": int(time.time()) - state["last"] if "last" in state else None,
                    "alarm": state.get("alarm"),
                    "recovering": bool(state.get("recovering")),
                    "limit_s": LIMIT,
                    "bark_config_valid": channels.bark_ready(),
                }
            )
        )
        return 0
    if mode == "test-once":
        result = trial(TEST)
        print(json.dumps({"test": result}))
        return int(result != "accepted")
    import fcntl

    lock = os.open(STATE.parent, os.O_DIRECTORY | os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    start = time.monotonic()
    while True:
        tick(STATE, SIGNAL, time.monotonic() - start)
        if previous(STATE).get("last"):
            HEALTH.touch()
        time.sleep(15)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
        sys.exit("NAS watch unavailable. Check local state, network and private configuration.")
