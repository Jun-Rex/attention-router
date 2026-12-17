"""Forward only the last successful live cycle time to a private NAS over SSH."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

# No incoming network service is needed. The remote directory must already exist.
PUBLISH = r"""set -eu
umask 077
cd "$HOME/.attention-router-watch/inbox"
read -r stamp
case "$stamp" in ''|*[!0-9]*) exit 1;; esac
now=$(date +%s)
test "$stamp" -le "$((now+60))" && test "$stamp" -ge "$((now-210))" || exit 1
if [ ! -f cycle ] || [ "$(cat cycle)" -lt "$stamp" ]; then
tmp=$(mktemp .cycle.XXXXXXXX)
printf '%s\n' "$stamp" > "$tmp"
mv -f "$tmp" cycle
fi
if [ -f ../state/watch.json ]; then cat ../state/watch.json; fi
"""


def read_cycle(home, now):
    addr = (home / "inbox.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(addr, uri=True, timeout=3)) as db:
        row = db.execute("SELECT value FROM meta WHERE name='cycle'").fetchone()
    cycle = json.loads(row[0]) if row else None
    if isinstance(cycle, dict) and cycle.get("send") is True:
        stamp = cycle.get("at")
        if type(stamp) is int and 0 <= now - stamp <= 150:
            return stamp
    raise ValueError("No recent live cycle")


def publish(home, config, host):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
        raise ValueError
    stamp = read_cycle(home, int(time.time()))
    result = subprocess.run(
        [
            "/usr/bin/ssh",
            "-F",
            str(config),
            "-T",
            "-oBatchMode=yes",
            "-oForwardAgent=no",
            "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes",
            "-oConnectTimeout=6",
            host,
            PUBLISH,
        ],
        input=f"{stamp}\n".encode(),
        timeout=12,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode == 0 and isinstance(result.stdout, bytes) and result.stdout:
        info = json.loads(result.stdout)
        last = info["last"]
        if type(last) != int or last <= 0:
            raise ValueError
        outages = []
        for event in info.get("outages", []):
            start, end, status = event["start"], event.get("end"), event["result"]
            if (
                type(start) is int
                and (end is None or type(end) is int)
                and status in ("accepted", "failed", "unknown", "unsent")
            ):
                outages.append({"start": start, "end": end, "result": status})
        data = {"last": last, "outages": outages}
        with tempfile.NamedTemporaryFile(dir=home, delete=False) as f:
            f.write(json.dumps(data).encode())
        os.replace(f.name, home / "nas-observed.json")
    return result.returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-config", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--home", type=Path, default=Path.home() / ".local/state/attention-router")
    args = parser.parse_args()
    try:
        sys.exit(publish(args.home, args.ssh_config, args.host))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.TimeoutExpired):
        sys.exit(1)
