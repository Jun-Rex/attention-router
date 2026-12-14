#!/usr/bin/env python3
"""Single-owner event intake, inbox and delivery. No listener or cloud dependency."""

import argparse
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from channels import send
from console_source import collect
from router import Router, configure, require, short
from workflow import process


def deliver(channel, token, title, body):
    if channel != "mac":
        return send(channel, token, title, body)
    script = """on run params
        display notification (item 2 of params) with title (item 1 of params)
    end run"""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", script, "--", title, body],
            capture_output=True,
            timeout=6,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"state": "unknown", "reason": "mac_timeout"}
    except OSError:
        return {"state": "failed", "reason": "mac_unavailable"}
    return (
        {"state": "accepted", "reason": "submitted"}
        if not result.returncode
        else {"state": "failed", "reason": "mac_error"}
    )


def output(data):
    print(json.dumps(data, ensure_ascii=False))


def parse():
    p = argparse.ArgumentParser(description="个人通知中心。默认查看待处理事项。")
    p.add_argument("--home", type=Path, help="独立配置和状态目录，适合离线测试")
    commands = p.add_subparsers(dest="op")
    inbox = commands.add_parser("inbox", help="查看仍需行动的事项")
    inbox.add_argument("--json", action="store_true")
    commands.add_parser("review", help="逐条接手、推迟或直接选择，回车保留原状")
    commands.add_parser("listen-replies", help="监听本人引用回复或批次短码指令")
    cmd = commands.add_parser("listen-cards", help="使用已绑定的飞书应用接收本人卡片选择")
    cmd.add_argument("--if-subscribed", action="store_true", help="仅在飞书后台确认回调已订阅时启动")
    commands.add_parser("process", help="执行待处理的已登记本机流程，不调用通知渠道")
    cmd = commands.add_parser("history", help="查看执行记录与结果")
    cmd.add_argument("ref", nargs="?")
    cmd = commands.add_parser("select", help="登记本地 A/B 文件决策，选择后生成新文件")
    cmd.add_argument("--title", required=True)
    cmd.add_argument("--a", required=True, type=Path)
    cmd.add_argument("--b", required=True, type=Path)
    cmd.add_argument("--dest", required=True, type=Path)
    cmd.add_argument("--latest", type=int, help="最迟提醒的 Unix 秒")
    commands.add_parser("status", help="检查覆盖、路由、投递与最后一次运行")
    commands.add_parser("emit", help="从标准输入接收 JSON Lines").add_argument(
        "--source", help="桥接外部输入时强制核对已绑定的来源"
    )
    for name, msg in [("cycle", "先采集来源，再计算本轮提醒"), ("dispatch", "只计算本轮提醒")]:
        cmd = commands.add_parser(name, help=msg)
        cmd.add_argument("--send", action="store_true", help="真实投递到已配置的目标")
    for name, msg in [
        ("ack", "已接手，不再提醒"),
        ("retry", "仅释放明确失败的投递"),
        ("snooze", "指定分钟后再提醒"),
        ("reply", "回答当前选项，已绑定的任务将续办"),
    ]:
        cmd = commands.add_parser(name, help=msg)
        cmd.add_argument("ref", help="收件箱中的编号和版本，例 3.1")
        if name == "snooze":
            cmd.add_argument("minutes", type=int)
        elif name == "reply":
            cmd.add_argument("choice")
    commands.add_parser("focus", help="普通提醒暂停多少分钟，用 0 解除").add_argument(
        "minutes", type=int
    )
    cmd = commands.add_parser("run", help="跟踪一条本机命令，正常结束保持安静")
    cmd.add_argument("--title", required=True)
    cmd.add_argument("--minutes", type=int, required=True, help="含宽限的预期耗时")
    cmd.add_argument("command", nargs=argparse.REMAINDER, help="-- 可执行文件 参数")
    return p.parse_args()


def show(rows, cfg, now):
    def fmt(t):
        return dt.datetime.fromtimestamp(t, cfg["tz"]).strftime("%m-%d %H:%M")

    if not rows:
        print("目前没有需要你接手的事项。用 attention status 查看覆盖范围。")
    for e in rows:
        status = "超时未回报 · " if e["state"] == "watch" else ""
        print(f"[{e['ref']}] {status}{e['title']}  ·  {e['reason']}")
        print(f"  {e['action']}  {e['impact']}")
        details = [e["source"] + "/" + e["key"]]
        if e["snooze"] > now:
            details.append("推迟至 " + fmt(e["snooze"]))
        if e.get("occurrences", 0) > 1:
            details.append(f"24 小时内第 {e['occurrences']} 次")
        if e.get("latest"):
            details.append("最迟提醒 " + fmt(e["latest"]))
        if e.get("expires"):
            details.append("失效 " + fmt(e["expires"]))
        if e.get("choices"):
            details.append(" / ".join(e["choices"]))
            if e.get("recommend"):
                details.append("建议 " + e["recommend"])
        if e.get("answer"):
            details.append("已选 " + e["answer"])
        print("  " + " · ".join(details))


