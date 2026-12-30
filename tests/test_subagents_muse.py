"""Muse Code fixture sessions. No CLI, credentials or network required."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from choir import board, machines, subagents, worker
from choir.crew import AgentConfig, init_home
from choir.providers.base import TurnRequest
from choir.providers.muse import MuseProvider
from choir.subagents import muse


class MuseProcess(unittest.TestCase):
    def test_real_descriptors_scope_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            parent = profile / "sessions/2026/01/01" / str(uuid4())
            child = parent / "subagent" / str(uuid4())
            child.mkdir(parents=True)
            meta = dict(stream=dict(kind="session", id=child.name), recorded_at=int(time.time()*1e6),
                        payload_type="runtime.session.metadata", payload=dict(record=dict(model_id="test")))
            log = child / "session.jsonl"
            log.write_text('{"retained_frame":"batch"}\n' + json.dumps(meta) + "\n")

            def read():
                return muse.observe(os.getpid(), profile=profile)

            with (parent / ".session.lock").open("w"), (parent / ".session.lock").open("r"):
                with (child / ".session.lock").open("w"):
                    self.assertEqual(read()[0]["state"], "running")
                self.assertEqual(read()[0]["state"], "unknown")
            self.assertEqual(read(), [])


class MuseChildren(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.parent = self.root / "sessions/2026/12/30" / str(uuid4())
        self.parent.mkdir(parents=True)
        self.locks = {self.parent / ".session.lock"}
        for mock in (patch.object(muse, "_locks", return_value=self.locks),
                     patch.object(muse, "process_start", return_value=100)):
            mock.start()
            self.addCleanup(mock.stop)

    def child(self, parent=None, model="muse-spark", created=102):
        folder = (parent or self.parent) / "subagent" / str(uuid4())
        folder.mkdir(parents=True)
        self.locks.add(folder / ".session.lock")
        self.append(folder, "runtime.session.metadata",
                    dict(record=dict(model_id=model, prompt="secret")), created)
        self.append(folder, "runtime.session", dict(kind="run", event=dict(kind="started")))
        return folder

    def append(self, folder, kind, payload, created=103):
        with (folder / "session.jsonl").open("a") as f:
            print(json.dumps(dict(stream=dict(kind="session", id=folder.name),
                                  recorded_at=created * 1_000_000,
                                  payload_type=kind, payload=payload)), file=f)

    def read(self, launched=100):
        return muse.observe(101, launched, profile=self.root)

    def test_live_and_completed(self):
        child = self.child()
        self.child(self.parent.parent / str(uuid4()), "other")
        self.child(child, "nested")
        self.child(created=98)  # earlier turn
        with patch.object(muse.time, "time", return_value=110):
            active, = self.read()
        self.assertEqual((active["model"], active["state"], active["elapsed_s"]),
                         ("muse-spark", "running", 8))
        self.locks.remove(child / ".session.lock")
        self.assertEqual(self.read()[0]["state"], "unknown")
        self.append(child, "runtime.session", dict(kind="run", event=dict(kind="terminal")))
        finished, = self.read()
        self.assertEqual(finished["id"], active["id"])
        self.assertNotIn("elapsed_s", finished)
        self.assertEqual(finished["state"], "finished")
        other = self.child(model="private/path")
        self.append(other, "session.end", dict(kind="session_end"))
        self.assertEqual([row["state"] for row in self.read()], ["finished", "finished"])
        self.assertNotIn("private", json.dumps(self.read()))

    def test_reused_pid_ambiguous_and_unavailable(self):
        self.child()
        self.assertFalse(self.read(1))
        with patch.object(muse, "_locks", side_effect=subprocess.TimeoutExpired("lsof", 2)):
            self.assertFalse(self.read())
        self.locks.add(self.parent.parent / str(uuid4()) / ".session.lock")
        self.assertFalse(self.read())
        self.locks.clear()
        self.assertFalse(self.read())

    def test_untrusted_records(self):
        child = self.child()
        for data in (b"bad\n", b"[]\n", b" " * 17000, (child / "session.jsonl").read_bytes()):
            folder = self.child()
            (folder / "session.jsonl").write_bytes(data)
        path = self.child() / "session.jsonl"
        path.unlink()
        path.symlink_to(child / "session.jsonl")
        self.assertEqual(len(self.read()), 1)
        folder = self.parent / "subagent"
        folder.rename(self.root / "elsewhere")
        folder.symlink_to(self.root / "elsewhere")
        self.assertFalse(self.read())

    def test_local_provider_status_and_cleanup(self):
        self.assertIs(subagents.reader("muse"), muse)
        child = self.child()
        crew = init_home(self.root / "crew", [AgentConfig("art", "muse")])
        store = crew.store()
        store.send("you", "art", "work")
        t = store.claim_wake("art", provider="muse")
        env = dict(CHOIR_HOME=str(crew.home), CHOIR_TURN=t.id)
        marker = crew.home / (t.id + ".pid")

        def during(*args, **kwargs):
            self.assertEqual(json.loads(marker.read_text()), dict(pid=101, provider="muse"))
            snap = board.snapshot(crew, store)
            self.assertEqual(snap["agents"][0]["subagent_provider"], "muse")
            self.assertIn("Muse subagent · running", board.render_text(snap))
            self.assertIn("<p>Muse subagents</p>", board.render_html(snap))
            for private in (child.name, self.parent.name, str(self.root), "secret"):
                self.assertNotIn(private, json.dumps(snap))
            return '{"payload_type":"run.terminal.completed","payload":{"text":"done"}}', ""

        with patch.object(muse, "default_profile", return_value=self.root), \
             patch.object(MuseProvider, "binary", return_value="muse"), patch("subprocess.Popen") as proc:
            proc.return_value.pid = 101
            proc.return_value.returncode = 0
            proc.return_value.communicate.side_effect = during
            self.assertTrue(MuseProvider().run_turn(TurnRequest("art", "work", str(self.root), env=env)).ok)
        self.assertFalse(marker.exists())
        self.assertEqual(board.snapshot(crew, store)["agents"][0]["subagents"], [])

    def test_worker_heartbeat_and_coordinator(self):
        child = self.child()
        crew = init_home(self.root / "crew", [AgentConfig("desk", "machine")])
        store = crew.store()
        binding = machines.pair(crew, store, "desk")
        cfg = dict(tasks={"art": [sys.executable, "-c", "pass"]}, workdir=str(self.root),
                   providers={"art": "muse"})
        store.send("you", "desk", "art")
        seen = []

        def exchange(cfg, req):
            report = dict(tasks=["art"], providers=cfg["providers"])
            response = machines.exchange(crew, store, dict(req, name="desk", binding=binding, report=report))
            if req["op"] == "ping":
                self.assertNotIn(child.name, json.dumps(req))
                self.assertNotIn("secret", json.dumps(req))
                seen.append(board.snapshot(crew, store)["agents"][0])
            return response

        with patch.object(muse, "default_profile", return_value=self.root), patch("subprocess.Popen") as proc:
            proc.return_value.pid = 101
            proc.return_value.wait.side_effect = [subprocess.TimeoutExpired("task", 15), 0]
            worker.cycle(cfg, self.root / "pending", exchange)
        self.assertEqual(seen[0]["subagent_provider"], "muse")
        self.assertEqual(seen[0]["subagents"][0]["model"], "muse-spark")
        self.assertEqual(board.snapshot(crew, store)["agents"][0]["subagents"], [])


if __name__ == "__main__":
    unittest.main()
