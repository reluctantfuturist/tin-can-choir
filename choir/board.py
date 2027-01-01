"""What is happening: one snapshot shared by `status`, `board` and capabilities.

Capacity is shown only as the provider reported it. When nothing was
reported, the snapshot says so instead of guessing.
"""
from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path

from . import quota, subagents
from .crew import Crew
from .identity import PRODUCT_NAME
from .store import Store
from .observations import LOCAL_FIELDS, model_history, variant_label

NOT_REPORTED = "not reported by provider"
LANE_METERED = "remote, metered (billed by the gateway)"
LANE_LOCAL = "local subscription"
LANE_OFFLINE = "offline demo"
LANE_OWN = "self-hosted (configured)"


def lane_label(provider: str, features: dict | None) -> tuple[str, bool | None]:
    """Return the access label and billing status, or None for unverified billing."""
    if provider == "machine":
        return "remote machine", None
    if provider == "local":
        return LANE_OWN, None
    f = features or {}
    if f.get("metered") or f.get("remote"):
        return LANE_METERED, True
    return (LANE_OFFLINE if provider == "offline" else LANE_LOCAL), False

PRIME_RADIANT_CREDIT = {
    "text": '"Model Capabilities" by Prime Radiant',
    "site": "https://primeradiant.com/model-capabilities/",
    "license": "CC BY 4.0",
    "license_url": "https://creativecommons.org/licenses/by/4.0/",
}


def snapshot(crew: Crew, store: Store, *, turns: int = 15, failures: int = 10,
             features: dict[str, dict] | None = None) -> dict:
    """``features`` maps agent name -> ProviderStatus.features. Agents missing
    from it fall back to what crew.toml says (a gateway provider is metered)."""
    features = features or {}
    pools = quota.read(crew.home)
    holds = store.holds()
    counts = store.counts()
    live = store.live_turns()
    from .machines import machines, describe
    workers = machines(crew, store)
    agents = []
    for name, a in crew.agents.items():
        limit = crew.server_limit(name)
        running = store.running_turn(name)
        requested = store.selection(running.message_ids[0]) if running else {}
        recent = store.turns(name, limit=20)
        last_model = next((t for t in recent if t.model), None)
        reported = next((t for t in recent if t.usage), None)
        fails = store.failures(name, limit=50)
        c = counts.get(name, {})
        lapsed = bool(running and running.lease_until <= store.now())
        feats = features.get(name)
        if feats is None:
            feats = {"metered": a.metered, "remote": a.metered}
        lane, metered = lane_label(a.provider, feats)
        children, source = [], None
        if running and not lapsed:
            if running.provider == "machine":
                info = workers.get(name, {})
                if info.get("subagent_turn") == running.id:
                    children, source = info.get("subagents", []), info.get("subagent_provider", "claude")
            else:
                children, source = subagents.local(crew.home, running.id, running.provider), running.provider
        agents.append({
            "subagents": children, "subagent_provider": source if children else None,
            "name": name, "provider": a.provider, "metered": metered,
            "api_key_env": a.api_key_env if metered else None,   # the NAME only
            "model": requested.get("model", a.model),
            **({k: getattr(running, k) for k in LOCAL_FIELDS if getattr(running, k)}
               if running else a.local_identity()),
            "model_source": "assignment" if "model" in requested else
                            "crew.toml" if a.model else "none set" if a.endpoint else "CLI default",
            "effort": requested.get("effort", a.effort),
            "requested": requested,
            "lane": lane,
            "state": ("held" if name in holds else "lease expired" if lapsed
                      else "running" if running
                      else "waiting" if c.get("unread") and limit and limit.full(live)
                      else "offline" if name in workers and not workers[name]["online"]
                      else "idle"),
            "lease_lapsed": lapsed,
            "running_turn": running.id if running else None,
            "lease_until": running.lease_until if running else None,
            "held": holds.get(name),
            "unread": c.get("unread", 0), "in_turn": c.get("in_turn", 0),
            "done": c.get("done", 0),
            "last_model": last_model.model if last_model else None,
            "usage": reported.usage if reported else None,
            "usage_turn": reported.id if reported else None,
            "capacity": (describe(workers[name]) if name in workers else
                         quota.describe(pools.get(a.provider), NOT_REPORTED)),
            "turns": len(recent), "failures": len(fails),
            "last_failure": fails[0].kind if fails else None,
        })
    you = counts.get("you", {})
    return {
        "product": PRODUCT_NAME,
        "home": crew.home.name,
        "agents": agents,
        "quota": {k: v for k, v in pools.items() if any(a["provider"] == k for a in agents)},
        "you_unread": you.get("unread", 0),
        "open_briefs": [{"id": m.id, "agent": m.recipient, "sender": m.sender,
                         "preview": m.preview(),
                         "asked": [c.recipient for c in store.delegations(m.id, m.recipient)]}
                        for m in store.open_briefs()],
        "turns": [t.as_dict() for t in store.turns(limit=turns)],
        "model_history": model_history((t.provider, t.model, t.state, t.local_model, t.upstream_model, t.quantization)
                                      for t in store.turns(limit=100, states=("ok", "failed", "expired"))),
        "failures": [f.as_dict() for f in store.failures(limit=failures)],
        "late": store.events(limit=10, kind="late_complete"),
        "unknowns": [
            "Stale or missing quota readings cannot establish current capacity.",
            "Usage is available only when the provider reports it.",
            "CLI detection does not confirm access to a model.",
        ],
    }


