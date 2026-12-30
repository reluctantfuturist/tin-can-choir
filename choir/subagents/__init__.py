"""Live child agents of a running turn. Read only process records and child metadata.

Each provider has a reader in this package. A reader takes the launched PID
and returns rows in the small public schema that ``clean`` enforces:
``id`` (a 12-character hash, never a native ID), ``kind``, ``model``,
``state`` and, while running, ``elapsed_s``.

Readers depend on files that the provider CLIs write for themselves. None of
these formats is documented, and a new CLI version can change them without
notice. Readers check what they read and return no rows when the layout is
not the one they know. They never guess.
"""
import calendar
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from ..identity import HOME_ENV

MAX_RECORD = 65536
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def process_start(pid):
    """Process start time in epoch seconds, if it runs as this user."""
    ps = subprocess.run(["ps", "-p", str(pid), "-o", "uid=,lstart="],
                        capture_output=True, text=True, timeout=1,
                        env={"PATH": "/bin:/usr/bin", "TZ": "UTC", "LC_ALL": "C"})
    parts = ps.stdout.split()
    if len(parts) != 6 or parts[0] != str(os.getuid()):
        return None
    return calendar.timegm(time.strptime(" ".join(parts[1:]), "%a %b %d %H:%M:%S %Y"))


def _read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > MAX_RECORD:
            return {}, 0
        data = json.loads(f.read(MAX_RECORD + 1))
        return (data if isinstance(data, dict) else {}), int(st.st_mtime)


def tracker(provider, cwd=None):
    """A ``run_cli`` hook that records the launched process for ``local``."""
    def track(env, pid):
        return _track(env, pid, provider, cwd)
    return track


@contextmanager
def _track(env, pid, provider, cwd):
    """Expose only the launched process to other local Choir readers."""
    turn = env.get("CHOIR_TURN", "")
    if not env.get(HOME_ENV) or not re.fullmatch(r"t_[0-9a-f]{22}", turn):
        yield
        return
    path = Path(env[HOME_ENV]) / (turn + ".pid")
    record = {"pid": pid, "provider": provider}
    if cwd:
        record["cwd"] = os.path.abspath(cwd)
    try:
        with path.open("x") as f:
            json.dump(record, f)
    except OSError:
        yield
        return
    try:
        yield
    finally:
        with suppress(OSError):
            path.unlink(missing_ok=True)


def reader(provider):
    """The reader module for ``provider``, or None when it has no children to show."""
    return READERS.get(provider) if isinstance(provider, str) else None


def local(home, turn, provider):
    found = reader(provider)
    if not found:
        return []
    try:
        record, created = _read(home / (turn + ".pid"))
        # Records written before the provider field existed came from Claude.
        if record.get("provider", "claude") != provider:
            return []
        cwd = record.get("cwd")
        return found.observe(record.get("pid"), created,
                             cwd=cwd if isinstance(cwd, str) else None)
    except (OSError, ValueError, RecursionError):
        return []


def label(value, default):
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
        item = dict(id=key, kind=label(row.get("kind"), "Agent"),
                    model=label(row.get("model"), None), state=row["state"])
        age = row.get("elapsed_s")
        if item["state"] == "running" and type(age) is int and 0 <= age < 2**31:
            item["elapsed_s"] = age
        out.append(item)
    return out


def ordered(rows):
    """Running children first, then the most recent, as ``clean`` keeps the first 64."""
    return clean(sorted(rows, key=lambda r: (r["state"] != "running", r["elapsed_s"], r["id"])))


from . import claude, codex, muse  # noqa: E402  (readers import the helpers above)

READERS = {"claude": claude, "codex": codex, "muse": muse}
