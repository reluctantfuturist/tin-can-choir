"""Provider interface and the small helpers every adapter shares.

The bus never picks a model or an effort level. Adapters pass ``model`` and
``effort`` to the CLI only when the request sets them, run exactly one turn,
never retry, and report what the CLI reported. Anything the CLI does not
report stays ``None``.

Prompt convention
-----------------
The bridge and the offline provider must agree on how message IDs appear in a
prompt, so the convention lives here::

    === message m_01ABC kind=brief from=lead thread=m_01ABC ===
    <full body>
    === end m_01ABC ===

``build_prompt()`` writes it; ``parse_messages()`` reads it back.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol

from .. import identity
from ..cancellation import communicate

FAILURE_KINDS = ("quota", "auth", "missing_cli", "unsupported", "timeout", "crash")


@dataclass
class ProviderStatus:
    name: str
    available: bool
    binary: str | None
    version: str | None
    features: dict[str, bool | None] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def __post_init__(self):
        # A self-hosted label establishes neither server location nor billing.
        default = None if self.name == "local" else False
        self.features.setdefault("metered", default)
        self.features.setdefault("remote", default)


@dataclass
class TurnRequest:
    agent: str
    prompt: str
    workdir: str
    model: str | None = None
    effort: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout_s: int = 600
    options: dict[str, str] = field(default_factory=dict)  # per-agent provider keys (gateways)
    withhold_env: tuple[str, ...] = ()  # extra variable names kept from local CLIs
    cancelled: Callable[[], bool] | None = None


@dataclass
class Failure:
    kind: str
    detail: str
    reset_at: str | None = None


@dataclass
class TurnResult:
    ok: bool
    text: str
    usage: dict | None
    model: str | None
    failure: Failure | None = None


class Provider(Protocol):
    name: str

    def detect(self) -> ProviderStatus: ...

    def run_turn(self, req: TurnRequest) -> TurnResult: ...


# --------------------------------------------------------------------------
# Prompt convention (shared with the bridge)
# --------------------------------------------------------------------------

_HEADER = re.compile(
    r"^=== message (?P<id>m_[A-Za-z0-9_-]+) kind=(?P<kind>\w+) "
    r"from=(?P<sender>\S+) thread=(?P<thread>\S+) ===$",
    re.M,
)


def bus_command() -> str:
    """How an agent should invoke the bus from a shell.

    Prefers the installed ``choir`` command; otherwise the module form with
    the current interpreter, so it works from a plain checkout.
    """
    if shutil.which(identity.COMMAND):
        return identity.COMMAND
    return f"{shlex.quote(sys.executable)} -m choir.cli"


def format_message(msg: dict) -> str:
    """One message block. ``msg`` needs id, kind, sender, thread, body."""
    mid = msg["id"]
    return (
        f"=== message {mid} kind={msg.get('kind', 'brief')} "
        f"from={msg.get('sender', 'you')} thread={msg.get('thread') or mid} ===\n"
        f"{msg.get('body', '')}\n"
        f"=== end {mid} ==="
    )


def build_prompt(agent: str, messages: list[dict], command: str | None = None,
                 *, index: str | None = None) -> str:
    """The whole prompt the bridge hands a provider for one turn."""
    cmd = command or bus_command()
    blocks = index or "\n\n".join(format_message(m) for m in messages)
    return (
        f"You are '{agent}', one agent in a small crew that passes notes over "
        f"{identity.PRODUCT_NAME}. New mail for you:\n\n{blocks}\n\n"
        "How to answer:\n"
        f"- Reply to a brief once: {cmd} reply MESSAGE_ID \"your result\"\n"
        f"- Ask another agent: {cmd} send AGENT \"request\" --parent MESSAGE_ID\n"
        f"- Stop a job you sent: {cmd} cancel BRIEF_ID. Wait for confirmation before retrying.\n"
        f"- Read a full message or thread: {cmd} read ID / {cmd} thread ID\n"
        f"- See who is on the crew and what capacity is known: {cmd} status\n"
        "If you cannot run commands, finish with your answer as plain text; "
        "it will be delivered as your reply. One reply per brief.\n"
        "If you ask another agent with --parent MESSAGE_ID and do not reply yourself, "
        "that brief stays open: your turn text is not posted. You are woken again when "
        "their result or a failure notice arrives, and then you decide when to send "
        f"the one final {cmd} reply MESSAGE_ID."
    )


def build_text_prompt(agent: str, messages: list[dict]) -> str:
    """The whole prompt for an agent without tools. It names no commands,
    because a model that cannot run them may return one as its answer."""
    blocks = "\n\n".join(format_message(m) for m in messages)
    return (
        f"You are '{agent}', one agent in a small crew that passes notes over "
        f"{identity.PRODUCT_NAME}. New mail for you:\n\n{blocks}\n\n"
        "You have no tools and cannot run commands or open files. Write only the "
        "answer itself. Your text is delivered as your reply."
    )


def parse_messages(prompt: str) -> list[dict]:
    """Read message headers back out of a prompt built by ``build_prompt``."""
    out = []
    for m in _HEADER.finditer(prompt):
        start = m.end() + 1
        end_marker = f"\n=== end {m['id']} ==="
        end = prompt.find(end_marker, m.end())
        body = prompt[start:end] if end != -1 else ""
        out.append(dict(id=m["id"], kind=m["kind"], sender=m["sender"],
                        thread=m["thread"], body=body))
    return out


# --------------------------------------------------------------------------
# Binary discovery and subprocess running
# --------------------------------------------------------------------------

def find_binary(name: str, override: str | None = None) -> str | None:
    """PATH first, then ``~/.local/bin`` (the default user install spot for
    several agent CLIs, often missing from non-login shells). An explicit
    override (constructor argument or ``CHOIR_<NAME>_BIN``) wins."""
    explicit = override or os.environ.get(f"CHOIR_{name.upper()}_BIN")
    if explicit:
        return explicit if os.access(explicit, os.X_OK) else None
    found = shutil.which(name)
    if found:
        return found
    local = Path.home() / ".local" / "bin" / name
    return str(local) if os.access(local, os.X_OK) else None


# Variable names never handed to a local CLI process, turns and probes alike.
# Values are never read, logged or echoed; names are dropped from the copy of
# the environment the child gets. Everything else (PATH, HOME, the CLI's own
# sign-in) passes through untouched.
GATEWAY_KEY_ENV = ("OPENROUTER_API_KEY", "AI_GATEWAY_API_KEY")
# API-key variables that make a subscription CLI bill per use instead, each
# taken from the CLI's own help or messages. Withheld from every local lane,
# because an agent in one CLI can start another from its shell.
LANE_KEY_ENV = {
    "claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY"),
    "muse": ("META_API_KEY",),
}
ALWAYS_WITHHELD = GATEWAY_KEY_ENV + tuple(n for names in LANE_KEY_ENV.values() for n in names)


def child_env(env: dict | None = None, withhold=()) -> dict:
    """os.environ plus ``env``, minus every withheld name."""
    drop = set(ALWAYS_WITHHELD) | {n for n in withhold or () if n}
    return {k: v for k, v in {**os.environ, **(env or {})}.items() if k not in drop}


def withheld_note(lane: str) -> str:
    own = " and ".join(LANE_KEY_ENV[lane])
    return (f"Starts {lane} without {own}, which would switch it to metered API billing, "
            "and without the gateway keys or any api_key_env your crew names.")


@dataclass
class Completed:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    missing: bool = False


def run_cli(argv: list[str], *, cwd: str | None = None, env: dict | None = None,
            stdin: str | None = None, timeout_s: float = 600, withhold=(), track=None,
            cancelled=None) -> Completed:
    """Run once with a scrubbed environment (see ``child_env``). On timeout
    the whole process group is stopped."""
    full_env = child_env(env, withhold)
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=full_env, text=True,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError:
        return Completed(None, "", "", missing=True)
    except PermissionError:
        return Completed(None, "", "", missing=True)
    try:
        with track(full_env, proc.pid) if track else nullcontext():
            if cancelled:
                out, err = communicate(proc, stdin, cancelled, timeout_s)
            else:
                out, err = proc.communicate(stdin, timeout=timeout_s)
        return Completed(proc.returncode, out or "", err or "")
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return Completed(proc.returncode, out or "", err or "", timed_out=True)


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            continue


def probe(binary: str, args: list[str], env: dict | None = None, withhold=()) -> str:
    """Short read-only call such as ``--version`` or ``--help``."""
    res = run_cli([binary, *args], env=env, timeout_s=15, withhold=withhold)
    return (res.stdout or "") + (res.stderr or "")


def first_version(text: str) -> str | None:
    m = re.search(r"\d+\.\d+(?:\.\d+)?(?:[-.+][0-9A-Za-z.]+)?", text)
    return m.group(0) if m else None


# --------------------------------------------------------------------------
# Redaction and failure classification
# --------------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_REDACTIONS = [
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+"), r"\1 [redacted]"),
    (re.compile(r"(?i)\b(token|api[_-]?key|authorization|secret|password)"
                r"(\s*[:=]\s*|\s+)\S+"), r"\1 [redacted]"),
    (re.compile(r"\b(sk|pk|rk|ghp|gho|xox[abp])[-_][A-Za-z0-9_-]{8,}"), "[redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_.-]+"), "[redacted]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"(?:[A-Za-z]:\\|~/|/)(?:[^\s'\"]+[/\\])+[^\s'\"]*"), "[path]"),
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), "[id]"),
    (re.compile(r"\b[A-Za-z0-9+/_-]{40,}={0,2}"), "[redacted]"),
]


def redact(text: str, limit: int = 240) -> str:
    """A short excerpt safe to store and show: no paths, tokens or emails."""
    s = _ANSI.sub("", text or "")
    for pattern, repl in _REDACTIONS:
        s = pattern.sub(repl, s)
    s = " ".join(s.split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


_QUOTA = re.compile(
    r"rate[ _-]?limit|too many requests|\b429\b|usage limit|quota|limit reached|"
    r"hit your (?:usage )?limit|reached your (?:usage )?limit|out of credits|"
    r"insufficient credits|allowance (?:is )?exhausted|weekly limit|session limit|"
    r"credit balance|overloaded", re.I)
_AUTH = re.compile(
    r"unauthori[sz]ed|\b401\b|\b403\b|not logged in|please (?:run )?/?login|"
    r"log ?in required|invalid api key|authentication|expired (?:token|session|credentials)|"
    r"(?:token|session|credentials) (?:has |have )?expired|missing credentials|"
    r"no credentials", re.I)
_UNSUPPORTED = re.compile(
    r"unknown (?:option|argument|flag)|unrecognized (?:option|argument)|"
    r"unexpected argument|invalid value .* for|"
    r"model .{0,60}(?:not found|not available|not supported|does not exist|is invalid)|"
    r"(?:unknown|invalid|unsupported) model", re.I)


def classify(text: str, *, now: datetime | None = None) -> Failure:
    """Turn raw CLI error text into a Failure with a redacted detail."""
    kind = "crash"
    if _QUOTA.search(text or ""):
        kind = "quota"
    elif _AUTH.search(text or ""):
        kind = "auth"
    elif _UNSUPPORTED.search(text or ""):
        kind = "unsupported"
    reset = parse_reset(text or "", now=now) if kind == "quota" else None
    return Failure(kind, redact(text) or f"{kind} (no detail reported)", reset)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_reset(text: str, *, now: datetime | None = None) -> str | None:
    """Only times the CLI states unambiguously: epoch, ISO or 'in N units'."""
    now = now or datetime.now(timezone.utc)
    m = re.search(r"(?:\||reset[s_ ]?(?:at)?[\":= ]*)(\d{10}|\d{13})\b", text, re.I)
    if m:
        n = int(m.group(1))
        return iso(datetime.fromtimestamp(n / 1000 if n > 1e12 else n, timezone.utc))
    m = re.search(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)",
                  text)
    if m and re.search(r"reset|retry|try again|until|available", text, re.I):
        raw = m.group(1).replace(" ", "T").replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return iso(dt)
        except ValueError:
            pass
    m = re.search(r"(?:try again|retry|resets?)\s+(?:after|in)\s+(\d+)\s*"
                  r"(s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?)\b", text, re.I)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        secs = n * (3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1)
        return iso(now + timedelta(seconds=secs))
    return None


def failed(kind: str, detail: str, reset_at: str | None = None, *,
           usage: dict | None = None, model: str | None = None, text: str = "") -> TurnResult:
    return TurnResult(False, text, usage, model, Failure(kind, redact(detail), reset_at))


def from_process(res: Completed, timeout_s: float, cli: str) -> TurnResult | None:
    """Common failures that need no CLI-specific parsing, else None."""
    if res.missing:
        return failed("missing_cli", f"{cli} could not be started")
    if res.timed_out:
        return failed("timeout", f"{cli} gave no result within {int(timeout_s)}s; stopped")
    return None


def missing_result(cli: str) -> TurnResult:
    return failed("missing_cli", f"{cli} CLI not found on PATH or in ~/.local/bin")


def selection_note() -> str:
    return ("Model and effort are passed only when the crew sets them; "
            "otherwise the CLI's own default applies.")
