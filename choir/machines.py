"""Coordinator side of the pull protocol. The SSH account is trusted by the crew."""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from pathlib import Path
import re
import secrets
import sys

from . import subagents
from .pressure import sample
from .store import ChoirError, OPERATOR, TurnClosed, iso

LEASE = 300
# Child samples ride on heartbeats only, never in the stored hardware report.
SAMPLE_KEYS = ("subagents", "subagent_turn", "subagent_provider")
MAX_REPORT = 16 * 1024  # 32 tasks x three 128-byte names (task, provider key and label), plus telemetry
MAX_FILES = 16
MAX_BYTES = 8 * 1024 * 1024
FRAME = 12 * 1024 * 1024
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def machine_id(name, report):
    # A public label for shared capacity, never an address or credential.
    label = report.get("machine_id", name)
    if not isinstance(label, str) or not NAME.fullmatch(label):
        raise ChoirError("Invalid machine_id. Use a short label like build-box.")
    return label


def machines(crew, store):
    workers = {n: {"online": False} for n, a in crew.agents.items() if a.provider == "machine"}
    if workers:
        held = store.holds()
        with store._db() as db:
            for name, seen, report in db.execute("SELECT agent,seen,report FROM machines WHERE seen IS NOT NULL"):
                if name in workers:
                    age = (store.clock() - datetime.fromisoformat(seen)).total_seconds()
                    workers[name] = dict(json.loads(report), online=0 <= age < 60, seen=seen)
        for name, info in workers.items():
            info.setdefault("machine_id", name)
            turn = store.running_turn(name)
            if not (turn and info["online"] and turn.lease_until > store.now()
                    and info.get("subagent_turn") == turn.id):
                for key in SAMPLE_KEYS:
                    info.pop(key, None)
            info.update(held=name in held, busy=bool(turn), queued=store.unread_count(name))
    return workers


def by_host(workers):
    """Keep one whole sample per host, ordered by coordinator receipt time."""
    groups = {}
    local = {"online", "seen", "held", "busy", "queued", "tasks", "providers", "free_disk_gib"}
    shared = {"seen", "os", "arch", "cpus", "ram_gib", "gpu", "power", "cpu_speed_limit_pct",
              "memory_pressure", "swapouts", "swapout_pages", "sample_seconds", "sampled_at",
              "load_1m", "load_5m", "load_15m"}
    for name, info in workers.items():
        group = groups.setdefault(info["machine_id"], {"mailboxes": {}, "observations": {}})
        mailbox = group["mailboxes"][name] = {k: v for k, v in info.items() if k in local}
        if info.get("subagents"):
            mailbox["running_subagents"] = sum(c["state"] == "running" for c in info["subagents"])
        if info.get("seen", "") > group["observations"].get("seen", ""):
            group["observations"] = {k: v for k, v in info.items() if k in shared}
    return groups


def describe(info):
    parts = ["online" if info["online"] else "offline"]
    if info.get("machine_id"):
        parts.append("host " + info["machine_id"])
    if info.get("tasks"):
        labels = info.get("providers")
        parts.append(", ".join(f"{task} ({labels[task]})" if isinstance(labels, dict) and task in labels else task
                               for task in info["tasks"]))
    for key, unit in (("cpus", " CPUs"), ("ram_gib", " GiB RAM"), ("gpu", ""),
                      ("free_disk_gib", " GiB free"), ("load_1m", " load 1m"),
                      ("load_5m", " load 5m"), ("load_15m", " load 15m"),
                      ("memory_pressure", " memory pressure"), ("power", " power"),
                      ("cpu_speed_limit_pct", "% CPU limit")):
        if info.get(key) is not None:
            parts.append(str(info[key]) + unit)
    if info.get("swapout_pages") is not None:
        parts.append(f"{info['swapout_pages']} pages swapped out in {info.get('sample_seconds')}s")
    return " · ".join(parts)


def planning(crew, store, command):
    workers = machines(crew, store)
    if not workers:
        return ""
    return ("\n\nCoordinator: " + json.dumps(sample()) +
            "\nMachines (last reported observations): " + json.dumps(by_host(workers)) +
            "\nMailboxes on one host share CPU, memory and GPU. Send to a mailbox name. "
            "Providers map task names to model tools on that host. Send the task name, a newline and the prompt. Use --model and --effort for provider tasks. "
            "Compare 1/5/15 minute load with CPU count, memory pressure, swap activity, CPU limits and queues. "
            "Recheck spikes before expanding work. Missing or stale readings are unknown." +
            f"\nChoose a mailbox and task yourself. Use {command} send MAILBOX 'TASK' --parent ID. "
            "The first line is the exact task name. Optional subsequent lines go to stdin. "
            "Offline work waits. Check machine list --by-host for current availability. "
            "Use machine fetch BRIEF_ID DIRECTORY for returned files.")


