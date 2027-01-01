"""Antigravity CLI (``agy``) children.

``agy`` keeps its state in ``~/.gemini/antigravity-cli``. Two parts of it
matter here, and neither is a documented interface:

* ``conversation_summaries.db``: one SQLite row per conversation, with
  ``parent_conversation_id``, ``agent_name`` (the subagent type), ``status``
  (``CASCADE_RUN_STATUS_RUNNING``, ``..._IDLE`` and others), ``killed`` and
  ``not_fully_idle``. The database records its own layout version in
  ``summarystore_meta.schema_version`` (4 as of agy 1.5.5). A headless
  turn's own row appears while it runs. A child's row appears only when the
  child stops, so this file can show a child as finished but never as running.
* ``brain/<conversation>/.system_generated/``: written live. The parent
  starts each child by sending it a message, stored as
  ``messages/<id>.json`` with ``sender`` and ``recipient`` conversation IDs,
  and the child's steps are appended to ``logs/transcript.jsonl``, with the
  model name on each model step.

A child counts as running while its transcript has changed in the last
``ACTIVE_S`` seconds and its summary row does not exist yet or says it is
busy, as finished once its row says it is idle or killed, and as unknown
otherwise. Until its row appears, its kind shows as "Agent".

To survive version changes, the reader:

* checks on every read that the summary table has the columns it uses, and
  reads nothing if one is missing;
* maps only the statuses it knows and reports any other value as "unknown";
* reads the database read-only, falling back to a schema-only read for
  diagnostics when agy is not running and has left no shared-memory file;
* opens only regular files the user owns, no symlinks, with a size cap;
* keeps only labels, IDs and times: never titles, previews, prompts or the
  text of a message, which it parses only for its sender and recipient.

When a new agy version changes any of this, children stop appearing. The turn
itself is not affected.

No record maps a PID to a conversation. The parent is the one top-level
conversation in the agent's working folder whose last user input came after
the process started. If several match, the reader skips the turn.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import time

from . import ordered
from .codex import _started

NAME = "Antigravity"
SUMMARY = "conversation_summaries.db"
TESTED_SCHEMA = "4"  # Shown in diagnostics. Other versions are read if the columns check out.
REQUIRED = {"conversation_id", "workspace_uris", "status", "parent_conversation_id",
            "spawner_conversation_id", "last_user_input_time", "agent_name", "killed",
            "not_fully_idle"}
BUSY = {"CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_BUSY",
        "CASCADE_RUN_STATUS_CANCELING"}
IDLE = "CASCADE_RUN_STATUS_IDLE"
SLACK_S = 2
ACTIVE_S = 60
MAX_MESSAGE = 1 << 20
MAX_TAIL = 65536
MAX_SCAN = 512


def default_profile():
    """The folder a worker's task uses."""
    return Path.home() / ".gemini" / "antigravity-cli"


def task_cwd(argv, workdir):
    """agy has no flag that moves the working folder; ``--add-dir`` only adds one."""
    return workdir


def _own_file(path, limit):
    """Bytes of a regular file the user owns, or None. Never follows a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > limit:
            return None
        return f.read(limit + 1)


def database(root):
    path = root / SUMMARY
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        return None
    return path


def connect(path, extra=""):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro" + extra, uri=True, timeout=0.5)
    db.execute("PRAGMA query_only = ON")
    return db


def schema_ok(db):
    have = {row[1] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
    return REQUIRED <= have


def schema_version(db):
    try:
        row = db.execute(
            "SELECT value FROM summarystore_meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row and isinstance(row[0], str) and row[0].isdigit() else None


def diagnose(profile=None):
    """One line for provider diagnostics: can children be read on this machine?"""
    root = profile or default_profile()
    tested = f"summary schema {TESTED_SCHEMA}"
    try:
        path = database(root)
        if path is None:
            return ("Subagents: no Antigravity conversation summary found yet (this version "
                    f"of Choir knows {tested}).")
        try:
            with closing(connect(path)) as db:
                ok, version = schema_ok(db), schema_version(db)
        except sqlite3.Error:
            # With agy closed, a read-only open can fail for want of the -shm
            # file. The layout does not change while nobody writes, so reading
            # the file as immutable is safe for this check only.
            with closing(connect(path, "&immutable=1")) as db:
                ok, version = schema_ok(db), schema_version(db)
    except (OSError, sqlite3.Error):
        return ("Subagents: the Antigravity conversation summary could not be read (this "
                f"version of Choir knows {tested}).")
    if not ok:
        return (f"Subagents: {SUMMARY} does not have the layout Choir expects, so none will "
                f"be shown. Antigravity may have changed it; this version of Choir knows "
                f"{tested}.")
    note = ""
    if version != TESTED_SCHEMA:
        age = ("newer" if version and int(version) > int(TESTED_SCHEMA) else
               "older" if version else "unknown")
        note = f", at schema {version or 'unknown'} ({age}; tested: {TESTED_SCHEMA})"
    return (f"Subagents are read from Antigravity's undocumented {SUMMARY} and brain "
            f"folder{note}. An agy update can hide them; turns still run.")


def _epoch(value):
    """Seconds from agy's text timestamps, or None."""
    if not isinstance(value, str) or value.startswith("0001-"):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _folder_uris(cwd):
    return {Path(p).as_uri() for p in (os.path.abspath(cwd), os.path.realpath(cwd))}


