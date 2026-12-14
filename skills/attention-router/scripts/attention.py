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

import destinations
import handoff
from channels import bark_ready, send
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
    cmd.add_argument("--share-a", help="允许在飞书展示的 A 版差异，不要含文件名或隐私")
    cmd.add_argument("--share-b", help="允许在飞书展示的 B 版差异，与 --share-a 一同使用")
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
    cmd.add_argument("--latest", type=int, help="最迟提醒的 Unix 秒，不早于预期回报时间")
    cmd.add_argument("command", nargs=argparse.REMAINDER, help="-- 可执行文件 参数")
    cmd = commands.add_parser("recommend", help="离线检查项目入口，推荐规则，不写配置")
    cmd.add_argument("path", type=Path, nargs="?", default=Path.cwd())
    cmd.add_argument("--json", action="store_true")
    cmd = commands.add_parser("why", help="解释一次提醒的依据、动作与回执")
    cmd.add_argument("ref")
    cmd.add_argument("--json", action="store_true")
    cmd = commands.add_parser("destination", help="查看或独立开关一个本机收件目标")
    cmd.add_argument("name", nargs="?", choices=destinations.NAMES)
    cmd.add_argument("mode", nargs="?", choices=("on", "off"))
    cmd = commands.add_parser("return", help="把一次交付退回原执行者，按轮次去重")
    cmd.add_argument("key")
    cmd.add_argument("--round", type=int, required=True)
    cmd.add_argument("--owner", required=True)
    cmd.add_argument("--reason", required=True)
    cmd.add_argument("--wait", type=int, default=1800, help="本轮总等待上限，秒")
    cmd.add_argument("--latest", type=int, help="最迟提醒的 Unix 秒")
    cmd.add_argument("--human", action="store_true", help="需要本人决定，跳过执行者等待")
    cmd.add_argument("--reviewer", help="不同于原执行者的只读复核者")
    cmd.add_argument("--proof", help="可信来源指定的本地待验收文件")
    cmd.add_argument("--sha256", help="事先确认的正确内容摘要")
    commands.add_parser("queue", help="执行者拉取分配给自己的任务").add_argument("agent")
    cmd = commands.add_parser("next", help="等待并原子领取一个已分配的任务")
    cmd.add_argument("agent")
    cmd.add_argument("--wait", type=int, default=0, help="最多等待 300 秒")
    for name in ("take", "report", "confirm"):
        cmd = commands.add_parser(
            name,
            help={
                "take": "领取退回任务",
                "report": "按角色回报进展",
                "confirm": "原系统已核验本轮结果",
            }[name],
        )
        cmd.add_argument("ref")
        if name != "confirm":
            cmd.add_argument("--agent", required=True)
        if name == "report":
            cmd.add_argument("result", choices=("ready", "verified", "blocked"))
    return p.parse_args()


def show(rows, cfg, now):
    def fmt(t):
        return dt.datetime.fromtimestamp(t, cfg["tz"]).strftime("%m-%d %H:%M")

    if not rows:
        print("目前没有需要你接手的事项。用 attention status 查看覆盖范围。")
    for e in rows:
        status = "超时未回报 · " if e["state"] == "watch" else ""
        print(f"[{e['ref']}] {e['priority']} · {status}{e['title']}  ·  {e['reason']}")
        print(f"  {e['action']}  {e['impact']}")
        details = []
        if e.get("handoff_until") and e["ongoing"]:
            details.append("下一次检查 " + fmt(e["handoff_until"]))
        if e.get("wait_code"):
            from locator import kind_name, local_hint

            details.append(kind_name(e) + " · " + local_hint(e))
        if e.get("comparison"):
            print("  A · " + e["comparison"][0] + "    B · " + e["comparison"][1])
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
        if details:
            print("  " + " · ".join(details))


