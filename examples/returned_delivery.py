"""A producer, an original worker and a read-only reviewer. Run directly, no accounts or sends."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve()
CLI = SCRIPT.parents[1] / "skills/attention-router/scripts/attention.py"
EXPECTED = b"frame 1\nframe 2\n"


def call(home, *args):
    # Construct the command here. No input from the ticket is used as code or a filename.
    return json.loads(
        subprocess.check_output(
            [sys.executable, "-B", str(CLI), "--home", str(home), *args],
            env={"HOME": str(home), "PYTHONUTF8": "1"},
        )
    )


def agent(home, role):
    job = call(home, "next", role, "--wait", "5")
    if not job or job["key"] != "frames":
        raise RuntimeError("Missing local assignment")
    path = home / "frames.txt"
    status = "blocked"
    if role == "editor" and job["role"] == "owner":
        # This permission is specific to this example's newly created temporary directory.
        try:
            with path.open("xb") as f:
                f.write(EXPECTED)
            status = "ready"
        except FileExistsError:
            pass
    if role == "auditor" and job["role"] == "read_only" and path.read_bytes() == EXPECTED:
        status = "verified"
    call(home, "report", job["ref"], status, "--agent", role)


def demo():
    with tempfile.TemporaryDirectory() as folder:
        home = Path(folder)
        cfg = {"sources": {"returns": {"label": "待核对的交付"}}}
        (home / "config.json").write_text(json.dumps(cfg))

        def notify(number):
            return call(
                home,
                "return",
                "frames",
                "--owner",
                "editor",
                "--reviewer",
                "auditor",
                "--round",
                str(number),
                "--reason",
                "缺少导出清单",
            )

        first = notify(1)
        duplicate = notify(1)
        for role in ("editor", "auditor"):
            subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--agent", role],
                cwd=home,
                env={"HOME": folder, "PYTHONUTF8": "1", "DEMO_HOME": folder},
                check=True,
            )
        history = call(home, "why", first["ref"], "--json")
        before = call(home, "inbox", "--json")
        second = notify(2)
        return {
            "repeat_merged": duplicate["duplicate"],
            "verified": history["current"],
            "steps": [item["event"] for item in history["timeline"]],
            "pending_before_second": len(before),
            "rounds": [first["ref"], second["ref"]],
            "pending_now": len(call(home, "inbox", "--json")),
            "sent": len(call(home, "status")["deliveries"]),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", choices=["editor", "auditor"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.agent:
        agent(Path(os.environ["DEMO_HOME"]), args.agent)
    else:
        print(json.dumps(demo(), ensure_ascii=False, indent=2))
