"""Personal attention policy and local state. Times are Unix seconds."""

import datetime as dt
import json
import re
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo

import destinations
import handoff
import operations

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
    "wait_code",
    "wait_kind",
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
    "sync_feedback": False,
    "operations": False,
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
    require(type(cfg["sync_feedback"]) is bool, "原消息状态更新配置错误")
    require(type(cfg["operations"]) is bool, "运营统计开关无效")
    cfg["tz"] = ZoneInfo(cfg["timezone"])
    require(isinstance(cfg["windows"], list) and cfg["windows"], "需要汇总时刻")
    cfg["times"] = sorted({dt.datetime.strptime(t, "%H:%M").time() for t in cfg["windows"]})
    require(isinstance(cfg["routes"], dict), "routes 应为对象")
    for tier, channel in cfg["routes"].items():
        require(
            (
                tier in ("urgent", "digest")
                and channel in CHANNELS
                and (channel != "bark" or tier == "urgent")
            )
            or (tier == "fallback" and channel == "mac" and cfg["routes"].get("urgent") == "bark"),
            "通知渠道与等级不匹配",
        )
    require(isinstance(cfg["sources"], dict), "sources 应为对象")
    for k, v in cfg["sources"].items():
        require(
            valid_id(k)
            and isinstance(v, dict)
            and set(v)
            <= {"label", "urgent", "card_public", "batch_after", "allow_ab", "recheck_missed"}
            and type(v.get("card_public", False)) is bool
            and type(v.get("allow_ab", False)) is bool
            and (k == "selection" or not v.get("allow_ab"))
            and type(v.get("batch_after", 120)) is int
            and 60 <= v.get("batch_after", 120) <= 86400
            and short(v.get("label"), 32)
            and type(v.get("recheck_missed", False)) is bool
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
    require("returns" not in cfg["flows"], "退回任务不能绑定通用执行流程")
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
    if "wait_code" in event or "wait_kind" in event:
        require(
            state == "needs_human"
            and isinstance(event.get("wait_code"), str)
            and re.fullmatch("[0-9a-f]{8}", event["wait_code"])
            and event.get("wait_kind")
            in ("question", "plan", "permission", "form", "blocked", "input"),
            "等待会话标识或类型错误",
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
CREATE TABLE IF NOT EXISTS comparisons (
  ref TEXT PRIMARY KEY, a TEXT NOT NULL, b TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT);
"""


class Router:
    def __init__(self, path, cfg):
        self.cfg = cfg
        self.db = sqlite3.connect(path, timeout=8)
        self.db.row_factory = sqlite3.Row
        self.db_file = self.db.execute("PRAGMA database_list").fetchone()[2]
        from workflow import FLOW_SCHEMA

        self.db.executescript(SCHEMA + FLOW_SCHEMA + operations.SCHEMA + handoff.SCHEMA)

    @property
    def track(self):
        return self.get("ops_since") is not None

    def get(self, key, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE name=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value)))

    def ingest(self, events, now, snapshot=None, *, comparison=None, sampled=False, ticket=None):
        counts = {"changed": 0, "refreshed": 0, "duplicate": 0, "stale": 0, "observed": 0}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for e in events:
                validate(e)
                require(
                    (e["source"] == "returns") == (ticket is not None),
                    "退回任务请通过 return 和 confirm 操作",
                )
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
                        if ticket is not None:
                            handoff.register(self, e, ticket, row, now, duplicate=True)
                        counts["duplicate"] += 1
                        if self.track and not sampled and e["state"] in ("blocked", "needs_human"):
                            self.db.execute(
                                """INSERT INTO ops_days(day,repeats) VALUES (?,1)
                                ON CONFLICT(day) DO UPDATE SET repeats=repeats+1""",
                                (operations.bucket(now),),
                            )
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
                    stable = ("state", "action", "choices", "expect_by", "wait_code", "wait_kind")
                    if old.get("choices"):
                        stable += ("title", "impact", "recommend", "expires", "latest")
                    earlier = e.get("latest", float("inf")) < old.get("latest", float("inf"))
                    if (
                        ticket is None
                        and not earlier
                        and not finished(self.db, row)
                        and all(old.get(k) == e.get(k) for k in stable)
                        and now < old.get("expires", float("inf"))
                    ):
                        self.db.execute(
                            "UPDATE cases SET seq=?,payload=? WHERE id=?", (e["seq"], data, row["id"])
                        )
                        if self.track and old.get("expires") != e.get("expires"):
                            self.db.execute(
                                "UPDATE ops_decisions SET expiry=? WHERE ref=?",
                                (e.get("expires"), f"{row['id']}.{row['revision']}"),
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
                if row and old["state"] != "resolved" and ticket is None:
                    handoff.log(
                        self,
                        f"{row['id']}.{row['revision']}",
                        now,
                        "来源撤回" if e["state"] == "resolved" else "被新版本替代",
                    )
                if e["state"] != "resolved":
                    current = self.db.execute(
                        "SELECT id FROM cases WHERE source=? AND key=?", key
                    ).fetchone()[0]
                    handoff.log(
                        self, f"{current}.{e['seq']}", now, "登记", e["source"] + " / " + e["state"]
                    )
                if ticket is not None:
                    handoff.register(self, e, ticket, row, now)
                if self.track:
                    operations.received(self, row, e, now)
                if comparison is not None:
                    require(
                        e["source"] == "selection"
                        and e.get("choices") == ["A", "B"]
                        and not row
                        and isinstance(comparison, (tuple, list))
                        and len(comparison) == 2
                        and all(
                            short(x, 48) and not any(t in x for t in ("/", "\\", "@", "<", ">"))
                            for x in comparison
                        )
                        and comparison[0].strip() != comparison[1].strip(),
                        "请提供两段不同的授权摘要",
                    )
                    self.db.execute(
                        "INSERT INTO comparisons VALUES(?,?,?)",
                        (
                            f"{self.db.execute('SELECT id FROM cases WHERE source=? AND key=?', key).fetchone()[0]}.{e['seq']}",
                            *comparison,
                        ),
                    )
                counts["changed"] += 1
            if snapshot is not None:
                self.set("console", snapshot)
            self.set("last_ingest", now)
        return counts

    def ingest_feed(self, events, now, snapshot=None):
        """Trusted collector only. One corrupt item cannot cancel other sources or pages."""
        try:
            self.ingest(events, now, snapshot, sampled=True)
            return 0
        except (ValueError, TypeError, OverflowError, RecursionError):
            bad = 0
            for event in events:
                try:
                    self.ingest([event], now, sampled=True)
                except (ValueError, TypeError, OverflowError, RecursionError):
                    bad += 1
            if snapshot is not None:
                with self.db:
                    self.set("console", snapshot)
            return bad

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
        if not destinations.enabled(self, name):
            return None
        if tier == "digest" and name == "feishu_reply" and self.cfg.get("prefer_cards"):
            from cards import preferred

            if preferred(self, now):
                return "feishu_card"
        return name

    def inbox(self, now, *, reservation=None):
        slot, next_slot = self.slots(now)
        focus = self.get("focus_until", 0)
        history = {
            (r["ref"], r["tier"]): r
            for r in self.db.execute(
                "SELECT ref,tier,state,at,channel,reason,token FROM claims JOIN deliveries USING(token,tier) JOIN cases ON ref=cases.id||'.'||cases.revision"
            )
            if r["token"] != reservation
        }
        items = []
        for row in self.db.execute(
            "SELECT * FROM cases WHERE json_extract(payload,'$.state') != 'resolved'"
        ):
            e = json.loads(row["payload"])
            if e["state"] == "resolved":
                continue
            due = e.get("expect_by", row["opened"])
            if now < due:
                continue
            ref = f"{row['id']}.{row['revision']}"
            from workflow import presentation

            is_return = e["source"] == "returns"
            info = handoff.present(self, ref, now) if is_return else presentation(self, row, e, now)
            trusted = self.cfg["sources"].get(e["source"], {})
            if info is None:
                # An unseen, expired wait is evidence of a gap, never a live approval request.
                expiry = e.get("expires", 0)
                if not (
                    trusted.get("recheck_missed")
                    and e["state"] == "needs_human"
                    and e.get("wait_code")
                    and not row["ack"]
                    and not row["answer"]
                    and expiry <= now < expiry + 43200
                    and expiry
                    and not e.get("choices")
                    and not e.get("latest")
                    and (ref, "urgent") not in history
                    and ((ref, "digest") not in history or history[ref, "digest"]["at"] >= expiry)
                ):
                    continue
                e.update(
                    title="上次等待已过期，状态未确认",
                    action="回原会话核实是否还需要你处理。",
                    impact="该提醒不代表审批仍有效。",
                    missed=True,
                )
                info = {"ongoing": False, "escalated": True}
            if e["source"] == "selection" and e.get("choices") == ["A", "B"]:
                notes = self.db.execute("SELECT a,b FROM comparisons WHERE ref=?", (ref,)).fetchone()
                if notes:
                    e["comparison"] = list(notes)
            # A verification failure after an answer is a new request to check
            # the result, not a reason to repeat the original deadline alert.
            followup = info.get("phase") == "uncertain" and row["answer"] is not None
            if followup or (info.get("phase") == "uncertain" and now >= e.get("expires", float("inf"))):
                e.pop("latest", None)
            latest = e.get("latest")
            prior = history.get((ref, "urgent"))
            # An existing Bark attempt still owns this version. Switching off new
            # sends must not suppress an independent, already configured Mac fallback.
            pending_bark = (
                prior is not None
                and prior["channel"] == "bark"
                and self.cfg["routes"].get("urgent") == "bark"
            )
            can_page = trusted.get("urgent") and (pending_bark or self.channel("urgent", now))
            urgent = latest is not None and latest <= now + 60 and can_page
            tier = None
            # A short-lived observation is not a deadline. Only explicit, authorized
            # deadlines which would miss the next useful digest bring a digest forward.
            timed = bool(latest and can_page)
            ahead = timed and latest <= next_slot + 900 and now >= max(row["opened"], due) + 120
            if info["ongoing"]:
                why = handoff.LABELS[info["phase"]] if is_return else "正在自动处理"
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
            elif is_return:
                tier, why = "digest", handoff.LABELS[info["phase"]]
            elif (
                "batch_after" in trusted
                and e.get("wait_code")
                and not e.get("missed")
                and now < max(row["opened"], due) + trusted["batch_after"]
            ):
                why = "等待原会话回应"
            elif ahead:
                tier, why = "digest", "等下次汇总将错过处理时间"
            elif info["escalated"] or (
                "batch_after" in trusted and now >= max(row["opened"], due) + trusted["batch_after"]
            ):
                tier, why = (
                    "digest",
                    "上次等待已过期，需核实"
                    if e.get("missed")
                    else "重复发生，转本人核实"
                    if info.get("reason_code") == "repeat"
                    else "自动处理未能确认结果"
                    if info["escalated"]
                    else "等待已超过观察期",
                )
            elif row["snooze"] or (max(due, row["opened"]) <= slot):
                tier, why = "digest", "已到汇总或约定提醒时间"
            else:
                why = "等待约定时间" if latest and latest < next_slot else "等下次汇总"
            if tier == "digest" and prior and not followup:
                why, tier = "已有紧急投递记录 " + prior["state"], None
            if (
                tier == "urgent"
                and prior
                and prior["channel"] == "bark"
                and self.cfg["routes"].get("fallback") == "mac"
                and prior["reason"] != "superseded"
                and (
                    prior["state"] == "failed"
                    or (prior["state"] == "unknown" and now >= prior["at"] + 60)
                )
            ):
                tier, why = "fallback", "Bark 拒绝" if prior["state"] == "failed" else "Bark 回执未确认"
            if tier and (ref, tier) in history:
                why, tier = "已有投递记录 " + history[ref, tier]["state"], None
            channel = self.channel(tier, now) if trusted else None
            if latest and not can_page:
                why += "，未开紧急通道"
            if tier and not channel and "仅收件箱" not in why:
                why += "，目的地未开启或绑定已变更，仅收件箱"
            items.append(
                dict(
                    e,
                    ref=ref,
                    seq=row["seq"],
                    reason=why,
                    priority=(
                        "P0"
                        if urgent
                        else "P1"
                        if timed or "batch_after" in trusted or info["escalated"]
                        else "P2"
                    ),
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
            key=lambda r: (
                r["ack"],
                r["snooze"] > now,
                r["priority"],
                bool(r.get("missed")),
                min(r.get("latest", float("inf")), r.get("expires", float("inf"))),
                r["opened"],
                r["ref"],
            ),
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
        handoff.log(
            self,
            ref,
            now,
            {"ack": "本人接手", "reply": "本人选择", "snooze": "推迟至", "retry": "请求重投"}.get(
                kind, "操作"
            ),
            str(value)
            if kind == "snooze"
            or (kind == "reply" and case["source"] == "selection" and value in ("A", "B"))
            else "",
        )
        if self.track and kind in ("ack", "reply", "snooze"):
            self.db.execute(
                "UPDATE ops_decisions SET acted=? WHERE ref=? AND acted IS NULL", (now, ref)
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

    def plan(self, now, *, reservation=None, refs=None):
        groups = {}
        for item in self.inbox(now, reservation=reservation):
            if refs is not None and item["ref"] not in refs:
                continue
            if item["tier"] and item["channel"]:
                groups.setdefault((item["tier"], item["channel"]), []).append(item)
        for (tier, channel), items in sorted(groups.items(), reverse=True):
            # Claim only what fits on the device. The next cycle picks up the rest.
            limit = {"feishu_card": 3, "feishu_reply": 5}.get(channel)
            more = max(0, len(items) - limit) if limit else 0
            items = items[:limit]
            batch_refs = [item["ref"] for item in items]
            names = list(dict.fromkeys(self.cfg["sources"][i["source"]]["label"] for i in items))
            title = ("现在需要你" if tier != "digest" else "待你处理") + f" · {len(items)} 项"
            body = "、".join(names[:3]) + "。在本机说“查看我的待办”或运行 attention inbox。"
            if channel == "bark" or tier == "fallback":
                labels = [self.cfg["sources"][i["source"]]["label"] + " " + i["ref"] for i in items[:3]]
                if tier == "fallback":
                    title = "紧急提醒 · Bark 未确认送达"
                has_chat = all(
                    i["source"] == "selection"
                    and self.cfg["sources"][i["source"]].get("allow_ab")
                    and i.get("comparison")
                    and self.db.execute(
                        """SELECT 1 FROM claims JOIN deliveries USING(token,tier)
                    WHERE ref=? AND tier='digest' AND channel IN ('feishu_card','feishu_reply') AND state='accepted' AND at>?""",
                        (i["ref"], now - 604800),
                    ).fetchone()
                    for i in items
                )
                body = "、".join(labels) + (
                    "。去飞书，按编号选版。" if has_chat else "。回电脑，打开本机收件箱查看。"
                )
                if channel == "bark":
                    title = f"已到处理时间 · {len(items)} 项"
            yield {
                "tier": tier,
                "channel": channel,
                "refs": batch_refs,
                "title": title,
                "body": body,
                "more": more,
            }

    def _send_notice(self, sender, batch, token, now):
        # Read a fresh snapshot after claiming. Do not hold a write lock over the network.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            refs = {row[0] for row in self.db.execute("SELECT ref FROM claims WHERE token=?", (token,))}
            fresh = next(
                (
                    b
                    for b in self.plan(now, reservation=token, refs=refs)
                    if b["tier"] == batch["tier"] and b["channel"] == batch["channel"]
                ),
                None,
            )
            active = set(fresh["refs"]) if fresh else set()
            self.db.executemany(
                "DELETE FROM claims WHERE ref=? AND token=?", [(ref, token) for ref in refs - active]
            )
        if not fresh:
            return {"state": "failed", "reason": "superseded"}
        batch.update(fresh)
        return sender(batch["channel"], token, batch["title"], batch["body"])

    def _send_active(self, fn, batch, token, now):
        items = [
            dict(e, tier=batch["tier"], more=batch.get("more", 0))
            for e in self.inbox(now)
            if e["ref"] in batch["refs"] and not e["ack"] and not e["ongoing"] and e["snooze"] <= now
        ]
        return fn(self, token, items, now) if items else {"state": "failed", "reason": "superseded"}

    def dispatch(self, now, sender, tiers=("urgent", "digest")):
        # Reserve one batch at a time. A crash after reservation leaves unknown, never an automatic replay.
        results = []
        base, started = now, time.monotonic()
        if "urgent" in tiers and self.cfg["routes"].get("fallback") and "fallback" not in tiers:
            pos = tiers.index("urgent") + 1
            tiers = (*tiers[:pos], "fallback", *tiers[pos:])
        for tier in tiers:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                now = base + int(time.monotonic() - started)
                rejected = set()
                automatic = (
                    tier == "digest"
                    and self.cfg["routes"].get(tier) == "feishu_reply"
                    and destinations.enabled(self, "feishu")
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
                            (SELECT token FROM deliveries WHERE state='failed' AND reason IN ('cards_offline','cards_preflight')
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
                for item in self.inbox(now):
                    if item["ref"] in batch["refs"]:
                        handoff.log(self, item["ref"], now, "触发原因", item["reason"])
                if self.track:
                    self.db.executemany(
                        "UPDATE ops_decisions SET attempted=1 WHERE ref=?",
                        [(ref,) for ref in batch["refs"]],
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
                    and result["reason"] in ("cards_offline", "cards_invalid", "cards_preflight")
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
                result = self._send_notice(sender, batch, token, base + int(time.monotonic() - started))
            with self.db:
                for claimed in self.db.execute(
                    "SELECT ref FROM claims WHERE token=?", (token,)
                ).fetchall():
                    handoff.log(
                        self,
                        claimed["ref"],
                        base + int(time.monotonic() - started),
                        "投递回执",
                        " / ".join((tier, batch["channel"], result["state"], result["reason"])),
                    )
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
