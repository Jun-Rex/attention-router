"""Replay a 16:00 delivery. Uses the real router, in-memory state and a fake sender."""

import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/attention-router/scripts"))
from router import Router, configure

ZONE = "Asia/Taipei"


def at(hhmm):
    date = datetime.fromisoformat(f"2026-01-01T{hhmm}:00")
    return int(date.replace(tzinfo=ZoneInfo(ZONE)).timestamp())


def simulate(*, resolved=False, claimed=False, focus=False, urgent=True):
    config = configure(
        {
            "timezone": ZONE,
            "windows": ["12:00", "18:30"],
            "sources": {"render": {"label": "Video review", "urgent": urgent}},
            "routes": {"digest": "mac", "urgent": "mac"},
        }
    )
    decision = {
        "source": "render",
        "key": "cut-17",
        "seq": 1,
        "state": "needs_human",
        "title": "Both cuts passed review",
        "action": "Choose A or B",
        "impact": "Delivery is due at 16:00",
        "choices": ["A", "B"],
        "latest": at("15:15"),
    }
    router = Router(":memory:", config)
    timeline = []

    def mock_send(*_):
        return {"state": "accepted", "reason": "simulation"}

    with closing(router.db):
        router.ingest([decision], at("11:35"))
        router.ingest([decision], at("11:36"))  # Same source, key and version.
        ref = router.inbox(at("11:36"))[0]["ref"]
        if focus:
            with router.db:
                router.set("focus_until", at("16:00"))
        if resolved:
            router.ingest(
                [{"source": "render", "key": "cut-17", "seq": 2, "state": "resolved"}],
                at("11:50"),
            )
        for time in ("12:00", "12:05", "15:13", "15:14", "15:15"):
            if claimed and time == "12:05":
                router.act(ref, "ack", at(time))
            for entry in router.dispatch(at(time), mock_send):
                timeline.append(f"{time} {entry['tier']}")
    return timeline


if __name__ == "__main__":
    print("Offline simulation | 16:00 delivery | 15:15 latest reminder")
    for label, options in (
        ("Resolved at 11:50", {"resolved": True}),
        ("Claimed at 12:05", {"claimed": True}),
        ("Still waiting", {}),
        ("Focus until 16:00", {"focus": True}),
        ("Urgent disabled", {"urgent": False}),
    ):
        print(f"{label:20}  {', '.join(simulate(**options)) or 'quiet'}")
