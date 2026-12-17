#!/usr/bin/env python3
"""Install one self-contained Skill. Only --mac-service starts a scheduler."""

import argparse
import hashlib
import json
import os
import plistlib
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = "attention-router"
LABEL = "local." + NAME
SOURCE = Path(__file__).resolve().parent / "skills" / NAME
PYTHON = os.path.abspath(sys.executable)
MANIFEST = ".attention-router.sha256.json"
# The first release de15025 predates local manifests. Support upgrades from its ZIP without Git.
LEGACY = {
    "SKILL.md": "8d0eb4be63ace9a0f8e0d1d8111b94d0c0aa879e7ca95366286b64a93c868e34",
    "agents/openai.yaml": "9931d0b34546dcb8cb5b8155d0f150c4d25b35a3e9d188de5c29c82cfd05fbd6",
    "references/agents.md": "b39b41d25b08a382f6d7f0fb927c2c845cae409c48e292eec4f4ff579ca12ed7",
    "references/channels.md": "9e0a48380fce63758e9a67823577975da17d1b59337de6c0d546457898205de1",
    "references/design.md": "14208809c47ac69a89a14afe2e64cfb761f1ab584fd6b65e1c94153033dbde94",
    "references/protocol.md": "419426f1f1b6de5b8280bcb94325a0701efc9bf4cf1b8a15940dd0b1385bf1b0",
    "scripts/agent_event.py": "42688e2e85c05ed48cefac0fe06390a3694fd63569124629237df57cab943840",
    "scripts/attention.py": "bffbbf1e361e1cd8b1410342a00135b35cd7571df5af77b9a3a29651a4887753",
    "scripts/channels.py": "ed29dd6868da38ab67309187ce797607c00afdee418daf35a104cc0e5cd3040a",
    "scripts/console_source.py": "ba9169ffae039b3b2c387acf6a4335a9c83dbd72ca175f5fe57e3e2b302fbee8",
    "scripts/router.py": "67a85e8e5b78cc8f8680aac07aa2b64a14bee0a22b84eb9fe1384b1ea88567bf",
}


def package(source):
    if source.is_symlink():
        raise ValueError("技能目录不能是链接")
    files = {}
    for pattern in ("SKILL.md", "agents/openai.yaml", "references/*.md", "scripts/*.py"):
        for file in source.glob(pattern):
            if (
                not file.name.startswith(".")
                and not file.is_symlink()
                and not file.parent.is_symlink()
                and file.is_file()
            ):
                files[file.relative_to(source)] = file.read_bytes()
    if not {Path("SKILL.md"), Path("scripts/attention.py")} <= files.keys():
        raise ValueError("技能源文件不完整")
    return files


def hashes(files):
    return {p.as_posix(): hashlib.sha256(data).hexdigest() for p, data in files.items()}


def install_skill(target, upgrade=False, watchdog=False):
    files = package(SOURCE)
    if watchdog and Path("scripts/guard.py") not in files:
        raise ValueError("安装包缺少独立检查程序 guard.py")
    manifest = target / MANIFEST
    if target.is_symlink() or manifest.is_symlink() or (manifest.exists() and not manifest.is_file()):
        raise ValueError("技能目录或清单类型异常，未修改")
    exists = target.exists()
    current = package(target) if exists else {}
    changes = {p: data for p, data in files.items() if current.get(p) != data}
    if exists:
        if not changes and not upgrade:
            return
        if not upgrade:
            raise ValueError("已有技能与安装包不同。核对来源后使用 --upgrade")
        previous = json.loads(manifest.read_bytes()) if manifest.is_file() else LEGACY
        present = hashes(current)
        if (
            not isinstance(previous, dict)
            or not previous
            or any(k not in present or present[k] != v for k, v in previous.items())
        ):
            raise ValueError("原安装清单不匹配。保留本机改动，未升级")
        for rel in files:
            path = target / rel
            if (
                path.is_symlink()
                or path.parent.is_symlink()
                or (path.parent.exists() and not path.parent.is_dir())
                or (path.exists() and rel.as_posix() not in previous)
            ):
                raise ValueError(f"安装路径已有非托管文件或链接，保留 {rel}")
        if not changes and manifest.is_file():
            return
    target.parent.mkdir(parents=True, exist_ok=True)
    # Prepare all writes before publishing files, with the inventory last. Never prune unrelated files.
    changes[Path(MANIFEST)] = json.dumps(hashes(files), sort_keys=True).encode()
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        stage = Path(folder) / NAME
        for relative, data in changes.items():
            dest = stage / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        if not exists:
            stage.rename(target)
        else:
            for relative in changes:
                dest = target / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                (stage / relative).replace(dest)