def require_machine(crew, name):
    if name not in crew.agents or crew.agents[name].provider != "machine":
        raise ChoirError("Configure this address with provider = 'machine' first.")


def pair(crew, store, name):
    require_machine(crew, name)
    with store._tx() as db:
        db.execute("INSERT OR IGNORE INTO machines(agent,binding) VALUES (?,?)",
                   (name, secrets.token_hex(24)))
        return db.execute("SELECT binding FROM machines WHERE agent=?", (name,)).fetchone()[0]


def decode_files(files):
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ChoirError("Invalid artifact list.")
    out = {}
    for name, value in files.items():
        if not NAME.fullmatch(name) or not isinstance(value, str):
            raise ChoirError("Invalid artifact.")
        out[name] = base64.b64decode(value, validate=True)
    if sum(map(len, out.values())) > MAX_BYTES:
        raise ChoirError("Artifact size limit exceeded.")
    return out


def reconnect(store, turn):
    """A machine owns its expired brief only while its original hold is intact.

    Explicit resume, cancellation or a newer claim permanently fences off this
    return. Normal provider leases still reject late completions.
    """
    if turn.state == "running" and store.renew_lease(turn.id, LEASE):
        return True
    store.expire_stale()
    with store._tx() as db:
        held = db.execute("""
            SELECT 1 FROM holds h JOIN failures f ON f.id=h.failure_id
            JOIN turns t ON t.id=f.turn_id
            WHERE h.agent=? AND t.id=? AND t.provider='machine' AND t.state='expired'
        """, (turn.agent, turn.id)).fetchone()
        if not held or len(turn.message_ids) != 1:
            return False
        mid = turn.message_ids[0]
        if not db.execute("""UPDATE deliveries SET state='in_turn',turn_id=?
            WHERE message_id=? AND state='unread' AND turn_id IS NULL
            AND NOT EXISTS (SELECT 1 FROM messages WHERE parent=? AND kind='result')""",
                          (turn.id, mid, mid)).rowcount:
            return False
        db.execute("UPDATE turns SET state='running',ended_at=NULL,lease_until=? WHERE id=?",
                   (iso(store.clock() + timedelta(seconds=LEASE)), turn.id))
        db.execute("DELETE FROM holds WHERE agent=?", (turn.agent,))
        store._event(db, "machine_reconnected", mid, turn.agent, turn.id)
        return True


def exchange(crew, store, req):
    """One poll, heartbeat or completion. A completion never claims more work."""
    name = req["name"]
    require_machine(crew, name)
    with store._tx() as db:
        row = db.execute("SELECT binding FROM machines WHERE agent=?", (name,)).fetchone()
        if not row or not secrets.compare_digest(row[0], req["binding"]):
            raise ChoirError("Wrong project or machine binding.")
        report = json.dumps(req["report"])
        if (len(report) > MAX_REPORT or not isinstance(req["report"], dict)
                or not isinstance(req["report"].get("tasks"), list)
                or not all(isinstance(t, str) and NAME.fullmatch(t) for t in req["report"]["tasks"])):
            raise ChoirError("Invalid machine report.")
        machine_id(name, req["report"])
        # Keep child samples outside the hardware report budget. Only a validated
        # heartbeat can attach them, and only to its own turn.
        info = dict(req["report"])
        for key in SAMPLE_KEYS:
            info.pop(key, None)
        if req["op"] != "ping":
            db.execute("UPDATE machines SET seen=?,report=? WHERE agent=?", (store.now(), json.dumps(info), name))
    if req["op"] == "poll":
        request = req["request"]
        if not re.fullmatch("[a-f0-9]{32}", request):
            raise ChoirError("Invalid poll request.")
        with store._db() as db:
            prior = db.execute("SELECT turn_id FROM machine_claims WHERE request=?", (request,)).fetchone()
        if prior:
            # Retry of the *same* poll before the worker started anything.
            turn = store.get_turn(prior[0])
            if turn.agent != name or not reconnect(store, turn):
                return {}
        else:
            turn = store.claim_wake(name, provider="machine", lease_s=LEASE, machine_request=request)
        if turn is None:
            return {}
        msg = store.get(turn.message_ids[0])
        if msg.kind != "brief":
            store.complete_turn(turn.id)
            return {}
        choice = store.selection(msg.id)
        if choice:
            task = msg.body.partition("\n")[0]
            providers = req["report"].get("providers")
            if not isinstance(providers, dict) or task not in providers:
                store.complete_turn(turn.id, "This task does not advertise model selection. No command ran.")
                return {}
        return {"turn": turn.id, "message": msg.id, "body": msg.body, **choice}
    turn = store.get_turn(req["turn"])
    if turn.agent != name or turn.provider != "machine" or turn.message_ids != [req["message"]]:
        raise ChoirError("Wrong machine turn.")
    if req["op"] == "ping":
        if not reconnect(store, turn):
            return {"active": False}
        children = subagents.clean(req.get("subagents"))
        providers = info.get("providers")
        if children and isinstance(providers, dict):
            task = store.get(req["message"]).body.partition("\n")[0]
            if subagents.reader(providers.get(task)):
                info.update(subagent_turn=turn.id, subagents=children,
                            subagent_provider=providers[task])
        with store._tx() as db:
            updated = db.execute("""UPDATE machines SET seen=?,report=? WHERE agent=? AND EXISTS
                       (SELECT 1 FROM turns WHERE id=? AND state='running')""",
                       (store.now(), json.dumps(info), name, turn.id))
            return {"active": updated.rowcount == 1}
    if req["op"] != "result":
        raise ChoirError("Invalid operation.")
    if turn.state == "ok":
        return {"accepted": True}  # completion committed, SSH acknowledgement lost
    files = decode_files(req["files"])
    text = req["text"]
    if not isinstance(text, str) or not text or len(text) > 32768:
        raise ChoirError("Invalid machine result.")
    if files:
        text += f"\nFiles for {req['message']}: " + ", ".join(sorted(files))
    if not reconnect(store, turn):
        return {"accepted": store.get_turn(turn.id).state == "ok"}
    try:
        store.complete_turn(turn.id, text, files=files)
    except TurnClosed:
        return {"accepted": store.get_turn(turn.id).state == "ok"}
    return {"accepted": True}


