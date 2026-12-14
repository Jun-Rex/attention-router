"""Local, optional operations counters. The console only sees bounded numeric snapshots."""

import datetime as dt
import json
import os
import sqlite3
import tempfile
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_decisions(
 ref TEXT PRIMARY KEY, opened INTEGER NOT NULL, expiry INTEGER, acted INTEGER, ended INTEGER,
 attempted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ops_days(day INTEGER PRIMARY KEY, cycles INTEGER DEFAULT 0, repeats INTEGER DEFAULT 0);
"""
DAY = 86400
ZONE = dt.timezone(dt.timedelta(hours=8))
FIELDS = (
    "new",
    "touched",
    "closed",
    "quiet",
    "replies",
    "elapsed",
    "executed",
    "verified",
    "automatic",
    "accepted",
    "failed",
    "unknown",
    "bark",
    "feishu",
    "mac",
    "repeats",
    "cycles",
)


def bucket(at):
    return (at + 28800) // DAY


def received(r, old, event, now):
    if old and event["state"] == "resolved":
        close(r, f"{old['id']}.{old['revision']}", now)
    if event["state"] in ("blocked", "needs_human"):
        opened = max(now, event.get("expect_by", now))
        r.db.execute(
            """INSERT INTO ops_decisions(ref,opened,expiry)
            SELECT id||'.'||revision,?,? FROM cases WHERE source=? AND key=?""",
            (opened, event.get("expires"), event["source"], event["key"]),
        )


def close(r, ref, now):
    r.db.execute(
        """UPDATE ops_decisions SET ended=? WHERE ref=? AND ended IS NULL
        AND opened<=? AND (expiry IS NULL OR expiry>? OR acted IS NOT NULL)""",
        (now, ref, now, now),
    )


def daily(r, since, now):
    # A day without a completed collection stays absent, even between active days.
    first = bucket(now) - 89
    start = max(since, first * DAY - 28800)
    rows = {}
    for d, n, repeats in r.db.execute(
        "SELECT day,cycles,repeats FROM ops_days WHERE day>=? AND cycles>0 ORDER BY day", (first,)
    ):
        rows[d] = dict(
            dict.fromkeys(FIELDS, 0),
            date=dt.datetime.fromtimestamp(d * DAY - 28800, ZONE).date().isoformat(),
            cycles=n,
            repeats=repeats,
        )

    def add(at, **counts):
        row = rows.get(bucket(at)) if at is not None and start <= at <= now else None
        if row:
            for k, value in counts.items():
                row[k] += value

    for opened, acted, ended, attempted in r.db.execute(
        """SELECT opened,acted,ended,attempted
            FROM ops_decisions WHERE opened<=? AND (opened>=? OR acted>=? OR ended>=?)""",
        (now, start, start, start),
    ):
        add(opened, new=1, touched=int(acted is not None))
        if acted is not None and acted >= opened:
            add(acted, replies=1, elapsed=acted - opened)
        if ended is not None:
            add(ended, closed=1, quiet=int(not attempted and acted is None))
    for at, channel, state in r.db.execute(
        """SELECT at,channel,state FROM deliveries
        WHERE at>=? AND reason NOT IN ('superseded','acceptance')""",
        (start,),
    ):
        if state == "accepted":
            name = "feishu" if channel.startswith("feishu") else channel
            if name in ("bark", "feishu", "mac"):
                add(at, accepted=1, **{name: 1})
        elif state in ("failed", "unknown"):
            add(at, **{state: 1})
    for at, stage, result, answer in r.db.execute(
        """SELECT a.at,a.stage,a.result,f.after_reply
            FROM attempts a JOIN flows f USING(ref) WHERE a.at>=? AND a.result IN ('done','verified')""",
        (start,),
    ):
        if stage == "resume" and result == "done":
            add(at, executed=1)
        if stage == "verify" and result == "verified":
            add(at, verified=1, automatic=int(not answer))
    return list(rows.values())


def begin(r, now):
    with r.db:
        r.db.execute("BEGIN IMMEDIATE")
        since = r.get("ops_since")
        if since is None:
            since = now
            r.set("ops_since", now)
        r.db.execute(
            """INSERT OR IGNORE INTO ops_decisions(ref,opened,expiry)
            SELECT id||'.'||revision, max(opened,json_extract(payload,'$.expect_by')), json_extract(payload,'$.expires')
            FROM cases WHERE json_extract(payload,'$.state')='watch'
            AND json_extract(payload,'$.expect_by') BETWEEN ? AND ?
            AND coalesce(json_extract(payload,'$.expires'),?+1)>?""",
            (since, now, now, now),
        )


def snapshot(r, now):
    import cards
    import feishu_reply
    from channels import bark_ready

    with r.db:
        r.db.execute("BEGIN IMMEDIATE")
        since = r.get("ops_since")
        if since is None:
            since = now
            r.set("ops_since", now)
        r.db.execute(
            """INSERT INTO ops_days(day,cycles) VALUES (?,1)
                    ON CONFLICT(day) DO UPDATE SET cycles=cycles+1""",
            (bucket(now),),
        )
        cutoff = bucket(now) - 89
        r.db.execute("DELETE FROM ops_days WHERE day<?", (cutoff,))
        r.db.execute(
            """DELETE FROM ops_decisions WHERE opened<? AND coalesce(ended,0)<?
            AND coalesce(acted,0)<? AND ref NOT IN (SELECT id||'.'||revision FROM cases
            WHERE json_extract(payload,'$.state')!='resolved')""",
            (cutoff * DAY - 28800,) * 3,
        )
    with r.db:
        r.db.execute("BEGIN")
        rows = r.inbox(now)
        live = dict.fromkeys(("pending", "owned", "processing", "uncertain", "snoozed"), 0)
        for e in rows:
            name = (
                "uncertain"
                if e.get("phase") == "uncertain"
                else "processing"
                if e["ongoing"]
                else "owned"
                if e["ack"]
                else "snoozed"
                if e["snooze"] > now
                else "pending"
            )
            live[name] += 1
        spools = r.get("spools", {})
        signals = {
            "card": cards.preferred(r, now) if r.cfg["prefer_cards"] else None,
            "reply": feishu_reply.available(r, now)
            if r.cfg["routes"].get("digest") == "feishu_reply"
            else None,
            "bark": bark_ready() if r.cfg["routes"].get("urgent") == "bark" else None,
            "bridge": all(spools.get(key, {}).get("status") == "ok" for key in r.cfg["spools"])
            if r.cfg["spools"]
            else None,
            "input": not bool(r.get("input_errors", {})),
        }
        return {
            "version": 1,
            "at": now,
            "since": since,
            "signals": signals,
            "live": live,
            "days": daily(r, since, now),
        }


def publish(r, home, now):
    """Never withhold the dispatch heartbeat on a failed metrics export."""
    try:
        data = snapshot(r, now)
        with tempfile.NamedTemporaryFile(dir=home, delete=False) as out:
            out.write(json.dumps(data, separators=(",", ":")).encode())
        os.replace(out.name, Path(home) / "operations.json")
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return False
    return True
