"""Stop requests for a single brief. Only the executing worker confirms a stop."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time

from .store import ChoirError, OPERATOR


class Stopped(Exception):
    """The current worker stopped its own task or skipped starting it."""


def stop_group(proc):
    """The caller owns a new session. Keep the leader unreaped until escalation."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        time.sleep(0.5)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS can return EPERM when the only member is the unreaped leader.
        if proc.poll() is None:
            raise
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return
        raise
    proc.wait()


def communicate(proc, text, requested, timeout=None):
    """Drain pipes while checking the control channel. Never re-send stdin."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            wait = 1 if deadline is None else min(1, max(0, deadline - time.monotonic()))
            return proc.communicate(text, timeout=wait)
        except subprocess.TimeoutExpired:
            text = None
            if requested():
                stop_group(proc)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
                raise Stopped()
            if deadline is not None and time.monotonic() >= deadline:
                raise


def pending(store, turn_id):
    with store._db() as db:
        return bool(db.execute("SELECT 1 FROM cancellations WHERE turn_id=? AND confirmed IS NULL",
                               (turn_id,)).fetchone())


def status(store, message):
    with store._db() as db:
        row = db.execute("SELECT confirmed FROM cancellations WHERE message=?", (message,)).fetchone()
    return ("cancelled" if row[0] else "cancel_requested") if row else None


def request(store, message, sender, caller_turn=None):
    msg = store.get(message)
    if msg.kind != "brief" or sender not in (OPERATOR, msg.sender):
        raise ChoirError("Only the sender or operator can cancel a brief.")
    with store._tx() as db:
        if caller_turn:
            store._check_lease(db, caller_turn, sender)
        prior = db.execute("SELECT confirmed FROM cancellations WHERE message=?", (message,)).fetchone()
        if prior:
            return "cancelled" if prior[0] else "cancel_requested"
        if db.execute("SELECT 1 FROM messages WHERE parent=? AND kind='result'", (message,)).fetchone():
            raise ChoirError("This brief already has a result.")
        state, tid = db.execute("SELECT state,turn_id FROM deliveries WHERE message_id=?", (message,)).fetchone()
        if state == "unread":
            # A disconnected machine can still be executing an expired lease.
            held = db.execute("""SELECT t.id,t.message_ids FROM holds h JOIN failures f ON f.id=h.failure_id
                JOIN turns t ON t.id=f.turn_id WHERE h.agent=? AND t.agent=h.agent
                AND t.provider='machine' AND t.state='expired'""", (msg.recipient,)).fetchone()
            if held and json.loads(held[1]) == [message]:
                tid = held[0]
                db.execute("UPDATE turns SET state='running',ended_at=NULL WHERE id=?", (tid,))
                db.execute("UPDATE deliveries SET state='in_turn',turn_id=? WHERE message_id=?", (tid,message))
                db.execute("DELETE FROM holds WHERE agent=?", (msg.recipient,))
            else:
                db.execute("UPDATE deliveries SET state='done' WHERE message_id=?", (message,))
                db.execute("INSERT INTO cancellations VALUES(?,NULL,?,?)", (message,store.now(),store.now()))
                store._reply(db, msg, "Assignment cancelled before dispatch.", True)
                store._event(db, "cancelled", message, msg.recipient)
                return "cancelled"
        turn = db.execute("SELECT message_ids,provider FROM turns WHERE id=? AND agent=? AND state='running'",
                          (tid, msg.recipient)).fetchone()
        if not turn or json.loads(turn[0])[0] != message:
            raise ChoirError("This brief does not own an active turn.")
        if turn[1] not in ("machine", "claude", "codex", "muse"):
            raise ChoirError("This provider does not support stopping a running job.")
        db.execute("INSERT INTO cancellations VALUES(?,?,?,NULL)", (message,tid,store.now()))
        store._event(db, "cancel_requested", message, msg.recipient, tid)
        return "cancel_requested"


def confirm(store, turn_id, files=None, detail=""):
    """Commit the stop, release the slot and return exactly one result."""
    with store._tx() as db:
        row = db.execute("""SELECT c.message,c.confirmed,t.agent,t.state FROM cancellations c
            JOIN turns t ON t.id=c.turn_id WHERE c.turn_id=?""", (turn_id,)).fetchone()
        if not row:
            return False
        message, confirmed, agent, state = row
        if confirmed:
            return True
        if state != "running":
            return False
        msg = store.get(message)
        db.execute("UPDATE turns SET state='cancelled',ended_at=? WHERE id=?", (store.now(),turn_id))
        db.execute("UPDATE cancellations SET confirmed=? WHERE turn_id=?", (store.now(),turn_id))
        db.execute("UPDATE deliveries SET state='done' WHERE message_id=? AND turn_id=?", (message,turn_id))
        # Other mail read in this interrupted turn still needs attention.
        db.execute("UPDATE deliveries SET state='unread',turn_id=NULL WHERE turn_id=? AND message_id<>?",
                   (turn_id,message))
        if files:
            db.executemany("INSERT INTO machine_files VALUES (?,?,?)",
                           [(message,k,v) for k,v in files.items()])
        store._reply(db,msg,"Assignment cancelled. Check partial work before retrying. " + detail,True)
        store._event(db,"cancelled",message,agent,turn_id)
        return True
