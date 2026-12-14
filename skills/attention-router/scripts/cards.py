"""Single-owner Feishu Card 2.0 adapter. Only accept events from the bound CLI."""

import hashlib
import json
import os
import queue
import re
import secrets
import sqlite3
import stat
import subprocess
import threading
import time
from uuid import UUID

EVENT = "card.action.trigger"
READY = f"[event] ready event_key={EVENT}"
TTL = 7 * 86400
BUTTONS = """CREATE TABLE IF NOT EXISTS card_buttons (
    key TEXT PRIMARY KEY, owner TEXT, message TEXT, chat TEXT, sent INTEGER,
    ref TEXT, snapshot TEXT, operation TEXT, position INTEGER
)"""


def _digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _owner():
    app = os.getenv("ATTENTION_FEISHU_APP_ID", "")
    person = os.getenv("ATTENTION_FEISHU_OPEN_ID", "")
    if not re.fullmatch(r"cli_[0-9A-Za-z_-]+", app) or not re.fullmatch(r"ou_[0-9A-Za-z_-]+", person):
        raise ValueError("未配置本人飞书应用和接收对象")
    return app, person


def _cli(app):
    cli = [
        os.getenv("ATTENTION_LARK_CLI", "lark-cli"),
        "--profile",
        os.getenv("ATTENTION_LARK_PROFILE") or app,
    ]
    check = subprocess.run(cli + ["whoami", "--as", "bot"], capture_output=True, timeout=6, check=False)
    if check.returncode:
        raise OSError("无法核实应用身份")
    identity = json.loads(check.stdout)
    if (
        not isinstance(identity, dict)
        or identity.get("appId") != app
        or identity.get("identity") != "bot"
        or identity.get("available") is not True
    ):
        raise ValueError("飞书应用或身份不匹配")
    return cli


def available(router, now, status_key="cards_liveness"):
    try:
        binding = _digest(*_owner())
    except ValueError:
        return False
    status = router.get(status_key, {})
    return (
        status.get("ready") is True
        and status.get("binding") == binding
        and 0 <= now - status["at"] <= 45
    )


BINDING = {
    "app_id": "ATTENTION_FEISHU_APP_ID",
    "open_id": "ATTENTION_FEISHU_OPEN_ID",
    "profile": "ATTENTION_LARK_PROFILE",
    "cli": "ATTENTION_LARK_CLI",
}


def _read_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise TypeError
    values = {env: data[k] for k, env in BINDING.items()}
    if not all(
        isinstance(v, str) and v.strip() and len(v) <= 1024 and v.isprintable() for v in values.values()
    ):
        raise ValueError
    return values


def bind_identity(router, path):
    """A broken optional binding must not stop local checks or use ambient credentials."""
    router.identity_file = path
    try:
        router.identity_values = _read_identity(path)
        if router.identity_values is not None:
            os.environ.update(router.identity_values)
            _owner()
        return True
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        for env in BINDING.values():
            os.environ.pop(env, None)
        router.identity_values = False
        return False


def binding_current(router):
    path = getattr(router, "identity_file", None)
    if path is None:
        return True
    try:
        return _read_identity(path) == router.identity_values
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        return False


def preflight(router, now):
    """Consume only an existing subscription. Never register or publish one."""
    binding = None
    try:
        app, person = _owner()
        binding = _digest(app, person)
        cli = _cli(app)
        proc = subprocess.run(
            [*cli, "event", "consume", EVENT, "--as", "bot", "--dry-run"],
            capture_output=True,
            timeout=20,
            check=False,
        )
        data = json.loads(proc.stdout)
        verdict = data["data"]["decision"]
        if (
            proc.returncode
            or data.get("ok") is not True
            or data.get("dry_run") is not True
            or verdict.get("event_key") != EVENT
        ):
            raise ValueError
        subscription = [
            v.get("status")
            for v in verdict["preconditions"]
            if v.get("name") == "console_event_published"
        ]
        state = (
            "ready" if verdict.get("status") == "ready" and subscription == ["ok"] else "unavailable"
        )
        if "blocked" in subscription:
            state = "not_subscribed"
    except (ValueError, KeyError, OSError, TypeError, AttributeError, subprocess.TimeoutExpired):
        state = "unavailable"
    with router.db:
        router.set("card_preflight", {"at": now, "state": state, "binding": binding})
    return state == "ready"