def run_job(router, args, now, mask):
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    require(
        cmd and 0 < args.minutes <= 525600 and short(args.title), "请提供标题、分钟数和要执行的命令"
    )
    base = {"source": "jobs", "key": uuid.uuid4().hex[:16]}
    router.ingest(
        [
            dict(
                base,
                seq=1,
                state="watch",
                title=args.title,
                expect_by=now + args.minutes * 60,
                action="先核对原任务是否仍在运行。",
                impact="已超过预期回报时间，结果未知。",
            )
        ],
        now,
    )
    try:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("ATTENTION_BARK_", "ATTENTION_FEISHU_"))
        }
        if os.name == "posix":
            rc = subprocess.run(cmd, env=env, umask=mask, check=False).returncode
        else:
            rc = subprocess.run(cmd, env=env, check=False).returncode
    except OSError:
        rc = 127
    except KeyboardInterrupt:
        rc = 130
    event = dict(base, seq=2, state="resolved")
    if rc:
        event.update(
            state="blocked" if "jobs" in router.cfg["flows"] else "needs_human",
            title=args.title,
            action="检查原任务的退出记录和已产生的结果，再决定是否重试。",
            impact=f"命令退出码 {rc}，交付未确认。",
        )
    router.ingest([event], int(time.time()))
    return rc if rc >= 0 else 128 - rc


def review(r, home):
    now = int(time.time())
    rows = r.inbox(now)
    active = [
        i
        for i in rows
        if not i["ongoing"] and not i.get("answer") and not i["ack"] and not i["snooze"] > now
    ]
    if not active or not sys.stdin.isatty():
        show(rows, r.cfg, now)
        return
    for item in active:
        show([item], r.cfg, now)
        choices = item.get("choices", [])
        options = [(str(i), label, "reply", label) for i, label in enumerate(choices, 1)]
        options.append(("a", "我来处理", "ack", None))
        if now + 1800 < min(item.get("latest", float("inf")), item.get("expires", float("inf"))):
            options.append(("s", "30 分钟后", "snooze", None))
        try:
            pick = input(
                "   ".join(f"[{key}] {label}" for key, label, _, _ in options) + "   [回车] 跳过  "
            ).strip()
        except (KeyboardInterrupt, EOFError):
            break
        selected = next((o for o in options if pick == o[0]), None)
        if not selected:
            continue
        _, _, kind, value = selected
        now = int(time.time())
        ref = item["ref"]
        r.act(ref, kind, now, now + 1800 if kind == "snooze" else value)
        if kind == "reply":
            process(r, home, only=ref)
            row = r.db.execute("SELECT phase FROM flows WHERE ref=?", (ref,)).fetchone()
            if row and row[0] == "done":
                print("原任务已执行并通过核验。")
            elif row and row[0] == "uncertain":
                print("还不能确认结果，请核对原任务。")
            else:
                print("已记录选择，等待原任务确认。")
        else:
            print("已接手。" if kind == "ack" else "已推迟。")


