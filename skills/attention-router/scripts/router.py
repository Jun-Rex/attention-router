"""Personal attention policy and local state. Times are Unix seconds."""

import datetime as dt
import json
import re
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo

ID = re.compile(r"[A-Za-z0-9_.:-]{1,96}")
FIELDS = {
    "source",
    "key",
    "seq",
    "state",
    "title",
    "action",
    "impact",
    "expect_by",
    "latest",
    "expires",
    "choices",
    "recommend",
}
DEFAULTS = {
    "timezone": "Asia/Taipei",
    "windows": ["12:00", "18:30"],
    "routes": {},
    "sources": {},
    "console": None,
    "workers": {},
    "flows": {},
    "spools": {},
    "bark_config": None,
    "prefer_cards": False,
}
# Only operator-authored public labels and counts may reach external channels.
CHANNELS = {"mac", "bark", "feishu", "feishu_card", "feishu_reply"}


def require(test, message):
    if not test:
        raise ValueError(message)


def short(s, length=140):
    return isinstance(s, str) and s.isprintable() and s.strip() and len(s) <= length


def valid_id(v):
    return isinstance(v, str) and bool(ID.fullmatch(v))


def configure(raw):
    require(isinstance(raw, dict) and set(raw) <= set(DEFAULTS), "配置字段不合法")
    cfg = {**DEFAULTS, **raw}
    require(type(cfg["prefer_cards"]) is bool, "卡片优先设置不合法")
    cfg["tz"] = ZoneInfo(cfg["timezone"])
    require(isinstance(cfg["windows"], list) and cfg["windows"], "需要汇总时刻")
    cfg["times"] = sorted({dt.datetime.strptime(t, "%H:%M").time() for t in cfg["windows"]})
    require(isinstance(cfg["routes"], dict), "routes 应为对象")
    for tier, channel in cfg["routes"].items():
        require(
            tier in ("urgent", "digest")
            and channel in CHANNELS
            and (channel != "bark" or tier == "urgent"),
            "通知渠道与等级不匹配",
        )
    require(isinstance(cfg["sources"], dict), "sources 应为对象")
    for k, v in cfg["sources"].items():
        require(
            valid_id(k)
            and isinstance(v, dict)
            and set(v) <= {"label", "urgent", "card_public", "batch_after", "allow_ab"}
            and type(v.get("card_public", False)) is bool
            and type(v.get("allow_ab", False)) is bool
            and (k == "selection" or not v.get("allow_ab"))
            and type(v.get("batch_after", 120)) is int
            and 60 <= v.get("batch_after", 120) <= 86400
            and short(v.get("label"), 32)
            and type(v.get("urgent", False)) is bool,
            "来源配置须含简短公开名称，可选 urgent 布尔值",
        )
    console = cfg["console"]
    if console is not None:
        require(
            isinstance(console, dict)
            and short(console.get("path"), 1024)
            and set(console) <= {"path", "expected"}
            and isinstance(console.get("expected", []), list),
            "运营台源配置错误",
        )
    require(cfg["bark_config"] is None or short(cfg["bark_config"], 1024), "Bark 配置路径无效")
    require(
        isinstance(cfg["spools"], dict)
        and all(
            re.fullmatch("vm[1-9][0-9]*", k) and k in cfg["sources"] and short(v, 1024)
            for k, v in cfg["spools"].items()
        ),
        "未绑定的虚拟机来源",
    )
    from workflow import check_config

    check_config(cfg)
    return cfg


def validate(event):
    require(isinstance(event, dict) and not set(event) - FIELDS, "事件字段不合法")
    require(all(valid_id(event.get(k)) for k in ("source", "key")), "来源或事项编号不合法")
    require(type(event.get("seq")) is int and 0 < event["seq"] < 2**63, "需要正整数版本")
    state = event.get("state")
    require(state in ("watch", "blocked", "needs_human", "resolved", "observed"), "未知状态")
    if state in ("watch", "blocked", "needs_human"):
        require(
            all(short(event.get(k)) for k in ("title", "action", "impact")),
            "请写明事项、本人动作和等待影响",
        )
    else:
        require(set(event) <= {"state", "seq", "source", "key"}, "记录和撤回应只带标识及状态")
    require(("expect_by" in event) == (state == "watch"), "仅 watch 必须提供 expect_by")
    dates = [event[k] for k in ("expect_by", "latest", "expires") if k in event]
    require(
        all(type(t) is int and 0 < t < 253402214400 for t in dates)
        and dates == sorted(dates)
        and ("expires" not in event or len(dates) < 2 or dates[-1] > dates[-2]),
        "使用秒级时间，预期回报不晚于最迟提醒，失效时间须更晚",
    )
    choices = event.get("choices")
    if "choices" in event or "recommend" in event:
        require(
            state in ("needs_human", "blocked")
            and isinstance(choices, list)
            and 2 <= len(choices) <= 5
            and all(short(v, 60) for v in choices)
            and len(set(choices)) == len(choices)
            and ("recommend" not in event or event["recommend"] in choices),
            "选项或建议无效",
        )


SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY, source TEXT, key TEXT, seq INTEGER, revision INTEGER,
  payload TEXT, opened INTEGER, ack INTEGER DEFAULT 0, snooze INTEGER DEFAULT 0,
  answer TEXT, UNIQUE(source,key)
);
CREATE TABLE IF NOT EXISTS deliveries (
  token TEXT PRIMARY KEY, at INTEGER, tier TEXT, channel TEXT, state TEXT, reason TEXT, receipt TEXT
);
CREATE TABLE IF NOT EXISTS claims (
  ref TEXT, tier TEXT, token TEXT, PRIMARY KEY(ref,tier)
);
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT);
"""


class Router:
    def __init__(self, path, cfg):
        self.cfg = cfg
        self.db = sqlite3.connect(path, timeout=8)
        self.db.row_factory = sqlite3.Row
        from workflow import FLOW_SCHEMA

        self.db.executescript(SCHEMA + FLOW_SCHEMA)

    def get(self, key, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE name=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value)))

    def ingest(self, events, now, snapshot=None):
        counts = {"changed": 0, "refreshed": 0, "duplicate": 0, "stale": 0, "observed": 0}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for e in events:
                validate(e)
                if e["state"] == "observed":
                    # Observations have no authority over an open decision or lease.
                    counts["observed"] += 1
                    continue
                key = (e["source"], e["key"])
                row = self.db.execute("SELECT * FROM cases WHERE source=? AND key=?", key).fetchone()
                data = json.dumps({k: v for k, v in e.items() if k != "seq"}, sort_keys=True)
                if row and e["seq"] <= row["seq"]:
                    if e["seq"] == row["seq"]:
                        require(row["payload"] == data, "同一版本出现冲突，请核对来源")
                        counts["duplicate"] += 1
                    else:
                        counts["stale"] += 1
                    continue
                from workflow import finished, register

                if row:
                    old = json.loads(row["payload"])
                    require(
                        not (old["state"] == "needs_human" and e["state"] == "watch"),
                        "先用 resolved 结束旧问题，再登记新观察",
                    )
                    if old.get("choices") and e["state"] in ("needs_human", "blocked"):
                        require(
                            "choices" in e, "不能用普通等待覆盖已登记的选项。请核对来源或撤回旧问题"
                        )
                    # Changes to incidental text or freshness alone cannot reset an acknowledgement.
                    stable = ("state", "action", "choices", "expect_by")
                    if old.get("choices"):
                        stable += ("title", "impact", "recommend", "expires", "latest")
                    earlier = e.get("latest", float("inf")) < old.get("latest", float("inf"))
                    if (
                        not earlier
                        and not finished(self.db, row)
                        and all(old.get(k) == e.get(k) for k in stable)
                        and now < old.get("expires", float("inf"))
                    ):
                        self.db.execute(
                            "UPDATE cases SET seq=?,payload=? WHERE id=?", (e["seq"], data, row["id"])
                        )
                        counts["refreshed"] += 1
                        continue
                self.db.execute(
                    """INSERT INTO cases (source,key,seq,revision,payload,opened) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(source,key) DO UPDATE SET seq=excluded.seq,revision=excluded.revision,
                    payload=excluded.payload,opened=excluded.opened,ack=0,snooze=0,answer=NULL""",
                    (*key, e["seq"], e["seq"], data, now),
                )
                register(self, key, now, row)
                counts["changed"] += 1
            if snapshot is not None:
                self.set("console", snapshot)
            self.set("last_ingest", now)
        return counts

    def slots(self, now):
        tz = self.cfg["tz"]
        day = dt.datetime.fromtimestamp(now, tz).date()
        slots = sorted(
            int(dt.datetime.combine(day + dt.timedelta(days=i), t, tz).timestamp())
            for i in (-1, 0, 1)
            for t in self.cfg["times"]
        )
        return max(s for s in slots if s <= now), min(s for s in slots if s > now)

    def channel(self, tier, now):
        name = self.cfg["routes"].get(tier)
        if tier == "digest" and name == "feishu_reply" and self.cfg.get("prefer_cards"):
            from cards import preferred

            if preferred(self, now):
                return "feishu_card"
        return name

    def inbox(self, now):
        slot, next_slot = self.slots(now)
        focus = self.get("focus_until", 0)
        history = {
            (r["ref"], r["tier"]): r["state"]
            for r in self.db.execute(
                "SELECT ref,tier,state FROM claims JOIN deliveries USING(token,tier)"
            )
        }
        items = []
        for row in self.db.execute("SELECT * FROM cases"):
            e = json.loads(row["payload"])
            if e["state"] == "resolved":
                continue
            due = e.get("expect_by", row["opened"])
            if now < due:
                continue
            ref = f"{row['id']}.{row['revision']}"
            from workflow import presentation

            info = presentation(self, row, e, now)
            if info is None:
                continue
            trusted = self.cfg["sources"].get(e["source"], {})
            latest = e.get("latest")
            can_page = trusted.get("urgent") and self.cfg["routes"].get("urgent")
            urgent = latest is not None and latest <= now + 60 and can_page
            tier = None
            if info["ongoing"]:
                why = "正在自动处理"
            elif row["ack"]:
                why = "已接手，等来源确认"
            elif row["snooze"] > now:
                why = "已推迟"
            elif not trusted or (not self.cfg["routes"].get("digest") and not (latest and can_page)):
                why = "仅收件箱，未配置可用推送"
            elif urgent:
                why = "即将或已经到最迟提醒时间"
                tier = "urgent"
            elif not self.cfg["routes"].get("digest"):
                why = "仅在最迟提醒时间通知"
            elif now < focus:
                why = "专注中"
            elif latest and can_page and latest <= now + 900 and not row["snooze"]:
                why = "临近最迟提醒，合并为一次"
            elif info["escalated"] or (
                "batch_after" in trusted and now >= max(row["opened"], due) + trusted["batch_after"]
            ):
                tier, why = (
                    "digest",
                    "重复发生，转本人核实"
                    if info.get("reason_code") == "repeat"
                    else "自动处理未能确认结果"
                    if info["escalated"]
                    else "等待已超过观察期",
                )
            elif row["snooze"] or (max(due, row["opened"]) <= slot and now - slot < 900):
                tier, why = "digest", "已到汇总或约定提醒时间"
            else:
                why = "等待约定时间" if latest and latest < next_slot else "等下次汇总"
            if tier == "digest" and (ref, "urgent") in history:
                why, tier = "已有紧急投递记录 " + history[ref, "urgent"], None
            if tier and (ref, tier) in history:
                why, tier = "已有投递记录 " + history[ref, tier], None
            channel = self.channel(tier, now) if trusted else None
            if latest and not can_page:
                why += "，未开紧急通道"
            if tier and not channel and "仅收件箱" not in why:
                why += "，仅收件箱"
            items.append(
                dict(
                    e,
                    ref=ref,
                    seq=row["seq"],
                    reason=why,
                    tier=tier,
                    channel=channel,
                    ack=bool(row["ack"]),
                    snooze=row["snooze"],
                    answer=row["answer"],
                    **info,
                    opened=row["opened"],
                )
            )
        return sorted(
            items,
            key=lambda r: (r["ack"], r["snooze"] > now, r.get("latest", float("inf")), r["opened"]),
        )

    def act(self, ref, kind, now, value=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._act_locked(ref, kind, now, value)

    def _act_locked(self, ref, kind, now, value=None):
        case = next((r for r in self.inbox(now) if r["ref"] == ref), None)
        require(case, "事项已撤回、已变更或编号无效，请刷新")
        row_id = int(ref.split(".")[0])
        require(
            not case["ongoing"] or (kind == "reply" and case.get("answer") == value),
            "自动处理中，等待结果",
        )
        if kind == "snooze":
            require(
                type(value) is int
                and now < value <= case.get("latest", float("inf"))
                and value < case.get("expires", float("inf")),
                "推迟时间超出可用窗口",
            )
            require(not case["answer"], "已记录选择，等来源处理")
            self.db.execute("UPDATE cases SET ack=0,snooze=? WHERE id=?", (value, row_id))
            self.db.execute("DELETE FROM claims WHERE ref=? AND tier='digest'", (ref,))
        elif kind == "retry":
            require(not case["ack"], "已接手，无需重投")
            cur = self.db.execute(
                """DELETE FROM claims WHERE ref=? AND token IN
                (SELECT token FROM deliveries WHERE state='failed')""",
                (ref,),
            )
            require(cur.rowcount > 0, "只可释放已明确失败的投递")
            self.db.execute("UPDATE cases SET snooze=? WHERE id=?", (now, row_id))
        elif kind == "ack":
            self.db.execute("UPDATE cases SET ack=1,snooze=0 WHERE id=?", (row_id,))
        elif kind == "reply":
            require(
                value in case.get("choices", []) and case["answer"] in (None, value),
                "无此选项或已答复",
            )
            self.db.execute("UPDATE cases SET ack=1,answer=?,snooze=0 WHERE id=?", (value, row_id))
            from workflow import answered

            answered(self, case, now)
        else:
            raise ValueError("未知操作")

    def plan(self, now):
        groups = {}
        for item in self.inbox(now):
            if item["tier"] and item["channel"]:
                groups.setdefault((item["tier"], item["channel"]), []).append(item)
        for (tier, channel), items in sorted(groups.items(), reverse=True):
            refs = [item["ref"] for item in items]
            names = list(dict.fromkeys(self.cfg["sources"][i["source"]]["label"] for i in items))
            title = ("现在需要你" if tier == "urgent" else "待你处理") + f" · {len(items)} 项"
            body = "、".join(names[:3]) + "。在本机说“查看我的待办”或运行 attention inbox。"
            yield {"tier": tier, "channel": channel, "refs": refs, "title": title, "body": body}

    def _send_active(self, fn, batch, token, now):
        items = [
            dict(e, tier=batch["tier"])
            for e in self.inbox(now)
            if e["ref"] in batch["refs"] and not e["ack"] and not e["ongoing"] and e["snooze"] <= now
        ]
        return fn(self, token, items, now) if items else {"state": "failed", "reason": "superseded"}

    def dispatch(self, now, sender, tiers=("urgent", "digest")):
        # Reserve one batch at a time. A crash after reservation leaves unknown, never an automatic replay.
        results = []
        base, started = now, time.monotonic()
        for tier in tiers:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                now = base + int(time.monotonic() - started)
                rejected = set()
                automatic = (
                    tier == "digest"
                    and self.cfg["routes"].get(tier) == "feishu_reply"
                    and self.cfg["prefer_cards"]
                )
                if automatic:
                    import feishu_reply

                    replies_ready = feishu_reply.available(self, now)
                    if replies_ready:
                        # Only the text listener can rescue a rejected card. Keep its initial
                        # failure recorded, and re-evaluate live items before sending anything.
                        rejected = {
                            row["ref"]
                            for row in self.db.execute("""
                            SELECT ref FROM claims JOIN deliveries USING(token,tier)
                            WHERE tier='digest' AND channel='feishu_card'
                              AND state='failed' AND reason='cards_invalid'""")
                        }
                        self.db.executemany(
                            "DELETE FROM claims WHERE ref=? AND tier='digest'",
                            [(ref,) for ref in rejected],
                        )
                    if self.channel(tier, now) == "feishu_card" or replies_ready:
                        # This exact reason is set before the sender runs. Never replay a send attempt.
                        self.db.execute("""DELETE FROM claims WHERE tier='digest' AND token IN
                            (SELECT token FROM deliveries WHERE state='failed' AND reason='cards_offline'
                            AND channel IN ('feishu_card','feishu_reply'))""")
                batch = next((x for x in self.plan(now) if x["tier"] == tier), None)
                if not batch:
                    continue
                if rejected.intersection(batch["refs"]):
                    batch["channel"] = "feishu_reply"
                token = str(uuid.uuid4())
                self.db.execute(
                    "INSERT INTO deliveries VALUES(?,?,?,?,?,?,?)",
                    (token, now, tier, batch["channel"], "unknown", "reserved", None),
                )
                self.db.executemany(
                    "INSERT INTO claims VALUES(?,?,?)", [(ref, tier, token) for ref in batch["refs"]]
                )
            if batch["channel"] in ("feishu_card", "feishu_reply"):
                if batch["channel"] == "feishu_card":
                    from cards import send_card
                else:
                    from feishu_reply import send_batch as send_card

                result = self._send_active(send_card, batch, token, now)
                now = base + int(time.monotonic() - started)
                if (
                    automatic
                    and batch["channel"] == "feishu_card"
                    and result["state"] == "failed"
                    and result["reason"] in ("cards_offline", "cards_invalid")
                    and feishu_reply.available(self, now)
                ):
                    # Only a definite non-send may switch format under the same reservation.
                    batch["channel"] = "feishu_reply"
                    with self.db:
                        self.db.execute(
                            "UPDATE deliveries SET channel=?, at=? WHERE token=?",
                            (batch["channel"], now, token),
                        )
                    result = self._send_active(feishu_reply.send_batch, batch, token, now)
            else:
                result = sender(batch["channel"], token, batch["title"], batch["body"])
            with self.db:
                self.db.execute(
                    "UPDATE deliveries SET state=?,reason=?,receipt=? WHERE token=?",
                    (result["state"], result["reason"], result.get("receipt"), token),
                )
            results.append(
                {
                    "tier": tier,
                    "count": len(batch["refs"]),
                    "channel": batch["channel"],
                    "state": result["state"],
                    "reason": result["reason"],
                }
            )
        return results
