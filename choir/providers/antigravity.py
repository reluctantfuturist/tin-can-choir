"""Antigravity CLI adapter (``agy``).

Verified against ``agy --help``, ``agy usage --json`` and real headless turns
(Antigravity CLI 1.5.x), plus Google's headless docs:

* ``agy --output-format stream-json``  with the prompt on stdin: one headless
  turn (``agy`` reads a piped prompt as ``--print`` would); NDJSON
  events: ``init`` (``model`` only when one was set), ``step_update`` (text
  deltas, per-step usage, ``subagent_info``) and a final ``result`` with
  ``status`` (``SUCCESS`` or another state), ``response``, ``error`` and
  cumulative ``usage``
* ``--model <id>``   only when the crew sets a model
* ``--effort <lvl>`` only when the crew sets effort
* ``agy usage --json``  quota buckets (``remaining_fraction``,
  ``reset_time``) without a model turn. Exposed as ``capacity()``; it contacts
  Google, so callers should ask for it deliberately.

Never passed: ``--dangerously-skip-permissions``, ``--mode``, ``--settings``,
``--sandbox``, ``--add-dir``. Approval stays at the CLI's default, and in print
mode an approval nobody can give is denied without stopping the turn, so a
``reply`` command may not run; the final text is then delivered as the reply.
Detection sets ``AGY_CLI_DISABLE_AUTO_UPDATE=1`` only for its own probes so
looking never triggers a download.
"""

from __future__ import annotations

import json

from .. import subagents
from .base import (ProviderStatus, TurnRequest, TurnResult, classify, find_binary,
                   first_version, from_process, missing_result, parse_messages, probe,
                   redact, run_cli, selection_note, withheld_note)

_PROBE_ENV = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}

# In print mode an approval prompt has nobody to answer it, so agy denies the
# tool call and carries on. For the common case, one brief, ask for the answer
# as final text; the bridge posts that. Permissions themselves are untouched.
SINGLE_BRIEF_NOTE = (
    "\n\nAntigravity note: you have one brief to answer. Give your answer as your "
    "final message text and do not run the reply command; commands that need "
    "approval are denied in this headless run, and your final text is delivered as "
    "the reply to {id}.")


def turn_prompt(prompt: str) -> str:
    """The prompt as sent: unchanged, except a single-brief note."""
    msgs = parse_messages(prompt)
    if len(msgs) == 1 and msgs[0]["kind"] == "brief":
        return prompt + SINGLE_BRIEF_NOTE.format(id=msgs[0]["id"])
    return prompt


def _usage(u) -> dict | None:
    if not isinstance(u, dict):
        return None
    names = {"input_tokens": "input_tokens", "cache_read_tokens": "cached_input_tokens",
             "output_tokens": "output_tokens", "thinking_tokens": "reasoning_tokens"}
    out = {mine: u[theirs] for theirs, mine in names.items() if type(u.get(theirs)) is int}
    return out or None


def parse_events(stdout: str) -> dict:
    steps, result, model = {}, {}, None
    seen = False
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("event")
        body = ev.get(kind) if isinstance(kind, str) and isinstance(ev.get(kind), dict) else {}
        if kind == "init" and isinstance(body.get("model"), str):
            model = body["model"]
        elif kind == "step_update" and body.get("step_type") == "agent_response" \
                and isinstance(body.get("text_delta"), str) \
                and type(body.get("step_index")) is int:
            steps.setdefault(body["step_index"], []).append(body["text_delta"])
        elif kind == "result":
            result, seen = body, True
    # ``response`` joins every response of the turn, including "started a
    # subagent, waiting" notes. The reply is the last one, as for the other lanes.
    last = "".join(steps[max(steps)]).strip() if steps else None
    if not seen:
        return dict(status=None, text=last or "", error=None, usage=None, model=model)
    text = result.get("response")
    error = result.get("error")
    return dict(status=result.get("status"),
                text=last if last else text if isinstance(text, str) else "",
                error=error if isinstance(error, str) else None,
                usage=_usage(result.get("usage")), model=model)