def main():
    mask = os.umask(0o077)
    args = parse()
    home = (
        (args.home or Path(os.environ.get("ATTENTION_HOME") or "~/.local/state/attention-router"))
        .expanduser()
        .absolute()
    )
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = home / "config.json"
    cfg = configure(json.loads(config.read_text(encoding="utf-8")) if config.exists() else {})
    r = Router(home / "inbox.sqlite3", cfg)
    r.config_path = config
    now = int(time.time())
    if args.op in ("listen-replies", "listen-cards", "status", "cycle", "dispatch"):
        from cards import bind_identity

        bound = bind_identity(r, home / "feishu.json")
        if not bound and args.op.startswith("listen-"):
            raise ValueError("请检查本人飞书绑定和文件权限")
    if cfg["bark_config"]:
        os.environ["ATTENTION_BARK_CONFIG"] = cfg["bark_config"]
    if args.op == "review":
        return review(r, home)
    if args.op == "listen-replies":
        from feishu_reply import listen

        return listen(r)
    if args.op == "listen-cards":
        from cards import listen, preflight

        if args.if_subscribed and not preflight(r, now):
            return 0

        return listen(r)
    if args.op == "history":
        out = [
            dict(row)
            for row in r.db.execute(
                """SELECT ref,at,stage,worker,result FROM attempts
          WHERE ? IS NULL OR ref=? ORDER BY rowid DESC LIMIT 50""",
                (args.ref, args.ref),
            )
        ]
        output(out)
    elif args.op == "process":
        output(process(r, home))
    elif args.op == "select":
        from selection import register

        require(
            cfg["flows"].get("selection", {}).get("resume") == "select_file"
            and cfg["flows"]["selection"].get("verify") == "select_file",
            "请先绑定选片续办和核验器",
        )
        event = register(home, args.a, args.b, args.dest, args.title, args.latest)
        r.ingest([event], now)
        row = next(i for i in r.inbox(now) if i["key"] == event["key"])
        process(r, home, only=row["ref"])
        output({"ref": row["ref"], "title": row["title"], "choices": row["choices"]})
    elif args.op == "emit":
        events = [json.loads(line) for line in sys.stdin if line.strip()]
        if args.source is not None:
            require(
                all(isinstance(e, dict) and e.get("source") == args.source for e in events),
                "事件不属于该桥接来源",
            )
        output(r.ingest(events, now) if events else {"skipped": True})
    elif args.op == "run":
        return run_job(r, args, now, mask)
    elif args.op in ("ack", "snooze", "reply", "retry"):
        r.act(
            args.ref,
            args.op,
            now,
            now + args.minutes * 60 if args.op == "snooze" else getattr(args, "choice", None),
        )
        result = {"ref": args.ref, "recorded": args.op}
        if args.op == "reply":
            # Run just this locally authorised continuation. Independent tasks use the scheduler.
            result["steps"] = process(r, home, only=args.ref)
        output(result)
    elif args.op == "focus":
        require(0 <= args.minutes <= 525600, "请输入有效分钟数")
        with r.db:
            r.set("focus_until", now + args.minutes * 60 if args.minutes else 0)
        output({"minutes": args.minutes})
    elif args.op == "status":
        rows = r.inbox(now)
        cycle = r.get("cycle")
        from cards import available
        from feishu_reply import available as replies_available

        try:
            guard = json.loads((home / "guard.json").read_bytes())
        except (OSError, ValueError):
            guard = None
        deliveries = [
            dict(v)
            for v in r.db.execute(
                "SELECT at,channel,tier,state,reason FROM deliveries ORDER BY rowid DESC LIMIT 10"
            )
        ]
        watches = sum(
            1
            for (x,) in r.db.execute("SELECT payload FROM cases")
            if json.loads(x).get("expect_by", 0) > now
        )
        output(
            {
                "open": len(rows),
                "unclaimed": sum(not i["ack"] and not i["ongoing"] for i in rows),
                "processing": sum(i["ongoing"] for i in rows),
                "flows": list(cfg["flows"]),
                "spools": r.get("spools", {}),
                "card_listener": available(r, now),
                "feishu_binding_valid": bound,
                "card_preflight": {
                    k: v for k, v in r.get("card_preflight", {}).items() if k in ("at", "state")
                },
                "digest_channel": r.channel("digest", now),
                "reply_listener": replies_available(r, now),
                "guard": guard,
                "watching": watches,
                "cycle": cycle,
                "cycle_age_s": (now - cycle["at"] if cycle else None),
                "console": r.get("console") if cfg["console"] else None,
                "sources": list(cfg["sources"]),
                "routes": cfg["routes"],
                "timezone": cfg["timezone"],
                "windows": cfg["windows"],
                "focus_until": r.get("focus_until"),
                "deliveries": deliveries,
            }
        )
    elif args.op in ("cycle", "dispatch"):
        stats = {}
        if args.op == "cycle" and cfg["console"]:
            src = cfg["console"]
            ev, stats = collect(Path(src["path"]).expanduser(), now, src.get("expected"))
            if "console" in cfg["flows"]:
                for item in ev:
                    if item["source"] == "console" and item["state"] == "needs_human":
                        item["state"] = "blocked"
            r.ingest(ev, now, stats)
        steps = []
        early = []
        if args.op == "cycle":
            if cfg["spools"]:
                from spool import read_bounded

                snapshots = {}
                for source, path in cfg["spools"].items():
                    items, counts = read_bounded(path, source, now)
                    snapshots[source] = counts
                    health = {
                        "source": "coverage",
                        "key": "bridge-" + source,
                        "seq": now,
                        "state": "resolved",
                    }
                    if counts["status"] != "ok":
                        health.update(
                            state="needs_human",
                            title="虚拟机状态无法核实",
                            action="检查原有共享通道及来宾状态。",
                            impact="无法确认是否有正在等待的任务。",
                        )
                    r.ingest(items + [health], now)
                with r.db:
                    r.set("spools", snapshots)
            if args.send:
                # Dispatch due urgent items before slow workers. Recheck the remaining batches afterwards.
                now = int(time.time())
                early = r.dispatch(now, deliver, tiers=("urgent",))
                steps = process(r, home)
        now = int(time.time())
        if args.send:
            from cards import refresh_subscription

            refresh_subscription(r, now)
            now = int(time.time())
        sent = early + r.dispatch(now, deliver) if args.send else None
        if args.op == "cycle":
            with r.db:
                r.set("cycle", {"at": now, "send": args.send})
        output(
            {
                "console": stats,
                "steps": steps,
                "sent": sent,
                "preview": [] if args.send else list(r.plan(now)),
            }
        )
        if sent and any(v["state"] != "accepted" for v in sent):
            return 1
    elif getattr(args, "json", False):
        output(r.inbox(now))
    else:
        show(r.inbox(now), cfg, now)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error, TypeError, ZoneInfoNotFoundError) as error:
        print(
            str(error) if type(error) is ValueError else "检查本地输入或配置 · " + type(error).__name__,
            file=sys.stderr,
        )
        sys.exit(2)
