"""Recommend integrations offline. Read only bounded project metadata, never run project code."""

import json
import os
import re
import stat
from pathlib import Path

SOURCES = {
    "jobs": ("长任务", "启动时约定回报，成功撤回，非零退出或逾期先核查。"),
    "returns": ("交付退回", "按交付物和退回轮次交给原执行者，只读复核或超时转本人。"),
    "console": ("服务健康", "连续异常先读新样本，恢复撤回，监测缺口单列。"),
    "mac1": ("Codex 等待", "仅明确同步提问，使用配对事件撤回，不把普通停止当阻塞。"),
    "vm1": ("Claude Code 等待", "仅转交明确等待，回答或会话结束撤回，不重复启用原推送。"),
}
NOTIFY = re.compile(
    r"(?i)\b(bark|feishu|lark-cli|slack|telegram|notify|ntfy|webhook|attention-router)\b|飞书|告警|推送"
)
FILES = {
    "Makefile": "jobs",
    "pyproject.toml": "jobs",
    "Cargo.toml": "jobs",
    "go.mod": "jobs",
    "package.json": "jobs",
    "Dockerfile": "console",
    "compose.yaml": "console",
    "compose.yml": "console",
    "docker-compose.yml": "console",
    "docker-compose.yaml": "console",
    "AGENTS.md": "mac1",
    ".codex/config.toml": "mac1",
    "CLAUDE.md": "vm1",
    ".claude/settings.json": "vm1",
    "Jenkinsfile": "returns",
    ".gitlab-ci.yml": "returns",
    "README.md": None,
    ".github/copilot-instructions.md": None,
}


def inspect(project, cfg):
    base = Path(project).resolve(strict=True)
    if not base.is_dir():
        raise ValueError("请指定项目目录")
    files = dict(FILES)
    found = {}
    notices = []
    skipped = []

    def regular(rel):
        cur = base
        for part in Path(rel).parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        return True

    folder = ".github/workflows"
    if regular(folder) and (base / folder).is_dir():
        with os.scandir(base / folder) as entries:
            for index, entry in enumerate(entries):
                if index >= 100:
                    skipped.append(folder)
                    break
                if entry.name.endswith((".yml", ".yaml")) and entry.name.isprintable():
                    files[folder + "/" + entry.name] = "returns"
    for rel, source in files.items():
        path = base / rel
        try:
            if not regular(rel):
                skipped.append(rel)
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            if source:
                found.setdefault(source, []).append(rel)
            with path.open("rb") as f:
                raw = f.read(65537)
            if len(raw) > 65536:
                skipped.append(rel)
            text = raw[:65536].decode("utf-8", errors="replace")
            if NOTIFY.search(text):
                notices.append(rel)
            if rel == "package.json":
                package = json.loads(text)
                if (
                    isinstance(package, dict)
                    and isinstance(package.get("scripts"), dict)
                    and "deploy" in package["scripts"]
                ):
                    found.setdefault("returns", []).append(rel)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            skipped.append(rel)
    suggestions = []
    for source, evidence in found.items():
        title, rule = SOURCES[source]
        policy = cfg["sources"].get(source)
        suggestions.append(
            {
                "source": source,
                "topic": title,
                "evidence": evidence,
                "rule": rule,
                "registered": bool(policy),
                "current_wait": (policy or {}).get("batch_after"),
                "action": "先核对原提醒出口"
                if notices
                else "复用已登记来源"
                if policy
                else "先做离线回放",
            }
        )
    return {
        "suggestions": suggestions,
        "notification_hints": notices,
        "incomplete": skipped,
        "applied": False,
    }


def show(result):
    print("仅按项目特征建议，未运行项目或改写配置。")
    if result["notification_hints"]:
        print("可能已有提醒，请先核对出口：", "、".join(result["notification_hints"]))
    if result["incomplete"]:
        print("跳过或未读全：", "、".join(result["incomplete"]))
    for s in result["suggestions"]:
        print(s["topic"], "·", s["source"], "已登记" if s["registered"] else "未登记", "·", s["action"])
        print("  ", s["rule"], "依据", ", ".join(s["evidence"]))
    if not result["suggestions"]:
        print("在已检查的入口中未发现足够依据。请先明确需要本人接手的结果。")
