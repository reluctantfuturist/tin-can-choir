"""Command line: `choir COMMAND`. Run `choir --help` for the list."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .handoffs import reply_page, turn_page
from .identity import COMMAND, DEFAULT_HOME_DIRNAME, HOME_ENV, PRODUCT_NAME
from .store import OPERATOR, ChoirError, Message, UnknownRecipient, AmbiguousRecipient


def _out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def _me() -> str:
    return os.environ.get("CHOIR_AGENT") or OPERATOR


def _crew(args):
    from .crew import load_crew
    return load_crew(Path(args.home).resolve() if getattr(args, "home", None) else None)


def _full(m: Message) -> str:
    head = [f"id:      {m.id}", f"from:    {m.sender}", f"to:      {m.recipient}",
            f"kind:    {m.kind}" + (" (auto: the agent's final text)" if m.auto else ""),
            f"thread:  {m.thread}", f"parent:  {m.parent or '-'}", f"sent:    {m.created_at}",
            f"state:   {m.state}"]
    return "\n".join(head) + "\n\n" + m.body


def _line(m: Message) -> str:
    return (f"{m.id}  {m.sender} -> {m.recipient}  [{m.kind}{', auto' if m.auto else ''}"
            f"{', ' + m.state if m.state else ''}]  {m.preview()}")


# --------------------------------------------------------------------------- commands

def cmd_init(args):
    from .crew import DEMO_AGENTS, find_home, init_home, parse_agent_spec
    home = Path(args.home).resolve() if args.home else (
        Path(os.environ[HOME_ENV]).expanduser().resolve() if os.environ.get(HOME_ENV)
        else Path.cwd() / DEFAULT_HOME_DIRNAME)
    agents = [parse_agent_spec(s) for s in args.agent] if args.agent else None
    if args.demo or not agents:
        agents = (agents or []) + [a for a in DEMO_AGENTS
                                   if a.name not in {x.name for x in agents or []}]
    crew = init_home(home, agents, force=args.force)
    _out(f"Created {home.name}/ with {len(crew.agents)} agent(s): "
         + ", ".join(f"{n} ({a.provider})" for n, a in crew.agents.items()))
    _out(f"Agent settings: {home.name}/crew.toml")
    return 0


def cmd_work(args):
    from .observations import work
    with _crew(args).store()._db() as db:
        _out(json.dumps(work(db, args), indent=2))


def cmd_memory(args):
    from .observations import memory
    crew = _crew(args)
    with crew.store()._db() as db:
        items = memory(db, task=args.task, model=args.model, agents=crew.agents.values(),
                       local_model=args.local_model, upstream_model=args.upstream_model,
                       quantization=args.quantization)
    _out(json.dumps(items, indent=2))


def cmd_report(args):
    from .observations import report
    store = _crew(args).store()
    with store._tx() as db:
        if os.environ.get("CHOIR_TURN"):
            store._check_lease(db, os.environ["CHOIR_TURN"], _me())
        saved = report(db, args, _me())
    _out(json.dumps(saved))


def cmd_send(args):
    crew = _crew(args)
    if args.to in crew.agents and crew.agents[args.to].provider == "machine":
        if args.kind != "brief":
            raise ChoirError("Send a task name to a machine. Its command is configured on the worker.")
    store = crew.store()
    sender = args.sender or _me()
    msg = store.send(sender, args.to, args.body, kind=args.kind, thread=args.thread,
                     parent=args.parent, key=args.key, model=args.model, effort=args.effort,
                     turn_id=os.environ.get("CHOIR_TURN") or None)
    _out(f"sent {msg.id} to {msg.recipient} (thread {msg.thread})")
    return 0


def cmd_reply(args):
    store = _crew(args).store()
    msg = store.reply(args.id, _me(), args.body, turn_id=os.environ.get("CHOIR_TURN") or None)
    _out(f"replied {msg.id} to {msg.recipient} (parent {msg.parent}, thread {msg.thread})")
    return 0


def cmd_inbox(args):
    store = _crew(args).store()
    agent = args.agent or os.environ.get("CHOIR_AGENT")
    msgs = store.inbox(agent, include_done=args.all)
    if not msgs:
        _out("No unread mail." if not args.all else "No mail.")
    for m in msgs:
        _out(_line(m))
    return 0


def cmd_cancel(args):
    from .cancellation import request
    print(request(_crew(args).store(), args.id, _me(), os.environ.get("CHOIR_TURN")))
    return 0


def cmd_read(args):
    store = _crew(args).store()
    msg = store.get(args.id)
    from .cancellation import status
    msg.state = status(store, msg.id) or msg.state
    # Rule 5: only a complete read by the recipient in its running turn counts.
    try:
        sys.stdout.write(_full(msg) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError):
        return 1
    store.pickup(msg.id, os.environ.get("CHOIR_AGENT"), os.environ.get("CHOIR_TURN"))
    return 0


def cmd_updates(args):
    store = _crew(args).store()
    turn = store.get_turn(args.turn)
    if _me() not in (OPERATOR, turn.agent):
        raise ChoirError("Use the turn ID of the receiving agent.")
    if args.offset < 0:
        raise ChoirError("Offset must be nonnegative.")
    msgs = [store.get(mid).as_dict() for mid in turn.message_ids]
    _out(json.dumps(turn_page(store, turn.agent, msgs, args.offset), ensure_ascii=False))
    return 0


def cmd_thread(args):
    store = _crew(args).store()
    messages = store.thread(args.id)
    if args.index:
        if args.offset < 0:
            raise ChoirError("Offset must be nonnegative.")
        _out(json.dumps(reply_page((m.as_dict() for m in messages), args.offset), ensure_ascii=False))
        return 0
    if args.offset:
        raise ChoirError("Use --offset with --index.")
    for m in messages:
        _out(f"--- {m.id}  {m.sender} -> {m.recipient}  {m.kind}"
             f"{' (auto)' if m.auto else ''}  parent={m.parent or '-'}  [{m.state}]")
        _out(m.body)
    return 0


def _endpoint_statuses(agents) -> dict:
    """detect() for each endpoint agent with its own settings. Endpoint detect()
    is local: no network, and it names a key's variable, never the key."""
    import dataclasses
    out = {}
    for name, a in agents.items():
        if not a.endpoint:
            continue
        s = _detect(a.provider, _gateway_config(a))
        if not a.model and s.available:
            # detect() checks the server settings; a turn also needs a model.
            s = dataclasses.replace(s, available=False, notes=[
                "Not ready: no model in crew.toml. Set one, or pass --model with each brief.",
                *(s.notes or [])])
        out[name] = s
    return out


