"""Best-effort host observations. No thresholds or scheduling decisions."""
import os
import platform
import re
import subprocess
import time
from pathlib import Path


def probe(*args, timeout=1):
    try:
        return subprocess.check_output(args, text=True, timeout=timeout, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""


def sample(previous=None):
    info = dict(cpus=os.cpu_count(), memory_pressure=None, cpu_speed_limit_pct=None,
                swapouts=None, swapout_pages=None, sample_seconds=None)
    try:
        for minutes, value in zip((1, 5, 15), os.getloadavg()):
            info[f"load_{minutes}m"] = round(value, 2)
    except OSError:
        pass
    system = platform.system()
    if system == "Darwin":
        level = probe("sysctl", "-n", "kern.memorystatus_vm_pressure_level")
        info["memory_pressure"] = {"1": "normal", "2": "warning", "4": "critical"}.get(level)
        limit = re.search(r"CPU_Speed_Limit\s*=\s*(\d{1,3})\b", probe("pmset", "-g", "therm"))
        if limit:
            info["cpu_speed_limit_pct"] = int(limit[1])
        swapped = re.search(r"Swapouts:\s+(\d+)", probe("vm_stat"))
    elif system == "Linux":
        try:
            swapped = re.search(r"^pswpout\s+(\d+)", Path("/proc/vmstat").read_text(), re.M)
        except OSError:
            swapped = None
    else:
        swapped = None
    now = int(time.time())
    info["sampled_at"] = now
    if swapped:
        total = info["swapouts"] = int(swapped[1])
        if previous and previous[1] is not None:
            seconds = now - previous[0]
            if 0 < seconds <= 120 and total >= previous[1]:
                info.update(swapout_pages=total-previous[1], sample_seconds=seconds)
    return info
