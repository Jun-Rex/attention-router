"""Refresh only messages sent by this router to the bound owner, never send a second IM."""

import copy
import json
import re
import sqlite3
import subprocess
import time

import cards
import destinations
import handoff

SCHEMA = """CREATE TABLE IF NOT EXISTS views(
 message TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL, sent INTEGER NOT NULL,
 refs TEXT NOT NULL, template TEXT NOT NULL, shown TEXT, lease INTEGER DEFAULT 0,
 failures INTEGER DEFAULT 0, retry_at INTEGER DEFAULT 0
)"""


def remember(r, msg, kind, items, content, now, owner):
    """Part of the receipt transaction. Retain the owner-visible template until terminal or TTL."""
    r.db.execute(SCHEMA)
    rows = items[: 3 if kind == "interactive" else 5]
    refs = []
    for e in rows:
        policy = r.cfg["sources"][e["source"]]
        refs.append([e["ref"], e["source"], cards._digest(policy)])
    if kind == "text":
        # After an edit only the original message's quote instructions are needed.
        content = content["text"].split("\n\n")[1 : 1 + len(rows)]
        if len(content) != len(rows):
            return
    r.db.execute(
        "INSERT INTO views(message,owner,kind,sent,refs,template,shown) VALUES(?,?,?,?,?,?,?)",
        (
            msg,
            owner,
            kind,
            now,
            json.dumps(refs),
            json.dumps(content, ensure_ascii=False),
            json.dumps([""] * len(refs)),
        ),
    )


def _status(r, ref, source, binding, now, message, sent):
    policy = r.cfg["sources"].get(source)
    if not policy or cards._digest(policy) != binding:
        return "设置已变更，请回本机核实", True, ""
    row = r.db.execute(
        """SELECT c.*,f.phase FROM cases c LEFT JOIN flows f ON f.ref=?
        WHERE c.id||'.'||c.revision=? AND c.source=?""",
        (ref, ref, source),
    ).fetchone()
    if (
        source == "returns"
        and row
        and r.db.execute(
            "SELECT 1 FROM returns_queue WHERE ref=? AND phase='closed'", (ref,)
        ).fetchone()
    ):
        return "本轮已核验关闭", True, "green"
    previous = r.db.execute("SELECT phase FROM flows WHERE ref=?", (ref,)).fetchone()
    if previous and previous[0] == "done":
        return (
            (
                ("已选 " + row["answer"] + "。" if row and row["answer"] in ("A", "B") else "")
                + "定稿已生成并通过核验，未发布。"
                if source == "selection"
                else "已处理并通过核验"
            ),
            True,
            "green",
        )
    if not row:
        current = r.db.execute("SELECT payload FROM cases WHERE id=?", (ref.split(".")[0],)).fetchone()
        resolved = current and json.loads(current[0])["state"] == "resolved"
        return ("原任务已结束本次等待" if resolved else "已被新版替代，原操作已失效"), True, ""
    if row["phase"] == "uncertain":
        return "结果未确认，请回本机核对。不会自动重做。", True, "orange"
    if row["answer"] is not None:
        answer = row["answer"]
        label = ("已选 " + answer) if source == "selection" and answer in ("A", "B") else "已记录选择"
        if row["phase"] in ("resume", "verify"):
            return (
                f"{label}，等待本机生成并核验定稿。"
                if source == "selection"
                else "已记录选择，等待本机核验",
                False,
                "blue",
            )
        return f"{label}，等待原任务确认。", False, "blue"
    if row["ack"]:
        return "你已接手，本次提醒已停止。请回原任务处理。", False, "blue"
    if row["snooze"] > now:
        from datetime import datetime

        return (
            "已推迟至 " + datetime.fromtimestamp(row["snooze"], r.cfg["tz"]).strftime("%H:%M"),
            True,
            "",
        )
    if not r.db.execute(
        "SELECT 1 FROM card_buttons WHERE message=? AND ref=?", (message, ref)
    ).fetchone():
        return "这条提醒已失效，请查看最新状态", True, ""
    expiry = json.loads(row["payload"]).get("expires")
    if expiry and now >= expiry and sent < expiry:
        return "等待信号已过期，请回原任务核实", True, ""
    return "", False, ""