def _lane_features(agents, statuses=None) -> dict[str, dict]:
    """ProviderStatus.features per agent, for the lane label in status and board.

    Local subscription CLIs are not executed here to keep status instant; by
    contract their metered/remote features are False.
    """
    statuses = _endpoint_statuses(agents) if statuses is None else statuses
    out = {}
    for name, a in agents.items():
        out[name] = dict(statuses[name].features or {}) if name in statuses else {}
        if a.metered:
            # a gateway is remote and metered even if detect() could not run
            out[name].setdefault("metered", True)
            out[name].setdefault("remote", True)
    return out


def _gateway_config(agent) -> dict:
    return {k: v for k, v in (("model", agent.model), ("api_key_env", agent.api_key_env),
                              ("base_url", agent.base_url)) if v}


def _pointer() -> str | None:
    try:
        from . import capabilities
        return capabilities.short_pointer()
    except Exception:
        return None


def cmd_status(args):
    from .board import render_text, snapshot
    from .quota import refresh_codex
    crew = _crew(args)
    if args.refresh_quota and not refresh_codex(crew):
        print("No new Codex reading. Showing available observations.", file=sys.stderr)
    snap = snapshot(crew, crew.store(), features=_lane_features(crew.agents))
    pointer = _pointer()
    if args.json:
        if pointer:
            snap["capabilities"] = pointer
        _out(json.dumps(snap, indent=2))
    else:
        _out(render_text(snap) + (f"\n{pointer}" if pointer else ""))
    return 0