def preferred(router, now):
    if not available(router, now):
        return False
    stamp = router.get("card_preflight", {})
    return (
        stamp.get("state") == "ready"
        and stamp.get("binding") == _digest(*_owner())
        and 0 <= now - stamp.get("at", 0) < 900
    )


def refresh_subscription(router, now):
    """Run outside the reservation transaction, never on preview or a local-only route."""
    if (
        not router.cfg["prefer_cards"]
        or router.cfg["routes"].get("digest") != "feishu_reply"
        or not available(router, now)
    ):
        return
    stamp = router.get("card_preflight", {})
    age = now - stamp.get("at", 0)
    if (
        not 0 <= age < 720
        or stamp.get("binding") != _digest(*_owner())
        or (age >= 60 and any(v["tier"] == "digest" for v in router.plan(now)))
    ):
        preflight(router, now)


def choices_for(source, item):
    if item["source"] == "selection":
        if source.get("allow_ab") and item.get("choices") == ["A", "B"] and item.get("comparison"):
            return item["choices"]
        return []
    if source.get("card_public"):
        return item.get("choices", [])
    return []


def _snapshot(item, public):
    return _digest(
        item["ref"],
        item["snooze"],
        item.get("choices"),
        *([item["comparison"]] if item.get("comparison") else []),
        item.get("title") if public else None,
        public,
    )


def _text(content, **style):
    return {"tag": "plain_text", "content": content, **style}


def heading(router, item, now):
    from datetime import datetime

    from locator import kind_name

    source = router.cfg["sources"][item["source"]]

    def when(t):
        dt = datetime.fromtimestamp(t, router.cfg["tz"])
        return dt.strftime(
            "%H:%M"
            if dt.date() == datetime.fromtimestamp(now, router.cfg["tz"]).date()
            else "%m-%d %H:%M"
        )

    name = item["title"] if source.get("card_public") else source["label"]
    label = f"{name} · {item['ref']}"
    if item.get("wait_code"):
        app = "Codex" if item["source"] == "mac1" else "虚拟机"
        if item.get("missed"):
            return f"{app} · {item['wait_code'].upper()} · 上次等待已过期，回原会话核实"
        label = f"{app} · {item['wait_code'].upper()} · {kind_name(item)}，回原会话处理"
    if item.get("latest"):
        label += " · 最迟提醒 " + when(item["latest"])
    if item.get("expires"):
        label += " · " + when(item["expires"]) + " 失效"
    if item.get("phase") == "uncertain":
        label += "\n请回本机核对执行结果，系统没有自动重做。"
    elif item["source"] == "selection":
        if choices_for(source, item):
            label += "\n选定后在本机生成并核验定稿，不会发布。"
        else:
            label += "\n请在本机核对两版，再打开收件箱选版。"
    elif source.get("card_public") and item.get("choices") and item.get("recommend") in item["choices"]:
        label += "\n建议 " + item["recommend"]
    return label


