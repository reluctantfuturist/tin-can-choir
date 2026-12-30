"""Muse Code adapter.

Verified against the CLI's own ``muse --help``, ``muse exec --help`` and
``muse usage --help`` (Muse Code 1.5.x), plus one run of the free
``--provider echo`` mode to see the event stream:

* ``muse exec --json -- PROMPT``  one headless turn; JSONL records with a
  ``payload_type``: ``run.output.delta`` (text), ``run.usage`` (per-model
  tokens and an ``allowance`` field), ``run.terminal.<state>`` (final text,
  ``terminal`` state and ``reason``)
* ``--model <id>``                only when the crew sets a model
* ``--reasoning-effort <level>``  only when the crew sets effort
* ``muse usage --json``           subscription allowance without a model
  turn: ``allowance.window`` / ``allowance.weekly`` with ``usedPercent`` and
  ``resetsAtMs``. Exposed as ``capacity()``; it contacts the Muse service, so
  callers should ask for it deliberately, not on every loop.

Never passed: ``--yolo``, ``--disable-approval``, ``--disable-sandbox``,
``--trust-workspace``, ``--approval-mode``. Approval and the sandbox stay at
the CLI's defaults (on). Detection sets ``MUSE_NO_AUTO_UPDATE=1`` only for its
own ``--help``/``--version`` probes so looking never triggers a download.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from .. import subagents
from .base import (ProviderStatus, TurnRequest, TurnResult, classify, find_binary,
                   first_version, from_process, iso, missing_result, probe, redact,
                   run_cli, selection_note, withheld_note)

_PROBE_ENV = {"MUSE_NO_AUTO_UPDATE": "1"}


def _ms(value) -> str | None:
    try:
        return iso(datetime.fromtimestamp(int(value) / 1000, timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def parse_events(stdout: str) -> dict:
    deltas, final, terminal, reason, usage, model = [], None, None, None, None, None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        kind = str(rec.get("payload_type", ""))
        p = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        if kind == "run.output.delta" and isinstance(p.get("text"), str):
            deltas.append(p["text"])
        elif kind == "run.usage":
            usage, model = _usage(p)
        elif kind.startswith("run.terminal."):
            terminal = p.get("terminal") or kind.rsplit(".", 1)[-1]
            if isinstance(p.get("text"), str):
                final = p["text"]
            reason = p.get("reason")
    text = final if final is not None else "".join(deltas)
    return dict(text=text, terminal=terminal, reason=reason, usage=usage, model=model)


def _usage(p: dict) -> tuple[dict | None, str | None]:
    models = [m for m in p.get("models") or [] if isinstance(m, dict)]
    if not models and not p.get("allowance"):
        return None, None
    keys = ("input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens")
    total = {k: sum(int(m.get(k) or 0) for m in models) for k in keys}
    usage = {"input_tokens": total["input_tokens"],
             "cached_input_tokens": total["cached_tokens"],
             "output_tokens": total["output_tokens"],
             "reasoning_tokens": total["reasoning_tokens"],
             "calls": p.get("calls")}
    named = {m["model"]: {k: m.get(k) for k in keys} for m in models if m.get("model")}
    if named:
        usage["by_model"] = named
    if isinstance(p.get("allowance"), dict):
        usage["allowance"] = normalize_allowance(p["allowance"])
    model = max(named, key=lambda n: named[n].get("output_tokens") or 0) if named else None
    return {k: v for k, v in usage.items() if v is not None}, model


def normalize_allowance(a: dict) -> dict:
    out = {}
    for window in ("window", "weekly"):
        w = a.get(window)
        if isinstance(w, dict) and (w.get("usedPercent") is not None
                                    or w.get("resetsAtMs") is not None):
            out[window] = {"used_percent": w.get("usedPercent"),
                           "resets_at": _ms(w.get("resetsAtMs"))}
    if a.get("asOfMs") is not None:
        out["as_of"] = _ms(a.get("asOfMs"))
    if isinstance(a.get("tier"), str):
        out["plan"] = a["tier"]
    return out


class MuseProvider:
    name = "muse"
    cli = "muse"

    def __init__(self, binary: str | None = None):
        self._override = binary

    def binary(self) -> str | None:
        return find_binary(self.cli, self._override)

    def detect(self) -> ProviderStatus:
        b = self.binary()
        if not b:
            return ProviderStatus(self.name, False, None, None, {},
                                  ["Muse Code CLI not found on PATH or in ~/.local/bin."])
        top = probe(b, ["--help"], env=_PROBE_ENV)
        exec_help = probe(b, ["exec", "--help"], env=_PROBE_ENV)
        features = {
            "noninteractive": "non-interactively" in exec_help or "headless" in exec_help,
            "json_usage": "--json" in exec_help,
            "model_flag": "--model" in exec_help,
            "effort_flag": "--reasoning-effort" in exec_help,
            "capacity_report": "usage" in top and "allowance" in top,
        }
        notes = ["Runs with Muse's approval and sandbox defaults on. Writing to the bus "
                 "may need your approval settings; otherwise the final message is "
                 "delivered as the reply.",
                 withheld_note("muse"),
                 "Subagents use Muse session locks and local log metadata. "
                 "Missing logs or a changed layout can hide children.",
                 selection_note()]
        if features["capacity_report"]:
            notes.insert(0, "Reports allowance (short window and weekly, percent used and "
                            "reset time) through 'muse usage', without spending a turn.")
        else:
            notes.insert(0, "Remaining allowance is not reported by this CLI version.")
        if not features["noninteractive"]:
            notes.append("This version has no headless 'muse exec'; turns are unsupported.")
        return ProviderStatus(self.name, True, b,
                              first_version(probe(b, ["--version"], env=_PROBE_ENV)),
                              features, notes)

    def capacity(self) -> dict | None:
        """Allowance as Muse reports it, or None. Contacts the Muse service."""
        b = self.binary()
        if not b:
            return None
        res = run_cli([b, "usage", "--json"], timeout_s=30)
        try:
            data = json.loads(res.stdout)
        except ValueError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("allowance"), dict):
            return None
        out = normalize_allowance(data["allowance"])
        out["source"] = "muse usage --json"
        return out

    def argv(self, b: str, req: TurnRequest) -> list[str]:
        args = [b, "exec", "--json"]
        if req.model:
            args += ["--model", req.model]
        if req.effort:
            args += ["--reasoning-effort", req.effort]
        return args + ["--", req.prompt]

    def run_turn(self, req: TurnRequest) -> TurnResult:
        b = self.binary()
        if not b:
            return missing_result(self.cli)
        res = run_cli(self.argv(b, req), cwd=req.workdir, env=req.env,
                      timeout_s=req.timeout_s, withhold=req.withhold_env,
                      track=subagents.tracker("muse"))
        common = from_process(res, req.timeout_s, "muse")
        if common:
            return common
        ev = parse_events(res.stdout)
        if res.returncode == 0 and ev["terminal"] == "completed":
            return TurnResult(True, ev["text"], ev["usage"], ev["model"], None)
        detail = " ".join(str(x) for x in (ev["terminal"], ev["reason"]) if x) \
            or res.stderr or f"exit code {res.returncode}"
        f = classify(f"{detail}\n{res.stderr}")
        f.detail = redact(detail)
        allowance = (ev["usage"] or {}).get("allowance") or {}
        if f.kind == "quota" and not f.reset_at:
            resets = [w.get("resets_at") for w in allowance.values()
                      if isinstance(w, dict) and (w.get("used_percent") or 0) >= 100]
            f.reset_at = max((r for r in resets if r), default=None)
        return TurnResult(False, "", ev["usage"], ev["model"], f)
