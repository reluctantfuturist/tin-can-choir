"""Exercise Claude child reporting without an account, model call or SSH server."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import ANY, patch

from choir import board, machines, subagents, worker
from choir.crew import AgentConfig, init_home
from choir.providers.base import TurnRequest
from choir.providers.claude import ClaudeProvider
from choir.store import utc_now


class Subagents(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.crew = init_home(self.root / "crew", [
            AgentConfig("lead", "claude"), AgentConfig("desk", "machine")])
        self.clock = utc_now()
        self.store = self.crew.store(clock=lambda: self.clock)
        self.profile = self.root / "profile"
        (self.profile / "sessions").mkdir(parents=True)
        self.start = "Fri Dec 25 09:00:00 2026"
        self.ps = subprocess.CompletedProcess([], 0, f"{os.getuid()} {self.start} /bin/claude")
        self.env = {"CHOIR_HOME": str(self.crew.home), "CLAUDE_CONFIG_DIR": str(self.profile)}

    def native(self, pid, sid):
        record = dict(sessionId=sid, pid=pid, startedAt=int(time.time()*1000), procStart=self.start)
        (self.profile / "sessions" / f"{pid}.json").write_text(json.dumps(record))
        folder = self.profile / "projects" / "private-project" / sid / "subagents"
        folder.mkdir(parents=True)
        return folder

    def test_slow_startup_and_reused_pid(self):
        launched = int(datetime(2026, 12, 25, 9, tzinfo=timezone.utc).timestamp())
        folder = self.native(321, "slow-session")
        (folder / "agent-one.meta.json").write_text('{"agentType":"Explore"}')
        record = self.profile / "sessions" / "321.json"
        data = json.loads(record.read_text())
        data["startedAt"] = (launched + 30) * 1000
        record.write_text(json.dumps(data))
        self.store.send("you", "lead", "work")
        turn = self.store.claim_wake("lead", provider="claude")
        marker = self.crew.home / (turn.id + ".pid")
        marker.write_text('{"pid":321}')
        with patch.dict(os.environ, self.env), patch("subprocess.run", return_value=self.ps):
            os.utime(marker, (launched, launched))
            agent = board.snapshot(self.crew, self.store)["agents"][0]
            self.assertEqual(agent["subagents"][0]["kind"], "Explore")
            # The same live process cannot belong to a turn launched a minute earlier.
            os.utime(marker, (launched - 60, launched - 60))
            self.assertEqual(board.snapshot(self.crew, self.store)["agents"][0]["subagents"], [])

    def test_live_provider_and_board(self):
        self.store.send("you", "lead", "work")
        t = self.store.claim_wake("lead", provider="claude")
        self.env["CHOIR_TURN"] = t.id
        marker = self.crew.home / (t.id + ".pid")
        folder = self.native(321, "private-sid")
        first = folder / "agent-private-id.meta.json"
        first.write_text(json.dumps(dict(agentType="Explore", model="sonnet", description="private-text")))
        (folder / "agent-second.meta.json").write_text('{"agentType":"Plan","finished":true}')
        other = self.native(322, "other-sid")
        (other / first.name).write_text('{"agentType":"Other"}')

        def during(*args, **kwargs):
            self.assertTrue(marker.exists())
            snap = board.snapshot(self.crew, self.store)
            self.assertEqual(len(snap["turns"]), 1)
            self.assertEqual(len(snap["agents"]), 2)
            self.assertIsNone(snap["agents"][0]["usage"])
            active, finished = snap["agents"][0]["subagents"]
            self.assertEqual((active["kind"], active["model"]), ("Explore", "sonnet"))
            self.assertIn("elapsed_s", active)
            self.assertEqual(finished["state"], "finished")
            self.assertNotIn("elapsed_s", finished)
            self.assertIsNone(finished["model"])
            self.assertIn("Subagents · 1 of 2 running", board.render_html(snap))
            self.assertIn("Claude subagent · running · Explore", board.render_text(snap))
            self.assertEqual(snap["agents"][0]["subagent_provider"], "claude")
            for secret in ("private-", "Other", "description", "sessionId"):
                self.assertNotIn(secret, json.dumps(snap))
            first.write_text('{"agentType":"Explore","finished":true}')
            updated = board.snapshot(self.crew, self.store)["agents"][0]["subagents"]
            self.assertEqual({r["state"] for r in updated}, {"finished"})
            self.assertIn(active["id"], {r["id"] for r in updated})
            return '{"type":"result","result":"done","usage":{"input_tokens":7}}', ""

        req = TurnRequest("lead", "work", str(self.root), env=self.env)
        with patch.dict(os.environ, self.env), patch("subprocess.Popen") as proc, \
             patch("subprocess.run", return_value=self.ps), patch.object(ClaudeProvider, "binary", return_value="claude"):
            proc.return_value.pid = 321
            proc.return_value.returncode = 0
            proc.return_value.communicate.side_effect = during
            result = ClaudeProvider().run_turn(req)
        self.assertTrue(result.ok)
        self.assertFalse(marker.exists())
        self.store.complete_turn(t.id, result.text, usage=result.usage)
        agent = board.snapshot(self.crew, self.store)["agents"][0]
        self.assertEqual(agent["subagents"], [])
        self.assertIsNone(agent["subagent_provider"])
        self.assertEqual(agent["usage"], {"input_tokens": 7})

    def test_registry_and_marker_provider(self):
        self.assertIs(subagents.reader("claude"), subagents.claude)
        for name in ("muse", "offline", "machine", None):
            self.assertIsNone(subagents.reader(name))
        turn = "t_" + "b"*22
        marker = self.crew.home / (turn + ".pid")
        rows = [dict(id="2"*12, kind="Plan", model=None, state="running")]
        with patch.object(subagents.claude, "observe", return_value=rows) as probe:
            with subagents.tracker("claude", str(self.root))(
                    dict(CHOIR_HOME=str(self.crew.home), CHOIR_TURN=turn), 55):
                record = json.loads(marker.read_text())
                self.assertEqual(record, dict(pid=55, provider="claude", cwd=str(self.root)))
                self.assertEqual(subagents.local(self.crew.home, turn, "claude"), rows)
                self.assertEqual(subagents.local(self.crew.home, turn, "muse"), [])
                marker.write_text(json.dumps(dict(pid=55, provider="other")))
                self.assertEqual(subagents.local(self.crew.home, turn, "claude"), [])
                marker.write_text(json.dumps(dict(pid=55)))   # written by an older Choir
                self.assertEqual(subagents.local(self.crew.home, turn, "claude"), rows)
            probe.assert_called_with(55, ANY, cwd=None)
        self.assertFalse(marker.exists())

    def test_ambiguous_dead_and_unsafe_metadata(self):
        folder = self.native(14, "child-session")
        good = folder / "agent-first.meta.json"
        good.write_text('{"agentType":"<private>","model":"private/path","finished":"no"}')
        (folder / "agent-link.meta.json").symlink_to(good)
        (folder / "agent-big.meta.json").write_bytes(b" " * 65537)
        (folder / "agent-bad.meta.json").write_bytes(b"{")
        (folder / "agent-output.jsonl").write_text('{"agentType":"private"}')
        with patch("subprocess.run", return_value=self.ps) as ps:
            def read():
                return subagents.claude.observe(14, profile=self.profile)
            only, = read()
            self.assertEqual((only["kind"], only["model"], only["state"]), ("Agent", None, "unknown"))
            ps.return_value = subprocess.CompletedProcess([], 0, self.ps.stdout.replace("2026", "2025"))
            self.assertFalse(read())
            ps.return_value = subprocess.CompletedProcess([], 0, self.ps.stdout.replace("/bin/claude", "/claude/versions/1.2"))
            self.assertEqual(read(), [only])
            self.assertFalse(subagents.claude.observe(14, 1, profile=self.profile))
            alias = self.profile / "projects" / "alias"
            alias.symlink_to(folder.parent.parent)
            self.assertEqual(read(), [only])
            (self.profile / "projects" / "other" / "child-session" / "subagents").mkdir(parents=True)
            self.assertFalse(read())
        with subagents.tracker("claude")(dict(CHOIR_HOME=str(self.root / "missing"), CHOIR_TURN="t_" + "a"*22), 13):
            pass

    def test_remote_sample_expires_and_cannot_follow_mailbox(self):
        link = machines.pair(self.crew, self.store, "desk")
        report = dict(tasks=["review"], providers=dict(review="claude"))
        def exchange(op, **request):
            return machines.exchange(self.crew, self.store, dict(op=op, name="desk",
                                     binding=link, report=report, **request))
        def agent():
            return board.snapshot(self.crew, self.store)["agents"][1]
        self.store.send("lead", "desk", "review")
        job = exchange("poll", request="a"*32)
        rows = [dict(id="4"*12, kind="Explore", model="opus", state="running", elapsed_s=12,
                     prompt="private-data", sessionId="private-id")]
        self.assertTrue(exchange("ping", **job, subagents=rows)["active"])
        self.assertEqual(agent()["subagents"][0]["kind"], "Explore")
        grouped = machines.by_host(machines.machines(self.crew, self.store))
        self.assertEqual(grouped["desk"]["mailboxes"]["desk"]["running_subagents"], 1)
        self.assertNotIn("Explore", json.dumps(grouped))
        self.assertNotIn("private", json.dumps(machines.machines(self.crew, self.store)))
        self.assertIn("Explore", board.render_text(board.snapshot(self.crew, self.store)))
        self.clock += timedelta(seconds=61)
        self.assertEqual(agent()["subagents"], [])
        self.assertTrue(exchange("ping", **job, subagents=rows)["active"])
        self.assertTrue(agent()["subagents"])
        self.clock += timedelta(seconds=machines.LEASE+1)
        self.assertEqual(agent()["subagents"], [])
        self.store.expire_stale()
        self.store.resume("desk")
        new = exchange("poll", request="b"*32)
        self.assertFalse(exchange("ping", **job, subagents=rows)["active"])
        self.assertEqual(agent()["subagents"], [])
        self.assertTrue(exchange("ping", **new, subagents=rows)["active"])
        report["providers"] = {"review": "muse"}
        self.assertTrue(exchange("ping", **new, subagents=rows)["active"])
        self.assertEqual(agent()["subagents"], [])
        report["providers"] = {"review": "claude"}
        self.assertTrue(exchange("ping", **new, subagents=rows)["active"])
        self.assertTrue(exchange("result", **new, text="done", files={})["accepted"])
        self.assertEqual(agent()["subagents"], [])

    def test_only_claude_worker_heartbeats_include_children(self):
        calls = []
        def call(cfg, req):
            calls.append(req)
            if req["op"] == "poll":
                return dict(turn="turn", message="msg", body="task")
            return dict(active=True, accepted=True)
        cfg = dict(tasks={"task": [sys.executable, "-c", "print(1)"]}, workdir=str(self.root))
        rows = [{"id": "1"*12, "kind": "Plan", "model": None, "state": "running"}]
        with patch.object(subagents.claude, "observe", return_value=rows) as probe:
            for provider in ("claude", "muse"):
                cfg["providers"] = {"task": provider}
                with patch("subprocess.Popen") as launch:
                    proc = launch.return_value
                    proc.pid = 41
                    proc.wait.side_effect = [subprocess.TimeoutExpired("task", 15), 0]
                    worker.cycle(cfg, self.root / "pending", call)
                poll, ping, result = calls
                self.assertNotIn("subagents", poll)
                self.assertNotIn("subagents", result)
                self.assertEqual(ping.get("subagents"), rows if provider == "claude" else None)
                calls.clear()
            probe.assert_called_once()