def command(home, script):
    path = home / ".local/bin/attention"
    if os.name == "nt":
        path = path.with_suffix(".cmd")
        line = f'@echo off\r\n@"{PYTHON}" -B "{script}"'.replace("%", "%%") + " %*\r\n"
    else:
        line = "#!/bin/sh\nexec " + shlex.join([PYTHON, "-B", str(script)]) + ' "$@"\n'
    if path.is_symlink() or (path.exists() and path.read_bytes() != line.encode()):
        raise ValueError(f"命令已被占用，未覆盖 {path}")
    return path, line.encode()


def launchctl(*args, probe=False):
    result = subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, check=False)
    if probe and result.returncode == 113:  # Launchd service not found.
        return None
    if result.returncode:
        raise ValueError(f"launchctl {args[0]} 失败，退出码 {result.returncode}")
    return result.stdout


def plan_service(home, script, args, kind):
    """Validate ownership and activity before changing any launch agent."""
    domain = f"gui/{os.getuid()}"
    label = LABEL if kind == "service" else f"{LABEL}.{kind}"
    job = f"{domain}/{label}"
    path = home / f"Library/LaunchAgents/{label}.plist"
    state = home / ".local/state" / NAME
    listening = kind in ("replies", "cards")
    interval = 120 if kind == "guard" else 60
    executable = {
        "service": [str(script), "cycle"],
        "guard": [str(script.with_name("guard.py"))],
        "replies": [str(script), "listen-replies"],
        "cards": [str(script), "listen-cards", "--if-subscribed"],
    }[kind]

    def definition(live, *, legacy=False):
        command = [PYTHON, "-B", *executable]
        if live and not listening:
            command.append("--send")
        schedule = (
            {"KeepAlive": True, "ThrottleInterval": 60} if listening else {"StartInterval": interval}
        )
        if kind == "cards" and legacy:
            schedule = {"StartInterval": 900}
        return plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": command,
                "RunAtLoad": True,
                **schedule,
                "Umask": 0o077,
                "StandardErrorPath": str(state / f"{kind}.stderr.log"),
            }
        )

    if path.is_symlink():
        raise ValueError("服务配置是链接，未修改")
    previous = path.read_bytes() if path.exists() else None
    migrate = (
        kind == "cards" and previous == definition(False, legacy=True) and (args.stop or args.upgrade)
    )
    if previous is not None and previous not in (definition(False), definition(True)) and not migrate:
        raise ValueError(f"已有服务配置来源不明或已修改，未覆盖 {label}")
    if args.stop and previous is None:
        return None
    loaded = launchctl("print", job, probe=True)
    if loaded is not None:
        lines = [line.strip() for line in loaded.splitlines()]
        if previous is None or f"path = {path}" not in lines:
            raise ValueError("同名服务来自其他位置，未修改")
        if listening:
            program = next(
                (line.removeprefix("program = ") for line in lines if line.startswith("program = ")),
                PYTHON,
            )
            if os.path.realpath(program) != os.path.realpath(PYTHON):
                raise ValueError("已加载的回复监听程序不符，未修改")
            if "arguments = {" in lines:
                first = lines.index("arguments = {") + 1
                if lines[first + 1 : lines.index("}", first)] != ["-B", *executable]:
                    raise ValueError("已加载的回复监听参数不符，未修改")
        if (
            not listening
            and (args.stop or args.upgrade)
            and any(line.startswith("pid = ") for line in lines)
        ):
            raise ValueError(f"{label} 正在检查，请稍后再试")
        if not args.stop and not migrate and previous != definition(args.send):
            raise ValueError("切换投递模式前请先执行 --stop")

    def apply():
        if args.stop:
            launchctl("disable", job)
            if loaded is not None:
                launchctl("bootout", job)
            print(f"{label} 已停用")
            return
        if migrate and loaded is not None:
            launchctl("bootout", job)
        if loaded is None or migrate:
            state.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.parent.mkdir(parents=True, exist_ok=True)
            if previous != definition(args.send):
                path.write_bytes(definition(args.send))
            launchctl("enable", job)
            launchctl("bootstrap", domain, str(path))
            launchctl("print", job)
        if listening:
            print(f"{label} 本人回复监听已注册" if kind == "replies" else f"{label} 卡片订阅检查已注册")
            if loaded is not None and args.upgrade and not migrate:
                print(
                    f"保留已加载的监听进程。若代码有更新，空闲时执行 launchctl kill SIGTERM {job} 重新加载"
                )
            return
        mode = "按配置投递" if args.send else "仅本地预览"
        print(f"{label} 每 {interval} 秒运行，{mode}")

    return apply


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--skills-dir", type=Path, help="只安装技能到指定的 skills 目录")
    group.add_argument("--mac-service", action="store_true", help="启用当前用户的 macOS 定时检查")
    group.add_argument("--stop", action="store_true", help="停用本工具创建的 macOS 定时检查，保留文件")
    parser.add_argument(
        "--send", action="store_true", help="允许定时检查按配置投递，需配合 --mac-service"
    )
    parser.add_argument(
        "--upgrade", action="store_true", help="核对上次安装清单，只更新本工具管理的文件"
    )
    parser.add_argument(
        "--watchdog", action="store_true", help="另启每两分钟的自检，需配合 --mac-service"
    )
    parser.add_argument(
        "--replies", action="store_true", help="另启本人飞书回复常驻监听，需配合 --mac-service"
    )
    parser.add_argument("--cards", action="store_true", help="检查本人飞书卡片订阅，就绪后监听")
    args = parser.parse_args(argv)
    if args.cards and not args.mac_service:
        parser.error("--cards 需要 --mac-service")
    if args.replies and not args.mac_service:
        parser.error("--replies 需要 --mac-service")
    if args.watchdog and not args.mac_service:
        parser.error("--watchdog 需要 --mac-service")
    if args.stop and args.upgrade:
        parser.error("--stop 与 --upgrade 不可同时使用")
    if args.send and not args.mac_service:
        parser.error("--send 需要 --mac-service")
    if (args.mac_service or args.stop) and sys.platform != "darwin":
        parser.error("仅 macOS 支持 launchd")
    home = Path.home()
    default = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "skills"
    target = (args.skills_dir or default).expanduser().absolute() / NAME
    script = target / "scripts/attention.py"
    services = []
    if args.stop or args.mac_service:
        kinds = ["service"]
        if args.watchdog:
            kinds.append("guard")
        if args.replies:
            kinds.append("replies")
        if args.cards:
            kinds.append("cards")
        for kind in ["cards", "replies", "guard", "service"] if args.stop else kinds:
            apply = plan_service(home, script, args, kind)
            if apply:
                services.append(apply)
    if args.stop:
        for apply in services:
            apply()
        if not services:
            print("未安装此服务")
        return
    if not args.skills_dir:
        path, data = command(home, script)
    install_skill(target, args.upgrade, args.watchdog)
    print(f"技能 {target}")
    if args.skills_dir:
        return
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(data)
        path.chmod(0o700)
    print(f"命令 {path}")
    for apply in services:
        apply()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
