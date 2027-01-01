"""Claude Code adapter.

Verified against the CLI's own ``claude --help`` (Claude Code 2.1.x):

* ``-p/--print``            one non-interactive turn, prompt read from stdin
* ``--output-format stream-json --verbose``  events and a final result with ``result``, ``is_error``,
                            ``usage`` and ``modelUsage`` (keys are model names)
* ``--model <model>``       only when the crew sets a model
* ``--effort <level>``      only when the crew sets effort (low..max)
* ``--allowedTools``        used for one narrow rule: the bus command itself,
                            so the agent can reply and send mail. Everything
                            else keeps the user's normal permission settings.

Never passed: ``--dangerously-skip-permissions``,
``--allow-dangerously-skip-permissions``, ``--permission-mode``, ``--bare``.
Some versions include subscription windows in rate_limit_event records.
"""

from __future__ import annotations

import json

from .. import quota, subagents
from ..identity import HOME_ENV

from .base import (ProviderStatus, TurnRequest, TurnResult, bus_command, classify,
                   find_binary, first_version, from_process, missing_result, probe, redact,
                   run_cli,
                   selection_note, withheld_note)


def parse_result(stdout: str) -> dict | None:
    """The last JSON object of type 'result' on stdout, if any."""
    found = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            found = obj
    if found is None:
        try:
            obj = json.loads(stdout)
            found = obj if isinstance(obj, dict) and "result" in obj else None
        except ValueError:
            pass
    return found


def usage_from(obj: dict) -> tuple[dict | None, str | None]:
    raw = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
    models = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else {}
    if not raw and not models:
        return None, None
    usage = {}
    if raw:
        usage["input_tokens"] = raw.get("input_tokens")
        usage["output_tokens"] = raw.get("output_tokens")
        usage["cached_input_tokens"] = raw.get("cache_read_input_tokens")
        usage["cache_write_tokens"] = raw.get("cache_creation_input_tokens")
    if models:
        usage["by_model"] = {
            name: {k: v.get(k) for k in ("inputTokens", "outputTokens",
                                         "cacheReadInputTokens", "cacheCreationInputTokens")
                   if isinstance(v, dict) and k in v}
            for name, v in models.items()}
    for key in ("num_turns", "duration_ms"):
        if key in obj:
            usage[key] = obj[key]
    if "total_cost_usd" in obj:
        # Claude Code reports an API-price estimate even on subscription plans.
        usage["reported_cost_usd_estimate"] = obj["total_cost_usd"]
    model = None
    if models:
        model = max(models, key=lambda n: (models[n] or {}).get("outputTokens", 0)
                    if isinstance(models[n], dict) else 0)
    return {k: v for k, v in usage.items() if v is not None}, model


class ClaudeProvider:
    name = "claude"
    cli = "claude"

    def __init__(self, binary: str | None = None):
        self._override = binary

    def binary(self) -> str | None:
        return find_binary(self.cli, self._override)

    def detect(self) -> ProviderStatus:
        b = self.binary()
        if not b:
            return ProviderStatus(self.name, False, None, None, {},
                                  ["Claude Code CLI not found on PATH or in ~/.local/bin."])
        help_text = probe(b, ["--help"])
        features = {
            "noninteractive": "--print" in help_text,
            "json_usage": "--output-format" in help_text and '"json"' in help_text,
            "model_flag": "--model" in help_text,
            "effort_flag": "--effort" in help_text,
            "scoped_allow": "--allowedTools" in help_text or "--allowed-tools" in help_text,
            "capacity_report": "stream-json" in help_text,
        }
        notes = ["Subscription windows are recorded when reported during a turn.",
                 "Runs with your normal Claude Code permission settings. The only added "
                 "rule allows the bus command so the agent can reply.",
                 withheld_note("claude"),
                 "Subagents are read from Claude Code's undocumented session metadata. "
                 "A Claude Code update can hide them; turns still run.",
                 selection_note()]
        if not features["noninteractive"]:
            notes.append("This version's help does not list --print; turns are unsupported.")
        return ProviderStatus(self.name, True, b, first_version(probe(b, ["--version"])),
                              features, notes)

    def argv(self, b: str, req: TurnRequest) -> list[str]:
        args = [b, "-p", "--output-format", "stream-json", "--verbose"]
        if req.model:
            args += ["--model", req.model]
        if req.effort:
            args += ["--effort", req.effort]
        args += ["--allowedTools", f"Bash({bus_command()}:*)"]
        return args

    def run_turn(self, req: TurnRequest) -> TurnResult:
        b = self.binary()
        if not b:
            return missing_result(self.cli)
        res = run_cli(self.argv(b, req), cwd=req.workdir, env=req.env, stdin=req.prompt,
                      timeout_s=req.timeout_s, withhold=req.withhold_env, cancelled=req.cancelled, track=subagents.tracker("claude"))
        if req.env.get(HOME_ENV):
            quota.observe_claude(req.env[HOME_ENV], res.stdout)
        common = from_process(res, req.timeout_s, "claude")
        if common:
            return common
        obj = parse_result(res.stdout)
        usage, model = usage_from(obj) if obj else (None, None)
        if obj and not obj.get("is_error") and res.returncode == 0 \
                and obj.get("subtype", "success") == "success":
            return TurnResult(True, str(obj.get("result") or ""), usage, model, None)
        detail = ""
        if obj:
            detail = " ".join(str(x) for x in (obj.get("subtype"), obj.get("result"),
                                               obj.get("error")) if x)
        detail = detail or res.stderr or f"No Claude result (exit code {res.returncode})"
        f = classify(f"{detail}\n{res.stderr}")
        f.detail = redact(detail)
        return TurnResult(False, "", usage, model, f)
