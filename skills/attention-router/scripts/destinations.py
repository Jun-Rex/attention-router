"""Opt-in pins for the three local destinations, shared by workers and listeners."""

import hashlib
import json
import tempfile
from pathlib import Path

NAMES = ("feishu", "bark", "mac")


def family(channel):
    return "feishu" if channel in ("feishu_card", "feishu_reply") else channel


def fingerprint(name):
    if name == "mac":
        return "local"
    try:
        if name == "feishu":
            import cards

            values = cards._owner()
        else:
            import channels

            values = channels._bark_target()
        return hashlib.sha256(json.dumps([name, *values]).encode()).hexdigest()
    except (ValueError, OSError, TypeError, RuntimeError):
        return None


def enabled(r, channel):
    if not channel:
        return False
    name = family(channel)
    active = current(r, name)
    if active is None:  # Existing configurations explicitly opt in via routes.
        return True
    return bool(active) and active == fingerprint(name)


def state(r):
    settings = {}
    for name in NAMES:
        pin = current(r, name)
        target = fingerprint(name)
        levels = [k for k, v in r.cfg["routes"].items() if family(v) == name]
        enabled_here = enabled(r, name)
        settings[name] = {
            "tiers": levels,
            "enabled": enabled_here and bool(levels),
            "switch": "configured"
            if pin is None
            else "off"
            if not pin
            else "on"
            if enabled_here
            else "binding_changed",
            "identity_ready": bool(target),
        }
    settings["mac"]["guard_allowed"] = enabled(r, "mac")
    return settings


def change(r, name, mode):
    if name not in NAMES or mode not in ("on", "off"):
        raise ValueError("需指定目的地和 on/off")
    target = fingerprint(name) if mode == "on" else False
    if name == "mac" and r.db_file:
        # The watchdog must respect mute even if the inbox is locked or damaged.
        path = Path(r.db_file).parent / "mac-alerts.json"
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
            json.dump(mode == "on", f)
        Path(f.name).replace(path)
        return state(r)
    if (
        mode == "on"
        and name != "mac"
        and (not target or not any(family(v) == name for v in r.cfg["routes"].values()))
    ):
        raise ValueError("先在本机核实该收件目标和路由，再单独启用")
    with r.db:
        r.set("destination." + name, target)
    return state(r)


def mac_pin(home):
    path = home / "mac-alerts.json"
    try:
        if path.is_symlink() or not path.is_file() and path.exists():
            return False
        return "local" if json.loads(path.read_bytes()) is True else False
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return False


def current(r, name):
    if name == "mac" and r.db_file:
        return mac_pin(Path(r.db_file).parent)
    return r.get("destination." + name)


def mac_guard_enabled(home):
    return mac_pin(home) is not False
