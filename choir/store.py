"""SQLite storage for messages, deliveries, turns and failures.

Every rule in docs/architecture.md ("Rules") is enforced here so that the
bridge, the CLI and any future front end share one behaviour.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

OPERATOR = "you"        # the human at the keyboard; a valid address, never woken
SYSTEM = "choir"        # sender name for notices the bus itself posts
RESERVED = (OPERATOR, SYSTEM)

KINDS = ("brief", "result", "note", "notice")
FAILURE_KINDS = ("quota", "auth", "missing_cli", "unsupported", "timeout", "crash")
# Failures that hold the agent until someone runs `choir resume` (rule 6).
HOLD_KINDS = ("quota", "auth", "missing_cli", "unsupported")
# A delivery that has failed this many turns also holds its agent, so a
# crashing turn can never loop on its own.
MAX_ATTEMPTS = 2
PREVIEW_CHARS = 160
DEFAULT_LEASE_S = 1800

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
    id TEXT PRIMARY KEY, thread TEXT NOT NULL, parent TEXT,
    sender TEXT NOT NULL, recipient TEXT NOT NULL, kind TEXT NOT NULL,
    body TEXT NOT NULL, created_at TEXT NOT NULL, idempotency_key TEXT,
    auto INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS messages_key ON messages(sender, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS one_final_result ON messages(parent) WHERE kind='result';
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread);
CREATE INDEX IF NOT EXISTS messages_parent ON messages(parent);
CREATE TABLE IF NOT EXISTS assignments(
    message TEXT PRIMARY KEY REFERENCES messages(id), model TEXT, effort TEXT);
CREATE TABLE IF NOT EXISTS deliveries(
    message_id TEXT PRIMARY KEY REFERENCES messages(id), recipient TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'unread', turn_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS deliveries_open ON deliveries(recipient, state);
CREATE TABLE IF NOT EXISTS turns(
    id TEXT PRIMARY KEY, agent TEXT NOT NULL, state TEXT NOT NULL,
    message_ids TEXT NOT NULL, started_at TEXT NOT NULL, lease_until TEXT NOT NULL,
    ended_at TEXT, provider TEXT, model TEXT, usage TEXT);
CREATE INDEX IF NOT EXISTS turns_agent ON turns(agent, state);
CREATE TABLE IF NOT EXISTS machines(
    agent TEXT PRIMARY KEY, binding TEXT NOT NULL UNIQUE, seen TEXT, report TEXT);
CREATE TABLE IF NOT EXISTS cancellations(
    message TEXT PRIMARY KEY REFERENCES messages(id), turn_id TEXT UNIQUE REFERENCES turns(id),
    requested TEXT NOT NULL, confirmed TEXT);
CREATE TABLE IF NOT EXISTS machine_claims(
    turn_id TEXT PRIMARY KEY, request TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS machine_files(
    message TEXT NOT NULL, name TEXT NOT NULL, content BLOB NOT NULL,
    PRIMARY KEY(message, name));
CREATE TABLE IF NOT EXISTS local_runs(
    turn_id TEXT PRIMARY KEY REFERENCES turns(id), local_model TEXT NOT NULL,
    upstream_model TEXT, quantization TEXT);
CREATE TABLE IF NOT EXISTS failures(
    id TEXT PRIMARY KEY, turn_id TEXT, agent TEXT NOT NULL, kind TEXT NOT NULL,
    detail TEXT NOT NULL, reset_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS holds(
    agent TEXT PRIMARY KEY, failure_id TEXT, kind TEXT, reset_at TEXT, since TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reports(
    message TEXT NOT NULL REFERENCES messages(id), reporter TEXT NOT NULL, task TEXT,
    outcome TEXT, evidence TEXT, related TEXT REFERENCES messages(id), created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS reports_message ON reports(message);
CREATE TABLE IF NOT EXISTS events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL,
    agent TEXT, turn_id TEXT, detail TEXT NOT NULL);
"""


class ChoirError(Exception):
    """A problem the user or agent can fix; the message says how."""


class UnknownRecipient(ChoirError):
    def __init__(self, name: str, suggestions: list[str]):
        self.name, self.suggestions = name, suggestions
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        super().__init__(f"No agent named {name!r} in this crew.{hint}")


class AmbiguousRecipient(ChoirError):
    def __init__(self, name: str, matches: list[str]):
        self.name, self.suggestions = name, matches
        super().__init__(f"{name!r} matches more than one agent: {', '.join(matches)}. "
                         "Use the exact name.")


class NotFound(ChoirError):
    pass