def normalize_usage(data) -> dict | None:
    """Buckets from ``agy usage --json`` as ``{bucket id: {...}}``, or None."""
    if not isinstance(data, dict):
        return None
    cmd = data.get("command") if isinstance(data.get("command"), dict) else {}
    info = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
    out = {}
    for group in info.get("groups") or []:
        if not isinstance(group, dict):
            continue
        for b in group.get("buckets") or []:
            if not isinstance(b, dict) or not isinstance(b.get("id"), str):
                continue
            frac = b.get("remaining_fraction")
            used = None
            if isinstance(frac, (int, float)) and not isinstance(frac, bool) \
                    and 0 <= frac <= 1:
                used = round(100 * (1 - frac), 3)
            out[b["id"]] = {"group": group.get("name") if isinstance(group.get("name"), str)
                            else None,
                            "window": b.get("window") if isinstance(b.get("window"), str)
                            else None,
                            "used_percent": used,
                            "resets_at": b.get("reset_time")
                            if isinstance(b.get("reset_time"), str) else None}
    return out or None


class AntigravityProvider:
    name = "antigravity"
    cli = "agy"

    def __init__(self, binary: str | None = None):
        self._override = binary

    def binary(self) -> str | None:
        return find_binary(self.cli, self._override)

    def detect(self) -> ProviderStatus:
        b = self.binary()
        if not b:
            return ProviderStatus(self.name, False, None, None, {},
                                  ["Antigravity CLI (agy) not found on PATH or in ~/.local/bin."])
        help_text = probe(b, ["--help"], env=_PROBE_ENV)
        features = {
            "noninteractive": "--print" in help_text,
            "json_usage": "stream-json" in help_text,
            "model_flag": "--model" in help_text,
            "effort_flag": "--effort" in help_text,
            "capacity_report": "models" in help_text and "--output-format" in help_text,
        }
        notes = ["Reports quota buckets (remaining share and reset time) through "
                 "'agy usage', without spending a turn.",
                 "Runs with Antigravity's default permissions. In print mode a command "
                 "that needs approval is denied, so the agent's final message is usually "
                 "delivered as its reply.",
                 withheld_note("antigravity"),
                 subagents.antigravity.diagnose(),
                 selection_note()]
        if not features["noninteractive"]:
            notes.append("This version has no 'agy --print'; turns are unsupported.")
        return ProviderStatus(self.name, True, b,
                              first_version(probe(b, ["--version"], env=_PROBE_ENV)),
                              features, notes)

    def capacity(self) -> dict | None:
        """Quota as Antigravity reports it, or None. Contacts Google."""
        b = self.binary()
        if not b:
            return None
        res = run_cli([b, "usage", "--json"], env=_PROBE_ENV, timeout_s=30)
        try:
            out = normalize_usage(json.loads(res.stdout))
        except (ValueError, RecursionError):
            return None
        if out is None:
            return None
        out["source"] = "agy usage --json"
        return out

    def argv(self, b: str, req: TurnRequest) -> list[str]:
        args = [b, "--output-format", "stream-json"]
        if req.model:
            args += ["--model", req.model]
        if req.effort:
            args += ["--effort", req.effort]
        return args

    def run_turn(self, req: TurnRequest) -> TurnResult:
        b = self.binary()
        if not b:
            return missing_result(self.cli)
        res = run_cli(self.argv(b, req), cwd=req.workdir, env=req.env,
                      stdin=turn_prompt(req.prompt), timeout_s=req.timeout_s, withhold=req.withhold_env,
                      track=subagents.tracker("antigravity", req.workdir))
        common = from_process(res, req.timeout_s, "agy")
        if common:
            return common
        ev = parse_events(res.stdout)
        if res.returncode == 0 and ev["status"] == "SUCCESS":
            return TurnResult(True, ev["text"], ev["usage"], ev["model"], None)
        detail = ev["error"] or (f"status {ev['status']}" if ev["status"] else "") \
            or res.stderr or f"exit code {res.returncode}"
        f = classify(f"{detail}\n{res.stderr}")
        f.detail = redact(detail)
        return TurnResult(False, "", ev["usage"], ev["model"], f)
