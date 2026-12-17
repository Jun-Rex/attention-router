"""Independently reread a single console signal. Never operate on the service."""

import json
import os
import sys
import time
from pathlib import Path


def check(job):
    if job["source"] != "console" or job["stage"] not in ("auto", "verify"):
        return "ask"
    config = json.loads((Path(os.environ["ATTENTION_HOME"]) / "config.json").read_bytes())["console"]
    name = job["key"].replace(":", "/")
    if name not in config["expected"]:
        return "ask"
    samples = json.loads(Path(config["path"]).expanduser().read_bytes())[name]
    stamp = samples[-1]["at"]
    if (
        samples[-1]["ok"] is True
        and type(stamp) is int
        and stamp > job.get("initial_sample", 0)
        and 0 <= time.time() - stamp <= 165
    ):
        return "verified" if job["stage"] == "verify" else "done"
    return "ask"


if __name__ == "__main__":
    job = json.load(sys.stdin)
    try:
        state = check(job)
    except (ValueError, IndexError, KeyError, OSError, TypeError):
        state = "ask"
    print(json.dumps({"step_id": job["step_id"], "result": state}))
