"""Outbound SSH worker. The owner supplies commands, paths and the SSH target locally."""
from __future__ import annotations

import base64
import fcntl
from functools import lru_cache
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shlex
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib

from . import subagents
from .cancellation import Stopped, stop_group
from .pressure import probe, sample
from .machines import FRAME, MAX_BYTES, MAX_FILES, NAME, machine_id
from .store import ChoirError, TurnClosed


@lru_cache
def hardware():
    ram = gpu = None
    if platform.system() == "Darwin":
        ram = probe("sysctl", "-n", "hw.memsize")
        match = re.search(r"Chipset Model: (.+)", probe("system_profiler", "SPDisplaysDataType", timeout=3))
        gpu = match[1][:80] if match else None
    elif platform.system() == "Linux":
        ram = str(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
        gpu = probe("nvidia-smi", "--query-gpu=name", "--format=csv,noheader")[:80] or None
    return dict(os=platform.system(), arch=platform.machine(), cpus=os.cpu_count(),
                ram_gib=round(int(ram)/2**30, 1) if ram and ram.isdigit() else None, gpu=gpu)


def report(cfg):
    power = None
    if platform.system() == "Darwin":
        status = probe("pmset", "-g", "batt")
        power = "ac" if "AC Power" in status else "battery" if "Battery Power" in status else None
    elif platform.system() == "Linux":
        for file in Path("/sys/class/power_supply").glob("*/online"):
            try:
                if (file.parent / "type").read_text().strip() == "Mains":
                    power = "ac" if file.read_text().strip() == "1" else "battery"
                    break
            except OSError:
                pass
    readings = sample(cfg.get("_sample"))
    cfg["_sample"] = readings["sampled_at"], readings["swapouts"]
    return dict(hardware(), can_cancel=True, machine_id=machine_id(cfg["name"], cfg),
                tasks=sorted(cfg["tasks"]), providers=cfg.get("providers", {}),
                free_disk_gib=round(shutil.disk_usage(cfg["workdir"]).free/2**30, 1),
                power=power, **readings)


def read_config(path):
    if path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
        raise ChoirError("Use a private machine config owned by you (chmod 600).")
    cfg = tomllib.loads(path.read_text())
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", cfg["host"])
            or not re.fullmatch("[a-f0-9]{48}", cfg["binding"])
            or not Path(cfg["home"]).is_absolute()
            or not Path(cfg["workdir"]).is_absolute() or not Path(cfg["workdir"]).is_dir()
            or not NAME.fullmatch(cfg["name"])):
        raise ChoirError("Check the host, name, binding and absolute home and workdir.")
    machine_id(cfg["name"], cfg)
    tasks = cfg["tasks"]
    if not isinstance(tasks, dict) or not 1 <= len(tasks) <= 32:
        raise ChoirError("List 1 to 32 tasks.")
    for name, argv in tasks.items():
        if (not NAME.fullmatch(name) or not isinstance(argv, list) or not argv or
                not all(isinstance(s, str) and s and "\0" not in s for s in argv)):
            raise ChoirError("Each task needs a name and a nonempty argument list.")
    providers = cfg.get("providers", {})
    if not isinstance(providers, dict) or any(
        task not in tasks or not isinstance(label, str) or not NAME.fullmatch(label)
        for task, label in providers.items()
    ):
        raise ChoirError("Provider labels must refer to configured tasks.")
    if type(cfg.get("timeout", 3600)) is not int or cfg.get("timeout", 3600) <= 0:
        raise ChoirError("timeout must be a positive number of seconds.")
    return cfg


def ssh(cfg, request):
    remote = shlex.join([cfg.get("choir", "choir"), "--home", cfg["home"], "machine", "exchange"])
    data = json.dumps(dict(request, name=cfg["name"], binding=cfg["binding"], report=report(cfg))).encode()
    if len(data) > FRAME:
        raise ChoirError("Result too large to send.")
    try:
        proc = subprocess.run(["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                               "-oServerAliveInterval=15", "-oServerAliveCountMax=3",
                               "-oForwardAgent=no", "-oClearAllForwardings=yes", "-oConnectTimeout=10",
                               "--", cfg["host"], remote], input=data, stdout=subprocess.PIPE,
                              timeout=None if request["op"] == "result" else 60)
    except subprocess.TimeoutExpired:
        raise ConnectionError("SSH timed out") from None
    if proc.returncode in (75, 255):
        raise ConnectionError("SSH disconnected")
    if proc.returncode:
        raise ChoirError("Coordinator rejected the exchange. Check the remote installation and pairing.")
    try:
        reply = json.loads(proc.stdout)
        if not isinstance(reply, dict):
            raise ConnectionError("Invalid SSH response")
        return reply
    except ValueError:
        raise ConnectionError("Invalid SSH response") from None


def artifacts(folder):
    if folder.is_symlink():
        raise ChoirError("Artifact directory was replaced.")
    files = {}
    left = MAX_BYTES
    for path in folder.iterdir():
        if not NAME.fullmatch(path.name) or len(files) >= MAX_FILES:
            raise ChoirError("Invalid artifact name or too many files.")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ChoirError("Only ordinary files can be returned.")
            raw = f.read(left + 1)
        if len(raw) > left:
            raise ChoirError("Artifact size limit exceeded.")
        files[path.name] = base64.b64encode(raw).decode()
        left -= len(raw)
    return files


