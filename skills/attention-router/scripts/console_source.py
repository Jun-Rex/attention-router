"""Read a local console snapshot and derive events without writing to the source."""

import argparse
import json
import re
import time
from pathlib import Path

MAX_AGE = 165
MIN_STEP, MAX_STEP = 30, 120
CHECK_ID = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _classify(samples, now):
    if not isinstance(samples, list) or not samples:
        return "gaps"
    last = 0
    for point in samples[-3:]:
        if not isinstance(point, dict) or type(point.get("ok")) is not bool:
            return "gaps"
        stamp = point.get("at")
        if type(stamp) is not int or not last < stamp <= now:
            return "gaps"
        last = stamp
    if now - last > MAX_AGE:
        return "gaps"
    if samples[-1]["ok"]:
        return "resolved"
    tail = samples[-3:]
    if len(tail) < 3 or any(point["ok"] for point in tail):
        return "pending"
    steps = [b["at"] - a["at"] for a, b in zip(tail, tail[1:])]
    if not all(MIN_STEP <= step <= MAX_STEP for step in steps):
        return "gaps"
    return "needs_human"


def collect(path, now, expected=None):
    """Return (events, counts). Pin expected IDs to detect disappearing series."""
    try:
        readings = json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        readings = {}
    if not isinstance(readings, dict):
        readings = {}
    names = list(readings) if expected is None else list(dict.fromkeys(expected))
    counts = {"total": len(names), "resolved": 0, "pending": 0, "needs_human": 0, "gaps": 0}
    events = []
    for name in names:
        if not isinstance(name, str) or len(name) > 96 or not CHECK_ID.fullmatch(name):
            counts["gaps"] += 1
            continue
        samples = readings.get(name)
        state = _classify(samples, now)
        counts[state] += 1
        if state in ("gaps", "pending"):
            continue
        event = {
            "source": "console",
            "key": name.replace("/", ":"),
            "seq": samples[-1]["at"],
            "state": state,
        }
        if state == "needs_human":
            event.update(
                title=f"运营台 {name} 连续三次异常",
                action="在运营台的服务监控中查看这项检查，核实实际影响。",
                impact="检查持续未通过，服务是否受影响仍待确认。",
            )
        events.append(event)

    coverage = {"source": "coverage", "key": "console", "seq": now, "state": "resolved"}
    if counts["gaps"] or not names:
        coverage.update(
            state="needs_human",
            title="运营台采集有缺口",
            action="在运营台核对采集器、检查清单和最后采样时间。",
            impact="部分检查缺少可信的新样本，无法确认当前状态。",
        )
    events.append(coverage)
    return events, counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    parser.add_argument("--expected", nargs="+", help="Only inspect the listed group/check IDs.")
    args = parser.parse_args()
    for item in collect(args.path, int(time.time()), args.expected)[0]:
        print(json.dumps(item, ensure_ascii=False))
