"""Bind an A/B decision to local files. Only the registration API accepts paths."""

import hashlib
import json
import os
import re
import secrets
import stat
import sys
from pathlib import Path


def check(condition):
    if not condition:
        raise ValueError("invalid_selection")


def identity(st):
    return [st.st_dev, st.st_ino]


def bind(path):
    path = Path(path).expanduser()
    check(path.name not in ("", ".", "..") and not path.parent.is_symlink())
    parent = path.parent.resolve(strict=True)
    check(parent.is_dir())
    return {"parent": str(parent), "dir_id": identity(parent.stat()), "name": path.name}


def directory(record):
    fd = os.open(record["parent"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    if identity(os.fstat(fd)) != record["dir_id"]:
        os.close(fd)
        raise ValueError("changed_directory")
    return fd


def fingerprint(record, target=None):
    parent = directory(record)
    try:
        name = record["name"]
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            before = os.fstat(fd)
            check(stat.S_ISREG(before.st_mode))
            digest = hashlib.sha256()
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
                if target is not None:
                    target.write(block)
            after = os.stat(name, dir_fd=parent, follow_symlinks=False)
            check(identity(before) == identity(after) and before.st_mtime_ns == after.st_mtime_ns)
            return [*identity(before), before.st_size, digest.hexdigest()]
    finally:
        os.close(parent)


def manifest(home, key):
    check(re.fullmatch(r"[0-9a-f]{32}", key))
    folder = Path(home) / "selections"
    st = folder.lstat()
    check(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077)
    return folder / (key + ".jsonl")


def record_key(line):
    # Salted so even two registrations of identical files have different identities.
    return hashlib.sha256(line.encode("ascii")).hexdigest()[:32]


def register(home, a, b, dest, title, latest=None):
    """Register two regular files and a new output name. Nothing is published here."""
    try:
        check(isinstance(title, str) and title.isprintable() and title.strip() and len(title) <= 140)
        check(latest is None or type(latest) is int and 0 < latest < 253402214400)
        (Path(home) / "selections").mkdir(mode=0o700, parents=True, exist_ok=True)
        output = bind(dest)
        parent = Path(output["parent"])
        check(not os.path.lexists(parent / output["name"]) and os.access(parent, os.W_OK | os.X_OK))
        check(parent != (Path(home) / "selections").resolve())
        files = {"A": bind(a), "B": bind(b)}
        for item in (output, *files.values()):
            check(str(Path(item["parent"]) / item["name"]) not in title)
        for item in files.values():
            item["fingerprint"] = fingerprint(item)
        check(files["A"]["fingerprint"][:2] != files["B"]["fingerprint"][:2])
        record = json.dumps({"salt": secrets.token_hex(16), "files": files, "dest": output}) + "\n"
        key = record_key(record)
        record_path = manifest(home, key)
        with os.fdopen(os.open(record_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(record)
        event = {
            "source": "selection",
            "key": key,
            "seq": 1,
            "state": "blocked",
            "title": title,
            "action": "选择 A 或 B，按登记的路径生成本机成片。",
            "impact": "选定前不生成成片。原文件不变，不会自动发布。",
            "choices": ["A", "B"],
        }
        if latest is not None:
            event["latest"] = latest
        return event
    except (OSError, RuntimeError, ValueError, TypeError):
        raise ValueError("请检查两份不同的本地原片、目录权限、标题和未占用的目标路径。") from None


def local_comparison(home, key):
    try:
        line = manifest(home, key).read_text().splitlines()[0] + "\n"
        check(record_key(line) == key)
        files = json.loads(line)["files"]
        return "    ".join(
            f"{label} · {ascii(files[label]['name']) if not files[label]['name'].isprintable() else files[label]['name']}"
            for label in ("A", "B")
        )
    except (OSError, TypeError, ValueError, IndexError, KeyError):
        return "请在原任务中核对候选文件。"


def publish(record, answer):
    dest = record["dest"]
    files = record["files"]
    other = files["B" if answer == "A" else "A"]
    check(fingerprint(other) == other["fingerprint"])
    # Only the completed file becomes visible at the registered name. A concurrent
    # creator, including a symlink, wins without ever being overwritten.
    parent = directory(dest)
    tmp = ".selection-" + secrets.token_hex(16)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as target:
                chosen = files[answer]
                check(fingerprint(chosen, target) == chosen["fingerprint"])
                target.flush()
                os.fsync(fd)
                created = identity(os.fstat(fd))
            os.link(tmp, dest["name"], src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            return created
        finally:
            os.unlink(tmp, dir_fd=parent)
    finally:
        os.close(parent)


def run(home, job):
    key, ref, answer, stage = (job[k] for k in ("key", "ref", "answer", "stage"))
    check(job["source"] == "selection" and re.fullmatch(r"[1-9][0-9]*\.1", ref))
    check(answer in ("A", "B") and stage in ("resume", "verify"))
    path = manifest(home, key)
    flags = (
        os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR | os.O_APPEND if stage == "resume" else os.O_RDONLY)
    )
    with os.fdopen(os.open(path, flags), "r+" if stage == "resume" else "r") as f:
        st = os.fstat(f.fileno())
        check(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077)
        line = f.readline(131072)
        check(record_key(line) == key)
        record = json.loads(line)
        proof = f.readline()
        if not proof and stage == "resume":
            created = publish(record, answer)
            f.write(json.dumps({"ref": ref, "answer": answer, "created": created}) + "\n")
            return "done"
        receipt = json.loads(proof)
        check(receipt["ref"] == ref and receipt["answer"] == answer)
        actual = fingerprint(record["dest"])
        check(
            actual[:2] == receipt["created"]
            and actual[2:] == record["files"][answer]["fingerprint"][2:]
        )
        return "verified" if stage == "verify" else "done"


def main():
    step, result = "", "ask"
    try:
        job = json.loads(sys.stdin.buffer.readline(16384))
        value = job["step_id"]
        check(isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable())
        step = value
        result = run(os.environ["ATTENTION_HOME"], job)
    except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError):
        pass
    print(json.dumps({"step_id": step, "result": result}))


if __name__ == "__main__":
    main()