def fetch(store, message, dest):
    with store._db() as db:
        rows = db.execute("SELECT name,content FROM machine_files WHERE message=?", (message,)).fetchall()
    if not rows or not all(NAME.fullmatch(name) for name, _ in rows):
        raise ChoirError("No files available for this brief.")
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, data in rows:
        with (dest / name).open("xb") as f:
            f.write(data)


def cancel(crew, store, message, sender, turn_id=None):
    msg = store.get(message)
    require_machine(crew, msg.recipient)
    if sender not in (OPERATOR, msg.sender):
        raise ChoirError("Only the sender or operator can cancel this brief.")
    with store._tx() as db:
        if turn_id:
            store._check_lease(db, turn_id, sender)
        if not db.execute("UPDATE deliveries SET state='done' WHERE message_id=? AND state='unread'",
                          (msg.id,)).rowcount:
            raise ChoirError("Only queued work can be cancelled. Check the running turn.")
        # An expired task owns its hold. Cancelling a different queued
        # brief must leave that task eligible for reconnect.
        held = db.execute("""
            SELECT t.message_ids FROM holds h JOIN failures f ON f.id=h.failure_id
            JOIN turns t ON t.id=f.turn_id
            WHERE h.agent=? AND t.agent=h.agent AND t.provider='machine'
        """, (msg.recipient,)).fetchone()
        if held and json.loads(held[0]) == [msg.id]:
            db.execute("DELETE FROM holds WHERE agent=?", (msg.recipient,))
        store._reply(db, msg, "Machine assignment cancelled. Check for partial work before retrying.", True)


def command(args):
    from .cli import _crew, _me
    import os
    import sqlite3
    try:
        if args.action == "connect":
            from .worker import connect
            return connect(args.config, args.once)
        crew = _crew(args)
        store = crew.store()
        if args.action == "pair":
            print(pair(crew, store, args.name))
        elif args.action == "list":
            workers = machines(crew, store)
            print(json.dumps(by_host(workers) if args.by_host else workers, indent=2))
        elif args.action == "fetch":
            fetch(store, args.message, args.dest)
        elif args.action == "cancel":
            cancel(crew, store, args.message, _me(), os.environ.get("CHOIR_TURN"))
        else:
            raw = sys.stdin.buffer.read(FRAME + 1)
            if len(raw) > FRAME:
                raise ChoirError("Message too large.")
            print(json.dumps(exchange(crew, store, json.loads(raw))))
    except KeyboardInterrupt:
        return 130
    except sqlite3.OperationalError:
        print("Machine database unavailable. Retry later.", file=sys.stderr)
        return 75
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise ChoirError(f"Machine request failed ({type(exc).__name__}). Check settings and paths.") from None


def add_commands(sub):
    p = sub.add_parser("machine", help="connect a worker over SSH or inspect its tasks")
    p.set_defaults(fn=command)
    modes = p.add_subparsers(dest="action", required=True)
    listing = modes.add_parser("list", help="show machines and latest capacity")
    listing.add_argument("--by-host", action="store_true", help="group mailboxes sharing a machine")
    modes.add_parser("pair", help="print the private link ID").add_argument("name")
    c = modes.add_parser("connect", help="pull tasks from the coordinator")
    c.add_argument("config", type=Path)
    c.add_argument("--once", action="store_true", help="finish at most one job")
    f = modes.add_parser("fetch", help="save returned files in a new directory")
    f.add_argument("message")
    f.add_argument("dest", type=Path)
    modes.add_parser("cancel", help="cancel a queued brief").add_argument("message")
    modes.add_parser("exchange", help="internal SSH protocol")