def _card(router, items, now):
    """Only a local binding knows which operation a random button key denotes."""
    urgent = any(i.get("tier") == "urgent" for i in items)
    color = "orange" if urgent else "blue"
    more = max(len(items) - 3, items[0].get("more", 0))
    title = ("请尽快处理" if urgent else "待你处理") + f" · {min(3, len(items))} 项"
    blocks, bindings = [], []
    for item in items[:3]:
        source = router.cfg["sources"][item["source"]]
        public = source.get("card_public") is True
        caption = heading(router, item, now)
        fields = [
            {"tag": "div", "text": _text(caption, text_size="heading-4" if not blocks else "normal")}
        ]
        choices = choices_for(source, item)
        ab = item["source"] == "selection" and bool(choices)
        if ab:
            a, b = item["comparison"]
            fields.append(
                {
                    "tag": "collapsible_panel",
                    "expanded": True,
                    "header": {"title": _text("查看两版差异")},
                    "elements": [{"tag": "div", "text": _text(f"A · {a}\nB · {b}")}],
                }
            )
        options = [("选 " + label if ab else label, "reply", i) for i, label in enumerate(choices)]
        if not options or ab:
            options.append(("我已接手，停止提醒", "ack", None))
        if (
            not item.get("answer")
            and now + 1800 <= item.get("latest", float("inf"))
            and now + 1800 < item.get("expires", float("inf"))
        ):
            options.append(("30 分钟后再提醒", "snooze", None))
        for label, operation, position in options:
            nonce = secrets.token_hex(16)
            fields.append(
                {
                    "tag": "button",
                    "width": "fill",
                    "type": "default" if bindings or operation == "reply" else "primary_filled",
                    "text": _text(label),
                    "behaviors": [{"type": "callback", "value": {"attention": nonce}}],
                }
            )
            bindings.append((_digest(nonce), item["ref"], _snapshot(item, public), operation, position))
        blocks.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "background_style": color + "-50",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "padding": "12px",
                        "elements": fields,
                    }
                ],
            }
        )
    note = (
        f"另有 {more} 项未展开，将分批提醒。" if more else ""
    ) + "接手后本次不再提醒，仍需在原任务完成处理。"
    blocks.append({"tag": "div", "text": _text(note, text_size="notation", text_color="grey")})
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "enable_forward": False,
            "summary": {"content": title},
        },
        "header": {
            "title": _text(title),
            "template": color,
            "icon": {"tag": "standard_icon", "token": "todo_colorful"},
        },
        "body": {"direction": "vertical", "vertical_spacing": "medium", "elements": blocks},
    }, bindings


def _send_args(cli, person, token, msg_type="interactive"):
    return [
        *cli,
        "im",
        "+messages-send",
        "--as",
        "bot",
        "--user-id",
        person,
        "--msg-type",
        msg_type,
        "--idempotency-key",
        token,
        "--content",
        "-",
        "--format",
        "json",
    ]


def send_card(router, token, items, now):
    return _send(router, token, items, now, "interactive", _card, "cards_liveness")