def observed(snap: dict) -> dict:
    """The per-agent facts choir.capabilities joins with the evidence sheet."""
    return {a["name"]: {"turns": a["turns"], "failures": a["failures"],
                        "failure": a["last_failure"], "usage": a["usage"],
                        "model": a["last_model"], "held": bool(a["held"])}
            for a in snap["agents"]}


def _children_of(a):
    found = subagents.reader(a.get("subagent_provider"))
    return found.NAME if found else "Native"


def _child_label(child):
    parts = [child["kind"], child["id"][:6], child["model"] or "model unknown"]
    if "elapsed_s" in child:
        minutes, seconds = divmod(child["elapsed_s"], 60)
        parts.append(f"~{minutes}m {seconds}s" if minutes else f"~{seconds}s")
    return " · ".join(parts)


def render_text(snap: dict) -> str:
    out = [f"{snap['product']} — agents in {snap['home']}/"]
    for a in snap["agents"]:
        model = variant_label(a) or a["model"] or ("none set" if a["model_source"] == "none set" else "CLI default")
        line = f"  {a['name']:<14} {a['provider']:<10} {a['state']:<8} unread {a['unread']}"
        if a["in_turn"]:
            line += f", in turn {a['in_turn']}"
        if a.get("requested"):
            model += " (assignment)"
        if a["provider"] == "machine":
            out.append(line + "   " + a["capacity"])
        else:
            out.append(line + f"   model: {model}   effort: {a['effort'] or 'default'}   access: {a['lane']}")
        for child in a.get("subagents", []):
            out.append(f"      {_children_of(a)} subagent · {child['state']} · {_child_label(child)}")
        if a["provider"] == "machine":
            continue
        if a["metered"]:
            out.append("      Gateway billing applies per request"
                       + (f"; key read from ${a['api_key_env']}" if a.get("api_key_env") else ""))
        if a["lease_lapsed"]:
            out.append(f"      turn {a['running_turn']} lease expired at {a['lease_until']} with "
                       "no result. The next `choir run` marks it "
                       "expired and returns its mail to unread.")
        elif a["running_turn"]:
            out.append(f"      running {a['running_turn']} (lease until {a['lease_until']})")
        if a["held"]:
            h = a["held"]
            reset = f", reported reset time {h['reset_at']}" if h.get("reset_at") else \
                ", no reset time reported"
            out.append(f"      HELD after {h['kind']} failure{reset}. "
                       f"Resume with: choir resume {a['name']}")
        usage = json.dumps(a["usage"]) if a["usage"] else NOT_REPORTED
        out.append(f"      capacity: {a['capacity']}; last usage: {usage}")
    out.append(f"  you: {snap['you_unread']} unread (see `choir inbox you`)")
    if snap.get("open_briefs"):
        out.append("Waiting for a final reply:")
        for b in snap["open_briefs"][:8]:
            out.append(f"  {b['id']} {b['agent']} asked {', '.join(b['asked'])}: {b['preview']}")
    if snap["turns"]:
        out.append("Recent turns:")
        for t in snap["turns"][:8]:
            out.append(f"  {t['id']} {t['agent']:<12} {t['state']:<8} "
                       f"{len(t['message_ids'])} msg  model: {t['model'] or 'not reported'}")
    if snap.get("model_history"):
        out.append("Recent executions by reported model (up to 100 finished turns):")
        for row in snap["model_history"]:
            out.append(f"  {row['provider'] or 'unknown'} / {row['model'] or 'unreported'}"
                       + (f" ({variant_label(row)})" if row.get("local_model") else "")
                       + f"  ok {row['ok']}  failed {row['failed']}  expired {row['expired']}")
    if snap["failures"]:
        out.append("Failures:")
        for f in snap["failures"][:5]:
            out.append(f"  {f['id']} {f['agent']} {f['kind']} turn {f['turn_id']}: {f['detail']}")
    else:
        out.append("No failures recorded.")
    for e in snap["late"][:3]:
        out.append(f"  late result for {e['turn_id']} ({e['agent']}): {e['detail']}")
    out.append("Not known:")
    out += [f"  - {u}" for u in snap["unknowns"]]
    return "\n".join(out)


