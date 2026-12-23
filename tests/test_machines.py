import json
import secrets
import shlex
import subprocess
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from choir import machines as m, worker
from choir.bridge import Bridge
from choir.crew import init_home, parse_agent_spec
from choir.store import ChoirError, utc_now


class Machines(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pending = self.root / "pending"
        self.crew = init_home(self.root / "state", [
            parse_agent_spec(s) for s in ("lead=offline", "laptop=machine", "desktop=machine")])
        self.now = utc_now()
        self.store = self.crew.store(clock=lambda: self.now)
        self.binding = m.pair(self.crew, self.store, "laptop")
        self.cfg = dict(name="laptop", binding=self.binding, workdir=str(self.root), tasks={
            "render": [sys.executable, "-c", """
import os, pathlib, sys
with open("runs", "a") as f: f.write("1")
print(sys.stdin.read())
(pathlib.Path(os.environ['CHOIR_ARTIFACTS']) / 'frame.ppm').write_bytes(bytes(range(8)))
"""]})

    def remote(self, cfg, req):
        return m.exchange(self.crew, self.store, dict(req, name=cfg["name"],
                          binding=cfg["binding"], report={"tasks": ["render"]}))

    def poll(self):
        return self.remote(self.cfg, {"op": "poll", "request": secrets.token_hex(16)})

    def test_lost_ack_one_run_one_wake(self):
        original = self.store.send("you", "lead", "project")
        turn = self.store.claim_wake("lead")
        msg = self.store.send("lead", "laptop", "render\nhello ; echo safe", parent=original.id,
                              key="frame", turn_id=turn.id)
        self.assertEqual(self.store.send("lead", "laptop", msg.body, key="frame",
                                        parent=original.id).id, msg.id)
        self.store.complete_turn(turn.id, "waiting")
        bridge = Bridge(self.crew, self.store)
        self.assertEqual(bridge.tick(), [])
        self.assertEqual(self.store.unread_count("laptop"), 1)
        self.assertFalse(m.machines(self.crew, self.store)["laptop"]["online"])

        def disconnect(cfg, req):
            result = self.remote(cfg, req)
            if req["op"] == "result":
                raise ConnectionError
            return result

        with self.assertRaises(ConnectionError):
            worker.cycle(self.cfg, self.pending, disconnect)
        self.assertTrue(self.pending.exists())
        worker.cycle(self.cfg, self.pending, self.remote)
        self.assertFalse(self.pending.exists())
        self.assertEqual((self.root / "runs").read_text(), "1")
        reply = self.store.result_for(msg.id)
        self.assertEqual((reply.recipient, reply.thread), ("lead", original.thread))
        self.assertIn("hello ; echo safe", reply.body)
        self.assertEqual(self.store.unread_count("lead"), 1)
        dest = self.root / "out"
        m.fetch(self.store, msg.id, dest)
        self.assertEqual((dest / "frame.ppm").read_bytes(), bytes(range(8)))
        with self.assertRaises(FileExistsError):
            m.fetch(self.store, msg.id, dest)
        self.assertEqual(bridge.run_until_quiet(), 1)
        self.assertEqual(bridge.log[0].agent, "lead")
        self.assertFalse(self.poll())

    def test_binding_cancel_and_no_fallback(self):
        msg = self.store.send("lead", "laptop", "render")
        for key in (dict(name="desktop"), dict(binding="wrong"), dict(name="lead")):
            with self.assertRaises(ChoirError):
                self.remote(dict(self.cfg, **key), {"op": "poll"})
        with self.assertRaises(ChoirError):
            m.cancel(self.crew, self.store, msg.id, "desktop")
        m.cancel(self.crew, self.store, msg.id, "lead")
        self.assertFalse(self.poll())
        self.assertIn("cancelled", self.store.result_for(msg.id).body)

    def test_lost_claim_held_until_explicit_recovery(self):
        msg = self.store.send("lead", "laptop", "render")
        job = self.poll()
        self.assertEqual(job["message"], msg.id)
        self.assertFalse(self.poll())
        with self.assertRaises(ChoirError):
            m.cancel(self.crew, self.store, msg.id, "lead")
        self.now += timedelta(seconds=m.LEASE-1)
        self.assertTrue(self.remote(self.cfg, dict(job, op="ping"))["active"])
        self.now += timedelta(seconds=65)
        self.assertFalse(m.machines(self.crew, self.store)["laptop"]["online"])
        self.assertFalse(self.poll())
        self.now += timedelta(seconds=m.LEASE+1)
        self.assertFalse(self.poll())
        self.assertIn("laptop", self.store.holds())
        self.assertEqual(self.store.inbox("lead")[0].kind, "notice")
        late = dict(job, op="result", text="late", files={})
        m.cancel(self.crew, self.store, msg.id, "lead")
        self.assertFalse(self.remote(self.cfg, late)["accepted"])
        self.store.resume("laptop")
        self.assertFalse(self.poll())

    def test_reject_cross_machine_result_and_unsafe_files(self):
        self.store.send("lead", "laptop", "render")
        job = self.poll()
        desktop = dict(self.cfg, name="desktop", binding=m.pair(self.crew, self.store, "desktop"))
        done = dict(job, op="result", text="ok", files={})
        with self.assertRaises(ChoirError):
            self.remote(desktop, done)
        for name in ("../file", "/file", ".", "a/b", "a\nb"):
            with self.assertRaises(ChoirError):
                self.remote(self.cfg, dict(done, files={name: "YQ=="}))
        self.assertTrue(self.remote(self.cfg, done)["accepted"])
        with patch.object(m, "MAX_BYTES", 1), self.assertRaises(ChoirError):
            m.decode_files({"a": "YQ==", "b": "YQ=="})
        art = self.root / "art"
        art.mkdir()
        (art / "external").symlink_to(self.store.path)
        with self.assertRaises(OSError):
            worker.artifacts(art)

    def test_poll_response_lost_and_long_outage(self):
        msg = self.store.send("lead", "laptop", "render")
        def lose(cfg, req):
            self.remote(cfg, req)
            raise ConnectionError
        with self.assertRaises(ConnectionError):
            worker.cycle(self.cfg, self.pending, lose)
        self.assertFalse((self.root / "runs").exists())
        turn = self.store.running_turn("laptop")
        self.now += timedelta(seconds=m.LEASE+1)
        self.store.expire_stale()
        def lose_result(cfg, req):
            if req["op"] == "result":
                raise ConnectionError
            return self.remote(cfg, req)
        with self.assertRaises(ConnectionError):
            worker.cycle(self.cfg, self.pending, lose_result)
        self.now += timedelta(seconds=m.LEASE+1)
        self.store.expire_stale()
        self.assertIn("laptop", self.store.holds())
        worker.cycle(self.cfg, self.pending, self.remote)
        self.assertNotIn("laptop", self.store.holds())
        self.assertEqual(self.store.get_turn(turn.id).state, "ok")
        self.assertEqual(len(self.store.turns("laptop")), 1)
        self.assertEqual((self.root / "runs").read_text(), "1")
        self.assertIn("render exited 0", self.store.result_for(msg.id).body)

    def test_explicit_resume_fences_old_completion(self):
        msg = self.store.send("lead", "laptop", "render")
        first = self.poll()
        self.now += timedelta(seconds=m.LEASE+1)
        self.store.expire_stale()
        self.store.resume("laptop")
        second = self.poll()
        self.assertNotEqual(first["turn"], second["turn"])
        self.assertFalse(self.remote(self.cfg, dict(first, op="result", text="late", files={}))["accepted"])
        self.assertTrue(self.remote(self.cfg, dict(second, op="result", text="new", files={}))["accepted"])
        self.assertEqual(self.store.result_for(msg.id).body, "new")

    def test_worker_crash_never_starts_same_turn_twice(self):
        msg = self.store.send("lead", "laptop", "render")
        with patch.object(worker, "execute", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            worker.cycle(self.cfg, self.pending, self.remote)
        worker.cycle(self.cfg, self.pending, self.remote)
        self.assertFalse((self.root / "runs").exists())
        self.assertIn("interrupted", self.store.result_for(msg.id).body)

    def test_worker_limits_keep_artifacts_and_reap_task(self):
        msg = self.store.send("lead", "laptop", "render")
        with patch.object(worker, "MAX_BYTES", 2):
            worker.cycle(self.cfg, self.pending, self.remote)
        self.assertIn("retained-", self.store.result_for(msg.id).body)
        self.assertEqual(next(self.root.glob("retained-*/frame.ppm")).read_bytes(), bytes(range(8)))
        self.cfg["tasks"]["stall"] = [sys.executable, "-c", "import time; time.sleep(60)"]
        self.assertIn("timed out", worker.execute(dict(self.cfg, timeout=0.1), "stall", self.root)[0])

    def test_failed_final_save_preserves_outputs(self):
        msg = self.store.send("lead", "laptop", "render")
        save = worker.save
        def fail(path, obj):
            if obj.get("files"):
                raise OSError("disk full")
            save(path, obj)
        with patch.object(worker, "save", side_effect=fail), self.assertRaises(OSError):
            worker.cycle(self.cfg, self.pending, self.remote)
        file = next(self.root.glob("retained-*/frame.ppm"))
        self.assertEqual(file.read_bytes(), bytes(range(8)))
        self.assertIn(file.parent.name, json.loads(self.pending.read_text())["text"])
        worker.cycle(self.cfg, self.pending, self.remote)
        self.assertIn(file.parent.name, self.store.result_for(msg.id).body)
        self.assertEqual((self.root / "runs").read_text(), "1")

    def test_ssh_request_is_data_and_config_is_private(self):
        cfg = self.root / "worker.toml"
        cfg.write_text(f"""name = "laptop"
binding = "{self.binding}"
host = "studio"
home = "/work/my project/.choir"
workdir = "{self.root}"
[tasks]
build = ["make"]
""")
        cfg.chmod(0o644)
        with self.assertRaises(ChoirError):
            worker.read_config(cfg)
        cfg.chmod(0o600)
        settings = worker.read_config(cfg)
        result = dict(op="result", text="private build log")
        with patch.object(worker, "report", return_value={"tasks": ["build"]}), \
             patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                 [], 0, stdout=b'{"accepted":true}')) as call:
            self.assertTrue(worker.ssh(settings, result)["accepted"])
        argv = call.call_args.args[0]
        self.assertEqual(shlex.split(argv[-1]), ["choir", "--home", settings["home"], "machine", "exchange"])
        self.assertIn("-oStrictHostKeyChecking=yes", argv)
        self.assertNotIn(self.binding, " ".join(argv))
        self.assertNotIn(result["text"], " ".join(argv))
        self.assertEqual(json.loads(call.call_args.kwargs["input"])["text"], result["text"])
        cfg.write_text(cfg.read_text().replace('"studio"', '"-unexpected"'))
        with self.assertRaises(ChoirError):
            worker.read_config(cfg)

    def test_ping_error_keeps_output(self):
        folder = self.root / "output"
        folder.mkdir()
        calls = []
        wait = subprocess.Popen.wait
        def slow(proc, timeout=None):
            if not calls:
                calls.append(True)
                raise subprocess.TimeoutExpired("render", 15)
            return wait(proc, timeout)
        def failed():
            raise ChoirError("coordinator unavailable")
        with patch.object(subprocess.Popen, "wait", slow), patch.object(sys, "stderr"):
            text, files = worker.execute(self.cfg, "render", folder, failed)
        self.assertIn("exited 0", text)
        self.assertIn("frame.ppm", files)

    def test_unknown_task_and_exit_code(self):
        with patch("subprocess.Popen") as run:
            self.assertIn("unavailable", worker.execute(self.cfg, "render; echo bad", self.root)[0])
            run.assert_not_called()
        self.cfg["tasks"]["check"] = [sys.executable, "-c", "raise SystemExit(3)"]
        self.assertIn("exited 3", worker.execute(self.cfg, "check", self.root)[0])
        self.assertTrue(m.machines(self.crew, self.store))
        self.poll()
        prompt = m.planning(self.crew, self.store, "choir")
        self.assertIn("render", prompt)
        self.assertNotIn(self.binding, prompt)
