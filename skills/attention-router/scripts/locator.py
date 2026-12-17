#!/usr/bin/env python3
"""Resolve a short session code on its originating machine. No conversation content goes out."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path

KINDS = {
    "question": "等待回答",
    "plan": "等待确认方案",
    "permission": "等待核对权限",
    "form": "有表单待填",
    "blocked": "需要核对阻塞",
    "input": "等待输入",
}


def code(session):
    return hashlib.sha256(session.encode()).hexdigest()[:8]


def kind_name(event):
    return KINDS.get(event.get("wait_kind"), "核对会话")


def match(token, guest=False):
    if not re.fullmatch(r"[a-f0-9]{8}", token):
        return []
    result = {}
    if guest:
        for p in (Path.home() / ".claude/projects").glob("*/*.jsonl"):
            if code(p.stem) == token:
                result[p.stem] = f"{p.parent.name[-48:]} · {p.stem[:8]}…{p.stem[-4:]}"
    else:
        path = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "session_index.jsonl"
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        item = json.loads(line)
                        if (
                            isinstance(item, dict)
                            and isinstance(item.get("id"), str)
                            and code(item["id"]) == token
                        ):
                            result[item["id"]] = str(item.get("thread_name") or "Codex 会话")[:60]
                    except (ValueError, RecursionError):
                        continue
        except OSError:
            pass
    return ["".join(c for c in s if c.isprintable()) for s in result.values()]


def local_hint(item):
    token = item["wait_code"]
    where = f"会话 {token.upper()}"
    if item["source"] == "mac1":
        names = match(token)
        if len(names) == 1:
            return f"{where} · {names[0]}"
        if len(names) > 1:
            return where + " · 多个匹配，请回原任务确认"
    if item["source"].startswith("vm"):
        return where + f" · 在虚拟机执行 ~/.local/bin/attention-locate {token}"
    return where


if __name__ == "__main__":
    values = match(sys.argv[1].lower(), True) if len(sys.argv) == 2 else []
    print(values[0] if len(values) == 1 else "未找到唯一会话，请在原客户端确认。")
