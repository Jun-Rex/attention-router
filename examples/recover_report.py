"""Recreate one missing local report. Run 'demo' or 'demo --conflict' from any directory."""

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve()
CLI = HERE.parents[1] / "skills/attention-router/scripts/attention.py"
SOURCE, KEY = "daily-report", "builds"


def read_json(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > 1_000_000:
        raise ValueError
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
        return json.load(file)


def summarize(rows):
    if (
        not isinstance(rows, list)
        or not rows
        or not all(
            isinstance(row, dict)
            and type(row.get("ok")) is bool
            and type(row.get("seconds")) is int
            and row["seconds"] >= 0
            for row in rows
        )
    ):
        raise ValueError
    return {
        "jobs": len(rows),
        "passed": sum(row["ok"] for row in rows),
        "seconds": sum(row["seconds"] for row in rows),
    }


def handle(home, role, job):
    # Only the trusted configuration supplies the worker role and private directory.
    if (job["source"], job["key"]) != (SOURCE, KEY):
        return "ask"
    if job["stage"] != ("verify" if role == "audit" else "auto"):
        return "ask"
    st = home.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return "ask"
    expected = summarize(read_json(home / "builds.json"))
    dest = home / "summary.json"
    if role == "inspect" and not os.path.lexists(dest):
        return "handoff"
    if role == "rebuild":
        with dest.open("x", encoding="utf-8") as f:
            json.dump(expected, f)
        return "done"
    # The verifier is a fresh process. It rereads both files, not the builder's receipt.
    actual = read_json(dest)
    if actual == expected and all(type(v) is int for v in actual.values()):
        return "verified" if role == "audit" else "done"
    return "ask"


def run_worker(role):
    step, result = "", "ask"
    try:
        job = json.loads(sys.stdin.buffer.readline(16384))
        step = job["step_id"]
        result = handle(Path(os.environ["ATTENTION_HOME"]), role, job)
    except (KeyError, TypeError, ValueError, RecursionError, OSError):
        pass
    print(json.dumps({"step_id": step, "result": result}))


def demo(conflict):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        command = [sys.executable, "-I", "-B", str(HERE)]
        cfg = {
            "sources": {SOURCE: {"label": "构建日报"}},
            "workers": {role: [*command, role] for role in ("inspect", "rebuild", "audit")},
            "flows": {SOURCE: {"auto": ["inspect", "rebuild"], "verify": "audit"}},
        }
        (home / "config.json").write_text(json.dumps(cfg))
        (home / "builds.json").write_text(
            json.dumps(
                [{"ok": True, "seconds": 40}, {"ok": False, "seconds": 23}, {"ok": True, "seconds": 51}]
            )
        )
        report = home / "summary.json"
        if conflict:
            report.write_text('{"edited":true}')

        def cli(*args, event=None):
            return json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(CLI), "--home", tmp, *args],
                    input=json.dumps(event).encode() if event else b"",
                )
            )

        event = {
            "source": SOURCE,
            "key": KEY,
            "seq": 1,
            "state": "blocked",
            "title": "构建日报缺失或无法核对",
            "action": "核对原始数据和已有日报。",
            "impact": "无法确认本批构建结果。",
        }
        cli("emit", "--source", SOURCE, event=event)
        steps = cli("process")
        inbox = cli("inbox", "--json")
        return {
            "steps": steps,
            "summary": read_json(report),
            "pending": len(inbox),
            "deliveries": len(cli("status")["deliveries"]),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["demo", "inspect", "rebuild", "audit"])
    parser.add_argument("--conflict", action="store_true", help="已有不同内容时转给本人核对")
    args = parser.parse_args()
    if args.role == "demo":
        print(json.dumps(demo(args.conflict), ensure_ascii=False, indent=2))
    else:
        run_worker(args.role)
