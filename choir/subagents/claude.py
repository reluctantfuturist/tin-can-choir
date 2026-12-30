"""Claude Code children.

Claude Code keeps a record per running process in ``<profile>/sessions/<pid>.json``
and one ``agent-*.meta.json`` per subagent in
``<profile>/projects/<project>/<session>/subagents/``. Neither is a documented
interface. Unknown fields are ignored and missing ones fall back to "Agent",
"model unknown" or state "unknown"; a missing or changed layout shows no children.
"""
import hashlib
import os
from pathlib import Path
import subprocess
import time

from . import LABEL, _read, ordered

NAME = "Claude"


def default_profile():
    """The profile a worker's task uses: its environment has no CLAUDE_CONFIG_DIR."""
    return Path.home() / ".claude"


def task_cwd(argv, workdir):
    return workdir


def _matches(pid, record):
    start = record.get("procStart")
    if record.get("pid") != pid or not isinstance(start, str):
        return False
    ps = subprocess.run(["ps", "-p", str(pid), "-o", "uid=,lstart=,comm="],
                        capture_output=True, text=True, timeout=1,
                        env={"PATH": "/bin:/usr/bin", "TZ": "UTC", "LC_ALL": "C"})
    parts = ps.stdout.strip().split(None, 6)
    # Some native installations run a versioned binary under a Claude directory.
    return (len(parts) == 7 and parts[0] == str(os.getuid()) and
            parts[1:6] == start.split() and "claude" in parts[6].lower())


def children(folder, now):
    """Read children of a verified live session, with active work first."""
    if folder.is_symlink():
        return []
    rows = []
    for path in folder.glob("agent-*.meta.json"):
        try:
            data, modified = _read(path)
        except (OSError, ValueError, RecursionError):
            continue
        if not data:
            continue
        done = data.get("finished")
        state = ("finished" if done is True else
                 "running" if done is False or "finished" not in data else "unknown")
        # Completion can rewrite mtime. Estimate elapsed time only while open.
        rows.append(dict(id=hashlib.blake2s(path.name.encode(), digest_size=6).hexdigest(),
                         kind=data.get("agentType"), model=data.get("model"), state=state,
                         elapsed_s=max(0, now - modified)))
    return ordered(rows)


def observe(pid, launched=None, *, profile=None, cwd=None):
    """Skip missing or ambiguous matches, including recycled PIDs. ``cwd`` is unused."""
    if type(pid) is not int or pid <= 0:
        return []
    try:
        root = profile or Path(os.environ.get("CLAUDE_CONFIG_DIR") or default_profile())
        sessions, projects = root / "sessions", root / "projects"
        if sessions.is_symlink() or projects.is_symlink():
            return []
        record, _ = _read(sessions / f"{pid}.json")
        sid = record.get("sessionId")
        if not isinstance(sid, str) or not LABEL.fullmatch(sid) or not _matches(pid, record):
            return []
        if launched is not None:
            # _matches verified procStart against ps in UTC. Claude can write
            # or reset startedAt long after launch, even for the same PID.
            from calendar import timegm
            started = timegm(time.strptime(record["procStart"], "%a %b %d %H:%M:%S %Y"))
            if started > launched + 2:
                return []
        match = None
        for project in projects.iterdir():
            folder = project / sid / "subagents"
            if project.is_symlink() or folder.parent.is_symlink() or folder.is_symlink():
                continue
            if folder.is_dir():
                if match is not None:
                    return []
                match = folder
        return children(match, int(time.time())) if match else []
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return []