def cmd_run(args):
    from .bridge import Bridge
    crew = _crew(args)
    bridge = Bridge(crew, crew.store(), timeout_s=args.timeout, on_event=_out)
    if args.once:
        n = bridge.run_until_quiet(max_turns=args.max_turns)
        _out(f"Turns started: {n}.")
        return 0
    _out(f"Monitoring messages for {len(crew.agents)} agent(s). Press Ctrl-C to stop.")
    try:
        bridge.run_forever(poll_s=args.poll)
    except KeyboardInterrupt:
        _out("stopping: no new wakes; waiting for running turns to finish (Ctrl-C again to "
             "leave them; their leases will expire and show in status).")
        bridge.wait()
    return 0


def cmd_resume(args):
    store = _crew(args).store()
    hold = store.resume(args.agent)
    if hold is None:
        _out(f"{args.agent} was not held.")
        return 0
    note = ""
    if hold.get("reset_at"):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        if hold["reset_at"][:19] > now:
            note = f" Note: the provider said it resets at {hold['reset_at']}, which is later."
    _out(f"{args.agent} resumed after {hold['kind']}. Its unread mail will wake it on the next "
         f"`{COMMAND} run`.{note}")
    return 0


def _provider_names():
    from .crew import KNOWN_PROVIDERS
    try:
        from . import providers
    except ImportError:
        return list(KNOWN_PROVIDERS)
    for attr in ("PROVIDER_NAMES", "NAMES", "names"):
        val = getattr(providers, attr, None)
        if val:
            return list(val() if callable(val) else val)
    return list(KNOWN_PROVIDERS)


def _detect(name, config=None):
    """detect() for one provider, or a status report when this build lacks it."""
    from .bridge import default_provider_factory
    from .crew import AgentConfig
    try:
        prov = default_provider_factory(AgentConfig(name="-", provider=name, **(config or {})))
        return prov.detect()
    except Exception as exc:
        from .providers.base import ProviderStatus
        return ProviderStatus(name=name, available=False, binary=None, version=None,
                              notes=[f"Not supported in this build ({type(exc).__name__})."])


def cmd_providers(args):
    from .board import lane_label
    rows = [_detect(n) for n in _provider_names()]
    crew = _crew_here(args)
    agents = crew.agents if crew else {}
    checked = _endpoint_statuses(agents)
    for name, s in checked.items():
        if limit := crew.server_limit(name):
            others = ", ".join(n for n in limit.agents if n != name)
            s.notes = [*(s.notes or []), f"Runs {limit.pace()} on {limit.host}"
                       + (f", shared with {others}." if others else ".")]
    feats = _lane_features(agents, checked)
    for row in rows:
        configured = [s for s in checked.values() if s.name == row.name]
        if configured:
            ready = sum(s.available for s in configured)
            row.available = ready > 0
            row.notes = [f"{ready} of {len(configured)} ready. See individual agent settings below."]
    if args.json:
        data = [r.__dict__ for r in rows]
        if agents:
            data = {"providers": data, "agents": [
                {"name": a.name, "provider": a.provider,
                 "lane": lane_label(a.provider, feats[a.name])[0],
                 "api_key_env": a.api_key_env,
                 **({"available": checked[a.name].available, "notes": checked[a.name].notes}
                    if a.name in checked else {})} for a in agents.values()]}
        _out(json.dumps(data, indent=2))
        return 0
    for s in rows:
        state = "available" if s.available else "not available"
        _out(f"{s.name:<11} {state}" + (f"  version {s.version}" if s.version else ""))
        _out(f"            access: {lane_label(s.name, s.features)[0]}")
        flags = [k for k, v in (s.features or {}).items() if v]
        if flags:
            _out(f"            features: {', '.join(flags)}")
        for n in s.notes or []:
            _out(f"            - {n}")
    if agents:
        _out("Your crew:")
        for a in agents.values():
            key = f"  key from ${a.api_key_env}" if a.api_key_env else ""
            _out(f"  {a.name:<14} {a.provider:<10} {lane_label(a.provider, feats[a.name])[0]}{key}")
            if a.name in checked:
                s = checked[a.name]
                _out(f"                 {'available' if s.available else 'not available'}")
                for n in s.notes or []:
                    _out(f"                 - {n}")
    return 0


