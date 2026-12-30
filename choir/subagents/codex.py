"""Codex CLI children.

Codex records threads in a SQLite file in its home folder (``$CODEX_HOME``,
default ``~/.codex``). A spawned agent is a ``threads`` row joined to its parent
by ``thread_spawn_edges(parent_thread_id, child_thread_id, status)``, where status
is ``open`` or ``closed``. Codex closes an edge only when the agent is closed
explicitly, so a child that has finished its task usually stays ``open``. An open
child counts as running while it has written to its thread in the last
``ACTIVE_S`` seconds, and as "unknown" after that. A long tool call can therefore
show as "unknown" until the child writes again.

This is Codex's private state, not an interface, and its layout is versioned:
the file is ``state_5.sqlite`` as of codex-cli 0.167 and the 0.180 source.
To survive version changes, the reader:

* opens the highest-numbered ``state_<n>.sqlite``, read-only, and checks it
  is a regular file the user owns;
* checks on every read that the tables and columns it uses exist, and reads
  nothing if one is missing;
* maps only the two known statuses and reports any other value as "unknown";
* reads the database in read-only mode, falling back to a schema-only read for
  diagnostics when Codex is not running and has left no shared-memory file;
* selects only labels and times, never titles, previews or first messages.

When a new Codex version changes any of this, children stop appearing. The
turn itself is not affected.

Codex has no record that maps a PID to a thread. The parent is the one
non-archived ``exec`` thread in the agent's working folder that was created
after the process started. If several threads match a turn, the reader skips it.
"""
import calendar
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time

from . import ordered

NAME = "Codex"
STATE_FILE = re.compile(r"state_(\d{1,4})\.sqlite")
TESTED_STATE = 5  # Shown in diagnostics. Other versions are read if the schema checks out.
REQUIRED = {
    "threads": {"id", "source", "cwd", "archived", "created_at_ms", "updated_at_ms",
                "agent_role", "model"},
    "thread_spawn_edges": {"parent_thread_id", "child_thread_id", "status"},
}
SLACK_S = 2
ACTIVE_S = 60


def default_profile():
    """The home a worker's task uses: its environment has no CODEX_HOME."""
    return Path.home() / ".codex"


def task_cwd(argv, workdir):
    """The folder a ``codex exec`` task runs in: ``-C``/``--cd`` if given, else workdir."""
    for i, arg in enumerate(argv[:-1]):
        if arg in ("-C", "--cd"):
            return os.path.join(workdir, argv[i + 1])
    for arg in argv:
        if arg.startswith("--cd="):
            return os.path.join(workdir, arg[5:])
    return workdir


def database(root):
    """The newest state file, or None. Its version number is in the name."""
    found = []
    for path in root.glob("state_*.sqlite"):
        if m := STATE_FILE.fullmatch(path.name):
            found.append((int(m[1]), path))
    if not found:
        return None
    path = max(found)[1]
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        return None
    return path


def connect(path, extra=""):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro" + extra, uri=True, timeout=0.5)
    db.execute("PRAGMA query_only = ON")
    return db


def state(status, updated, now):
    if status == "closed":
        return "finished"
    if status == "open" and type(updated) is int and now - updated // 1000 <= ACTIVE_S:
        return "running"
    return "unknown"


def schema_ok(db):
    for table, columns in REQUIRED.items():
        have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if not columns <= have:
            return False
    return True


def diagnose(profile=None):
    """One line for provider diagnostics: can children be read on this machine?"""
    root = profile or Path(os.environ.get("CODEX_HOME") or default_profile())
    tested = f"state_{TESTED_STATE}.sqlite"
    try:
        path = database(root)
        if path is None:
            return f"Subagents: no Codex state file found yet (this version of Choir knows {tested})."
        try:
            with closing(connect(path)) as db:
                ok = schema_ok(db)
        except sqlite3.Error:
            # With Codex closed, a read-only open can fail for want of the -shm
            # file. The layout does not change while nobody writes, so reading
            # the file as immutable is safe for this check only.
            with closing(connect(path, "&immutable=1")) as db:
                ok = schema_ok(db)
    except (OSError, sqlite3.Error):
        return f"Subagents: the Codex state file could not be read (this version of Choir knows {tested})."
    if not ok:
        return (f"Subagents: {path.name} does not have the layout Choir expects, so none will "
                f"be shown. Codex may have changed it; this version of Choir knows {tested}.")
    version = int(STATE_FILE.fullmatch(path.name)[1])
    age = "newer" if version > TESTED_STATE else "older"
    note = "" if version == TESTED_STATE else f", which is {age} than the tested {tested}"
    return (f"Subagents are read from Codex's undocumented {path.name}{note}. A Codex "
            "update can hide them; turns still run.")


def _started(pid):
    """Process start time in epoch seconds, if it runs as this user."""
    ps = subprocess.run(["ps", "-p", str(pid), "-o", "uid=,lstart="],
                        capture_output=True, text=True, timeout=1,
                        env={"PATH": "/bin:/usr/bin", "TZ": "UTC", "LC_ALL": "C"})
    parts = ps.stdout.split()
    if len(parts) != 6 or parts[0] != str(os.getuid()):
        return None
    return calendar.timegm(time.strptime(" ".join(parts[1:]), "%a %b %d %H:%M:%S %Y"))


def children(db, parent, now):
    rows = []
    for child, status, role, model, created, updated in db.execute(
            """SELECT e.child_thread_id, e.status, t.agent_role, t.model, t.created_at_ms,
                      t.updated_at_ms
               FROM thread_spawn_edges AS e LEFT JOIN threads AS t ON t.id = e.child_thread_id
               WHERE e.parent_thread_id = ? LIMIT 256""", (parent,)):
        if not isinstance(child, str):
            continue
        age = now - created // 1000 if type(created) is int else -1
        rows.append(dict(id=hashlib.blake2s(child.encode(), digest_size=6).hexdigest(),
                         kind=role, model=model, state=state(status, updated, now),
                         elapsed_s=max(-1, age)))
    return ordered(rows)


def observe(pid, launched=None, *, profile=None, cwd=None):
    """Children of the live ``codex exec`` turn in ``cwd``. Skip anything ambiguous."""
    if type(pid) is not int or pid <= 0 or not isinstance(cwd, str):
        return []
    try:
        started = _started(pid)
        # A marker left by a crash can name a PID that was reused later.
        if started is None or (launched is not None and started > launched + SLACK_S):
            return []
        root = profile or Path(os.environ.get("CODEX_HOME") or default_profile())
        if root.is_symlink():
            return []
        path = database(root)
        if path is None:
            return []
        db = connect(path)
        try:
            if not schema_ok(db):
                return []
            folders = sorted({os.path.abspath(cwd), os.path.realpath(cwd)})
            marks = ",".join("?" * len(folders))
            # ps already truncates to seconds. Backdating this lower bound
            # can attach the previous turn while the current one starts up.
            parents = db.execute(
                f"""SELECT id FROM threads WHERE source = 'exec' AND archived = 0
                    AND cwd IN ({marks}) AND created_at_ms >= ? LIMIT 2""",
                (*folders, started * 1000)).fetchall()
            if len(parents) != 1 or not isinstance(parents[0][0], str):
                return []
            return children(db, parents[0][0], int(time.time()))
        finally:
            db.close()
    except (OSError, ValueError, OverflowError, sqlite3.Error, subprocess.SubprocessError):
        return []
