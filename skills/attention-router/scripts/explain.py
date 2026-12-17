"""Owner-only explanation, combining historical decisions with the current policy."""

import datetime as dt
import json
import re


def describe(r, ref, now):
    if not re.fullmatch(r"[1-9][0-9]{0,18}\.[1-9][0-9]{0,18}", ref):
        raise ValueError("请输入完整编号，例如 12.3")
    row = r.db.execute("SELECT * FROM cases WHERE id||'.'||revision=?", (ref,)).fetchone()
    item = next((x for x in r.inbox(now) if x["ref"] == ref), None)
    timeline = [
        dict(x)
        for x in r.db.execute(
            "SELECT at,event,detail FROM decision_log WHERE ref=? ORDER BY rowid", (ref,)
        )
    ]

    def note(at, event, detail):
        timeline.append({"at": at, "event": event, "detail": detail})

    if row and not any(x["event"] == "登记" for x in timeline):
        timeline.insert(0, {"at": row["opened"], "event": "登记", "detail": row["source"]})
    # Older installations already have delivery and worker receipts, but no policy snapshots.
    for d in r.db.execute(
        "SELECT at,channel,tier,state,reason FROM claims JOIN deliveries USING(token,tier) WHERE ref=?",
        (ref,),
    ):
        if not any(
            x["event"] == "投递回执" and x["detail"].startswith(d["tier"] + " / ") for x in timeline
        ):
            note(d["at"], "投递记录", f"{d['tier']} / {d['channel']} / {d['state']} / {d['reason']}")
    for a in r.db.execute(
        "SELECT at,worker,stage,result FROM attempts WHERE ref=? ORDER BY rowid", (ref,)
    ):
        note(a["at"], "执行记录", f"{a['stage']} / {a['worker']} / {a['result']}")
    if not timeline:
        raise ValueError("未找到这个版本的记录")
    result = {"ref": ref, "timeline": sorted(timeline, key=lambda x: x["at"])}
    if row:
        event = json.loads(row["payload"])
        result.update(
            source=row["source"],
            title=event.get("title"),
            latest=event.get("latest"),
            answer=row["answer"],
        )
        if row["answer"] and not any(x["event"] == "本人选择" for x in timeline):
            result["previous_answer"] = True
    if item:
        result.update(
            current=item["reason"],
            source=item["source"],
            action=item["action"],
            impact=item["impact"],
            title=item["title"],
            latest=item.get("latest"),
            answer=item.get("answer"),
            until=item.get("handoff_until") if item["ongoing"] else None,
            channel=item["channel"],
            tier=item["tier"],
        )
    else:
        task = r.db.execute("SELECT phase FROM flows WHERE ref=?", (ref,)).fetchone()
        q = r.db.execute("SELECT phase FROM returns_queue WHERE ref=?", (ref,)).fetchone()
        resolved = bool(row and json.loads(row["payload"])["state"] == "resolved")
        result["current"] = (
            "已核验关闭"
            if task and task[0] == "done" or q and q[0] == "closed" and row
            else "来源已撤回"
            if resolved or any(x["event"] == "来源撤回" for x in timeline)
            else "已被新版本替代"
            if not row
            else "未到回报时间或信号已过期"
        )
    return result


def show(data, tz):
    def fmt(t):
        return dt.datetime.fromtimestamp(t, tz).strftime("%m-%d %H:%M:%S")

    print(f"[{data['ref']}] {data.get('title') or ''} · {data['current']}")
    if data.get("action"):
        print(data["action"], data["impact"])
    for field, label in (("latest", "最迟提醒"), ("until", "下一次检查"), ("answer", "已选")):
        if data.get(field):
            print(label, fmt(data[field]) if field != "answer" else data[field])
    if data.get("previous_answer"):
        print("旧记录未保存答复时刻。")
    for point in data["timeline"]:
        print(fmt(point["at"]), point["event"], point["detail"])