def _send(router, token, items, now, msg_type, render, status_key, bind=None):
    import destinations

    if not destinations.enabled(router, "feishu"):
        return {"state": "failed", "reason": "destination_off"}
    if not binding_current(router):
        return {"state": "failed", "reason": "binding_changed"}
    if not available(router, now, status_key):
        return {"state": "failed", "reason": "cards_offline"}
    try:
        if str(UUID(token)) != token or not items:
            raise ValueError
        app, person = _owner()
        try:
            cli = _cli(app)
        except (OSError, subprocess.TimeoutExpired):
            return {"state": "failed", "reason": "cards_preflight"}
        content, buttons = render(router, items, now)
        router.db.execute(BUTTONS)
    except (KeyError, ValueError, TypeError, OSError, subprocess.TimeoutExpired, sqlite3.Error):
        return {"state": "failed", "reason": "cards_config"}
    unknown = {"state": "unknown", "reason": "card_unconfirmed"}
    try:
        result = subprocess.run(
            _send_args(cli, person, token, msg_type),
            input=json.dumps(content, ensure_ascii=False).encode(),
            timeout=12,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            # Distinguish a confirmed precondition failure from a possibly delivered message.
            error = json.loads(result.stderr)
            if (
                isinstance(error, dict)
                and error.get("ok") is False
                and isinstance(error.get("error"), dict)
                and error["error"].get("type")
                in {"validation", "authorization", "authentication", "configuration"}
            ):
                return {
                    "state": "failed",
                    "reason": "cards_invalid"
                    if error["error"]["type"] == "validation"
                    else "cards_rejected",
                }
            return unknown
        response = json.loads(result.stdout)
        if response["identity"] != "bot" or response["ok"] is not True:
            return unknown
        msg, chat = response["data"]["message_id"], response["data"]["chat_id"]
        if not re.fullmatch("om_[A-Za-z0-9_-]+", msg) or not re.fullmatch("oc_[A-Za-z0-9_-]+", chat):
            return unknown
        if msg_type == "text":
            # Command codes can repeat across digests. Bind each to its own acknowledged message.
            buttons = [(_digest(msg, key), *rest) for key, *rest in buttons]
        with router.db:
            router.db.execute("DELETE FROM card_buttons WHERE sent<=?", (now - TTL,))
            if bind:
                bind(msg)
            if router.cfg.get("sync_feedback"):
                import feedback

                feedback.remember(router, msg, msg_type, items, content, now, _digest(app, person))
            router.db.executemany("DELETE FROM card_buttons WHERE ref=?", [(i["ref"],) for i in items])
            router.db.executemany(
                "INSERT INTO card_buttons VALUES(?,?,?,?,?,?,?,?,?)",
                [(key, _digest(app, person), msg, chat, now, *rest) for key, *rest in buttons],
            )
        return {"state": "accepted", "reason": "ok", "receipt": msg}
    except (KeyError, ValueError, TypeError, OSError, subprocess.TimeoutExpired, sqlite3.Error):
        return unknown


def apply_event(router, payload, now):
    """For a normalized, trusted CLI stream; never expose as a bare webhook."""
    ignored = {"state": "ignored", "reason": "invalid_callback"}
    try:
        app, person = _owner()
        if (
            not isinstance(payload, dict)
            or payload.get("type") != EVENT
            or payload.get("app_id") != app
            or payload.get("operator_id") != person
            or payload.get("host") != "im_message"
            or payload.get("action_tag") != "button"
            or payload.get("form_value")
            or not payload.get("event_id")
        ):
            return ignored
        value = payload["action_value"]
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict) or not re.fullmatch("[0-9a-f]{32}", value.get("attention", "")):
            return ignored
        router.db.execute(BUTTONS)
        with router.db:
            router.db.execute("BEGIN IMMEDIATE")
            return _apply_locked(
                router,
                _digest(value["attention"]),
                app,
                person,
                payload["message_id"],
                payload["chat_id"],
                now,
            )
    except (KeyError, TypeError, ValueError, RecursionError):
        return ignored


def _apply_locked(router, key, app, person, message, chat, now, *, created=None):
    ignored = {"state": "ignored", "reason": "invalid_callback"}
    row = router.db.execute("SELECT * FROM card_buttons WHERE key=?", (key,)).fetchone()
    if (
        not row
        or row["owner"] != _digest(app, person)
        or row["message"] != message
        or row["chat"] != chat
        or not 0 <= now - row["sent"] < TTL
        or (created is not None and not row["sent"] - 5 <= created <= now + 5)
    ):
        return ignored
    item = next((i for i in router.inbox(now) if i["ref"] == row["ref"]), None)
    if not item or item["ack"] or item["snooze"] > now:
        return ignored
    public = router.cfg["sources"][item["source"]].get("card_public") is True
    if row["snapshot"] != _snapshot(item, public):
        return ignored
    arg = None
    if row["operation"] == "reply":
        options = choices_for(router.cfg["sources"][item["source"]], item)
        if not options or not 0 <= row["position"] < len(options):
            return ignored
        arg = options[row["position"]]
    elif row["operation"] == "snooze":
        arg = now + 1800
    router._act_locked(row["ref"], row["operation"], now, arg)
    router.db.execute("DELETE FROM card_buttons WHERE ref=?", (row["ref"],))
    return {"state": "recorded", "reason": row["operation"]}


def listen(router):
    return _listen(router, EVENT, "cards_liveness", apply_event)


_PENDING_LIMIT = 32
_BINDING_WINDOW = 20
_RECHECK_SECONDS = 0.5