def _crew_here(args):
    """The crew if there is one here; providers works without one."""
    try:
        return _crew(args)
    except ChoirError:
        return None


def cmd_capabilities(args):
    try:
        from . import capabilities
    except ImportError:
        _out("Capability evidence is not available in this build yet.")
        _out('Source when it is: "Model Capabilities" by Prime Radiant, '
             "https://primeradiant.com/model-capabilities/ (CC BY 4.0).")
        return 0
    from .crew import find_home
    home = Path(args.home).resolve() if getattr(args, "home", None) else find_home()
    argv = (["fetch"] if args.action == "fetch" else []) + (["--json"] if args.json else [])
    return capabilities.main(argv, home)


def _capability_credit():
    try:
        from . import capabilities
        c = capabilities.CREDIT
        return {"text": '"Model Capabilities" by Prime Radiant', "site": c["site"],
                "license": "CC BY 4.0", "license_url": "https://creativecommons.org/licenses/by/4.0/"}
    except Exception:
        return None


def _board_page(args, *, live: bool = False) -> str:
    from .board import render_html, snapshot
    crew = _crew(args)
    snap = snapshot(crew, crew.store(), features=_lane_features(crew.agents))
    stamp = datetime.now(timezone.utc).strftime(f"%Y-%m-%d %H:%M{':%S' if live else ''} UTC")
    return render_html(snap, credit=_capability_credit(), generated_at=stamp, live=live)


def _serve_board(args) -> int:
    from .board_server import BoardServer
    # Reload this project's config on each request, even if a parent also has a crew.
    args.home = _crew(args).home.resolve()
    try:
        server = BoardServer(lambda: _board_page(args, live=True), port=args.serve,
                             allow_hosts=args.allow_host,
                             on_error=lambda exc: sys.stderr.write(f"{COMMAND}: {exc}\n"))
    except ValueError as exc:
        raise ChoirError(f"--allow-host: {exc}") from None
    except OSError as exc:
        raise ChoirError(f"cannot listen on port {args.serve}: {exc.strerror}. "
                         "Choose another with --serve PORT") from None
    with server:
        _out(f"Board: http://127.0.0.1:{server.server_address[1]}/  Press Ctrl-C to stop.")
        sys.stdout.flush()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def _port(value: str) -> int:
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("the port must be between 0 and 65535")
    return port


def cmd_board(args):
    if args.serve is not None:
        return _serve_board(args)
    if args.allow_host:
        raise ChoirError("--allow-host only applies with --serve")
    if args.html:
        path = Path(args.html)
        path.write_text(_board_page(args), encoding="utf-8")
        _out(f"wrote {path.name} (a static page; run again to refresh)")
        return 0
    from .board import render_text, snapshot
    crew = _crew(args)
    snap = snapshot(crew, crew.store(), features=_lane_features(crew.agents))
    _out(render_text(snap))
    return 0


def cmd_uninstall(args):
    from .crew import CREW_FILE, DB_FILE, find_home
    home = Path(args.home).resolve() if args.home else find_home()
    _out(f"{PRODUCT_NAME} keeps everything for this project in one folder: {home.name}/ "
         f"(set {HOME_ENV} to use another). Nothing is installed machine-wide.")
    _out("To remove:")
    _out(f"  1. Stop any `{COMMAND} run` you started (Ctrl-C).")
    _out(f"  2. Delete the state folder: {COMMAND} uninstall --yes   (or remove {home.name}/ "
         "yourself)")
    _out("  3. If you installed the command: pip uninstall tin-can-choir")
    _out("Your provider CLIs, their logins and your project files are not touched.")
    if not args.yes:
        return 0
    if not home.exists():
        _out(f"{home.name}/ does not exist; nothing to remove.")
        return 0
    if not ((home / CREW_FILE).exists() or (home / DB_FILE).exists()):
        raise ChoirError(f"{home.name}/ does not look like a {PRODUCT_NAME} folder "
                         f"(no {CREW_FILE} or {DB_FILE}); refusing to delete it.")
    shutil.rmtree(home)
    _out(f"removed {home.name}/")
    return 0