class AlreadyAnswered(ChoirError):
    def __init__(self, brief_id: str, result_id: str):
        self.brief_id, self.result_id = brief_id, result_id
        super().__init__(f"{brief_id} already has its result ({result_id}). "
                         "One result per brief; send a note with --parent if you need to add more.")


class TurnClosed(ChoirError):
    """complete_turn/fail_turn on a turn that is no longer running."""


# --------------------------------------------------------------------------- helpers

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


_id_lock = threading.Lock()
_id_last = 0


def new_id(prefix: str) -> str:
    """Stable, sortable, prefixed: m_/t_/f_ + 16 hex of time + 6 random hex."""
    global _id_last
    with _id_lock:
        stamp = max(time.time_ns(), _id_last + 1)
        _id_last = stamp
    return f"{prefix}_{stamp:016x}{secrets.token_hex(3)}"


_SECRETISH = [
    re.compile(r"(?i)\bbearer\s+\S+"),
    re.compile(r"(?i)\b(bearer|token|api[_-]?key|authorization|password|secret)\b\s*[:=]?\s*\S+"),
    re.compile(r"\b(sk|pk|rk|ghp|gho|xox[abp])[-_][A-Za-z0-9_\-]{8,}"),
    re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"),
]


def redact(text: str, limit: int = 300) -> str:
    """Short, single-line, without anything that looks like a credential or home path."""
    text = " ".join(str(text or "").split())
    home = os.path.expanduser("~")
    if home and home != "~":
        text = text.replace(home, "~")
    for pattern in _SECRETISH:
        text = pattern.sub("[redacted]", text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class Message:
    id: str
    thread: str
    parent: str | None
    sender: str
    recipient: str
    kind: str
    body: str
    created_at: str
    idempotency_key: str | None = None
    auto: bool = False
    state: str | None = None          # delivery state
    turn_id: str | None = None

    def preview(self) -> str:
        flat = " ".join(self.body.split())
        return flat if len(flat) <= PREVIEW_CHARS else flat[: PREVIEW_CHARS - 1] + "…"

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class Turn:
    id: str
    agent: str
    state: str
    message_ids: list[str]
    started_at: str
    lease_until: str
    ended_at: str | None = None
    provider: str | None = None
    model: str | None = None
    usage: dict | None = None
    local_model: str | None = None
    upstream_model: str | None = None
    quantization: str | None = None

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class FailureRecord:
    id: str
    turn_id: str | None
    agent: str
    kind: str
    detail: str
    reset_at: str | None
    created_at: str

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class CompleteOutcome:
    turn: Turn
    auto_replies: list[Message] = field(default_factory=list)
    # Briefs the agent delegated (sent a child brief with --parent) and so
    # left open for its own later `reply`. Done, not unread, not answered.
    left_open: list[str] = field(default_factory=list)


def _msg(row: sqlite3.Row) -> Message:
    keys = row.keys()
    return Message(
        id=row["id"], thread=row["thread"], parent=row["parent"], sender=row["sender"],
        recipient=row["recipient"], kind=row["kind"], body=row["body"],
        created_at=row["created_at"], idempotency_key=row["idempotency_key"],
        auto=bool(row["auto"]),
        state=row["state"] if "state" in keys else None,
        turn_id=row["turn_id"] if "turn_id" in keys else None)


_TURN_SELECT = ("SELECT t.*,l.local_model,l.upstream_model,l.quantization FROM turns t "
                "LEFT JOIN local_runs l ON l.turn_id=t.id ")


def _turn(row: sqlite3.Row) -> Turn:
    return Turn(id=row["id"], agent=row["agent"], state=row["state"],
                message_ids=json.loads(row["message_ids"]), started_at=row["started_at"],
                lease_until=row["lease_until"], ended_at=row["ended_at"],
                provider=row["provider"], model=row["model"],
                local_model=row["local_model"], upstream_model=row["upstream_model"],
                quantization=row["quantization"],
                usage=json.loads(row["usage"]) if row["usage"] else None)


def _failure(row: sqlite3.Row) -> FailureRecord:
    return FailureRecord(**{k: row[k] for k in row.keys()})


_MSG_SELECT = ("SELECT m.*, d.state, d.turn_id FROM messages m "
               "LEFT JOIN deliveries d ON d.message_id = m.id ")


# --------------------------------------------------------------------------- store

def selection(db, message_id):
    row = db.execute("SELECT model, effort FROM assignments WHERE message=?",
                     (message_id,)).fetchone()
    return {k: v for k, v in dict(row).items() if v} if row else {}


def post(db, mid, sender, recipient, body, thread, parent, kind, now, *,
         key=None, auto=False, model=None, effort=None):
    """Write the envelope, delivery and optional assignment in the caller's transaction."""
    for value in (model, effort):
        if value is not None and (not isinstance(value, str) or not value.strip()
                                  or value.startswith("-") or any(ord(c) < 32 for c in value)):
            raise ChoirError("Model and effort must be nonempty values without flags or control characters.")
    db.execute("INSERT INTO messages(id,thread,parent,sender,recipient,kind,body,"
               "created_at,idempotency_key,auto) VALUES (?,?,?,?,?,?,?,?,?,?)",
               (mid, thread, parent, sender, recipient, kind, body, now, key, int(auto)))
    db.execute("INSERT INTO deliveries(message_id,recipient) VALUES (?,?)", (mid, recipient))
    if model or effort:
        db.execute("INSERT INTO assignments VALUES (?,?,?)", (mid, model, effort))


class Store:
    """All state for one crew. Safe to use from several threads and processes."""

    def __init__(self, path: str | os.PathLike, agents: Iterable[str],
                 clock: Callable[[], datetime] = utc_now):
        self.path = Path(path)
        self.agents = list(agents)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    # -- plumbing
    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=10000")
            yield db
        finally:
            db.close()

    @contextmanager
    def _tx(self):
        """A write transaction that takes the lock up front (no lost updates)."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def now(self) -> str:
        return iso(self.clock())

    def _event(self, db, kind: str, detail: str, agent=None, turn_id=None):
        db.execute("INSERT INTO events(at, kind, agent, turn_id, detail) VALUES (?,?,?,?,?)",
                   (self.now(), kind, agent, turn_id, detail))

    # -- addressing (rule 1)
    def addresses(self) -> list[str]:
        return [*self.agents, OPERATOR]

    def resolve(self, name: str) -> str:
        names = self.addresses()
        if name in names:
            return name
        folded = [n for n in names if n.lower() == (name or "").lower()]
        if len(folded) > 1:
            raise AmbiguousRecipient(name, folded)
        close = difflib.get_close_matches(name or "", names, n=3, cutoff=0.5)
        suggestions = list(dict.fromkeys(folded + close)) or names[:5]
        raise UnknownRecipient(name, suggestions)

    def selection(self, message_id):
        with self._db() as db:
            return selection(db, message_id)

    # -- messages
    def send(self, sender: str, recipient: str, body: str, *, kind: str = "brief",
             thread: str | None = None, parent: str | None = None,
             key: str | None = None, auto: bool = False,
             model: str | None = None, effort: str | None = None,
             turn_id: str | None = None) -> Message:
        """Post a message. Same (sender, key) twice returns the original (rule 2)."""
        if kind == "result":
            raise ChoirError("Use reply to post a result for a brief.")
        if kind != "brief" and (model is not None or effort is not None):
            raise ChoirError("Only briefs can select a model or effort.")
        if kind not in KINDS:
            raise ChoirError(f"Unknown kind {kind!r}; use one of {', '.join(KINDS)}.")
        if not body or not body.strip():
            raise ChoirError("Message body is empty.")
        recipient = self.resolve(recipient)
        if sender not in RESERVED:
            sender = self.resolve(sender)
        with self._tx() as db:
            if turn_id is not None:
                self._check_lease(db, turn_id, sender)
            if key is not None:
                row = db.execute(_MSG_SELECT + "WHERE m.sender=? AND m.idempotency_key=?",
                                 (sender, key)).fetchone()
                if row:
                    choice = selection(db, row["id"])
                    if ((row["recipient"], row["body"], row["kind"], row["parent"],
                         row["thread"], choice.get("model"), choice.get("effort")) !=
                            (recipient, body, kind, parent, thread or row["thread"], model, effort)):
                        raise ChoirError("Idempotency key reused for a different message.")
                    return _msg(row)
            if parent is not None:
                prow = db.execute("SELECT thread FROM messages WHERE id=?", (parent,)).fetchone()
                if not prow:
                    raise NotFound(f"No message {parent} (given as parent).")
                thread = thread or prow["thread"]
            mid = new_id("m")
            thread = thread or mid
            post(db, mid, sender, recipient, body, thread, parent, kind, self.now(),
                 key=key, auto=auto, model=model, effort=effort)
            return _msg(db.execute(_MSG_SELECT + "WHERE m.id=?", (mid,)).fetchone())

    def get(self, message_id: str) -> Message:
        with self._db() as db:
            row = db.execute(_MSG_SELECT + "WHERE m.id=?", (message_id,)).fetchone()
        if not row:
            raise NotFound(f"No message {message_id}.")
        return _msg(row)

    def result_for(self, brief_id: str) -> Message | None:
        with self._db() as db:
            row = db.execute(_MSG_SELECT + "WHERE m.parent=? AND m.kind='result' "
                             "ORDER BY m.created_at, m.rowid LIMIT 1", (brief_id,)).fetchone()
        return _msg(row) if row else None

    def latest_notice(self, brief_id: str) -> str | None:
        """Look up a child notice without copying the whole thread for each child."""
        with self._db() as db:
            row = db.execute("SELECT id FROM messages WHERE parent=? AND kind='notice' "
                             "ORDER BY created_at DESC, rowid DESC LIMIT 1", (brief_id,)).fetchone()
        return row[0] if row else None

    def delegations(self, brief_id: str, agent: str) -> list[Message]:
        """Briefs ``agent`` sent with ``--parent brief_id``, oldest first."""
        with self._db() as db:
            return [_msg(r) for r in db.execute(
                _MSG_SELECT + "WHERE m.parent=? AND m.sender=? AND m.kind='brief' "
                "ORDER BY m.created_at, m.rowid", (brief_id, agent))]

    def original_for(self, message_id: str, agent: str, max_depth: int = 20) -> Message | None:
        """The nearest brief addressed to ``agent`` up the parent chain of a message.

        For a result or notice about a child brief the agent sent, this is the
        brief the agent was originally asked to do.
        """
        mid, seen = self.get(message_id).parent, set()
        while mid and mid not in seen and len(seen) < max_depth:
            seen.add(mid)
            try:
                m = self.get(mid)
            except NotFound:
                return None
            if m.kind == "brief" and m.recipient == agent and m.sender != SYSTEM:
                return m
            mid = m.parent
        return None

    def open_briefs(self, agent: str | None = None) -> list[Message]:
        """Briefs read and delegated by their recipient that still have no result."""
        sql = (_MSG_SELECT + "WHERE m.kind='brief' AND m.sender != ? AND d.state='done' "
               "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.parent=m.id AND r.kind='result') "
               "AND EXISTS (SELECT 1 FROM messages c WHERE c.parent=m.id AND c.kind='brief' "
               "AND c.sender=m.recipient) ")
        args: list = [SYSTEM]
        if agent:
            sql += "AND m.recipient=? "
            args.append(agent)
        sql += "ORDER BY m.created_at, m.rowid"
        with self._db() as db:
            return [_msg(r) for r in db.execute(sql, args)]

    def reply(self, message_id: str, sender: str, body: str, *, auto: bool = False,
              turn_id: str | None = None) -> Message:
        """The one result for a message (rule 8): parent=ID, same thread, to its sender."""
        parent = self.get(message_id)
        if sender != parent.recipient:
            raise ChoirError(f"{message_id} was sent to {parent.recipient}, not {sender}; "
                             "only its recipient can reply. Use `send --parent` for a note.")
        if parent.sender == SYSTEM:
            raise ChoirError(f"{message_id} is a notice from the bus; there is no one to reply to.")
        with self._tx() as db:
            if turn_id is not None:
                self._check_lease(db, turn_id, sender)
            return self._reply(db, parent, body, auto)

    def _check_lease(self, db, turn_id, sender):
        if not db.execute("SELECT 1 FROM turns WHERE id=? AND agent=? "
                          "AND state='running' AND lease_until>?",
                          (turn_id, sender, self.now())).fetchone():
            raise TurnClosed(f"Turn {turn_id} is no longer active for {sender}.")

    def _reply(self, db, parent, body, auto):
        if parent.kind != "brief":
            raise ChoirError("Only briefs accept a final result. Send a note for other mail.")
        if not body or not body.strip():
            raise ChoirError("Message body is empty.")
        if not auto and db.execute("SELECT 1 FROM cancellations WHERE message=?", (parent.id,)).fetchone():
            raise TurnClosed("This assignment is being cancelled.")
        existing = db.execute("SELECT id FROM messages WHERE parent=? AND kind='result'",
                              (parent.id,)).fetchone()
        if existing:
            raise AlreadyAnswered(parent.id, existing["id"])
        mid = new_id("m")
        post(db, mid, parent.recipient, parent.sender, body, parent.thread, parent.id,
             "result", self.now(), auto=auto)
        return _msg(db.execute(_MSG_SELECT + "WHERE m.id=?", (mid,)).fetchone())

    def inbox(self, agent: str | None = None, *, include_done: bool = False,
              limit: int = 50) -> list[Message]:
        """Previews only; never changes delivery state (rule 3)."""
        sql = _MSG_SELECT + "WHERE 1=1 "
        args: list = []
        if agent:
            sql += "AND d.recipient=? "
            args.append(self.resolve(agent))
        if not include_done:
            sql += "AND d.state != 'done' "
        sql += "ORDER BY m.created_at, m.rowid LIMIT ?"
        args.append(limit)
        with self._db() as db:
            return [_msg(r) for r in db.execute(sql, args)]

    def thread(self, message_id: str) -> list[Message]:
        """Every message in the thread of ``message_id``, oldest first."""
        thread = self.get(message_id).thread
        with self._db() as db:
            return [_msg(r) for r in db.execute(
                _MSG_SELECT + "WHERE m.thread=? ORDER BY m.created_at, m.rowid", (thread,))]

    def pickup(self, message_id: str, agent: str | None, turn_id: str | None) -> bool:
        """Rule 5: the recipient fully read this during its running turn.

        Call only after the full body was delivered to the reader. Adds the
        message to that turn; it becomes ``done`` only when the turn ends ok.
        Returns True if the delivery moved into the turn.
        """
        if not agent or not turn_id:
            return False
        with self._tx() as db:
            row = db.execute("SELECT * FROM deliveries WHERE message_id=?",
                             (message_id,)).fetchone()
            if not row or row["recipient"] != agent or row["state"] != "unread":
                return False
            turn = db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
            if (not turn or turn["agent"] != agent or turn["state"] != "running"
                    or turn["lease_until"] <= self.now()):
                return False
            ids = json.loads(turn["message_ids"])
            ids.append(message_id)
            db.execute("UPDATE turns SET message_ids=? WHERE id=?", (json.dumps(ids), turn_id))
            db.execute("UPDATE deliveries SET state='in_turn', turn_id=? WHERE message_id=?",
                       (turn_id, message_id))
            return True

    # -- turns
    def unread_count(self, agent: str) -> int:
        with self._db() as db:
            return db.execute("SELECT COUNT(*) FROM deliveries WHERE recipient=? AND "
                              "state='unread'", (agent,)).fetchone()[0]

    def has_unread(self) -> list[str]:
        """Agents with unread mail, oldest message first. One cheap query; no
        provider involved."""
        with self._db() as db:
            rows = db.execute(
                "SELECT d.recipient FROM deliveries d JOIN messages m ON m.id=d.message_id "
                "WHERE d.state='unread' GROUP BY d.recipient "
                "ORDER BY MIN(m.created_at), MIN(m.rowid)")
            return [r[0] for r in rows if r[0] in self.agents]

    def live_turns(self) -> set[str]:
        """Agents with a running turn whose lease has not ended."""
        with self._db() as db:
            rows = db.execute("SELECT agent FROM turns WHERE state='running' AND lease_until > ?",
                              (self.now(),))
            return {r[0] for r in rows}

    def running_turn(self, agent: str) -> Turn | None:
        with self._db() as db:
            row = db.execute(_TURN_SELECT + "WHERE agent=? AND state='running' "
                             "ORDER BY started_at DESC LIMIT 1", (agent,)).fetchone()
        return _turn(row) if row else None

    def get_turn(self, turn_id: str) -> Turn:
        with self._db() as db:
            row = db.execute(_TURN_SELECT + "WHERE id=?", (turn_id,)).fetchone()
        if not row:
            raise NotFound(f"No turn {turn_id}.")
        return _turn(row)

    def claim_wake(self, agent: str, *, provider: str | None = None,
                   local_identity: Callable[[str | None], dict] | None = None,
                   lease_s: int = DEFAULT_LEASE_S, sharing: tuple[str, ...] = (),
                   parallel: int | None = None, machine_request: str | None = None,
                   update_bytes: int | None = None) -> Turn | None:
        """Rule 4: one brief or a batch of updates, or None.

        With ``parallel``, also None while that many of the ``sharing`` agents
        have a running turn. The mail stays unread."""
        if agent not in self.agents:
            self.resolve(agent)
        self.expire_stale()
        with self._tx() as db:
            if db.execute("SELECT 1 FROM holds WHERE agent=?", (agent,)).fetchone():
                return None
            if db.execute("SELECT 1 FROM turns WHERE agent=? AND state='running'",
                          (agent,)).fetchone():
                return None
            if parallel is not None:
                marks = ",".join("?" * len(sharing))
                running = db.execute("SELECT COUNT(*) FROM turns WHERE state='running' "
                                     f"AND agent IN ({marks})", tuple(sharing)).fetchone()[0]
                if running >= parallel:
                    return None
                # A slot may have opened after an older waiter was skipped. Check
                # the queue again under the same write lock as the capacity check.
                if len(sharing) > 1:
                    first = db.execute(f"""
                        SELECT d.recipient FROM deliveries d JOIN messages m ON m.id=d.message_id
                        WHERE d.state='unread' AND d.recipient IN ({marks})
                          AND NOT EXISTS (SELECT 1 FROM holds h WHERE h.agent=d.recipient)
                          AND NOT EXISTS (SELECT 1 FROM turns t
                                          WHERE t.agent=d.recipient AND t.state='running')
                        ORDER BY m.created_at,m.rowid LIMIT 1""", sharing).fetchone()
                    if not first or first[0] != agent:
                        return None
            rows = db.execute(
                "SELECT d.message_id,m.kind,length(CAST(m.body AS BLOB)) + "
                "length(m.id)*2 + length(m.sender) + length(m.thread) + length(m.kind) + 48 "
                "FROM deliveries d "
                "JOIN messages m ON m.id=d.message_id "
                "WHERE d.recipient=? AND d.state='unread' ORDER BY m.created_at, m.rowid",
                (agent,))
            ids = []
            used = 0
            for mid, kind, size in rows:
                if kind == "brief":
                    if not ids:
                        ids.append(mid)
                    break
                # Text-only readers cannot fetch a preview. Leave overflow unread,
                # but always deliver at least one whole message, even if oversized.
                if update_bytes is not None and ids and used + size > update_bytes:
                    break
                used += size
                ids.append(mid)
            if not ids:
                return None
            tid = new_id("t")
            now = self.clock()
            db.execute("INSERT INTO turns(id, agent, state, message_ids, started_at, lease_until,"
                       " provider) VALUES (?,?,?,?,?,?,?)",
                       (tid, agent, "running", json.dumps(ids), iso(now),
                        iso(now + timedelta(seconds=lease_s)), provider))
            if machine_request:
                db.execute("INSERT INTO machine_claims VALUES (?,?)", (tid, machine_request))
            if local_identity:
                identity = local_identity(selection(db, ids[0]).get("model"))
                if identity:
                    db.execute("INSERT INTO local_runs VALUES (?,?,?,?)",
                               (tid, identity["local_model"], identity.get("upstream_model"),
                                identity.get("quantization")))
            db.executemany("UPDATE deliveries SET state='in_turn', turn_id=? WHERE message_id=?",
                           [(tid, i) for i in ids])
            self._event(db, "wake", f"{len(ids)} message(s)", agent, tid)
        return self.get_turn(tid)

    def renew_lease(self, turn_id: str, lease_s: int = DEFAULT_LEASE_S) -> bool:
        with self._tx() as db:
            cur = db.execute("UPDATE turns SET lease_until=? WHERE id=? AND state='running' "
                             "AND lease_until > ?",
                             (iso(self.clock() + timedelta(seconds=lease_s)), turn_id,
                              self.now()))
            return cur.rowcount == 1

    def complete_turn(self, turn_id: str, text: str = "", *, usage: dict | None = None,
                      model: str | None = None, provider: str | None = None,
                      files: dict[str, bytes] | None = None) -> CompleteOutcome:
        """Acknowledge updates and atomically reply to the turn’s own brief.

        A brief the agent delegated during the turn (it sent a child brief with
        ``--parent`` = that brief) is not auto-answered: the agent has said it
        is waiting on someone, so the brief stays open for the agent's own
        ``reply`` when the result or a failure notice wakes it.

        A turn that already expired or failed is not changed; the late
        completion is recorded as an event and ``TurnClosed`` is raised (rule 7).
        """
        with self._tx() as db:
            self._expire(db)
            row = db.execute(_TURN_SELECT + "WHERE id=?", (turn_id,)).fetchone()
            if not row:
                raise NotFound(f"No turn {turn_id}.")
            if row["state"] != "running":
                self._event(db, "late_complete",
                            f"completion arrived after turn was {row['state']}; not applied",
                            row["agent"], turn_id)
                late = True
            else:
                late = False
                turn = _turn(row)
                # Completion can beat a stop request before the worker observes it.
                db.execute("DELETE FROM cancellations WHERE turn_id=? AND confirmed IS NULL", (turn_id,))
                db.execute("UPDATE turns SET state='ok', ended_at=?, model=?, usage=?, "
                           "provider=COALESCE(?, provider) WHERE id=?",
                           (self.now(), model, json.dumps(usage) if usage is not None else None,
                            provider, turn_id))
                db.executemany("UPDATE deliveries SET state='done' WHERE message_id=? AND turn_id=?",
                               [(i, turn_id) for i in turn.message_ids])
                self._event(db, "turn_ok", f"{len(turn.message_ids)} message(s) seen",
                            turn.agent, turn_id)
                replies, delegated = [], []
                for mid in turn.message_ids:
                    msg = _msg(db.execute(_MSG_SELECT + "WHERE m.id=?", (mid,)).fetchone())
                    if msg.kind != "brief" or msg.sender == SYSTEM:
                        continue
                    if db.execute("SELECT 1 FROM messages WHERE parent=? AND kind='result'",
                                  (mid,)).fetchone():
                        continue
                    if db.execute("SELECT 1 FROM messages WHERE parent=? AND sender=? "
                                  "AND kind='brief'", (mid, turn.agent)).fetchone():
                        delegated.append(mid)
                        self._event(db, "left_open", f"{mid} waiting on delegated work",
                                    turn.agent, turn_id)
                    elif mid == turn.message_ids[0]:
                        body = (text or "").strip() or "(The agent finished its turn without reply text.)"
                        replies.append(self._reply(db, msg, body, True))
                        if files:
                            db.executemany("INSERT INTO machine_files VALUES (?,?,?)",
                                           [(mid, k, v) for k, v in files.items()])
                    else:
                        # Reading another brief mid-turn cannot answer it with this turn's text.
                        db.execute("UPDATE deliveries SET state='unread',turn_id=NULL "
                                   "WHERE message_id=?", (mid,))
        if late:
            raise TurnClosed(f"Turn {turn_id} is {row['state']}; late completion recorded, "
                             "not applied.")
        outcome = CompleteOutcome(turn=self.get_turn(turn_id))
        outcome.auto_replies.extend(replies)
        outcome.left_open.extend(delegated)
        return outcome

    def fail_turn(self, turn_id: str, kind: str, detail: str = "", *,
                  reset_at: str | None = None, state: str = "failed",
                  model: str | None = None, usage: dict | None = None) -> FailureRecord:
        """Rule 6: deliveries back to unread, failure recorded, notice to issuers."""
        if kind not in FAILURE_KINDS:
            kind = "crash"
        with self._tx() as db:
            row = db.execute(_TURN_SELECT + "WHERE id=?", (turn_id,)).fetchone()
            if not row:
                raise NotFound(f"No turn {turn_id}.")
            if row["state"] != "running":
                self._event(db, "late_failure",
                            f"failure ({kind}) arrived after turn was {row['state']}; not applied",
                            row["agent"], turn_id)
                raise TurnClosed(f"Turn {turn_id} is already {row['state']}.")
            return self._fail(db, _turn(row), kind, detail, reset_at, state, model, usage)

    def _fail(self, db, turn: Turn, kind, detail, reset_at, state, model=None, usage=None):
        now = self.now()
        db.execute("DELETE FROM cancellations WHERE turn_id=? AND confirmed IS NULL", (turn.id,))
        db.execute("UPDATE turns SET state=?, ended_at=?, model=COALESCE(?, model), "
                   "usage=COALESCE(?, usage) WHERE id=?",
                   (state, now, model, json.dumps(usage) if usage is not None else None, turn.id))
        db.executemany("UPDATE deliveries SET state='unread', turn_id=NULL, attempts=attempts+1 "
                       "WHERE message_id=? AND turn_id=?", [(i, turn.id) for i in turn.message_ids])
        fid = new_id("f")
        detail = redact(detail) or kind
        db.execute("INSERT INTO failures(id, turn_id, agent, kind, detail, reset_at, created_at)"
                   " VALUES (?,?,?,?,?,?,?)", (fid, turn.id, turn.agent, kind, detail, reset_at, now))
        most = db.execute("SELECT MAX(attempts) FROM deliveries WHERE message_id IN (%s)"
                          % ",".join("?" * len(turn.message_ids)), turn.message_ids).fetchone()[0]
        # A disconnected machine may still be compiling or rendering.
        held = turn.provider == "machine" or kind in HOLD_KINDS or (most or 0) >= MAX_ATTEMPTS
        if held:
            db.execute("INSERT OR REPLACE INTO holds(agent, failure_id, kind, reset_at, since) "
                       "VALUES (?,?,?,?,?)", (turn.agent, fid, kind, reset_at, now))
        self._event(db, "turn_" + state, f"{kind}: {detail}" + (" (agent held)" if held else ""),
                    turn.agent, turn.id)
        # One notice per issuer, naming the failure kind and turn id.
        issuers: dict[str, list[str]] = {}
        for mid in turn.message_ids:
            m = db.execute("SELECT sender, kind, thread FROM messages WHERE id=?", (mid,)).fetchone()
            if m and m["kind"] == "brief" and m["sender"] not in (SYSTEM, turn.agent):
                issuers.setdefault(m["sender"], []).append(mid)
        for issuer, briefs in issuers.items():
            reset = f" Reported reset time: {reset_at}." if reset_at else ""
            hold = (f" {turn.agent} is held: no new turn starts until someone runs "
                    f"`choir resume {turn.agent}`." if held else
                    f" The messages are unread again and {turn.agent} may wake for them once more.")
            if turn.provider == "machine":
                hold = (" This machine is held. It may still be working and can reconnect. "
                        "Check partial work before resuming. Resume permits re-execution and "
                        "rejects any previous result.")
            body = (f"Turn {turn.id} for {turn.agent} ended {state} ({kind}): {detail}.{reset}"
                    f"{hold} Affected: {', '.join(briefs)}. The bus did not retry elsewhere or "
                    "change the model; check any partial work and decide whether to wait, "
                    "resume, or send the work to another agent.")
            # Reconnecting can expire the same machine turn many times. Record
            # every failure and refresh the hold, but wake the issuer only once
            # for identical timeouts, including notices created before upgrade.
            if turn.provider == "machine" and state == "expired" and db.execute(
                    "SELECT 1 FROM messages WHERE parent=? AND sender=? AND recipient=? "
                    "AND kind='notice' AND body=?",
                    (briefs[0], SYSTEM, issuer, body)).fetchone():
                continue
            mid = new_id("m")
            first = db.execute("SELECT thread FROM messages WHERE id=?", (briefs[0],)).fetchone()
            db.execute("INSERT INTO messages(id, thread, parent, sender, recipient, kind, body,"
                       " created_at, idempotency_key) VALUES (?,?,?,?,?,?,?,?,?)",
                       (mid, first["thread"], briefs[0], SYSTEM, issuer, "notice", body, now,
                        f"notice:{fid if turn.provider == 'machine' else turn.id}:{issuer}"))
            db.execute("INSERT INTO deliveries(message_id, recipient) VALUES (?,?)", (mid, issuer))
        return FailureRecord(fid, turn.id, turn.agent, kind, detail, reset_at, now)

    def expire_stale(self) -> list[Turn]:
        """Rule 7: running turns past their lease become expired."""
        with self._tx() as db:
            return self._expire(db)

    def _expire(self, db):
        expired = []
        rows = db.execute(_TURN_SELECT + "WHERE state='running' AND lease_until <= ? "
                          "AND NOT EXISTS (SELECT 1 FROM cancellations c WHERE c.turn_id=t.id)",
                          (self.now(),)).fetchall()
        for row in rows:
            turn = _turn(row)
            self._fail(db, turn, "timeout",
                       "lease expired before the turn reported back (lost acknowledgment, "
                       "crash or disconnect)", None, "expired")
            expired.append(turn)
        return expired

    # -- holds
    def holds(self) -> dict[str, dict]:
        with self._db() as db:
            return {r["agent"]: dict(r) for r in db.execute("SELECT * FROM holds")}

    def resume(self, agent: str) -> dict | None:
        agent = self.resolve(agent)
        with self._tx() as db:
            row = db.execute("SELECT * FROM holds WHERE agent=?", (agent,)).fetchone()
            if not row:
                return None
            db.execute("DELETE FROM holds WHERE agent=?", (agent,))
            # Fresh start: the operator chose to try again.
            db.execute("UPDATE deliveries SET attempts=0 WHERE recipient=? AND state='unread'",
                       (agent,))
            self._event(db, "resume", f"hold ({row['kind']}) cleared", agent)
            return dict(row)

    # -- reporting
    def turns(self, agent: str | None = None, limit: int = 20,
              states: Iterable[str] | None = None) -> list[Turn]:
        sql, args = _TURN_SELECT + "WHERE 1=1 ", []
        if agent:
            sql += "AND agent=? "
            args.append(agent)
        if states:
            states = list(states)
            sql += "AND state IN (%s) " % ",".join("?" * len(states))
            args += states
        sql += "ORDER BY started_at DESC LIMIT ?"
        args.append(limit)
        with self._db() as db:
            return [_turn(r) for r in db.execute(sql, args)]

    def failures(self, agent: str | None = None, limit: int = 20) -> list[FailureRecord]:
        sql, args = "SELECT * FROM failures ", []
        if agent:
            sql += "WHERE agent=? "
            args.append(agent)
        sql += "ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        with self._db() as db:
            return [_failure(r) for r in db.execute(sql, args)]

    def events(self, limit: int = 30, kind: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM events ", []
        if kind:
            sql += "WHERE kind=? "
            args.append(kind)
        sql += "ORDER BY seq DESC LIMIT ?"
        args.append(limit)
        with self._db() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def counts(self) -> dict[str, dict[str, int]]:
        with self._db() as db:
            out: dict[str, dict[str, int]] = {}
            for r in db.execute("SELECT recipient, state, COUNT(*) n FROM deliveries "
                                "GROUP BY recipient, state"):
                out.setdefault(r["recipient"], {})[r["state"]] = r["n"]
            return out