def _css() -> str:
    path = Path(__file__).with_name("board_style.css")
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return ("body{font-family:system-ui,sans-serif;margin:1.5rem;background:#221c15;color:#f3e9d2}"
            "a{color:#f0b429}table{border-collapse:collapse}td,th{padding:.25rem .5rem;"
            "border-bottom:1px solid #4a4036;text-align:left}.failure{color:#e06c5a}")


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def _time(value, *, short=False) -> str:
    """Show stored UTC times to the second. Leave provider reset hints intact."""
    if not value:
        return "Not reported"
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return _e(value)
    if dt.tzinfo is None:
        return _e(value)
    utc = dt.astimezone(timezone.utc)
    label = utc.strftime("%b %d, %H:%M:%S" if short else "%b %d, %Y · %H:%M:%S")
    return f'<time datetime="{_e(utc.isoformat())}">{label} UTC</time>'


_PROVIDERS = {"offline": "Offline demo", "claude": "Claude Code", "codex": "Codex",
              "muse": "Muse Code", "antigravity": "Antigravity", "openrouter": "OpenRouter", "vercel": "Vercel AI Gateway",
              "gateway": "API gateway", "local": "Local model"}


def _badge(state: str) -> str:
    label = {"ok": "Completed", "held": "Paused"}.get(state, state.capitalize())
    color = {"running": "green", "held": "gold", "failed": "red",
             "expired": "red", "lease expired": "red"}.get(state, "")
    return f'<span class="badge {color}">{_e(label)}</span>'


def _usage(usage: dict | None) -> str:
    if not usage:
        return ""
    tokens = []
    for key, label in (("input_tokens", "input"), ("prompt_tokens", "prompt"),
                       ("cached_input_tokens", "cached input"), ("cache_write_tokens", "cache write"),
                       ("output_tokens", "output"), ("completion_tokens", "completion"),
                       ("reasoning_output_tokens", "reasoning"), ("total_tokens", "total")):
        if isinstance(usage.get(key), int):
            tokens.append(f"{usage[key]:,} {label}")
    summary = " · ".join(tokens) or "Provider data"
    raw = _e(json.dumps(usage, indent=2, ensure_ascii=False))
    return f'<details class="usage"><summary>{summary}</summary><pre>{raw}</pre></details>'


