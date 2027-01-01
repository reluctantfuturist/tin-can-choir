"""Antigravity child reporting against a fixture state folder. No account or model call."""
import calendar
from datetime import datetime, timezone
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

from choir import board, subagents, worker
from choir.crew import AgentConfig, init_home
from choir.providers.antigravity import AntigravityProvider
from choir.providers.base import TurnRequest
from choir.store import utc_now
from choir.subagents import antigravity

# conversation_summaries.db as agy 1.5.5 writes it (summary schema 4).
SCHEMA = """
CREATE TABLE `conversation_summaries` (`conversation_id` text,`title` text NOT NULL DEFAULT "",
  `preview` text NOT NULL DEFAULT "",`step_count` integer NOT NULL DEFAULT 0,
  `last_modified_time` datetime NOT NULL,`workspace_uris` text NOT NULL,
  `status` text NOT NULL DEFAULT "",`source` text NOT NULL DEFAULT "",
  `project_id` text NOT NULL DEFAULT "",`agent_name` text NOT NULL DEFAULT "",
  `parent_conversation_id` text NOT NULL DEFAULT "",`nesting_depth` integer NOT NULL DEFAULT 0,
  `battle_id` text NOT NULL DEFAULT "",`winning_conversation_id` text NOT NULL DEFAULT "",
  `not_fully_idle` numeric NOT NULL DEFAULT false,`killed` numeric NOT NULL DEFAULT false,
  `last_user_input_time` datetime NOT NULL,`last_user_input_step_index` integer NOT NULL DEFAULT -1,
  `app_data_dir` text NOT NULL DEFAULT "",`raw_summary` blob,`group_id` text NOT NULL DEFAULT "",
  non_top_level NUMERIC NOT NULL DEFAULT 0, pinned NUMERIC NOT NULL DEFAULT 0,
  coordinator NUMERIC NOT NULL DEFAULT 0, has_waiting_steps NUMERIC NOT NULL DEFAULT 0,
  spawner_conversation_id TEXT NOT NULL DEFAULT '',PRIMARY KEY (`conversation_id`));
CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO summarystore_meta VALUES ('schema_version', '4');
"""
START = "Fri Dec 25 09:00:00 2026"
STARTED = calendar.timegm(time.strptime(START, "%a %b %d %H:%M:%S %Y"))
RUNNING, IDLE = "CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_IDLE"


def stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f+00:00")