def run_job(router, args, now, mask):
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    require(
        cmd and 0 < args.minutes <= 525600 and short(args.title), "请提供标题、分钟数和要执行的命令"
    )
    base = {"source": "jobs", "key": uuid.uuid4().hex[:16]}
    timing = {}
    if args.latest is not None:
        require(args.latest >= now + args.minutes * 60, "最迟提醒时间不可早于预期回报")
        timing["latest"] = args.latest
    router.ingest(
        [
            dict(
                base,
                **timing,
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
        if timing:
            # If the overrun was already owned or paged, don't reopen its page on exit.
            previous = next(
                (
                    item
                    for item in router.inbox(int(time.time()))
                    if item["source"] == "jobs" and item["key"] == base["key"]
                ),
                None,
            )
            if not previous or (
                not previous["ack"]
                and not router.db.execute(
                    "SELECT 1 FROM claims WHERE ref=? AND tier='urgent'", (previous["ref"],)
                ).fetchone()
            ):
                event.update(timing)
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
        options = [(chr(65 + i), "选 " + label, "reply", label) for i, label in enumerate(choices)]
        if item["source"] == "selection" and choices:
            print("  选定后生成本机定稿并核验，不会发布。")
            if not item.get("comparison"):
                import selection

                print("  " + selection.local_comparison(home, item["key"]))
        options.append(("K", "我已接手，停止本次提醒", "ack", None))
        if now + 1800 < min(item.get("latest", float("inf")), item.get("expires", float("inf"))):
            options.append(("s", "30 分钟后", "snooze", None))
        try:
            pick = input(
                "   ".join(f"[{key}] {label}" for key, label, _, _ in options) + "   [回车] 跳过  "
            ).strip()
        except (KeyboardInterrupt, EOFError):
            break

        def match(value, opts=options, labels=choices):
            if value in ("接手", "推迟"):
                value = "K" if value == "接手" else "s"
            if value in ("1", "2", "3", "4", "5") and int(value) <= len(labels):
                value = chr(64 + int(value))
            return next((o for o in opts if value.upper() == o[0].upper()), None)

        selected = match(pick)
        while pick and not selected:
            try:
                pick = input("未执行。请输入上面的字母，或回车跳过  ").strip()
            except (KeyboardInterrupt, EOFError):
                return
            selected = match(pick)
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
            print("已停止本次提醒，任务仍需你处理。" if kind == "ack" else "将在 30 分钟后再提醒。")


def main():
    mask = os.umask(0o077)
    args = parse()
    home = (
        (args.home or Path(os.environ.get("ATTENTION_HOME") or "~/.local/state/attention-router"))
        .expanduser()
        .absolute()
    )
    config = home / "config.json"
    cfg = configure(json.loads(config.read_text(encoding="utf-8")) if config.exists() else {})
    if args.op == "recommend":
        import recommend

        report = recommend.inspect(args.path, cfg)
        if args.json:
            output(report)
        else:
            recommend.show(report)
        return 0
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    r = Router(home / "inbox.sqlite3", cfg)
    r.config_path = config
    now = int(time.time())
    if args.op in (
        "listen-replies",
        "listen-cards",
        "status",
        "cycle",
        "dispatch",
        "why",
        "destination",
        "inbox",
        "review",
        None,
    ):
        from cards import bind_identity

        bound = bind_identity(r, home / "feishu.json")
        if not bound and (args.op or "").startswith("listen-"):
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

        if args.if_subscribed:
            stamp = r.get("card_preflight", {})
            if stamp.get("state") == "not_subscribed" and 0 <= now - stamp["at"] < 900:
                return 0
            if not preflight(r, now):
                return 0

        return listen(r)
    if args.op == "destination":
        if args.mode:
            output(destinations.change(r, args.name, args.mode))
        else:
            values = destinations.state(r)
            output(values[args.name] if args.name else values)
    elif args.op == "why":
        import explain

        data = explain.describe(r, args.ref, now)
        if args.json:
            output(data)
        else:
            explain.show(data, cfg["tz"])
    elif args.op == "return":
        output(
            handoff.submit(
                r,
                now,
                args.key,
                args.round,
                args.owner,
                args.reason,
                wait=args.wait,
                latest=args.latest,
                human=args.human,
                reviewer=args.reviewer,
                proof=args.proof,
                digest=args.sha256,
            )
        )
    elif args.op == "next":
        output(handoff.next_job(r, args.agent, args.wait))
    elif args.op == "queue":
        output(handoff.queue(r, args.agent, now))
    elif args.op in ("take", "report", "confirm"):
        output(
            handoff.action(
                r, args.ref, None, getattr(args, "result", args.op), getattr(args, "agent", None)
            )
        )
    elif args.op == "history":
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
        comparison = None
        if args.share_a is not None or args.share_b is not None:
            comparison = [args.share_a, args.share_b]
            require(
                all(
                    short(x, 48) and not any(t in x for t in ("/", "\\", "://", "@", "<", ">"))
                    for x in comparison
                )
                and comparison[0].strip() != comparison[1].strip(),
                "对比摘要需两段不同的短文字，每段最多 48 字，不含路径、链接或账号",
            )
        event = register(home, args.a, args.b, args.dest, args.title, args.latest)
        r.ingest([event], now, comparison=comparison)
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
                "input_errors": r.get("input_errors", {}),
                "feedback": r.get("feedback", {}),
                "callbacks": r.get("callbacks", {}),
                "spools": r.get("spools", {}),
                "card_listener": available(r, now),
                "feishu_binding_valid": bound,
                "card_preflight": {
                    k: v for k, v in r.get("card_preflight", {}).items() if k in ("at", "state")
                },
                "digest_channel": r.channel("digest", now),
                "destinations": destinations.state(r),
                "reply_listener": replies_available(r, now),
                "guard": guard,
                "watching": watches,
                "cycle": cycle,
                "cycle_age_s": (now - cycle["at"] if cycle else None),
                "console": r.get("console") if cfg["console"] else None,
                "sources": list(cfg["sources"]),
                "routes": cfg["routes"],
                "urgent_sources": sorted(k for k, v in cfg["sources"].items() if v.get("urgent")),
                "bark_config_valid": bark_ready() if cfg["routes"].get("urgent") == "bark" else None,
                "timezone": cfg["timezone"],
                "windows": cfg["windows"],
                "focus_until": r.get("focus_until"),
                "deliveries": deliveries,
            }
        )
    elif args.op in ("cycle", "dispatch"):
        stats = {}
        errors = {}
        if args.op == "cycle" and args.send and cfg["operations"]:
            from operations import begin

            begin(r, now)
        if args.op == "cycle" and cfg["console"]:
            src = cfg["console"]
            try:
                ev, stats = collect(Path(src["path"]).expanduser(), now, src.get("expected"))
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                OverflowError,
                RecursionError,
                RuntimeError,
            ):
                ev, stats = (
                    [],
                    {
                        "total": len(src.get("expected", [])),
                        "gaps": max(1, len(src.get("expected", []))),
                    },
                )
                errors["console"] = 1
            if "console" in cfg["flows"]:
                for item in ev:
                    if item["source"] == "console" and item["state"] == "needs_human":
                        item["state"] = "blocked"
            rejected = r.ingest_feed(ev, now, stats)
            if rejected:
                errors["console"] = rejected
            if errors.get("console"):
                r.ingest_feed(
                    [
                        {
                            "source": "coverage",
                            "key": "console-input",
                            "seq": now,
                            "state": "needs_human",
                            "title": "运营台事件未能全部接收",
                            "action": "检查采集程序和事件版本。",
                            "impact": "部分状态无法确认。",
                        }
                    ],
                    now,
                )
            else:
                r.ingest_feed(
                    [{"source": "coverage", "key": "console-input", "seq": now, "state": "resolved"}],
                    now,
                )
        steps = []
        early = []
        if args.op == "cycle":
            if cfg["spools"]:
                from spool import read_bounded

                snapshots = {}
                for source, path in cfg["spools"].items():
                    try:
                        items, counts = read_bounded(
                            path,
                            source,
                            now,
                            include_missed=cfg["sources"][source].get("recheck_missed", False),
                        )
                        rejected = r.ingest_feed(items, now)
                        if rejected:
                            errors[source] = rejected
                            counts.update(
                                status="partial",
                                accepted=max(0, counts["accepted"] - rejected),
                                rejected=counts["rejected"] + rejected,
                            )
                    except (
                        ValueError,
                        TypeError,
                        KeyError,
                        RecursionError,
                        OverflowError,
                        RuntimeError,
                        OSError,
                    ):
                        errors[source] = 1
                        counts = {"status": "unavailable", "accepted": 0, "rejected": 1, "expired": 0}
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
                    r.ingest_feed([health], now)
                with r.db:
                    r.set("spools", snapshots)
            with r.db:
                r.set("input_errors", errors)
            if args.send:
                # Dispatch due urgent items before slow workers. Recheck the remaining batches afterwards.
                now = int(time.time())
                early = r.dispatch(now, deliver, tiers=("urgent",))
                steps = process(r, home)
        now = int(time.time())
        if args.send:
            from cards import refresh_subscription

            if destinations.enabled(r, "feishu"):
                refresh_subscription(r, now)
            now = int(time.time())
        sent = early + r.dispatch(now, deliver) if args.send else None
        if args.op == "cycle" and args.send:
            if cfg["sync_feedback"]:
                from feedback import sync

                sync(r, int(time.time()), limit=2)
            with r.db:
                r.set(
                    "cycle", {"at": now, "send": args.send, "fallback": cfg["routes"].get("fallback")}
                )
            if cfg["operations"]:
                from operations import publish

                publish(r, home, int(time.time()))
            elif r.track:
                with r.db:
                    r.db.execute("DELETE FROM meta WHERE name='ops_since'")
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
