"""Local delivery returns. Owners pull tickets. Only a bounded evidence reader can run unattended."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS returns_queue(
 ref TEXT PRIMARY KEY, owner TEXT NOT NULL, reviewer TEXT, due INTEGER NOT NULL,
 phase TEXT NOT NULL, until_at INTEGER NOT NULL, proof TEXT, digest TEXT, signature TEXT
);
CREATE TABLE IF NOT EXISTS decision_log(ref TEXT, at INTEGER, event TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS log_ref ON decision_log(ref,at);
"""
ACTIVE = """SELECT q.*,c.key,c.payload FROM returns_queue q JOIN cases c
  ON q.ref=c.id||'.'||c.revision WHERE q.phase!='closed' AND c.source='returns'"""
LABELS = {
    "offered": "已退回原执行者，等待领取",
    "working": "原执行者已领取，等待回报",
    "pending": "原执行者已回报，等待来源确认",
    "review": "等待备用执行者只读核验",
    "reading": "备用执行者正在只读核验",
    "proof": "等待独立核对文件摘要",
    "human": "需要本人处理",
    "timeout": "已到等待上限，需本人核实",
    "closed": "本次退回已核验关闭",
}


def log(r, ref, now, event, detail=""):
    r.db.execute("INSERT INTO decision_log VALUES(?,?,?,?)", (ref, now, event, detail))


def submit(
    r,
    now,
    key,
    number,
    owner,
    reason,
    *,
    wait=1800,
    latest=None,
    reviewer=None,
    proof=None,
    digest=None,
    human=False,
):
    from router import require, valid_id

    require("returns" in r.cfg["sources"], "请先登记 returns 来源")
    require(
        valid_id(owner) and (reviewer is None or (valid_id(reviewer) and reviewer != owner)),
        "需要不同的原执行者和复核者",
    )
    require(type(wait) is int and 60 <= wait <= 1800, "等待上限须在 60 到 1800 秒之间")
    require(
        (proof is None) == (digest is None) and not (reviewer and proof),
        "选择一种复核方式，文件和 SHA-256 必须配对",
    )
    if proof is not None:
        require(bool(re.fullmatch("[a-f0-9]{64}", digest)), "需要可信来源提供的完整 SHA-256")
        # Bind a single local directory, even if the result is not there yet.
        target = Path(proof).expanduser()
        parent = target.parent.resolve(strict=True)
        info = parent.stat()
        require(stat.S_ISDIR(info.st_mode) and target.name not in ("", ".", ".."), "无效的核验文件")
        proof = json.dumps([str(parent), target.name, info.st_dev, info.st_ino])
    event = {
        "source": "returns",
        "key": key,
        "seq": number,
        "state": "needs_human",
        "title": reason,
        "action": "核对退回原因和交付结果。",
        "impact": "本轮交付尚未确认通过。",
    }
    if latest is not None:
        event["latest"] = latest
    spec = {
        "owner": owner,
        "reviewer": reviewer,
        "wait": wait,
        "human": human,
        "proof": proof,
        "digest": digest,
    }
    result = r.ingest([event], now, ticket=spec)
    if result["stale"]:
        raise ValueError("退回轮次已过期")
    return {"ref": spec["ref"], "duplicate": bool(result["duplicate"])}