DEMO_BRIEF = ("Check the installation instructions.\n"
              "ask helper: Check the required Python version.")


def cmd_demo(args):
    from .bridge import Bridge
    from .board import render_text, snapshot
    from .crew import DEMO_AGENTS, init_home
    tmp = Path(tempfile.mkdtemp(prefix="choir-demo-"))
    home = tmp / DEFAULT_HOME_DIRNAME
    old = os.environ.get(HOME_ENV)
    os.environ[HOME_ENV] = str(home)
    step = iter(range(1, 100))
    say = lambda title: _out(f"\n[{next(step)}] {title}")
    try:
        _out(f"{PRODUCT_NAME} demo")
        _out("Offline demo. Two simulated agents exchange messages in a temporary directory.")
        crew = init_home(home, DEMO_AGENTS)
        store = crew.store()
        say("Agents: " + ", ".join(f"{n} ({a.provider})" for n, a in crew.agents.items()))
        say("You send a brief to lead")
        brief = store.send(OPERATOR, "lead", DEMO_BRIEF, key="demo-brief")
        _out(f"  {COMMAND} send lead \"...\"  ->  {brief.id}")
        say("Run agents with unread messages")
        bridge = Bridge(crew, store, timeout_s=60, on_event=lambda s: _out("  " + s))
        turns = bridge.run_until_quiet(max_turns=10)
        _out(f"  Turns started: {turns}")
        say("Your inbox (previews only)")
        mine = store.inbox(OPERATOR)
        for m in mine:
            _out("  " + _line(m))
        result = store.result_for(brief.id)
        if result is None:
            raise ChoirError("demo: lead did not reply; see `choir status` output below.")
        say(f"Thread for {brief.id}")
        for m in store.thread(brief.id):
            _out(f"  {m.id}  {m.sender} -> {m.recipient}  {m.kind}  parent={m.parent or '-'}")
            _out(f"      {m.preview()}")
        say("Status")
        _out("  " + render_text(snapshot(crew, store)).replace("\n", "\n  "))
        ok = all(m.state == "done" for m in store.thread(brief.id) if m.recipient != OPERATOR)
        say("Done" if ok else "Done, but some mail is still open (see status)")
        _out(f"  Configure Claude Code and Codex: {COMMAND} init --agent lead=claude --agent reviewer=codex"
             " (see README.md)")
        return 0 if ok else 1
    finally:
        if old is None:
            os.environ.pop(HOME_ENV, None)
        else:
            os.environ[HOME_ENV] = old
        if args.keep:
            _out(f"  demo state kept in {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
            _out("  demo folder removed")


# --------------------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=COMMAND, description=f"{PRODUCT_NAME} sends tasks and replies between AI agents.")
    p.add_argument("--version", action="version", version=f"{COMMAND} {__version__}")
    p.add_argument("--home", help=f"state folder (default ${HOME_ENV} or ./{DEFAULT_HOME_DIRNAME})")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name, fn, help):
        sp = sub.add_parser(name, help=help, description=help)
        sp.set_defaults(fn=fn)
        return sp

    from .observations import add_commands, add_memory
    from .machines import add_commands as machine_commands
    machine_commands(sub)
    add_memory(sub).set_defaults(fn=cmd_memory)
    work, report = add_commands(sub)
    work.set_defaults(fn=cmd_work)
    report.set_defaults(fn=cmd_report)

    sp = add("init", cmd_init, "create the state folder and crew.toml")
    sp.add_argument("--demo", action="store_true", help="add the two offline demo agents")
    sp.add_argument("--agent", action="append", default=[], metavar="NAME=PROVIDER[:MODEL]",
                    help="add an agent, e.g. lead=claude (repeatable)")
    sp.add_argument("--force", action="store_true", help="overwrite an existing crew.toml")

    sp = add("send", cmd_send, "send a message to an agent (or to `you`)")
    sp.add_argument("to")
    sp.add_argument("body")
    sp.add_argument("--thread")
    sp.add_argument("--parent")
    sp.add_argument("--model", help="model for this brief")
    sp.add_argument("--effort", help="reasoning effort for this brief")
    sp.add_argument("--key", help="idempotency key: sending twice with it delivers once")
    sp.add_argument("--from", dest="sender", help="sender (default $CHOIR_AGENT, else you)")
    sp.add_argument("--kind", choices=("brief", "note"), default="brief")

    sp = add("reply", cmd_reply, "send a reply to the original sender")
    sp.add_argument("id")
    sp.add_argument("body")

    sp = add("inbox", cmd_inbox, "previews of open mail; never marks anything read")
    sp.add_argument("agent", nargs="?")
    sp.add_argument("--all", action="store_true", help="include finished mail")

    sp = add("cancel", cmd_cancel, "cancel a brief on this host or a paired machine")
    sp.add_argument("id")

    sp = add("read", cmd_read, "show one full message")
    sp.add_argument("id")

    sp = add("updates", cmd_updates, "page through the messages in a turn")
    sp.add_argument("turn")
    sp.add_argument("--offset", type=int, default=0)

    sp = add("thread", cmd_thread, "show the whole thread a message belongs to")
    sp.add_argument("id")
    sp.add_argument("--index", action="store_true", help="show a page of message previews")
    sp.add_argument("--offset", type=int, default=0)

    sp = add("status", cmd_status, "agents, turns, unread, holds, failures, known capacity")
    sp.add_argument("--refresh-quota", action="store_true",
                    help="read configured Codex account limits without a model turn")
    sp.add_argument("--json", action="store_true")

    sp = add("run", cmd_run, "run agents with unread messages")
    sp.add_argument("--once", action="store_true", help="work through waiting mail, then exit")
    sp.add_argument("--max-turns", type=int, default=20, help="limit for --once (default 20)")
    sp.add_argument("--timeout", type=int, default=1800, help="seconds per turn (default 1800)")
    sp.add_argument("--poll", type=float, default=2.0, help="seconds between local checks")

    sp = add("resume", cmd_resume, "let a held agent take turns again")
    sp.add_argument("agent")

    sp = add("providers", cmd_providers, "what each provider CLI offers on this machine")
    sp.add_argument("--json", action="store_true")

    sp = add("capabilities", cmd_capabilities,
             "show cached Prime Radiant data and local agent usage")
    sp.add_argument("action", nargs="?", choices=("fetch",))
    sp.add_argument("--json", action="store_true")

    sp = add("demo", cmd_demo, "simulate an exchange in a temporary directory")
    sp.add_argument("--keep", action="store_true", help="keep the temp folder afterwards")

    sp = add("board", cmd_board, "activity and capacity view")
    kind = sp.add_mutually_exclusive_group()
    kind.add_argument("--html", metavar="PATH", help="write a static HTML page")
    kind.add_argument("--serve", metavar="PORT", nargs="?", type=_port, const=8765,
                      help="serve a page that updates itself, on this computer only (default port 8765)")
    sp.add_argument("--allow-host", metavar="NAME", action="append", default=[],
                    help="with --serve, also answer to this host name, for a proxy such as Tailscale Serve")

    sp = add("uninstall", cmd_uninstall, "preview or delete local project state")
    sp.add_argument("--yes", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args) or 0
    except (UnknownRecipient, AmbiguousRecipient) as exc:
        sys.stderr.write(f"{COMMAND}: {exc}\n")
        return 3
    except ChoirError as exc:
        sys.stderr.write(f"{COMMAND}: {exc}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