def _subagent_details(a: dict) -> str:
    rows = "".join(f'<p>{_badge(child["state"])} {_e(_child_label(child))}</p>'
                   for child in a["subagents"])
    return f"<p>{_e(_children_of(a))} subagents</p>{rows}"


def _agent(a: dict) -> str:
    offline = a["provider"] == "offline"
    provider = _PROVIDERS.get(a["provider"], a["provider"])
    default = "—" if offline or a["provider"] == "machine" else "Default"
    model = variant_label(a) or a["model"] or ("None set" if a["model_source"] == "none set" else default)
    billing = ' <span class="meter">· remote, metered</span>' if a["metered"] else ""
    info = [f'<p>Messages in progress · {a["in_turn"]:,} &nbsp; Processed · {a["done"]:,}</p>']
    if a["running_turn"]:
        label = "Lease expired" if a["lease_lapsed"] else "Lease ends"
        info.append(f'<p>Turn <code>{_e(a["running_turn"])}</code> · {label} {_time(a["lease_until"])}</p>')
    summary = ""
    if children := a.get("subagents"):
        active = sum(c["state"] == "running" for c in children)
        summary = f'<small class="meter">Subagents · {active} of {len(children)} running</small>'
        info.append(_subagent_details(a))
    if a.get("requested"):
        info.append("<p>Requested for this turn · " + _e(", ".join(
            f"{key} {value}" for key, value in a["requested"].items())) + "</p>")
    if a["last_model"] and not offline:
        info.append(f'<p>Last reported model <code>{_e(a["last_model"])}</code></p>')
    if a["usage"]:
        info.append(f'<p>Last reported usage · <code>{_e(a["usage_turn"])}</code></p>'
                    + _usage(a["usage"]))
    if a["capacity"] != NOT_REPORTED:
        label = "Machine" if a["provider"] == "machine" else "Shared subscription"
        info.append(f'<p>{label} · {_e(a["capacity"])}</p>')
    return f"""<details class="agent" data-key="{_e(a['name'])}">
<summary class="columns">
<span class="name"><b>{_e(a['name'])}</b><small>{_e(provider)}{billing}</small>{summary}</span>
{_badge(a['state'])}
<span class="model" data-label="Model"><span class="sr">Configured model </span>{_e(model)}</span>
<span class="effort" data-label="Effort"><span class="sr">Configured effort </span>{_e(a['effort'] or default)}</span>
<span class="queue" data-label="Queued"><span class="sr">{a['unread']:,} unread</span><span aria-hidden="true">{a['unread']:,}</span></span>
</summary><div class="extra">{''.join(info)}</div></details>"""


def _attention(agents: list[dict]) -> str:
    rows = []
    for a in agents:
        name = _e(a["name"])
        if hold := a["held"]:
            reason = _e(hold["kind"].replace("_", " "))
            reset = f' · Reset {_time(hold["reset_at"])}' if hold.get("reset_at") else ""
            rows.append(f'<div><span><b>{name}</b> paused · {reason}{reset}</span>'
                        f'<code>choir resume {name}</code></div>')
        elif a["lease_lapsed"]:
            rows.append(f'<div><span><b>{name}</b> · Lease expired. Run again to recover the messages.</span>'
                        '<code>choir run</code></div>')
    if not rows:
        return ""
    return '<section class="attention"><h2>Needs attention</h2>' + "".join(rows) + '</section>'


