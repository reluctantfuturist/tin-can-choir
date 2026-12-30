"""Muse Code 1.5.1. Scope direct children to the live process's session lock."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from . import ordered, process_start

NAME = "Muse"
UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
LOCK = ".session.lock"


def default_profile():
    return Path.home() / ".local/share/muse"


def task_cwd(argv, workdir):
    return workdir


def _locks(pid):
    """Deduplicate open descriptors. The root lock can be open twice."""
    if sys.platform == "darwin":
        result = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-F0n"],
                                capture_output=True, timeout=2, check=True)
        return {Path(os.fsdecode(field[1:])) for field in result.stdout.split(b"\0")
                if field.startswith(b"n/") and field.endswith(b"/.session.lock")}
    locks = set()
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            path = fd.readlink()
        except FileNotFoundError:  # Closed during enumeration.
            continue
        if path.name == LOCK:
            locks.add(path)
    return locks


def _record(line, sid):
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    if (isinstance(row, dict) and row.get("stream") == {"kind": "session", "id": sid}
            and isinstance(row.get("payload"), dict)):
        return row
    return {}


def _child(folder, live, started, now):
    """Only decode the metadata frame and the final lifecycle event."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(folder / "session.jsonl", flags), "rb", buffering=0) as log:
        info = os.fstat(log.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        # 1.5.1 may write permission and task frames before model metadata.
        for line in log.read(16384).split(b"\n")[:-1][:16]:
            if b'runtime.session.metadata' not in line:
                continue
            meta = _record(line, folder.name)
            if meta.get("payload_type") == "runtime.session.metadata":
                break
        else:
            return None
        record = meta["payload"].get("record")
        created = meta.get("recorded_at")
        if (not isinstance(record, dict) or type(created) is not int
                or not started <= created // 1_000_000 <= now):
            return None
        log.seek(max(0, info.st_size - 4096))
        last = _record(log.read(4096).rstrip().rsplit(b"\n", 1)[-1], folder.name)
    payload = last.get("payload", {})
    event = payload.get("event")
    done = (last.get("payload_type") == "session.end" or
            (last.get("payload_type") == "runtime.session" and payload.get("kind") == "run"
             and isinstance(event, dict) and event.get("kind") == "terminal"))
    return dict(id=hashlib.blake2s(folder.name.encode(), digest_size=6).hexdigest(),
                kind="Agent", model=record.get("model_id"),
                state="finished" if done else "running" if live else "unknown",
                elapsed_s=now - created // 1_000_000)


def observe(pid, launched=None, *, profile=None, cwd=None):
    if type(pid) is not int or pid <= 0:
        return []
    try:
        started = process_start(pid)
        if started is None or (launched is not None and started > launched + 2):
            return []
        root = (profile or default_profile()) / "sessions"
        locks = _locks(pid)
        # sessions/YYYY/MM/DD/<session-id>/.session.lock
        parents = {f.parent for f in locks if f.is_relative_to(root)
                   and len(f.relative_to(root).parts) == 5 and UUID.fullmatch(f.parent.name)}
        if len(parents) != 1:
            return []
        parent, = parents
        children = parent / "subagent"
        if children.resolve(strict=True) != children:
            return []
        # Prefer open child locks even in a large session. Never follow nested agents.
        folders = (d for d in children.iterdir() if UUID.fullmatch(d.name) and not d.is_symlink())
        rows = []
        now = int(time.time())
        for folder in sorted(folders, key=lambda d: d / LOCK not in locks):
            try:
                row = _child(folder, folder / LOCK in locks, started, now)
            except OSError:
                continue
            if row:
                rows.append(row)
                if len(rows) == 64:
                    break
        return ordered(rows)
    except (OSError, ValueError, OverflowError, RuntimeError, subprocess.SubprocessError):
        return []
