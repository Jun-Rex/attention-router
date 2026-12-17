"""Durable, bounded handoff. Only the local operator can bind workers to a source."""

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

FLOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS flows (
 ref TEXT PRIMARY KEY, case_id INTEGER, opened INTEGER, phase TEXT,
 hop INTEGER DEFAULT 0, lease INTEGER DEFAULT 0, step TEXT, reason TEXT,
 suggestion TEXT, repeated INTEGER, binding TEXT, after_reply INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS by_case ON flows(case_id,opened);
CREATE TABLE IF NOT EXISTS attempts (
 step TEXT PRIMARY KEY, ref TEXT, stage TEXT, worker TEXT, at INTEGER, result TEXT
);
"""
BUILTINS = {"triage": "local_agent.py", "recheck": "check_signal.py", "select_file": "selection.py"}
RUNNABLE = {"auto", "resume", "verify"}
TIMEOUT = 18


def check_config(cfg):
    from router import require, short, valid_id

    workers, flows = cfg["workers"], cfg["flows"]
    require(isinstance(workers, dict) and isinstance(flows, dict), "处理器配置应为对象")
    for name, args in workers.items():
        require(
            valid_id(name)
            and name not in BUILTINS
            and isinstance(args, list)
            and args
            and all(short(v, 1024) for v in args)
            and os.path.isabs(args[0]),
            "处理器需固定程序绝对路径和参数",
        )
    allowed = set(workers) | set(BUILTINS)
    for source, flow in flows.items():
        require(
            source in cfg["sources"]
            and isinstance(flow, dict)
            and set(flow) <= {"auto", "resume", "verify", "repeat", "budget"},
            "流程未绑定已登记来源",
        )
        chain = flow.get("auto", [])
        require(
            isinstance(chain, list)
            and len(chain) <= 5
            and len(set(chain)) == len(chain)
            and all(x in allowed for x in chain),
            "必须指定有限、不重复的处理链",
        )
        for stage in ("resume", "verify"):
            require(stage not in flow or flow[stage] in allowed, "未配置处理器")
        require("resume" not in flow or "verify" in flow, "续办必须绑定结果核验")
        require("triage" not in (flow.get("verify"), flow.get("resume")), "AI 只负责判断，不执行或验收")
        require(
            all(
                type(flow.get(k, default)) is int and lo <= flow.get(k, default) <= hi
                for k, default, lo, hi in (("repeat", 3, 2, 30), ("budget", 120, 15, 3600))
            ),
            "升级阈值不合法",
        )


def binding(cfg, source):
    f = cfg["flows"].get(source, {})
    workers = list(f.get("auto", [])) + [f.get(k) for k in ("resume", "verify")]
    return hashlib.sha256(
        json.dumps([f, [cfg["workers"].get(w) for w in workers]], sort_keys=True).encode()
    ).hexdigest()


def ref(row):
    return f"{row['id']}.{row['revision']}"


def finished(db, row):
    return db.execute("SELECT 1 FROM flows WHERE ref=? AND phase='done'", (ref(row),)).fetchone()


def recover(r, now):
    # Reap only stale, superseded reservations. A stale write still needs
    # reconciliation, while read-only checks cannot block the next incident.
    r.db.execute(
        """UPDATE attempts SET result='unknown'
        WHERE result='reserved' AND ref IN (SELECT ref FROM flows
        WHERE phase='closed' AND lease<=?)""",
        (now,),
    )
    r.db.execute("""UPDATE flows SET phase='auto',reason='pending'
        WHERE phase='uncertain' AND reason='previous_read' AND NOT EXISTS
        (SELECT 1 FROM attempts a JOIN flows f ON a.ref=f.ref
        WHERE f.case_id=flows.case_id AND a.result='reserved')""")


def register(r, key, now, previous):
    if previous:
        r.db.execute(
            "UPDATE flows SET phase='closed',reason='source_changed' WHERE ref=? AND phase!='done'",
            (ref(previous),),
        )
    cfg = r.cfg["flows"].get(key[0])
    if cfg is None:
        return
    row = r.db.execute("SELECT * FROM cases WHERE source=? AND key=?", key).fetchone()
    event = json.loads(row["payload"])
    if event["state"] not in ("blocked", "needs_human"):
        return
    # Count real reopenings, never polling samples or edits to the same decision.
    last = r.db.execute(
        "SELECT opened,repeated FROM flows WHERE case_id=? ORDER BY rowid DESC LIMIT 1", (row["id"],)
    ).fetchone()
    reopened = (
        not previous
        or json.loads(previous["payload"])["state"] == "resolved"
        or finished(r.db, previous)
    )
    episode = now if reopened or not last else last["opened"]
    n = (
        r.db.execute(
            "SELECT count(DISTINCT opened) FROM flows WHERE case_id=? AND opened>? AND opened<?",
            (row["id"], now - 86400, episode),
        ).fetchone()[0]
        + 1
    )
    repeat = n >= cfg.get("repeat", 3)
    automatic = event["state"] == "blocked" and cfg.get("auto") and not repeat
    recover(r, now)
    pending = r.db.execute(
        """SELECT a.stage,a.worker,a.result FROM attempts a JOIN flows f ON f.ref=a.ref
        WHERE f.case_id=? AND (a.result='reserved' OR (f.phase='closed' AND a.result='unknown'
        AND a.stage!='verify' AND a.worker NOT IN ('triage','recheck')))""",
        (row["id"],),
    ).fetchall()
    phase = "auto" if automatic else "human"
    why = "repeat" if repeat else "pending" if automatic else "decision"
    if pending:
        safe = all(a["stage"] == "verify" or a["worker"] in ("triage", "recheck") for a in pending)
        phase, why = "uncertain", "previous_read" if safe and automatic else "unconfirmed"
    r.db.execute(
        "INSERT INTO flows(ref,case_id,opened,phase,reason,repeated,binding) VALUES(?,?,?,?,?,?,?)",
        (ref(row), row["id"], episode, phase, why, n, binding(r.cfg, key[0])),
    )


def presentation(r, row, e, now):
    task = r.db.execute("SELECT * FROM flows WHERE ref=?", (ref(row),)).fetchone()
    expired = now >= e.get("expires", float("inf"))
    if expired and not (task and (task["after_reply"] or task["phase"] == "uncertain")):
        return None
    if not task:
        return {"ongoing": False, "escalated": False}
    if task["phase"] in ("done", "closed"):
        return None
    active = task["phase"] in RUNNABLE
    # When a worker is overdue route to a person even if the scheduler has not caught up.
    if not task["after_reply"] and (
        e.get("latest", float("inf")) <= now + 60
        or now >= row["opened"] + r.cfg["flows"].get(e["source"], {}).get("budget", 120)
    ):
        active = False
    if task["suggestion"] and task["suggestion"] in e.get("choices", []) and "recommend" not in e:
        e["recommend"] = task["suggestion"]
    if task["phase"] == "uncertain":
        e.pop("choices", None)
        e.pop("recommend", None)
        e["action"] = "核实原任务是否生效。结果不明，已停止自动重做。"
    return {
        "ongoing": active,
        "escalated": task["reason"] in ("repeat", "unconfirmed", "binding_changed", "timed_out"),
        "phase": task["phase"],
        "reason_code": task["reason"],
        "occurrences": task["repeated"],
    }


def answered(r, case, now):
    f = r.cfg["flows"].get(case["source"], {})
    task = r.db.execute("SELECT * FROM flows WHERE ref=?", (case["ref"],)).fetchone()
    if task and (task["binding"] != binding(r.cfg, case["source"]) or task["step"]):
        raise ValueError("处理器绑定已变更或仍在运行，请核实来源")
    if not f.get("resume") or case["answer"] is not None:
        return
    if not task:
        raise ValueError("原决定未绑定续办器，请向来源复核")
    r.db.execute(
        "UPDATE flows SET phase='resume',after_reply=1,reason='answered',lease=0 WHERE ref=?",
        (case["ref"],),
    )


def manual(r, f, reason):
    uncertain = f["after_reply"] or reason == "unconfirmed"
    r.db.execute(
        "UPDATE flows SET phase=?,reason=?,step=NULL,lease=0 WHERE ref=?",
        ("uncertain" if uncertain else "human", reason, f["ref"]),
    )
    if f["after_reply"]:
        # Only re-open a digest for the follow-up check. Never release a page or fallback.
        r.db.execute("UPDATE cases SET ack=0,snooze=0 WHERE id=?", (f["case_id"],))
        # If this decision has an editable receipt, update it in place. A worker
        # failure must never cause a second actionable copy of the same decision.
        if (
            r.cfg.get("sync_feedback")
            and r.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='views'"
            ).fetchone()
            and r.db.execute(
                """SELECT 1 FROM claims JOIN deliveries USING(token,tier)
            JOIN views ON views.message=deliveries.receipt WHERE claims.ref=? AND deliveries.state='accepted'""",
                (f["ref"],),
            ).fetchone()
        ):
            return
        r.db.execute("DELETE FROM claims WHERE ref=? AND tier='digest'", (f["ref"],))


def acquire(r, now, only=None):
    with r.db:
        r.db.execute("BEGIN IMMEDIATE")
        recover(r, now)
        rows = r.db.execute("""SELECT f.*,c.source,c.key,c.payload,c.answer,c.opened AS entered
            FROM flows f JOIN cases c ON c.id=f.case_id AND f.ref=c.id||'.'||c.revision
            WHERE f.phase IN ('auto','resume','verify')
            ORDER BY f.after_reply DESC, f.opened,f.rowid""").fetchall()
        for f in rows:
            if only and f["ref"] != only:
                continue
            e = json.loads(f["payload"])
            if now >= e.get("expires", float("inf")) and f["phase"] != "verify" and not f["step"]:
                if f["after_reply"]:
                    manual(r, f, "unconfirmed")
                    continue
                r.db.execute(
                    "UPDATE flows SET phase='closed',reason='expired' WHERE ref=?", (f["ref"],)
                )
                continue
            if f["step"]:
                if f["lease"] <= now:
                    r.db.execute("UPDATE attempts SET result='unknown' WHERE step=?", (f["step"],))
                    manual(r, f, "unconfirmed")
                continue
            flow = r.cfg["flows"].get(f["source"], {})
            if f["binding"] != binding(r.cfg, f["source"]):
                manual(r, f, "binding_changed")
                continue
            stage = f["phase"]
            if not f["after_reply"] and (
                now >= f["entered"] + flow.get("budget", 120)
                or now + 60 >= e.get("latest", float("inf"))
            ):
                manual(r, f, "timed_out")
                continue
            name = flow["auto"][f["hop"]] if stage == "auto" else flow[stage]
            if name == "recheck" and stage == "auto" and now < f["entered"] + 60:
                continue
            step = hashlib.sha256(f"{f['ref']}:{stage}:{f['hop']}:{f['binding']}".encode()).hexdigest()[
                :32
            ]
            r.db.execute(
                "INSERT INTO attempts VALUES(?,?,?,?,?,?)",
                (step, f["ref"], stage, name, now, "reserved"),
            )
            r.db.execute(
                "UPDATE flows SET step=?,lease=? WHERE ref=?", (step, now + TIMEOUT + 15, f["ref"])
            )
            job = dict(e, ref=f["ref"], step_id=step, stage=stage, answer=f["answer"])
            if name == "recheck":
                job["initial_sample"] = int(f["ref"].split(".")[1])
            return name, job


def invoke(cfg, home, name, job):
    if name in BUILTINS:
        argv = [sys.executable, "-I", "-B", str(Path(__file__).with_name(BUILTINS[name]))]
    else:
        argv = cfg["workers"][name]
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("HOME", "PATH", "TMPDIR", "LANG", "SYSTEMROOT", "WINDIR")
    }
    env["ATTENTION_HOME"] = str(home)
    try:
        p = subprocess.run(
            argv,
            input=json.dumps(job).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=TIMEOUT,
            env=env,
            cwd=home,
        )
        if p.returncode == 0 and len(p.stdout) < 16384:
            reply = json.loads(p.stdout)
            if isinstance(reply, dict) and reply.get("step_id") == job["step_id"]:
                return reply
    except (OSError, ValueError, subprocess.TimeoutExpired, RecursionError):
        pass
    if name == "triage":
        return {"result": "handoff", "fallback": True, "route": "recheck", "step_id": job["step_id"]}
    return {"result": "unknown", "step_id": job["step_id"]}


def finish(r, name, job, reply, now):
    step = job["step_id"]
    result = reply.get("result")
    if result not in ("verified", "done", "ask", "handoff") or reply.get("step_id") != step:
        result = "unknown"
    with r.db:
        r.db.execute("BEGIN IMMEDIATE")
        f = r.db.execute(
            "SELECT * FROM flows WHERE ref=? AND step=? AND phase=?", (job["ref"], step, job["stage"])
        ).fetchone()
        label = "fallback" if reply.get("fallback") and name == "triage" else result
        if not f:
            label = "superseded"
        r.db.execute("UPDATE attempts SET result=? WHERE step=?", (label, step))
        if not f:
            return label
        flow = r.cfg["flows"][job["source"]]
        suggestion = reply.get("recommend")
        if suggestion not in job.get("choices", []) or not suggestion:
            suggestion = None
        stage = f["phase"]
        if stage == "verify" and result == "verified":
            nxt = "done"
            if r.track:
                from operations import close

                close(r, job["ref"], now)
        elif stage == "auto" and result == "handoff":
            remaining = flow["auto"][f["hop"] + 1 :]
            safe = not reply.get("fallback") or remaining[:1] == ["recheck"]
            if remaining and safe and reply.get("route") != "review":
                nxt = "auto"
            else:
                nxt = "human"
        elif stage != "verify" and result in ("done", "unknown") and flow.get("verify"):
            nxt = "verify"
        elif result == "ask" and not f["after_reply"] and stage == "auto":
            nxt = "human"
        else:
            manual(r, f, "unconfirmed")
            return label
        r.db.execute(
            """UPDATE flows SET phase=?,step=NULL,lease=0,hop=hop+?,
                       suggestion=coalesce(?,suggestion),reason=? WHERE ref=?""",
            (nxt, int(nxt == "auto"), suggestion, label, job["ref"]),
        )
        return label


def process(r, home, seconds=22, clock=time.time, worker=invoke, only=None):
    import handoff

    end = time.monotonic() + seconds
    results = handoff.process(r, clock, only)
    for _ in range(24):
        if time.monotonic() >= end:
            break
        picked = acquire(r, int(clock()), only)
        if not picked:
            break
        name, job = picked
        reply = worker(r.cfg, home, name, job)
        res = finish(r, name, job, reply, int(clock()))
        results.append({"ref": job["ref"], "stage": job["stage"], "worker": name, "result": res})
    return results