class AntigravityChildren(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "antigravity-cli"
        (self.home / "brain").mkdir(parents=True)
        self.work = self.root / "work"
        self.work.mkdir()
        self.db_path = self.home / "conversation_summaries.db"
        self.db = sqlite3.connect(self.db_path)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        ps = patch("subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, f"{os.getuid()} {START}\n"))
        self.ps = ps.start()
        self.addCleanup(ps.stop)

    def summary(self, cid, *, parent="", cwd=None, status=RUNNING, agent="", killed=0,
                busy=1, last_input=STARTED + 1):
        self.db.execute(
            """INSERT INTO conversation_summaries (conversation_id, title, preview,
               last_modified_time, workspace_uris, status, agent_name, parent_conversation_id,
               spawner_conversation_id, not_fully_idle, killed, last_user_input_time)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cid, "private-title", "private-preview", stamp(time.time()),
             json.dumps([Path(cwd or self.work).as_uri()]), status, agent, parent, parent,
             busy, killed, stamp(last_input) if last_input else "0001-01-01 00:00:00+00:00"))
        self.db.commit()

    def spawn(self, cid, parent, *, model=None, touched=None, size=None, sender=None):
        """What agy writes live when ``parent`` starts ``cid``."""
        sysdir = self.home / "brain" / cid / ".system_generated"
        (sysdir / "messages").mkdir(parents=True)
        (sysdir / "logs").mkdir()
        msg = {"id": "m-" + cid, "recipient": cid, "sender": sender or parent,
               "timestamp": "2026-12-25T09:00:03.5Z", "content": "private-prompt"}
        if size:
            msg["content"] = "x" * size
        (sysdir / "messages" / ("m-" + cid + ".json")).write_text(json.dumps(msg))
        steps = [{"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "private-prompt"}]
        if model:
            steps.append({"step_index": 1, "type": "PLANNER_RESPONSE", "model": model})
        log = sysdir / "logs" / "transcript.jsonl"
        log.write_text("".join(json.dumps(s) + "\n" for s in steps))
        if touched is not None:
            os.utime(log, (touched, touched))

    def read(self, **kw):
        kw.setdefault("cwd", str(self.work))
        return antigravity.observe(77, kw.pop("launched", None), profile=self.home, **kw)

    def family(self):
        self.summary("parent-conv")
        # Running: agy writes no summary row for a child until it stops.
        self.spawn("child-live", "parent-conv", model="gemini-helium-high")
        self.spawn("child-quiet", "parent-conv", touched=time.time() - 600)
        self.spawn("child-done", "parent-conv", model="gemini-4-hydrogen-low")
        self.summary("child-done", parent="parent-conv", status=IDLE, busy=0, agent="research",
                     last_input=None)
        self.summary("child-killed", parent="parent-conv", status=RUNNING, killed=1,
                     agent="self", last_input=None)
        self.summary("child-odd", parent="parent-conv", status="CASCADE_RUN_STATUS_NEW",
                     agent="<private>", busy=0, last_input=None)

    def test_children_of_the_matching_turn(self):
        self.family()
        self.summary("elsewhere", cwd=self.root)
        self.spawn("elsewhere-child", "elsewhere", model="x")
        rows = self.read()
        self.assertEqual(rows[0]["state"], "running")
        self.assertEqual(sorted(r["state"] for r in rows),
                         ["finished", "finished", "running", "unknown", "unknown"])
        running = rows[0]
        self.assertEqual((running["kind"], running["model"]), ("Agent", "gemini-helium-high"))
        self.assertIn("elapsed_s", running)
        finished = {r["kind"]: r for r in rows if r["state"] == "finished"}
        self.assertEqual(finished["research"]["model"], "gemini-4-hydrogen-low")
        self.assertIn("self", finished)
        self.assertNotIn("elapsed_s", finished["research"])
        unknown = sorted((r for r in rows if r["state"] == "unknown"), key=lambda r: r["kind"])
        self.assertEqual([r["kind"] for r in unknown], ["Agent", "Agent"])
        text = json.dumps(rows)
        for secret in ("private", "child-", "parent", "elsewhere", "m-child"):
            self.assertNotIn(secret, text)
        self.assertEqual(self.read(launched=STARTED), rows)

    def test_a_busy_row_needs_a_recent_transcript(self):
        self.summary("parent-conv")
        self.spawn("waiting", "parent-conv", touched=time.time() - 600)
        self.summary("waiting", parent="parent-conv", status=RUNNING, last_input=None)
        self.assertEqual([r["state"] for r in self.read()], ["unknown"])

    def test_only_messages_from_the_parent_to_the_folder_count(self):
        self.summary("parent-conv")
        self.spawn("from-sibling", "parent-conv", sender="someone-else")
        self.spawn("too-big", "parent-conv", size=antigravity.MAX_MESSAGE)
        (self.home / "brain" / "no-messages").mkdir()
        self.assertEqual(self.read(), [])
        self.spawn("good", "parent-conv")
        self.assertEqual(len(self.read()), 1)

    def test_ambiguous_old_or_stale_turns_show_nothing(self):
        self.family()
        self.summary("before-launch", last_input=STARTED - 60)
        self.assertEqual(len(self.read()), 5)
        self.assertFalse(self.read(launched=STARTED - 60))   # marker older than the process
        self.assertFalse(self.read(cwd=str(self.root)))
        self.assertFalse(antigravity.observe(77, profile=self.home))   # no folder, no match
        self.summary("second-turn")
        self.assertFalse(self.read())
        self.ps.return_value = subprocess.CompletedProcess([], 0, "")
        self.assertFalse(self.read())
        self.ps.return_value = subprocess.CompletedProcess([], 0, f"{os.getuid() + 1} {START}")
        self.assertFalse(self.read())

    def test_previous_turn_just_before_launch_is_not_the_parent(self):
        self.summary("previous", last_input=STARTED - 1)
        self.spawn("other-child", "previous")
        self.assertEqual(self.read(), [])

    def test_symlinked_folder_the_real_path_matches(self):
        link = self.root / "link"
        link.symlink_to(self.work)
        self.summary("parent-conv", cwd=os.path.realpath(self.work))
        self.spawn("child", "parent-conv")
        self.assertEqual(len(self.read(cwd=str(link))), 1)

    def test_schema_and_version_changes_fail_closed(self):
        self.family()
        self.assertIn("undocumented conversation_summaries.db and brain folder. An agy update",
                      antigravity.diagnose(self.home))
        self.db.execute("UPDATE summarystore_meta SET value = '5'")
        self.db.commit()
        self.assertIn("at schema 5 (newer; tested: 4)", antigravity.diagnose(self.home))
        self.assertEqual(len(self.read()), 5, "a new version is read while the columns fit")
        self.db.execute("ALTER TABLE conversation_summaries RENAME COLUMN killed TO stopped")
        self.db.commit()
        self.assertFalse(self.read())
        self.assertIn("does not have the layout", antigravity.diagnose(self.home))
        self.assertIn("no Antigravity conversation summary",
                      antigravity.diagnose(self.root / "missing"))
        self.db.close()
        self.db_path.rename(self.home / "real.db")
        self.db_path.symlink_to(self.home / "real.db")
        self.assertFalse(self.read())
        self.db = sqlite3.connect(self.home / "real.db")

    def test_symlinked_home_or_brain_shows_nothing_live(self):
        self.family()
        linked = self.root / "linked-home"
        linked.symlink_to(self.home)
        self.assertFalse(antigravity.observe(77, profile=linked, cwd=str(self.work)))
        brain = self.home / "brain"
        brain.rename(self.home / "brain-real")
        brain.symlink_to(self.home / "brain-real")
        self.assertEqual(sorted(r["state"] for r in self.read()),
                         ["finished", "finished", "unknown"], "summary rows only")

    def test_task_cwd(self):
        self.assertEqual(antigravity.task_cwd(["agy", "--add-dir", "x"], "/w"), "/w")


class AntigravityBoard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.crew = init_home(self.root / "crew", [AgentConfig("scout", "antigravity")])
        self.clock = utc_now()
        self.store = self.crew.store(clock=lambda: self.clock)
        self.rows = [dict(id="4"*12, kind="research", model="gemini-helium-high",
                          state="running", elapsed_s=4)]

    def test_local_turn_writes_marker_and_board_names_antigravity(self):
        self.store.send("you", "scout", "work")
        t = self.store.claim_wake("scout", provider="antigravity")
        env = {"CHOIR_HOME": str(self.crew.home), "CHOIR_TURN": t.id}
        marker = self.crew.home / (t.id + ".pid")

        def during(*args, **kwargs):
            record = json.loads(marker.read_text())
            self.assertEqual(record, dict(pid=93, provider="antigravity", cwd=str(self.root)))
            snap = board.snapshot(self.crew, self.store)
            agent = snap["agents"][0]
            self.assertEqual((agent["subagents"], agent["subagent_provider"]),
                             (self.rows, "antigravity"))
            self.assertIn("Antigravity subagent · running · research", board.render_text(snap))
            return ('{"event":"result","result":{"status":"SUCCESS","response":"done"}}', "")

        req = TurnRequest("scout", "work", str(self.root), env=env)
        with patch("subprocess.Popen") as proc, \
             patch.object(subagents.antigravity, "observe", return_value=self.rows) as probe, \
             patch.object(AntigravityProvider, "binary", return_value="agy"):
            proc.return_value.pid = 93
            proc.return_value.returncode = 0
            proc.return_value.communicate.side_effect = during
            self.assertTrue(AntigravityProvider().run_turn(req).ok)
        probe.assert_called_with(93, ANY, cwd=str(self.root))
        self.assertFalse(marker.exists())

    def test_worker_observes_antigravity_in_its_workdir(self):
        calls = []

        def call(cfg, req):
            calls.append(req)
            if req["op"] == "poll":
                return dict(turn="turn", message="msg", body="task")
            return dict(active=True, accepted=True)
        cfg = dict(tasks={"task": [sys.executable, "-c", "print(1)"]},
                   workdir=str(self.root), providers={"task": "antigravity"})
        with patch.object(subagents.antigravity, "observe", return_value=self.rows) as probe, \
             patch("subprocess.Popen") as launch:
            proc = launch.return_value
            proc.pid = 43
            proc.wait.side_effect = [subprocess.TimeoutExpired("task", 15), 0]
            worker.cycle(cfg, self.root / "pending", call)
        probe.assert_called_once_with(43, cwd=str(self.root),
                                      profile=Path.home() / ".gemini" / "antigravity-cli")
        self.assertEqual(calls[1]["subagents"], self.rows)


if __name__ == "__main__":
    unittest.main()
