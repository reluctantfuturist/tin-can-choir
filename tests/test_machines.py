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

from choir import machines as m, worker, pressure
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

    def test_three_hosts_with_four_independent_mailboxes(self):
        names = ["build", "review", "workstation", "laptop"]
        crew = init_home(self.root / "multi", [parse_agent_spec("lead=offline")] +
                         [parse_agent_spec(f"{n}=machine") for n in names])
        store = crew.store(clock=lambda: self.now)
        bindings = {n: m.pair(crew, store, n) for n in names}
        briefs = {n: store.send("lead", n, "check") for n in names}

        def request(name, op="poll", **payload):
            report = {"tasks": ["check"], "cpus": 8}
            if name in ("review", "build"):
                report.update(machine_id="shared", load_1m=2 if name == "build" else 12)
            return m.exchange(crew, store, dict(name=name, binding=bindings[name], op=op,
                              report=report, request=secrets.token_hex(16), **payload))

        jobs = {"review": request("review")}
        self.now += timedelta(seconds=61)
        for name in ("build", "laptop", "workstation"):
            jobs[name] = request(name)
        store.send("lead", "review", "check")
        workers = m.machines(crew, store)
        groups = m.by_host(workers)
        self.assertEqual(set(groups), {"shared", "laptop", "workstation"})
        shared = groups["shared"]
        self.assertEqual(shared["observations"]["load_1m"], 2)
        slots = shared["mailboxes"]
        self.assertEqual(set(slots), {"build", "review"})
        self.assertTrue(slots["build"]["online"])
        self.assertFalse(slots["review"]["online"])
        self.assertEqual((slots["review"]["queued"], slots["build"]["queued"]), (1, 0))
        self.assertTrue(all(w["busy"] for w in workers.values()))
        self.assertNotIn("cpus", slots["build"])
        prompt = m.planning(crew, store, "choir")
        self.assertIn(json.dumps(groups), prompt)
        self.assertNotIn(bindings["build"], prompt)
        with self.assertRaises(ChoirError):
            request("build", "result", **jobs["review"], text="wrong", files={})
        for name in names:
            self.assertTrue(request(name, "result", **jobs[name], text=name, files={})["accepted"])
            self.assertEqual(store.result_for(briefs[name].id).body, name)

    def test_host_labels_are_optional_and_validated(self):
        with patch.object(worker, "hardware", return_value={}), patch.object(worker, "sample",
                return_value={"sampled_at": 0, "swapouts": None}):
            self.assertEqual(worker.report(self.cfg)["machine_id"], "laptop")
            self.cfg.update(machine_id="build-box")
            self.assertEqual(worker.report(self.cfg)["machine_id"], "build-box")
            for invalid in ([], "", "ssh user@host"):
                self.cfg.update(machine_id=invalid)
                with self.assertRaises(ChoirError):
                    worker.report(self.cfg)
                with self.assertRaises(ChoirError):
                    m.exchange(self.crew, self.store, dict(name="laptop", binding=self.binding,
                               op="poll", request=secrets.token_hex(16), report=dict(tasks=[], machine_id=invalid)))

    def test_model_task_runs_on_paired_machine_and_returns_to_sender(self):
        self.cfg.update(tasks={"review": [sys.executable, "-c",
                         "import sys;print('reply:',sys.stdin.read(),*sys.argv[1:])"]}, providers={"review": "claude"})
        def remote(cfg, req):
            return m.exchange(self.crew, self.store, dict(req, name=cfg["name"],
                              binding=self.binding, report=worker.report(cfg)))
        with patch.object(worker, "hardware", return_value={}):
            self.assertFalse(worker.cycle(self.cfg, self.pending, remote))
            prompt = m.planning(self.crew, self.store, "choir")
            self.assertIn('"review": "claude"', prompt)
            self.assertIn("load_15m", prompt)
            msg = self.store.send("lead", "laptop", "review\nmy brief", model="chosen", effort="low")
            self.assertTrue(worker.cycle(self.cfg, self.pending, remote))
            reply = self.store.result_for(msg.id)
            self.assertEqual(reply.recipient, "lead")
            self.assertIn("reply: my brief --model chosen --effort low", reply.body)
            self.assertEqual(self.store.unread_count("lead"), 1)

    def test_no_silent_model_fallback_or_unconfigured_flags(self):
        msg = self.store.send("lead", "laptop", "render", model="chosen")
        self.assertFalse(self.poll())
        self.assertIn("No command ran", self.store.result_for(msg.id).body)
        self.cfg["providers"] = {"render": "claude"}
        with patch.object(subprocess, "Popen") as run:
            text, _ = worker.execute(self.cfg, "render", self.root, model="--version")
            self.assertIn("Invalid", text)
            run.assert_not_called()

    def test_pressure_trends_reset_and_gaps(self):
        probes = {"sysctl": "2", "pmset": "CPU_Speed_Limit = 83", "vm_stat": "Swapouts: 111."}
        with patch.object(pressure.platform, "system", return_value="Darwin"), \
             patch.object(pressure.time, "time", return_value=200), \
             patch.object(pressure.os, "getloadavg", return_value=(12, 4, 2)), \
             patch.object(pressure, "probe", side_effect=lambda cmd, *args: probes[cmd]):
            r = pressure.sample((185, 101))
            self.assertEqual([r["load_1m"], r["load_5m"], r["load_15m"]], [12, 4, 2])
            self.assertEqual((r["swapout_pages"], r["sample_seconds"]), (10, 15))
            self.assertEqual((r["memory_pressure"], r["cpu_speed_limit_pct"]), ("warning", 83))
            for old in (None, (200, 111), (185, 120), (40, 100)):
                self.assertIsNone(pressure.sample(old)["swapout_pages"])
            probes.update(sysctl="", pmset="", vm_stat="")
            self.assertIsNone(pressure.sample()["memory_pressure"])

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
        self.assertIsNone(self.store.result_for(msg.id))
        self.assertTrue(self.remote(self.cfg, dict(job, op="stopped"))["accepted"])
        self.assertFalse(self.remote(self.cfg, late)["accepted"])
        self.assertNotIn("laptop", self.store.holds())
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

    def test_repeated_expiry_one_notice_per_turn_even_after_pickup(self):
        msg = self.store.send("lead", "laptop", "render")
        job = self.poll()
        for i in range(25):
            self.now += timedelta(seconds=m.LEASE+1)
            self.store.expire_stale()
            self.assertIn("laptop", self.store.holds())
            if i == 0:
                self.store.complete_turn(self.store.claim_wake("lead").id)
            else:
                self.assertIsNone(self.store.claim_wake("lead"))
            self.assertTrue(self.remote(self.cfg, dict(job, op="ping"))["active"])
        self.assertEqual(len(self.store.failures("laptop", limit=50)), 25)
        result = dict(job, op="result", text="finished", files={})
        self.assertTrue(self.remote(self.cfg, result)["accepted"])
        self.assertTrue(self.remote(self.cfg, result)["accepted"])
        self.assertEqual([msg.kind for msg in self.store.thread(msg.id)], ["brief", "notice", "result"])
        self.assertEqual(self.store.claim_wake("lead").message_ids, [self.store.result_for(msg.id).id])

    def test_new_machine_attempt_reports_its_own_timeout(self):
        msg = self.store.send("lead", "laptop", "render")
        for _ in range(2):
            self.poll()
            self.now += timedelta(seconds=m.LEASE+1)
            self.store.expire_stale()
            self.store.resume("laptop")
        self.assertEqual(len([m for m in self.store.thread(msg.id) if m.kind == "notice"]), 2)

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

    def test_cancel_tree_disconnect_lost_stop_ack_and_next_job(self):
        from choir import cancellation
        msg = self.store.send("lead", "laptop", "build")
        other = self.store.send("lead", "laptop", "render")
        self.cfg["tasks"]["build"] = [sys.executable, "-c", """
import os, pathlib, sys, subprocess, time
subprocess.Popen([sys.executable, "-c", "import signal, time, pathlib; signal.signal(signal.SIGTERM,signal.SIG_IGN); pathlib.Path('ready').touch(); time.sleep(1.5); pathlib.Path('orphan').touch()"])
pathlib.Path(os.environ['CHOIR_ARTIFACTS'], 'partial').write_bytes(b'work')
time.sleep(10)
"""]
        wait = subprocess.Popen.wait
        job = {}
        def transfer(cfg, req):
            if req["op"] == "poll":
                job.update(self.remote(cfg,req))
                return job
            if req["op"] == "ping" and (self.root/"ready").exists():
                if not cancellation.pending(self.store,job["turn"]):
                    with self.assertRaises(ChoirError):
                        m.cancel(self.crew,self.store,msg.id,"desktop")
                    for _ in range(2):
                        self.assertEqual(m.cancel(self.crew,self.store,msg.id,"lead"),"cancel_requested")
                    self.now += timedelta(seconds=m.LEASE*2)
                    self.assertFalse(self.poll())
                    self.assertIsNone(self.store.result_for(msg.id))
                    raise ConnectionError("offline")
            if req["op"] == "stopped":
                self.assertTrue(self.remote(cfg,req)["accepted"])
                raise ConnectionError("lost ack")
            return self.remote(cfg,req)
        with patch.object(subprocess.Popen, "wait",lambda p,timeout=None:wait(p,min(.1,timeout) if timeout else None)):
            with self.assertRaises(ConnectionError):
                worker.cycle(self.cfg,self.pending,transfer)
        self.assertEqual(json.loads(self.pending.read_text())["op"],"stopped")
        self.assertTrue(worker.cycle(self.cfg,self.pending,self.remote))
        self.assertFalse(self.pending.exists())
        self.assertEqual(m.cancel(self.crew,self.store,msg.id,"lead"),"cancelled")
        self.assertEqual(self.store.get_turn(job["turn"]).state,"cancelled")
        self.assertEqual(len(self.store.inbox("lead")),1)
        self.assertEqual(self.poll()["message"],other.id)
        self.assertFalse(self.remote(self.cfg, dict(job,op="result",text="late",files={}))["accepted"])
        m.fetch(self.store,msg.id,self.root/"saved")
        self.assertEqual((self.root/"saved"/"partial").read_bytes(),b"work")
        import time
        time.sleep(1.5)
        self.assertFalse((self.root/"orphan").exists())

    def test_cancel_after_lost_poll_prevents_launch(self):
        msg = self.store.send("lead","laptop","render")
        def lose(cfg,req):
            self.remote(cfg,req)
            raise ConnectionError
        with self.assertRaises(ConnectionError):
            worker.cycle(self.cfg,self.pending,lose)
        m.cancel(self.crew,self.store,msg.id,"lead")
        worker.cycle(self.cfg,self.pending,self.remote)
        self.assertFalse((self.root/"runs").exists())
        self.assertIn("cancelled",self.store.result_for(msg.id).body)

    def test_no_forged_stop_or_wrong_message_and_completion_wins_race(self):
        msg = self.store.send("lead","laptop","render")
        job = self.poll()
        self.assertFalse(self.remote(self.cfg,dict(job,op="stopped"))["accepted"])
        m.cancel(self.crew,self.store,msg.id,"lead")
        with self.assertRaises(ChoirError):
            self.remote(self.cfg,dict(job,op="stopped",message="another"))
        self.assertTrue(self.remote(self.cfg,dict(job,op="result",text="finished",files={}))["accepted"])
        self.assertFalse(self.remote(self.cfg,dict(job,op="stopped"))["accepted"])
        self.assertEqual(self.store.result_for(msg.id).body,"finished")

    def test_revoked_heartbeat_stops_group_and_preserves_output(self):
        msg = self.store.send("lead", "laptop", "build")
        self.cfg["tasks"]["build"] = [sys.executable, "-c",
            "import os,pathlib,time; pathlib.Path(os.environ['CHOIR_ARTIFACTS'],'partial').write_text('part');"
            "time.sleep(1); pathlib.Path('finished').touch()"]
        self.cfg["timeout"] = 3
        wait = subprocess.Popen.wait

        def short_wait(proc, timeout=None):
            return wait(proc, min(timeout, .1) if timeout else timeout)

        def revoke(cfg, req):
            self.assertNotEqual(req["op"], "result")
            if req["op"] == "ping":
                if not list(self.root.glob("retained-*/partial")):
                    return {"active": True}
                self.now += timedelta(seconds=m.LEASE+1)
                self.store.expire_stale()
                self.store.resume("laptop")
            return self.remote(cfg, req)

        with patch.object(subprocess.Popen, "wait", short_wait), patch.object(sys, "stderr"):
            self.assertTrue(worker.cycle(self.cfg, self.pending, revoke))
        self.assertFalse((self.root / "finished").exists())
        self.assertFalse(self.pending.exists())
        rejected, = self.root.glob("rejected-*.json")
        self.assertEqual(json.loads(rejected.read_text())["message"], msg.id)
        self.assertTrue(list(self.root.glob("retained-*/partial")))
        self.assertEqual(self.poll()["message"], msg.id)

    def test_cancel_releases_only_the_held_brief(self):
        first, other, last = [self.store.send("lead", "laptop", f"render\n{i}") for i in range(3)]
        job = self.poll()
        self.now += timedelta(seconds=m.LEASE+1)
        self.store.expire_stale()
        m.cancel(self.crew, self.store, other.id, "lead")
        self.assertIn("laptop", self.store.holds())
        self.assertFalse(self.poll())
        m.cancel(self.crew, self.store, first.id, "lead")
        self.assertFalse(self.poll())
        self.assertTrue(self.remote(self.cfg, dict(job, op="ping"))["cancel"])
        self.assertTrue(self.remote(self.cfg, dict(job, op="stopped"))["accepted"])
        self.assertNotIn("laptop", self.store.holds())
        self.assertEqual(self.poll()["message"], last.id)
        self.assertFalse(self.remote(self.cfg, dict(job, op="ping"))["active"])
        self.assertFalse(self.remote(self.cfg, dict(job, op="result", text="late", files={}))["accepted"])
        self.assertIn("cancelled", self.store.result_for(first.id).body)

    def test_maximum_configured_report_round_trip(self):
        names = [f"task{i:02}" + "x"*122 for i in range(32)]
        cfg = self.root/"worker.toml"
        cfg.write_text(f'host="studio"\nhome="/repo"\nname="laptop"\nworkdir={json.dumps(str(self.root))}\n'
                       f'binding="{self.binding}"\n[tasks]\n' +
                       "".join(f'{t}=["run"]\n' for t in names) + "[providers]\n" +
                       "".join(f'{t}="{t}"\n' for t in names))
        cfg.chmod(0o600)
        with patch.object(worker, "hardware", return_value={"gpu": "A"*80}):
            report = worker.report(worker.read_config(cfg))
        self.assertGreater(len(json.dumps(report)), 8192)

        def send(op, **payload):
            return m.exchange(self.crew, self.store, dict(op=op, name="laptop", binding=self.binding,
                                                         report=report, **payload))
        msg = self.store.send("lead", "laptop", names[0])
        job = send("poll", request=secrets.token_hex(16))
        self.assertEqual(job["message"], msg.id)
        self.assertTrue(send("ping", **job)["active"])
        self.assertTrue(send("result", text="done", files={}, **job)["accepted"])
        report["gpu"] = "x"*65536
        with self.assertRaises(ChoirError):
            send("poll", request=secrets.token_hex(16))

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