def register(r, e, spec, old, now, duplicate=False):
    ref = (
        str(
            r.db.execute(
                "SELECT id FROM cases WHERE source='returns' AND key=?", (e["key"],)
            ).fetchone()[0]
        )
        + "."
        + str(e["seq"])
    )
    signature = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    spec["ref"] = ref
    if duplicate:
        row = r.db.execute("SELECT signature FROM returns_queue WHERE ref=?", (ref,)).fetchone()
        if not row or row[0] != signature:
            raise ValueError("同一轮不能改变责任人、时限或核验条件")
        return
    if old:
        prev = f"{old['id']}.{old['revision']}"
        if r.db.execute(
            "UPDATE returns_queue SET phase='closed' WHERE ref=? AND phase!='closed'", (prev,)
        ).rowcount:
            log(r, prev, now, "被新一轮退回替代", ref)
            if r.track:
                import operations

                operations.close(r, prev, now)
    due = min(now + spec["wait"], e.get("latest", 2**62) - 60)
    phase = "human" if spec["human"] or due <= now else "offered"
    # A standby must fit *inside* the original window, not restart the clock.
    reserve = min(300, (due - now) // 3) if spec["reviewer"] or spec["proof"] else 0
    until = due - max(0, reserve)
    r.db.execute(
        "INSERT INTO returns_queue VALUES(?,?,?,?,?,?,?,?,?)",
        (
            ref,
            spec["owner"],
            spec["reviewer"],
            due,
            phase,
            until,
            spec["proof"],
            spec["digest"],
            signature,
        ),
    )
    log(r, ref, now, LABELS[phase], spec["owner"])


def stage(q, now):
    if q["phase"] in ("closed", "human"):
        return q["phase"]
    if now >= q["due"]:
        return "timeout"
    if now < q["until_at"]:
        return q["phase"]
    if q["phase"] in ("working", "offered"):
        if q["proof"]:
            return "proof"
        if q["reviewer"]:
            return "review"
    return "timeout"


def present(r, ref, now):
    q = r.db.execute("SELECT * FROM returns_queue WHERE ref=?", (ref,)).fetchone()
    if not q:
        return {"ongoing": False, "escalated": True, "phase": "human", "reason_code": "human"}
    current = stage(q, now)
    if current == "closed":
        return None
    human = current in ("timeout", "human")
    return {
        "ongoing": not human,
        "escalated": human,
        "phase": current,
        "reason_code": current,
        "handoff_until": q["until_at"]
        if current in ("working", "offered", "reading", "pending")
        else q["due"],
    }


def queue(r, agent, now):
    result = []
    for q in r.db.execute(ACTIVE + " AND (q.owner=? OR q.reviewer=?) ORDER BY q.due", (agent, agent)):
        current = stage(q, now)
        role = (
            "owner"
            if current in ("offered", "working")
            else "read_only"
            if current in ("review", "reading")
            else None
        )
        if role and agent == q["owner" if role == "owner" else "reviewer"]:
            result.append(
                {
                    "ref": q["ref"],
                    "key": q["key"],
                    "role": role,
                    "phase": current,
                    "until": q["due"] if current == "review" else q["until_at"],
                    "reason": json.loads(q["payload"])["title"],
                }
            )
    return result


def next_job(r, agent, wait=0):
    """A trusted runner may wait for a single job without holding a SQLite lock."""
    from router import require, valid_id

    require(valid_id(agent) and 0 <= wait <= 300, "需要执行者标识和 0 至 300 秒等待时间")
    end = time.monotonic() + wait
    while True:
        for job in queue(r, agent, int(time.time())):
            if job["phase"] not in ("offered", "review"):
                continue
            try:
                job.update(action(r, job["ref"], None, "take", agent))
            except ValueError:
                continue  # a competing consumer has already taken the ticket
            return job
        left = end - time.monotonic()
        if left <= 0:
            return None
        time.sleep(min(left, 1))


def transition(r, q, now, phase, until, detail=""):
    r.db.execute("UPDATE returns_queue SET phase=?,until_at=? WHERE ref=?", (phase, until, q["ref"]))
    log(r, q["ref"], now, LABELS[phase], detail)
    if phase == "closed":
        r.db.execute("UPDATE cases SET ack=1 WHERE id||'.'||revision=?", (q["ref"],))
        if r.track:
            import operations

            operations.close(r, q["ref"], now)
    return {"ref": q["ref"], "phase": phase, "until": until}


def action(r, ref, now, op, agent=None):
    with r.db:
        r.db.execute("BEGIN IMMEDIATE")
        # Real callers sample after contention. Only offline simulation supplies an explicit clock.
        if now is None:
            now = int(time.time())
        q = r.db.execute(ACTIVE + " AND q.ref=?", (ref,)).fetchone()
        if not q:
            raise ValueError("已结束或旧轮次，拒绝操作")
        current = stage(q, now)
        owner = agent == q["owner"]
        review = agent is not None and agent == q["reviewer"]
        if op == "confirm":
            return transition(r, q, now, "closed", now, "来源已核验")
        if op == "take" and ((owner and current == "offered") or (review and current == "review")):
            cap = q["until_at"] if owner else q["due"]
            return transition(r, q, now, "working" if owner else "reading", min(cap, now + 300), agent)
        if owner and current == "working" and op == "ready":
            nxt = "proof" if q["proof"] else "review" if q["reviewer"] else "pending"
            return transition(
                r, q, now, nxt, q["due"] if nxt != "pending" else min(now + 300, q["due"]), agent
            )
        if review and current == "reading" and op == "verified":
            return transition(r, q, now, "closed", now, "只读复核通过 · " + agent)
        if op == "blocked" and ((current == "working" and owner) or (current == "reading" and review)):
            return transition(r, q, now, "human", now, "执行受阻 · " + agent)
        raise ValueError("执行者、轮次或领取时限不匹配")


def matches(proof, digest):
    parent, name, dev, ino = json.loads(proof)
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        d = os.fstat(fd)
        if (d.st_dev, d.st_ino) != (dev, ino):
            return False
        with os.fdopen(
            os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd), "rb"
        ) as f:
            before = os.fstat(f.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > 64 * 1024 * 1024:
                return False
            sha = hashlib.sha256()
            for chunk in iter(lambda: f.read(262144), b""):
                sha.update(chunk)
            after = os.stat(name, dir_fd=fd, follow_symlinks=False)
            return (
                sha.hexdigest() == digest
                and before.st_ino == after.st_ino
                and before.st_dev == after.st_dev
                and before.st_mtime_ns == after.st_mtime_ns
                and before.st_size == after.st_size
            )
    finally:
        os.close(fd)


def verify(q):
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
            input=json.dumps([q["proof"], q["digest"]]).encode(),
            capture_output=True,
            timeout=3,
            check=False,
            env={},
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def process(r, clock=time.time, only=None):
    """Duplicate reads can race. Only one current version can commit a result."""
    results = []
    for q in r.db.execute(ACTIVE + " ORDER BY due").fetchall():
        if only and q["ref"] != only:
            continue
        if stage(q, int(clock())) != "proof":
            continue
        ok = verify(q)
        with r.db:
            r.db.execute("BEGIN IMMEDIATE")
            now = int(clock())
            fresh = r.db.execute(ACTIVE + " AND q.ref=?", (q["ref"],)).fetchone()
            if fresh and stage(fresh, now) == "proof":
                transition(
                    r,
                    q,
                    now,
                    "closed" if ok else "human",
                    now,
                    "文件摘要相符" if ok else "文件摘要无法核实",
                )
                results.append(
                    {
                        "ref": q["ref"],
                        "worker": "file_check",
                        "stage": "verify",
                        "result": "verified" if ok else "ask",
                    }
                )
        if len(results) >= 3:
            break
    return results


if __name__ == "__main__":
    sys.exit(0 if matches(*json.load(sys.stdin)) else 1)