def execute(cfg, body, folder, ping=lambda **kw: None, *, model=None, effort=None):
    task, _, stdin = body.partition("\n")
    argv = cfg["tasks"].get(task)
    if not argv:
        return "Task unavailable. Run machine list for configured names.", {}
    if model or effort:
        provider = cfg.get("providers", {}).get(task)
        if provider not in ("claude", "codex", "muse"):
            return "Task does not support model selection. No command ran.", {}
        if any(v is not None and (not isinstance(v, str) or not v.strip() or v.startswith("-")
                                  or any(ord(c) < 32 for c in v)) for v in (model, effort)):
            return "Invalid model or effort. No command ran.", {}
        argv = list(argv)
        if model:
            argv += ["--model", model]
        if effort:
            if provider == "codex":
                argv += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
            else:
                argv += ["--reasoning-effort" if provider == "muse" else "--effort", effort]
    with tempfile.TemporaryFile() as log, tempfile.TemporaryFile() as data:
        env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "TMPDIR") if k in os.environ}
        env["CHOIR_ARTIFACTS"] = str(folder)
        data.write(stdin.encode())
        data.seek(0)
        try:
            proc = subprocess.Popen(argv, cwd=cfg["workdir"], env=env, stdin=data, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True,
                                    pass_fds=cfg.get("_locks", ()))
        except OSError as exc:
            return f"Could not start {task} ({type(exc).__name__}).", {}
        revoked = False
        deadline = time.monotonic() + cfg.get("timeout", 3600)
        try:
            while True:
                try:
                    code = proc.wait(timeout=min(5, max(0, deadline-time.monotonic())))
                    text = f"{task} exited {code}"
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        text = f"{task} timed out"
                        break
                    try:
                        if found := subagents.reader(cfg.get("providers", {}).get(task)):
                            # Match the child environment, which uses the default profile.
                            rows = found.observe(proc.pid, cwd=found.task_cwd(argv, cfg["workdir"]),
                                                 profile=found.default_profile())
                            active = ping(subagents=rows)
                        else:
                            active = ping()
                    except Stopped:
                        stop_group(proc)
                        raise
                    except (OSError, ValueError, ChoirError):
                        print("Heartbeat failed. Retaining task output locally.", file=sys.stderr)
                        continue
                    if active is False:
                        revoked = True
                        text = f"{task} revoked. Partial artifacts kept in {folder.name}."
                        break
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
        size = log.tell()
        log.seek(max(0, size - 16384))
        text += (" (last 16 KiB)" if size > 16384 else "") + "\n" + log.read(16384).decode(errors="replace")
        if revoked:
            raise TurnClosed(text)
        try:
            return text, artifacts(folder)
        except (OSError, ChoirError) as exc:
            reason = str(exc) if isinstance(exc, ChoirError) else type(exc).__name__
            return text + f"\nArtifacts kept on worker in {folder.name} ({reason}).", None


def save(path, obj):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def cycle(cfg, pending, call=ssh):
    if not pending.exists():
        save(pending, {"op": "poll", "request": secrets.token_hex(16)})
    request = json.loads(pending.read_text())
    if request["op"] == "poll":
        job = call(cfg, request)
        if not job:
            pending.unlink()
            return False
        ids = {"turn": job["turn"], "message": job["message"]}
        # After this write, restart can only deliver a result, never re-run argv.
        folder = Path(tempfile.mkdtemp(prefix="retained-", dir=pending.parent))
        save(pending, dict(ids, op="result", files={},
                           text=f"Worker interrupted. Task may still be running. Check {folder.name} before retrying."))

        def ping(**observations):
            answer = call(cfg, dict(ids, op="ping", **observations))
            if answer.get("cancel") is True:
                raise Stopped()
            return answer.get("active")

        try:
            if job.get("cancel") is True:
                raise Stopped()
            text, files = execute(cfg, job["body"], folder, ping,
                                  model=job.get("model"), effort=job.get("effort"))
        except Stopped:
            try:
                files = artifacts(folder)
            except (ChoirError, OSError):
                files = {}
            detail = f"Partial output retained on worker in {folder.name}."
            if files:
                detail += " Files: " + ", ".join(sorted(files))
            request = dict(ids, op="stopped", files=files, detail=detail)
            save(pending, request)
        except TurnClosed as exc:
            save(pending, dict(ids, op="result", text=str(exc), files={}))
            return reject(pending)
        else:
            request = dict(ids, op="result", text=text, files=files or {})
            save(pending, request)
            if files is not None:
                shutil.rmtree(folder, ignore_errors=True)
    answer = call(cfg, request)
    if answer.get("accepted") is False:
        return reject(pending)
    if answer.get("accepted") is not True:
        raise ConnectionError("Missing result acknowledgement")
    pending.unlink()
    return True


def reject(pending):
    saved = pending.with_name("rejected-" + secrets.token_hex(12) + ".json")
    pending.rename(saved)
    print(f"Turn closed. Partial or late result retained at {saved}.", file=sys.stderr)
    return True


def connect(path, once):
    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, stop)
    cfg = read_config(path)
    directory = path.parent / (".choir-" + cfg["binding"])
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ChoirError("Worker state directory must be private.")
    with (directory / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ChoirError("Another worker or its task still owns this connection.") from None
        # A task that outlives the worker keeps the lock until it exits.
        cfg["_locks"] = (lock.fileno(),)
        while True:
            try:
                busy = cycle(cfg, directory / "pending.json")
                if once:
                    return
                if not busy:
                    time.sleep(10)
            except ConnectionError:
                if once:
                    raise ChoirError("SSH disconnected. Reconnect to deliver any saved result.") from None
                print("SSH disconnected. Retrying in 10 seconds.", file=sys.stderr)
                time.sleep(10)
