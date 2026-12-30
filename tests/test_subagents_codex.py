"""Codex child reporting against a fixture state database. No account or model call."""
import calendar
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import ANY, patch

from choir import board, machines, subagents, worker
from choir.crew import AgentConfig, init_home
from choir.providers.base import TurnRequest
from choir.providers.codex import CodexProvider
from choir.store import utc_now
from choir.subagents import codex

# The parts of codex-rs/state's schema the reader uses, as of state_5.sqlite.
SCHEMA = """
CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, source TEXT NOT NULL,
    cwd TEXT NOT NULL, title TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0,
    first_user_message TEXT NOT NULL DEFAULT '', agent_nickname TEXT, agent_role TEXT,
    model TEXT, created_at_ms INTEGER, updated_at_ms INTEGER);
CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL,
    child_thread_id TEXT NOT NULL PRIMARY KEY, status TEXT NOT NULL);
"""
START = "Fri Dec 25 09:00:00 2026"
STARTED = calendar.timegm(time.strptime(START, "%a %b %d %H:%M:%S %Y"))


class CodexChildren(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "codex-home"
        self.home.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.db_path = self.home / "state_5.sqlite"
        self.db = sqlite3.connect(self.db_path)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        ps = patch("subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, f"{os.getuid()} {START}\n"))
        self.ps = ps.start()
        self.addCleanup(ps.stop)

    def thread(self, tid, *, source="exec", cwd=None, created=STARTED + 1, role=None,
               model=None, archived=0, parent=None, status="open", updated=None):
        self.db.execute("""INSERT INTO threads (id, rollout_path, source, cwd, title, archived,
                           first_user_message, agent_nickname, agent_role, model, created_at_ms,
                           updated_at_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (tid, "/private/rollout.jsonl", source, str(cwd or self.work), "private-title",
                         archived, "private-prompt", "Private-Nick", role, model, created * 1000,
                         int((created if updated is None else updated) * 1000)))
        if parent:
            self.db.execute("INSERT INTO thread_spawn_edges VALUES (?,?,?)", (parent, tid, status))
        self.db.commit()

    def family(self):
        self.thread("parent-thread")
        self.thread("child-a", source='{"subagent":{}}', role="explorer", model="gpt-5.5",
                    parent="parent-thread", updated=time.time() - 5)
        # Done with its task but never closed: Codex leaves the edge open.
        self.thread("child-idle", source='{"subagent":{}}', role="idle", parent="parent-thread")
        self.thread("child-b", source='{"subagent":{}}', role="worker", parent="parent-thread",
                    status="closed")
        self.thread("child-c", source='{"subagent":{}}', role="<private>", model="a/b",
                    parent="parent-thread", status="paused")

    def read(self, **kw):
        kw.setdefault("cwd", str(self.work))
        return codex.observe(77, kw.pop("launched", None), profile=self.home, **kw)

    def test_children_of_the_matching_exec_thread(self):
        self.family()
        self.thread("elsewhere", cwd=self.root)
        self.thread("elsewhere-child", source='{"subagent":{}}', cwd=self.root,
                    parent="elsewhere", role="other")
        rows = self.read()
        self.assertEqual(rows[0]["state"], "running")
        self.assertEqual(sorted(r["state"] for r in rows), ["finished", "running", "unknown", "unknown"])
        running, finished = (next(r for r in rows if r["state"] == s) for s in ("running", "finished"))
        unknown, idle = sorted((r for r in rows if r["state"] == "unknown"), key=lambda r: r["kind"])
        self.assertEqual((running["kind"], running["model"], running["state"]),
                         ("explorer", "gpt-5.5", "running"))
        self.assertIn("elapsed_s", running)
        self.assertEqual((finished["kind"], finished["state"]), ("worker", "finished"))
        self.assertNotIn("elapsed_s", finished)
        self.assertEqual((unknown["kind"], unknown["model"]), ("Agent", None))
        self.assertEqual(idle["kind"], "idle")
        self.assertNotIn("elapsed_s", idle)
        text = json.dumps(rows)
        for secret in ("private", "Private", "child-", "parent", "other"):
            self.assertNotIn(secret, text)
        self.assertEqual(self.read(launched=STARTED), rows)

    def test_ambiguous_old_or_stale_turns_show_nothing(self):
        self.family()
        self.thread("archived", archived=1)
        self.thread("from-tui", source="cli")
        self.thread("before-launch", created=STARTED - 60)
        self.assertEqual(len(self.read()), 4)
        self.assertFalse(self.read(launched=STARTED - 60))   # marker older than the process
        self.assertFalse(self.read(cwd=str(self.root)))
        self.assertFalse(codex.observe(77, profile=self.home))   # no folder, no match
        self.thread("second-turn")
        self.assertFalse(self.read())
        self.ps.return_value = subprocess.CompletedProcess([], 0, "")
        self.assertFalse(self.read())
        self.ps.return_value = subprocess.CompletedProcess([], 0, f"{os.getuid() + 1} {START}")
        self.assertFalse(self.read())

    def test_previous_turn_just_before_launch_is_not_the_parent(self):
        self.thread("previous", created=STARTED - 1)
        self.thread("other-child", source='{"subagent":{}}', parent="previous")
        self.assertEqual(self.read(), [])
        self.family()
        self.assertEqual(len(self.read()), 4)

    def test_schema_and_version_changes_fail_closed(self):
        self.family()
        self.assertIn("undocumented state_5.sqlite. A Codex update", codex.diagnose(self.home))
        newer = sqlite3.connect(self.home / "state_6.sqlite")
        newer.executescript(SCHEMA.replace("agent_role", "agent_kind"))
        newer.close()
        self.assertFalse(self.read())
        self.assertIn("state_6.sqlite does not have the layout", codex.diagnose(self.home))
        (self.home / "state_6.sqlite").unlink()
        newer = sqlite3.connect(self.home / "state_6.sqlite")
        newer.executescript(SCHEMA)
        newer.close()
        self.assertIn("newer than the tested state_5.sqlite", codex.diagnose(self.home))
        (self.home / "state_6.sqlite").unlink()
        (self.home / "state_7.sqlite").symlink_to(self.db_path)
        self.assertFalse(self.read())
        (self.home / "state_7.sqlite").unlink()
        self.db.execute("DROP TABLE thread_spawn_edges")
        self.db.commit()
        self.assertFalse(self.read())
        self.assertIn("no Codex state file", codex.diagnose(self.root / "missing"))

    def test_task_cwd(self):
        self.assertEqual(codex.task_cwd(["codex", "exec", "-"], "/w"), "/w")
        self.assertEqual(codex.task_cwd(["codex", "exec", "-C", "sub", "-"], "/w"), "/w/sub")
        self.assertEqual(codex.task_cwd(["codex", "exec", "--cd=/abs", "-"], "/w"), "/abs")
        self.assertEqual(codex.task_cwd(["codex", "exec", "-C"], "/w"), "/w")


class CodexBoard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.crew = init_home(self.root / "crew", [
            AgentConfig("coder", "codex"), AgentConfig("desk", "machine")])
        self.clock = utc_now()
        self.store = self.crew.store(clock=lambda: self.clock)
        self.rows = [dict(id="3"*12, kind="explorer", model="gpt-5.5", state="running", elapsed_s=4)]

    def test_local_turn_writes_marker_and_board_names_codex(self):
        self.store.send("you", "coder", "work")
        t = self.store.claim_wake("coder", provider="codex")
        env = {"CHOIR_HOME": str(self.crew.home), "CHOIR_TURN": t.id}
        marker = self.crew.home / (t.id + ".pid")

        def during(*args, **kwargs):
            record = json.loads(marker.read_text())
            self.assertEqual(record, dict(pid=91, provider="codex", cwd=str(self.root)))
            snap = board.snapshot(self.crew, self.store)
            agent = snap["agents"][0]
            self.assertEqual((agent["subagents"], agent["subagent_provider"]), (self.rows, "codex"))
            self.assertIn("Codex subagent · running · explorer", board.render_text(snap))
            self.assertIn("<p>Codex subagents</p>", board.render_html(snap))
            return ('{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
                    '{"type":"turn.completed","usage":{"input_tokens":3}}', "")

        req = TurnRequest("coder", "work", str(self.root), env=env)
        with patch("subprocess.Popen") as proc, \
             patch.object(subagents.codex, "observe", return_value=self.rows) as probe, \
             patch.object(CodexProvider, "binary", return_value="codex"):
            proc.return_value.pid = 91
            proc.return_value.returncode = 0
            proc.return_value.communicate.side_effect = during
            self.assertTrue(CodexProvider().run_turn(req).ok)
        probe.assert_called_with(91, ANY, cwd=str(self.root))
        self.assertFalse(marker.exists())

    def test_remote_codex_task_reports_children(self):
        link = machines.pair(self.crew, self.store, "desk")
        report = dict(tasks=["review"], providers=dict(review="codex"))
        self.store.send("coder", "desk", "review")
        ids = machines.exchange(self.crew, self.store, dict(
            op="poll", name="desk", binding=link, report=report, request="c"*32))
        ping = dict(op="ping", name="desk", binding=link, report=report, subagents=self.rows, **ids)
        self.assertTrue(machines.exchange(self.crew, self.store, ping)["active"])
        snap = board.snapshot(self.crew, self.store)
        self.assertEqual(snap["agents"][1]["subagent_provider"], "codex")
        self.assertIn("Codex subagent · running", board.render_text(snap))
        report["providers"]["review"] = ["codex"]
        self.assertTrue(machines.exchange(self.crew, self.store, ping)["active"])
        agent = board.snapshot(self.crew, self.store)["agents"][1]
        self.assertEqual(agent["subagents"], [])
        self.assertIsNone(agent["subagent_provider"])

    def test_worker_observes_codex_in_its_task_folder(self):
        calls = []
        def call(cfg, req):
            calls.append(req)
            if req["op"] == "poll":
                return dict(turn="turn", message="msg", body="task")
            return dict(active=True, accepted=True)
        cfg = dict(tasks={"task": [sys.executable, "-C", "sub", "-c", "print(1)"]},
                   workdir=str(self.root), providers={"task": "codex"})
        with patch.object(subagents.codex, "observe", return_value=self.rows) as probe, \
             patch("subprocess.Popen") as launch:
            proc = launch.return_value
            proc.pid = 42
            proc.wait.side_effect = [subprocess.TimeoutExpired("task", 15), 0]
            worker.cycle(cfg, self.root / "pending", call)
        probe.assert_called_once_with(42, cwd=os.path.join(str(self.root), "sub"),
                                      profile=Path.home() / ".codex")
        self.assertEqual(calls[1]["subagents"], self.rows)


if __name__ == "__main__":
    unittest.main()