def parent(db, cwd, started):
    """The one top-level conversation of this turn, or None."""
    uris, found = _folder_uris(cwd), []
    for cid, workspaces, last_input in db.execute(
            """SELECT conversation_id, workspace_uris, last_user_input_time
               FROM conversation_summaries
               WHERE parent_conversation_id = '' AND spawner_conversation_id = ''
               ORDER BY last_modified_time DESC LIMIT 64"""):
        when = _epoch(last_input)
        # Not backdated: a lower bound before the start can attach the previous turn.
        if not isinstance(cid, str) or when is None or when < started:
            continue
        try:
            folders = json.loads(workspaces)
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(folders, list) and uris & {f for f in folders if isinstance(f, str)}:
            found.append(cid)
    return found[0] if len(found) == 1 else None


def _summaries(db, parent_id):
    rows = {}
    for cid, kind, status, killed, busy in db.execute(
            """SELECT conversation_id, agent_name, status, killed, not_fully_idle
               FROM conversation_summaries WHERE parent_conversation_id = ? LIMIT 256""",
            (parent_id,)):
        if isinstance(cid, str):
            rows[cid] = (kind, status, killed, busy)
    return rows


def _spawned_by(folder, child, parent_id):
    """When ``parent_id`` sent ``child`` its first message, or None."""
    messages = folder / ".system_generated" / "messages"
    try:
        names = sorted(e.name for e in os.scandir(messages)
                       if e.name.endswith(".json") and e.is_file(follow_symlinks=False))
    except OSError:
        return None
    first = None
    for name in names[:16]:
        raw = _own_file(messages / name, MAX_MESSAGE)
        try:
            msg = json.loads(raw) if raw else None
        except (ValueError, RecursionError):
            continue
        if not isinstance(msg, dict) or msg.get("sender") != parent_id \
                or msg.get("recipient") != child:
            continue
        when = _epoch(msg.get("timestamp"))
        if when is not None and (first is None or when < first):
            first = when
    return first


def _transcript(folder):
    """Last write time and the latest model name in the child's transcript."""
    path = folder / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None, None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None, None
        f.seek(max(0, st.st_size - MAX_TAIL))
        tail = f.read(MAX_TAIL)
    model = None
    # The first line of the tail may be cut off; json rejects it.
    for line in tail.splitlines()[1 if st.st_size > MAX_TAIL else 0:]:
        try:
            step = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(step, dict) and isinstance(step.get("model"), str):
            model = step["model"]
    return st.st_mtime, model


def state(summary, touched, now):
    if summary is None:
        return "running" if touched is not None and now - touched <= ACTIVE_S else "unknown"
    _, status, killed, busy = summary
    if killed == 1:
        return "finished"
    if status in BUSY or busy == 1:
        return "running" if touched is not None and now - touched <= ACTIVE_S else "unknown"
    if status == IDLE and busy == 0:
        return "finished"
    return "unknown"


def children(root, db, parent_id, started, now):
    summaries = _summaries(db, parent_id)
    found = {}
    brain = root / "brain"
    try:
        entries = list(os.scandir(brain))[:4096] if not brain.is_symlink() else []
    except OSError:
        entries = []
    fresh = []
    for e in entries:
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() \
                and st.st_mtime >= started - SLACK_S and e.name != parent_id:
            fresh.append((st.st_mtime, e.name))
    for _, name in sorted(fresh, reverse=True)[:MAX_SCAN]:
        if name in summaries:
            found[name] = None
            continue
        when = _spawned_by(brain / name, name, parent_id)
        if when is not None:
            found[name] = when
    for name in summaries:
        found.setdefault(name, None)
    rows = []
    for name, when in found.items():
        touched, model = _transcript(brain / name)
        summary = summaries.get(name)
        kind = summary[0] if summary else None
        begun = when if when is not None else started
        rows.append(dict(id=hashlib.blake2s(name.encode(), digest_size=6).hexdigest(),
                         kind=kind or None, model=model,
                         state=state(summary, touched, now),
                         elapsed_s=max(-1, int(now - begun))))
    return ordered(rows)


def observe(pid, launched=None, *, profile=None, cwd=None):
    """Children of the live headless ``agy`` turn in ``cwd``. Skip anything ambiguous."""
    if type(pid) is not int or pid <= 0 or not isinstance(cwd, str):
        return []
    try:
        started = _started(pid)
        # A marker left by a crash can name a PID that was reused later.
        if started is None or (launched is not None and started > launched + SLACK_S):
            return []
        root = profile or default_profile()
        if root.is_symlink():
            return []
        path = database(root)
        if path is None:
            return []
        with closing(connect(path)) as db:
            if not schema_ok(db):
                return []
            found = parent(db, cwd, started)
            if found is None:
                return []
            return children(root, db, found, started, time.time())
    except (OSError, ValueError, OverflowError, sqlite3.Error, subprocess.SubprocessError):
        return []
