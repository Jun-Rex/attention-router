"""Private Feishu replies to one known outbound message, via the bound CLI only."""

import json
import re
import secrets

import cards

EVENT = "im.message.receive_v1"
HEARTBEAT = "feishu_reply_liveness"
SEEN = """CREATE TABLE IF NOT EXISTS reply_receipts (
    message_hash TEXT PRIMARY KEY, received INTEGER
)"""
COMMAND = re.compile(r"([1-5]?)[ \t]*([A-Ea-e]|接手|推迟)")


# Retire codes permanently so an old conversation can never address a new batch.
CODES = """CREATE TABLE IF NOT EXISTS reply_codes (
    code_hash TEXT PRIMARY KEY, message TEXT UNIQUE, sent INTEGER
)"""
SHORT = re.compile(r"#([2-9A-HJ-NP-Za-hj-np-z]{4})[ \t]+([1-5]?[ \t]*([A-Ea-e]|接手|推迟))")


def _random_code():
    return "".join(secrets.choice("23456789ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(4))


def _reserve(router, now):
    with router.db:
        router.db.execute(CODES)
        router.db.execute(
            "UPDATE reply_codes SET message=NULL WHERE sent<=? AND message IS NOT NULL",
            (now - cards.TTL,),
        )
        for _ in range(12):
            code = _random_code()
            if router.db.execute(
                "INSERT OR IGNORE INTO reply_codes(code_hash,sent) VALUES(?,?)",
                (cards._digest("short", code), now),
            ).rowcount:
                return code
    raise ValueError("短码分配失败")


def available(router, now):
    return cards.available(router, now, HEARTBEAT)


def _text(router, items, now, tag=None):
    urgent = any(i.get("tier") == "urgent" for i in items)
    more = max(len(items) - 5, items[0].get("more", 0))
    lines = [("请尽快处理" if urgent else "待你处理") + f" · {min(5, len(items))} 项"]
    bindings = []
    single = len(items) == 1
    for index, item in enumerate(items[:5], 1):
        source = router.cfg["sources"][item["source"]]
        public = source.get("card_public") is True
        heading = cards.heading(router, item, now)
        lines.append(f"\n{index}. {heading}")
        actions = []
        for pos, choice in enumerate(cards.choices_for(source, item)):
            actions.append((chr(65 + pos), choice, "reply", pos))
        if not actions or item["source"] == "selection":
            actions.append(("接手", "", "ack", None))
        if (
            not item.get("answer")
            and now + 1800 <= item.get("latest", float("inf"))
            and now + 1800 < item.get("expires", float("inf"))
        ):
            actions.append(("推迟", "", "snooze", None))
        commands = []
        for code, choice, operation, pos in actions:
            numbered = f"{index}{code}"
            for alias in [numbered, code] if single else [numbered]:
                bindings.append(
                    (
                        cards._digest("reply", alias),
                        item["ref"],
                        cards._snapshot(item, public),
                        operation,
                        pos,
                    )
                )
            label = code if single else (numbered if choice else f"{index} {code}")
            if choice:
                detail = item["comparison"][pos] if item["source"] == "selection" else choice
                lines.append(f"  {label} · {detail}" if detail != code else "  选 " + label)
            else:
                commands.append(label + ("（30 分钟）" if code == "推迟" else ""))
        if commands:
            lines.append("  " + "  /  ".join(commands))
    if more:
        lines.append(f"\n另有 {more} 项未展开，将分批提醒。")
    if tag:
        sample = (
            "A" if cards.choices_for(router.cfg["sources"][items[0]["source"]], items[0]) else "接手"
        )
        lines.append(
            f"\n请引用本条回复，或直接发 #{tag} {'' if single else '1'}{sample}。单独发指令无效。每次一项，接手会停止本次提醒。"
        )
    else:
        lines.append("\n用飞书“回复”这条消息，每次只发一个指令。")
    # Feishu interprets <at> markup even in plain text.
    return {"text": "\n".join(lines).replace("<", "＜").replace(">", "＞")}, bindings


def send_batch(router, token, items, now):
    tag = None

    def render(router, items, now):
        nonlocal tag
        tag = _reserve(router, now)
        return _text(router, items, now, tag)

    def bind(message):
        # Commit the code and all of its allowed actions in the same transaction.
        router.db.execute(
            "UPDATE reply_codes SET message=? WHERE code_hash=?", (message, cards._digest("short", tag))
        )

    return cards._send(router, token, items, now, "text", render, HEARTBEAT, bind)


def apply_event(router, payload, now):
    ignored = {"state": "ignored", "reason": "invalid_reply"}
    try:
        app, person = cards._owner()
        if (
            not isinstance(payload, dict)
            or payload.get("type") != EVENT
            or payload.get("app_id") != app
            or payload.get("message_type") != "text"
            or payload.get("chat_type") != "p2p"
            or payload.get("sender_type") != "user"
            or payload.get("sender_id") != person
            or payload.get("mentions")
            or payload.get("update_time")
        ):
            return ignored
        msg, original = payload["message_id"], payload.get("reply_to")
        stamp = payload.get("create_time")
        if not re.fullmatch("om_[A-Za-z0-9_-]+", msg) or not re.fullmatch("[0-9]{13}", stamp):
            return ignored
        raw = payload["content"]
        if not isinstance(raw, str) or len(raw) > 24:
            return ignored
        raw = raw.strip(" \t")
        short = None
        if original in (None, ""):
            short = SHORT.fullmatch(raw)
            if not short or payload.get("root_id") or payload.get("thread_id"):
                return ignored
            raw = short[2]
        elif not re.fullmatch("om_[A-Za-z0-9_-]+", original):
            return ignored
        code = COMMAND.fullmatch(raw)
        if not code:
            return ignored
        seen = cards._digest(app, msg)
        router.db.execute(cards.BUTTONS)
        router.db.execute(SEEN)
        if short:
            router.db.execute(CODES)
        with router.db:
            router.db.execute("BEGIN IMMEDIATE")
            if router.db.execute(
                "SELECT 1 FROM reply_receipts WHERE message_hash=?", (seen,)
            ).fetchone():
                return ignored
            if short:
                batch = router.db.execute(
                    "SELECT message FROM reply_codes WHERE code_hash=?",
                    (cards._digest("short", short[1].upper()),),
                ).fetchone()
                if not batch or not batch["message"]:
                    return ignored
                original = batch["message"]
            if msg == original:
                return ignored
            key = cards._digest(original, cards._digest("reply", code[1] + code[2].upper()))
            result = cards._apply_locked(
                router, key, app, person, original, payload["chat_id"], now, created=int(stamp) / 1000
            )
            if result["state"] == "recorded":
                router.db.execute("DELETE FROM reply_receipts WHERE received<=?", (now - cards.TTL,))
                router.db.execute("INSERT INTO reply_receipts VALUES(?,?)", (seen, now))
            return result
    except (KeyError, TypeError, ValueError, RecursionError):
        return ignored


def listen(router):
    _, person = cards._owner()
    # Drop unrelated messages before reading CLI stdout. The handler validates again.
    query = (
        'select(.sender_type=="user" and .sender_id=='
        + json.dumps(person)
        + ' and .chat_type=="p2p" and .message_type=="text" and '
        + '((.reply_to!=null and .reply_to!="") or ((.content // "") | test('
        + json.dumps(r"^[ \t]*" + SHORT.pattern + r"[ \t]*$")
        + "))))"
    )
    return cards._listen(router, EVENT, HEARTBEAT, apply_event, ["--jq", query])
