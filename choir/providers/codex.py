"""Codex CLI adapter.

Verified against the CLI's own ``codex exec --help`` (codex-cli 0.177.x):

* ``codex exec ... -``     one non-interactive turn, prompt read from stdin
* ``--json``               JSONL events: ``item.completed`` with an
                           ``agent_message`` item, ``turn.completed`` with
                           ``usage``, ``turn.failed`` / ``error`` on failure
* ``-C <dir>``             agent workdir (also used as the process cwd)
* ``-m <model>``           only when the crew sets a model
* ``-c model_reasoning_effort="<level>"``
                           only when the crew sets effort. ``exec`` has no
                           dedicated effort flag; help marks ``-c`` as a
                           deprecated override, so this may change.

Never passed: ``--dangerously-bypass-approvals-and-sandbox``,
``--dangerously-bypass-hook-trust``, ``--sandbox``, ``--approve-for-me``,
``--skip-git-repo-check``, ``--trust``. The CLI's own sandbox default applies,
which usually means the agent cannot write the bus database and its final
text is delivered as the reply instead.
"""

from __future__ import annotations

import json

from .. import subagents
from .base import (ProviderStatus, TurnRequest, TurnResult, classify, find_binary,
                   first_version, from_process, missing_result, parse_messages, probe, redact,
                   run_cli, selection_note, withheld_note)

# Codex's default sandbox usually blocks writes to the bus database, so a
# `reply` command fails and can stall on an approval nobody is there to give.
# For the common case, one brief to answer, ask for the answer as final text;
# the bridge posts that as the reply. The sandbox itself is left as it is.
SINGLE_BRIEF_NOTE = (
    "\n\nCodex note: you have one brief to answer. Give your answer as your final "
    "message text and do not run the reply command; your sandbox usually cannot write "
    "to the bus, and your final text is delivered as the reply to {id}.")


def turn_prompt(prompt: str) -> str:
    """The prompt as sent to Codex: unchanged, except a single-brief note."""
    msgs = parse_messages(prompt)
    if len(msgs) == 1 and msgs[0]["kind"] == "brief":
        return prompt + SINGLE_BRIEF_NOTE.format(id=msgs[0]["id"])
    return prompt


def parse_events(stdout: str) -> dict:
    text, usage, model, errors = None, None, None, []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type", "")
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        if kind == "item.completed" and item.get("type") in ("agent_message", "assistant_message"):
            text = item.get("text", text)
        elif kind == "turn.completed" and isinstance(ev.get("usage"), dict):
            u = ev["usage"]
            usage = {k: u[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens",
                                       "reasoning_output_tokens") if k in u}
        elif kind in ("turn.failed", "error"):
            err = ev.get("error")
            msg = err.get("message") if isinstance(err, dict) else err or ev.get("message")
            if msg:
                errors.append(str(msg))
        for key in ("model",):
            if isinstance(ev.get(key), str):
                model = ev[key]
    return dict(text=text, usage=usage or None, model=model, errors=errors)


class CodexProvider:
    name = "codex"
    cli = "codex"

    def __init__(self, binary: str | None = None):
        self._override = binary

    def binary(self) -> str | None:
        return find_binary(self.cli, self._override)

    def detect(self) -> ProviderStatus:
        b = self.binary()
        if not b:
            return ProviderStatus(self.name, False, None, None, {},
                                  ["Codex CLI not found on PATH or in ~/.local/bin."])
        help_text = probe(b, ["exec", "--help"])
        features = {
            "noninteractive": "non-interactive" in help_text.lower()
                              or "Run Codex non-interactively" in help_text,
            "json_usage": "--json" in help_text,
            "model_flag": "--model" in help_text,
            "effort_flag": "--config" in help_text,
            "capacity_report": "app-server" in probe(b, ["--help"]),
        }
        notes = ["Account limits can be read through the Codex app server when signed in.",
                 "Uses Codex's own sandbox default. The agent usually cannot write to the "
                 "bus itself, so its final message is delivered as its reply.",
                 "Codex refuses to start outside a Git repository unless you trust the "
                 "folder yourself; the bus does not skip that check.",
                 "Effort is set through Codex's deprecated -c override because exec has "
                 "no dedicated flag.",
                 withheld_note("codex"),
                 subagents.codex.diagnose(),
                 selection_note()]
        if not features["noninteractive"]:
            notes.append("This version has no 'codex exec'; turns are unsupported.")
        return ProviderStatus(self.name, True, b, first_version(probe(b, ["--version"])),
                              features, notes)

    def argv(self, b: str, req: TurnRequest) -> list[str]:
        args = [b, "exec", "--json", "-C", req.workdir]
        if req.model:
            args += ["-m", req.model]
        if req.effort:
            args += ["-c", f"model_reasoning_effort={json.dumps(req.effort)}"]
        return args + ["-"]

    def run_turn(self, req: TurnRequest) -> TurnResult:
        b = self.binary()
        if not b:
            return missing_result(self.cli)
        res = run_cli(self.argv(b, req), cwd=req.workdir, env=req.env, stdin=turn_prompt(req.prompt),
                      timeout_s=req.timeout_s, withhold=req.withhold_env, cancelled=req.cancelled,
                      track=subagents.tracker("codex", req.workdir))
        common = from_process(res, req.timeout_s, "codex")
        if common:
            return common
        parsed = parse_events(res.stdout)
        if res.returncode == 0 and not parsed["errors"] and parsed["text"] is not None:
            return TurnResult(True, parsed["text"], parsed["usage"], parsed["model"], None)
        detail = " ".join(parsed["errors"]) or res.stderr or res.stdout \
            or f"exit code {res.returncode}"
        f = classify(f"{detail}\n{res.stderr}")
        f.detail = redact(detail)
        return TurnResult(False, "", parsed["usage"], parsed["model"], f)
