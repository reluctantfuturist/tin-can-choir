"""Live Claude Code children. Read only process records and child metadata."""
from contextlib import contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from .identity import HOME_ENV

MAX_RECORD = 65536
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def _read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > MAX_RECORD:
            return {}, 0
        data = json.loads(f.read(MAX_RECORD + 1))
        return (data if isinstance(data, dict) else {}), int(st.st_mtime)


@contextmanager
def track(env, pid):
    """Expose only the launched process to other local Choir readers."""
    turn = env.get("CHOIR_TURN", "")
    if not env.get(HOME_ENV) or not re.fullmatch(r"t_[0-9a-f]{22}", turn):
        yield
        return
    path = Path(env[HOME_ENV]) / (turn + ".pid")
    try:
        with path.open("x") as f:
            json.dump({"pid": pid}, f)
    except OSError:
        yield
        return
    try:
        yield
    finally:
        with suppress(OSError):
            path.unlink(missing_ok=True)


def local(home, turn):
    try:
        record, created = _read(home / (turn + ".pid"))
        return observe(record.get("pid"), created)
    except (OSError, ValueError, RecursionError):
        return []


def _matches(pid, record):
    start = record.get("procStart")
    if record.get("pid") != pid or not isinstance(start, str):
        return False
    ps = subprocess.run(["ps", "-p", str(pid), "-o", "uid=,lstart=,comm="],
                        capture_output=True, text=True, timeout=1,
                        env={"PATH": "/bin:/usr/bin", "TZ": "UTC", "LC_ALL": "C"})
    parts = ps.stdout.strip().split(None, 6)
    # Some native installations run a versioned binary under a Claude directory.
    return (len(parts) == 7 and parts[0] == str(os.getuid()) and
            parts[1:6] == start.split() and "claude" in parts[6].lower())


def _label(value, default):
    return value if isinstance(value, str) and LABEL.fullmatch(value) else default


def clean(rows):
    """Apply the same small public schema on both sides of the SSH link."""
    out = []
    if not isinstance(rows, list):
        return out
    for row in rows[:64]:
        if not isinstance(row, dict) or row.get("state") not in ("running", "finished", "unknown"):
            continue
        key = row.get("id")
        if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{12}", key):
            continue
        item = dict(id=key, kind=_label(row.get("kind"), "Agent"),
                    model=_label(row.get("model"), None), state=row["state"])
        age = row.get("elapsed_s")
        if item["state"] == "running" and type(age) is int and 0 <= age < 2**31:
            item["elapsed_s"] = age
        out.append(item)
    return out


def children(folder, now):
    """Read children of a verified live session, with active work first."""
    if folder.is_symlink():
        return []
    rows = []
    for path in folder.glob("agent-*.meta.json"):
        try:
            data, modified = _read(path)
        except (OSError, ValueError, RecursionError):
            continue
        if not data:
            continue
        done = data.get("finished")
        state = ("finished" if done is True else
                 "running" if done is False or "finished" not in data else "unknown")
        # Completion can rewrite mtime. Estimate elapsed time only while open.
        rows.append(dict(id=hashlib.blake2s(path.name.encode(), digest_size=6).hexdigest(),
                         kind=data.get("agentType"), model=data.get("model"), state=state,
                         elapsed_s=max(0, now - modified)))
    return clean(sorted(rows, key=lambda r: (r["state"] != "running", r["elapsed_s"], r["id"])))


def observe(pid, launched=None, *, profile=None):
    """Skip missing or ambiguous matches, including recycled PIDs."""
    if type(pid) is not int or pid <= 0:
        return []
    try:
        root = profile or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        sessions, projects = root / "sessions", root / "projects"
        if sessions.is_symlink() or projects.is_symlink():
            return []
        record, _ = _read(sessions / f"{pid}.json")
        sid = record.get("sessionId")
        if not isinstance(sid, str) or not LABEL.fullmatch(sid) or not _matches(pid, record):
            return []
        if launched is not None:
            # _matches verified procStart against ps in UTC. Claude can write
            # or reset startedAt long after launch, even for the same PID.
            from calendar import timegm
            started = timegm(time.strptime(record["procStart"], "%a %b %d %H:%M:%S %Y"))
            if started > launched + 2:
                return []
        match = None
        for project in projects.iterdir():
            folder = project / sid / "subagents"
            if project.is_symlink() or folder.parent.is_symlink() or folder.is_symlink():
                continue
            if folder.is_dir():
                if match is not None:
                    return []
                match = folder
        return children(match, int(time.time())) if match else []
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return []