def _turn(t: dict, lapsed: set[str]) -> str:
    state = "lease expired" if t["id"] in lapsed else t["state"]
    model = _e(t["model"] or _PROVIDERS.get(t["provider"], t["provider"]) or "Model not reported")
    if t.get("local_model"):
        model += " · " + _e(variant_label(t))
    count = len(t["message_ids"])
    ended = f'<p>Ended {_time(t["ended_at"])}</p>' if t["ended_at"] else ""
    return f"""<details class="turn" data-key="{_e(t['id'])}">
<summary><span><b>{_e(t['agent'])}</b><small>{model}</small></span>
{_badge(state)}<span class="when"><span class="sr">Started </span>{_time(t['started_at'], short=True)}</span></summary>
<div class="extra"><p>Turn <code>{_e(t['id'])}</code></p>
<p>{count} message{'s' if count != 1 else ''} · {' · '.join(_e(i) for i in t['message_ids'])}</p>
{ended}{_usage(t['usage'])}</div></details>"""


def _failure(f: dict) -> str:
    reset = f'<p>Reset {_time(f["reset_at"])}</p>' if f["reset_at"] else ""
    return f"""<details class="failure" data-key="{_e(f['id'])}">
<summary><span><b>{_e(f['agent'])}</b> · {_e(f['kind'].replace('_', ' '))}
<small>{_time(f['created_at'])}</small></span></summary>
<div class="extra"><p>{_e(f['detail'])}</p>{reset}
<p>Turn <code>{_e(f['turn_id'])}</code></p><p>Failure <code>{_e(f['id'])}</code></p></div>
</details>"""


def _brief(b: dict) -> str:
    # Link the request without exporting private message text.
    asked = ", ".join(dict.fromkeys(b["asked"]))
    return (f'<div class="brief"><b>{_e(b["agent"])}</b> → {_e(asked)}'
            f'<code>choir thread {_e(b["id"])}</code></div>')


def _metric(label: str, count: int, path: str, suffix: str = "") -> str:
    return (f'<div><dt><svg viewBox="0 0 24 24" aria-hidden="true"><path d="{path}"/></svg>'
            f'{label}</dt><dd>{count:,}{suffix}</dd></div>')


# Fetches the page again and swaps in <main> when something changed. Rows the
# reader expanded stay open, and keyboard focus stays on the same row.
LIVE_SCRIPT = """
(() => {
  const every = 5000;
  const main = () => document.querySelector("main");
  const stamp = root => root.querySelector(".stamp");
  const time = root => stamp(root).textContent.replace("Live · ", "");
  const key = row => {
    const outer = row.parentElement.closest("details");
    return (outer ? key(outer) + "/" : "") + row.className + ":" + (row.dataset.key || "");
  };
  const content = root => {
    const copy = root.cloneNode(true);
    stamp(copy).remove();
    return copy.innerHTML;
  };
  let shown = content(main()), updated = time(main()), timer;

  function show(next) {
    const latest = content(next);
    updated = time(next);
    if (latest === shown) {
      stamp(main()).replaceWith(stamp(next));
      return;
    }
    const open = new Set([...document.querySelectorAll("details[open]")].map(key));
    const focused = document.activeElement.closest("summary");
    const focusKey = focused && key(focused.parentElement);
    main().replaceWith(next);
    shown = latest;
    for (const row of document.querySelectorAll("details")) {
      row.open = open.has(key(row));
      if (key(row) === focusKey) row.firstElementChild.focus({preventScroll: true});
    }
  }

  // A visibility change can overlap a pending fetch, including its body read.
  let generation = 0;
  async function refresh() {
    const request = ++generation;
    clearTimeout(timer);
    if (document.hidden) return;
    try {
      const reply = await fetch(location.href, {cache: "no-store", signal: AbortSignal.timeout(10000)});
      if (!reply.ok) throw new Error(reply.status);
      const html = await reply.text();
      if (request !== generation) return;
      const next = new DOMParser().parseFromString(html, "text/html");
      show(document.adoptNode(next.querySelector("main")));
    } catch {
      if (request !== generation) return;
      stamp(main()).textContent = "Not updating · Last read " + updated;
    }
    clearTimeout(timer);
    timer = setTimeout(refresh, every);
  }

  document.addEventListener("visibilitychange", refresh);
  timer = setTimeout(refresh, every);
})();
"""