def _binding_pending(router, event_key, event, app, person, now):
    """A receipt may still be in flight when the owner's command arrives."""
    if event.get("app_id") != app or event.get("type") != event_key:
        return False
    channel = "feishu_card" if event_key == EVENT else "feishu_reply"
    # The two CLI calls time out after 6s and 12s. An abandoned reservation
    # must not hold up the listener after that window.
    sending = router.db.execute(
        """SELECT at FROM deliveries WHERE channel=? AND state='unknown'
           AND reason='reserved' AND at BETWEEN ? AND ?""",
        (channel, now - _BINDING_WINDOW, now),
    ).fetchall()
    if not sending:
        return False
    try:
        if not re.fullmatch("oc_[A-Za-z0-9_-]+", event["chat_id"]) or not re.fullmatch(
            "om_[A-Za-z0-9_-]+", event["message_id"]
        ):
            return False
        latest = max(r["at"] for r in sending)
        fields = {name: event[name] for name in ("app_id", "type", "chat_id", "message_id")}
        if event_key == EVENT:
            if not (
                event["operator_id"] == person
                and event["host"] == "im_message"
                and event["action_tag"] == "button"
                and not event.get("form_value")
                and isinstance(event.get("event_id"), str)
                and event["event_id"]
            ):
                return False
            value = event["action_value"]
            nonce = (json.loads(value) if isinstance(value, str) else value)["attention"]
            if not re.fullmatch("[0-9a-f]{32}", nonce):
                return False
            for name in ("operator_id", "host", "action_tag", "event_id"):
                fields[name] = event[name]
            fields["action_value"] = json.dumps({"attention": nonce})
            return latest, fields, None, None
        import feishu_reply

        text = event["content"]
        if (
            event_key != feishu_reply.EVENT
            or event["sender_id"] != person
            or event["sender_type"] != "user"
            or event["message_type"] != "text"
            or event["chat_type"] != "p2p"
            or event.get("mentions")
            or event.get("update_time")
            or not isinstance(text, str)
            or len(text) > 24
            or not re.fullmatch("[0-9]{13}", event["create_time"])
        ):
            return False
        created = int(event["create_time"]) / 1000
        eligible = [r["at"] for r in sending if r["at"] - 5 <= created <= now + 5]
        if not eligible:
            return False
        latest = max(eligible)
        for name in ("sender_id", "sender_type", "message_type", "chat_type", "create_time"):
            fields[name] = event[name]
        text = text.strip(" \t")
        tag = None
        if event.get("reply_to") not in (None, ""):
            if not re.fullmatch("om_[A-Za-z0-9_-]+", event["reply_to"]):
                return False
            fields["reply_to"] = event["reply_to"]
        else:
            short = feishu_reply.SHORT.fullmatch(text)
            if not short or event.get("root_id") or event.get("thread_id"):
                return False
            tag, text = short[1].upper(), short[2]
            batch = router.db.execute(
                "SELECT sent FROM reply_codes WHERE code_hash=? AND message IS NULL",
                (_digest("short", tag),),
            ).fetchone()
            if not batch or batch["sent"] not in eligible:
                return False
            latest = batch["sent"]
        command = feishu_reply.COMMAND.fullmatch(text)
        if not command:
            return False
        return latest, fields, tag, command[1] + command[2].upper()
    except (KeyError, TypeError, ValueError, RecursionError, sqlite3.OperationalError):
        return False