def _render(r, row, now):
    refs = json.loads(row["refs"])
    info = [_status(r, *data, now, row["message"], row["sent"]) for data in refs]
    states = [v[0] for v in info]
    if json.loads(row["shown"]) == states:
        return None
    content = json.loads(row["template"])
    count = states.count("")
    done = all(v[1] for v in info)
    title = f"还需处理 · {count} 项" if count else "处理进度"
    if not count and all(v[2] == "green" for v in info):
        title = "已核验完成"
    if row["kind"] == "interactive":
        view = copy.deepcopy(content)
        header = view["header"]
        header["title"] = cards._text(title)
        view["config"]["summary"] = {"content": title}
        color = (
            "orange"
            if any(i[2] == "orange" for i in info)
            else "green"
            if title == "已核验完成"
            else "blue"
        )
        header["template"] = color
        blocks = view["body"]["elements"]
        for i, state in enumerate(states):
            if state:
                blocks[i]["background_style"] = (info[i][2] or "grey") + "-50"
                blocks[i]["columns"][0]["elements"] = [
                    {
                        "tag": "div",
                        "text": cards._text(
                            f"{refs[i][0]} · {state}", text_size="heading-4" if i == 0 else "normal"
                        ),
                    }
                ]
        if not count:
            blocks[-1]["text"] = cards._text(
                "原卡已更新，无需重复操作。", text_size="notation", text_color="grey"
            )
    else:
        lines = [title]
        for i, state in enumerate(states):
            lines.append(f"{i + 1}. {refs[i][0]} · {state}" if state else content[i])
        if count:
            lines.append("请引用本条回复。接手后停止该项提醒。")
        view = {"text": "\n\n".join(lines)}
    return view, states, done


def _edit(r, row, view):
    app, person = cards._owner()
    if (
        not cards.binding_current(r)
        or row["owner"] != cards._digest(app, person)
        or not re.fullmatch(r"om_[A-Za-z0-9_-]+", row["message"])
    ):
        return False
    cli = cards._cli(app)
    if row["kind"] == "interactive":
        args = ["im", "messages", "patch", "--data", "-"]
        packet = {"content": json.dumps(view, separators=(",", ":"), ensure_ascii=False)}
        if len(packet["content"].encode()) > 30000:
            return False
    else:
        args = ["im", "+messages-edit", "--msg-type", "text", "--content", "-"]
        packet = view
    p = subprocess.run(
        [*cli, *args, "--as", "bot", "--message-id", row["message"], "--format", "json"],
        input=json.dumps(packet, ensure_ascii=False).encode(),
        timeout=8,
        capture_output=True,
        check=False,
    )
    if p.returncode:
        return False
    result = json.loads(p.stdout)
    return isinstance(result, dict) and (
        result.get("ok") is True or ("ok" not in result and result.get("code") == 0)
    )


def sync(r, now, limit=1, ref_event=None):
    """Only update acknowledged outbound messages. Never replay an action or a send."""
    try:
        if (
            not r.cfg.get("sync_feedback")
            or not destinations.enabled(r, "feishu")
            or not cards.binding_current(r)
        ):
            return
        owner = cards._digest(*cards._owner())
        if not r.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='views'"
        ).fetchone():
            return
        with r.db:
            r.db.execute("DELETE FROM views WHERE sent<=?", (now - cards.TTL,))
        target = (ref_event or {}).get("reply_to") or (ref_event or {}).get("message_id")
        candidates = r.db.execute(
            """SELECT message FROM views WHERE owner=? AND retry_at<=? AND lease<=?
            ORDER BY message=? DESC, sent DESC""",
            (owner, now, now, target),
        ).fetchall()
        for (msg,) in candidates:
            if limit <= 0:
                break
            with r.db:
                r.db.execute("BEGIN IMMEDIATE")
                row = r.db.execute(
                    "SELECT * FROM views WHERE message=? AND owner=? AND lease<=? AND retry_at<=?",
                    (msg, owner, now, now),
                ).fetchone()
                if not row:
                    continue
                output = _render(r, row, now)
                if not output:
                    continue
                r.db.execute("UPDATE views SET lease=? WHERE message=?", (now + 30, msg))
            view, states, done = output
            try:
                success = _edit(r, row, view)
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                success = False
            limit -= 1
            with r.db:
                r.db.execute("BEGIN IMMEDIATE")
                stats = r.get("feedback", {})
                key = "updated" if success else "failed"
                stats[key] = stats.get(key, 0) + 1
                stats.update(last=key, at=int(time.time()))
                r.set("feedback", stats)
                for ref, _, _ in json.loads(row["refs"]):
                    handoff.log(r, ref, stats["at"], "原消息回写", "已更新" if success else "未确认")
                if success and done:
                    r.db.execute("DELETE FROM views WHERE message=?", (msg,))
                    r.db.execute("DELETE FROM card_buttons WHERE message=?", (msg,))
                elif success:
                    r.db.execute(
                        "UPDATE views SET lease=0,shown=?,failures=0,retry_at=0 WHERE message=?",
                        (json.dumps(states), msg),
                    )
                else:
                    wait = min(3600, 60 * (2 ** min(row["failures"], 6)))
                    r.db.execute(
                        "UPDATE views SET lease=0,failures=failures+1,retry_at=? WHERE message=?",
                        (now + wait, msg),
                    )
    except (OSError, ValueError, KeyError, TypeError, IndexError, sqlite3.Error):
        # An unavailable presentation layer may not interrupt the next delivery.
        return