def render_html(snap: dict, *, credit: dict | None = None, generated_at: str = "",
                live: bool = False) -> str:
    c = credit or PRIME_RADIANT_CREDIT
    product = _e(snap["product"])
    agents = snap["agents"]
    running = sum(a["state"] == "running" for a in agents)
    queued = sum(a["unread"] for a in agents)
    lapsed = {a["running_turn"] for a in agents if a["lease_lapsed"]}
    briefs = snap.get("open_briefs", [])
    inbox = snap["you_unread"]
    metrics = [
        _metric("Running agents", running, "M2 12h5l3-9 4 18 3-9h5",
                f' <span>of {len(agents)}</span>'),
        _metric("Queued messages", queued, "M4 5h16M4 12h16M4 19h10"),
        _metric("Pending replies", len(briefs), "M4 4h16M4 20h16M6 4v3l12 10v3M18 4v3L6 17v3"),
        _metric("Your inbox", inbox, "M3 14l4-10h10l4 10v6H3zM3 14h5l2 3h4l2-3h5",
                " <span>unread</span>"),
    ]
    turns = "".join(_turn(t, lapsed) for t in snap["turns"])
    failures = "".join(_failure(f) for f in snap["failures"])
    pending = "".join(_brief(b) for b in briefs)
    stamp = ("Live" if live else "Snapshot") + (f' · {_e(generated_at)}' if generated_at else "")
    note = ("Updates every 5 seconds while <code>choir board --serve</code> is running." if live else
            "Static snapshot. Run <code>choir board --html board.html</code> again to refresh.")
    script = f"<script>{LIVE_SCRIPT}</script>" if live else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent board · {product}</title>
<style>{_css()}</style></head>
<body><main>
<header><div class="brand">
<svg viewBox="0 0 46 36" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2">
<g transform="rotate(-15 22 18)"><path d="M10 5h26c10 0 10 26 0 26H10" fill="currentColor"/>
<g stroke="var(--bg)"><path d="M19 6q10 12 0 24M25 6q10 12 0 24M31 6q10 12 0 24"/></g>
<ellipse cx="10" cy="18" rx="7" ry="13" fill="var(--bg)"/><circle cx="10" cy="18" r="1.5"/></g>
</svg>{product}</div>
<div class="stamp">{stamp}</div></header>
<div class="heading title"><h1>Agent board</h1></div>
<dl class="metrics">{''.join(metrics)}</dl>
{_attention(agents)}
<section><div class="heading"><h2>Agents</h2><span>Settings from crew.toml</span></div>
<div class="panel"><div class="columns labels" aria-hidden="true"><span>Agent / provider</span><span>Status</span>
<span>Model</span><span>Effort</span><span class="queue">Queued</span></div>
{''.join(_agent(a) for a in agents) or '<p class="empty">No agents configured.</p>'}</div></section>
<div class="activity">
<section><h2>Recent turns</h2><div class="panel">
{turns or '<p class="empty">No turns yet. Run <code>choir run --once</code> to process queued messages.</p>'}
</div></section>
<aside>
<section><h2>Your inbox</h2><div class="panel"><div class="brief"><b>{inbox:,} unread</b><code>choir inbox you</code></div></div></section>
<section><h2>Awaiting final reply</h2><div class="panel">
{pending or '<p class="empty">No pending delegated requests.</p>'}</div></section>
<section><h2>Failures</h2><div class="panel">
{failures or '<p class="empty">No failures recorded.</p>'}</div></section>
</aside></div>
<footer><p>{note}
Missing usage or capacity data is marked “not reported by provider” in <code>choir status</code>.</p>
<p><a href="{_e(c['site'])}">{_e(c['text'])}</a> · <a href="{_e(c['license_url'])}">{_e(c['license'])}</a></p>
</footer></main>{script}</body></html>
"""