def _receive(router, event_key, event, app, person, handler, waiting=None):
    """Attempt once. Only hold validated, parsed commands in listener memory."""
    from pathlib import Path

    from router import configure

    if not binding_current(router):
        return {"state": "ignored", "reason": "binding_changed"}
    event.setdefault("app_id", app)
    path = getattr(router, "config_path", None)
    if path:
        try:
            router.cfg = configure(json.loads(Path(path).read_bytes()))
        except (OSError, ValueError, TypeError, LookupError, RecursionError):
            return {"state": "ignored", "reason": "invalid_config"}
    now = int(time.time())
    # Snapshot before applying. A concurrent commit cannot race the final check.
    candidate = waiting is not None and _binding_pending(router, event_key, event, app, person, now)
    result = handler(router, event, now)
    if (
        (not candidate or result["state"] != "ignored")
        and event.get("app_id") == app
        and (event.get("sender_id") == person or event.get("operator_id") == person)
    ):
        with router.db:
            router.db.execute("BEGIN IMMEDIATE")
            counts = router.get("callbacks", {})
            field = event_key + "." + result["state"]
            counts[field] = counts.get(field, 0) + 1
            counts["last_at"] = now
            router.set("callbacks", counts)
        if result["state"] == "recorded" and router.cfg.get("sync_feedback"):
            import feedback

            feedback.sync(router, now, limit=1, ref_event=event)
    if candidate and result["state"] == "ignored" and len(waiting) < _PENDING_LIMIT:
        sent, fields, tag, command = candidate
        key = fields["event_id"] if event_key == EVENT else fields["message_id"]
        deadline = time.monotonic() + _BINDING_WINDOW - (now - sent)
        waiting.setdefault(key, (deadline, fields, tag, command))
    return result


def _recheck(router, event_key, app, person, handler, waiting):
    """Poll without holding a DB transaction or blocking subsequent events."""
    for key, (deadline, fields, tag, command) in list(waiting.items()):
        event = dict(fields)
        if command:
            event["content"] = f"#{tag} {command}" if tag else command
        if time.monotonic() < deadline and _binding_pending(
            router, event_key, event, app, person, int(time.time())
        ):
            # Buttons are committed just before the delivery status changes.
            original = fields["message_id"] if event_key == EVENT else fields.get("reply_to")
            if (
                not original
                or not router.db.execute(
                    "SELECT 1 FROM card_buttons WHERE message=? LIMIT 1", (original,)
                ).fetchone()
            ):
                continue
        del waiting[key]
        _receive(router, event_key, event, app, person, handler)


def _listen(router, event_key, status_key, handler, extra=()):
    """Keep the CLI's stdin open. Neither raw event data nor CLI stderr is logged."""
    app, person = _owner()
    cli = _cli(app)
    lines = queue.Queue(maxsize=100)
    ready = threading.Event()

    def stderr(pipe):
        for line in pipe:
            if line.decode(errors="replace").strip() == f"[event] ready event_key={event_key}":
                ready.set()
        lines.put(None)

    def stdout(pipe):
        for line in pipe:
            lines.put(line)
        lines.put(None)

    def heartbeat(ready):
        with router.db:
            router.set(
                status_key,
                {"ready": ready, "at": int(time.time()), "binding": _digest(app, person)},
            )

    with subprocess.Popen(
        [*cli, "event", "consume", event_key, "--as", "bot", *extra],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        threading.Thread(target=stderr, args=(process.stderr,), daemon=True).start()
        start = time.monotonic()
        try:
            while not ready.wait(0.2):
                if process.poll() is not None or time.monotonic() - start >= 30:
                    return 1
            heartbeat(True)
            threading.Thread(target=stdout, args=(process.stdout,), daemon=True).start()
            last = time.monotonic()
            waiting = {}
            next_check = last
            connected = True
            while connected or waiting:
                if connected and time.monotonic() - last >= 15:
                    if not binding_current(router):
                        return 1
                    heartbeat(True)
                    last = time.monotonic()
                if waiting and time.monotonic() >= next_check:
                    _recheck(router, event_key, app, person, handler, waiting)
                    next_check = time.monotonic() + _RECHECK_SECONDS
                if not connected and not waiting:
                    break
                timeout = min(5, max(0.01, last + 15 - time.monotonic())) if connected else 5
                if waiting:
                    timeout = min(timeout, max(0.01, next_check - time.monotonic()))
                try:
                    line = lines.get(timeout=timeout)
                except queue.Empty:
                    continue
                if line is None:
                    if connected:
                        connected = False
                        heartbeat(False)
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict):
                    # The CLI's flattened output omits app_id; pin it to the verified WS app.
                    _receive(router, event_key, event, app, person, handler, waiting)
        finally:
            if process.poll() is None:
                process.terminate()
            if ready.is_set():
                heartbeat(False)
    return 1
