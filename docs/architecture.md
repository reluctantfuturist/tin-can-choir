# Architecture

Tin Can Choir uses Python 3.11 or later and the standard library. Each project has a SQLite database. `choir run` runs in the foreground.

## State directory

`$CHOIR_HOME` or `./.choir/` in the project directory:

- `crew.toml` — agents (see below)
- `choir.db` — SQLite (WAL)
- `cache/` — opt-in caches (capabilities)

`crew.toml`:

```toml
[agents.lead]
provider = "offline"     # offline | claude | codex | muse | openrouter | vercel | gateway | local | machine
# model and effort are optional. Absent = the provider CLI default.
# The bus never picks or substitutes these.
workdir = "."
```

Use `choir send helper "..." --model NAME --effort LEVEL` for a single assignment.
Omitted fields inherit the recipient’s configuration. Reusing a sender’s key with
different content or choices fails. Each brief gets its own turn. Committing an
automatic result and acknowledging delivery use one SQLite transaction.

## Data model (store.py)

IDs are stable, sortable, prefixed: `m_…` messages, `t_…` turns, `f_…` failures.

- **message**: id, thread, parent (id or null), sender, recipient, kind
  (`brief` | `result` | `note` | `notice`), body, created_at,
  idempotency_key (unique per sender, nullable).
- **delivery** (one per message): state `unread` → `in_turn` → `done`;
  turn_id; attempts.
- **turn**: id, agent, state (`running` | `ok` | `failed` | `expired`),
  message_ids (JSON), started_at, lease_until, ended_at, provider, model
  (as reported, may be null), usage (JSON as reported, may be null).
- **failure**: id, turn_id, agent, kind (`quota` | `auth` | `missing_cli` |
  `unsupported` | `timeout` | `crash`), detail (short, redacted), reset_at
  (nullable), created_at.

### Message delivery

1. `send()` requires an exact registered recipient. Unknown → `UnknownRecipient`
   with suggestions; a name that matches more than one agent case-insensitively
   → `AmbiguousRecipient`. Never route to a fallback.
2. An identical retry with the same `(sender, idempotency_key)` returns the original message. Conflicting reuse fails.
3. Previews (`inbox`) never change delivery state.
4. `claim_wake(agent)` returns `None` if the agent has a `running` turn with a
   live lease, or has no `unread` deliveries. Otherwise it creates **one** turn
   holding the oldest brief or a consecutive batch of updates (state → `in_turn`).
5. A recipient agent that fully reads a message (`choir read ID` with
   `CHOIR_AGENT`=recipient and `CHOIR_TURN`=its running turn) adds that message
   to the running turn. When the turn completes `ok`, updates become `done`. Extra briefs read mid-turn stay queued unless answered or delegated. So results the agent already picked up in a completed turn
   never cause another wake.
6. A failed or expired turn returns its deliveries to `unread`, increments the attempt count and notifies each sending agent. A quota, authentication, missing CLI or unsupported configuration error pauses the agent until `choir resume AGENT`. A reported reset time does not resume the agent.
7. For provider turns, expired lease (lost acknowledgment, crash, reconnect) → turn `expired`,
   deliveries back to `unread`, visible in `choir status`. A late
   `complete_turn` on an expired turn is rejected and recorded, not applied.
8. A request can have one result. `choir reply ID BODY` sends that result to the original sender with the same thread ID and `parent=ID`. For an unanswered request, the bridge uses the provider’s final text unless the agent delegated work with `--parent ID`. Delegation marks the incoming delivery `done` and keeps the request open. The next related result or failure notice includes the original request so the agent can decide when to reply. `choir status` lists open requests.

### Large handoffs

For agents with tools, a batch of updates over 8 KiB becomes a paged index
in one wake. Delegation history has a separate 8 KiB allowance. A fresh brief
is always delivered in full. These limits apply to the mail sections of a
prompt. They do not estimate model tokens or limit crew and capacity information.

- Use `choir updates TURN_ID` to list messages and their original goals.
- Use `choir thread MESSAGE_ID --index` to list related work.
- For either index, pass `--offset N` using the returned `next_offset` until
  it is null. An index does not change delivery state.
- Use `choir read MESSAGE_ID` for the full message. Previews can omit findings.

A successful turn acknowledges its claimed updates, including indexed updates.
A failed turn returns them to the queue. Text-only endpoints receive smaller
batches of complete messages. A single oversized message is delivered alone.

### Delivery and failure handling

- Constructor: `Store(path, agents)` where `agents` is the list of crew names.
  Tables are `messages`, `deliveries` (keyed by `message_id`), `turns`,
  `failures`, `holds`, `events`.
- `you` is the operator. It is an implicit valid sender and recipient and is
  never listed in `crew.toml`. Every other sender must be a registered agent.
- Recipient matching: an exact, case-sensitive name match always wins. Without
  one, a single case-insensitive match is still rejected (`UnknownRecipient`
  with that name as the suggestion); two or more are `AmbiguousRecipient`.
- An expired lease is recorded as failure kind `timeout` with a detail that
  says the lease expired. The work can run again unless it has reached the attempt limit.
- A paired machine can reconnect to the same expired turn. Each expiry updates
  the hold and records a failure. Identical timeouts on that turn send one
  notification to the issuer. A new attempt gets a separate notification.
- For ordinary provider turns, `crash` and `timeout` do not hold the agent at once. Each one posts a notice
  and the work may be claimed again, up to
  `MAX_ATTEMPTS` attempts per delivery; after that the agent is held like the
  other four kinds.
- `choir status` is read-only and still shows a running turn whose lease has
  passed as `lease expired` (not as busy), even before any sweep.
- A second explicit `choir reply` to the same brief is rejected
  (`AlreadyAnswered`).
- Gateway usage is stored as the response's `usage` object, unchanged.
  Whether a lane is metered is a provider feature, not a usage field.

## Machine mailboxes

A machine address has a single consumer on another host. The local bridge
leaves that address alone. The [worker](machines.md) sends a private binding
and a persistent poll ID over SSH. Claim and poll ID commit together. Before
starting the local command, the worker replaces the poll with a durable
interruption report, then replaces that report with the result. A lost
acknowledgment retries delivery. File bytes, reply and delivery completion
commit together.

A machine lease expiry always holds the mailbox. Only the original attempt
can reconnect while its specific hold and unread delivery still exist.
Cancellation or explicit resume prevents recovery of that attempt. Other
providers retain the lease behavior described above.

## Bridge (bridge.py)

`choir run [--once]` checks SQLite for messages. For each idle agent with unread
work, oldest message first: `claim_wake` → build prompt (full bodies of the
turn's messages plus how to reply) → `provider.run_turn(...)` → `complete_turn`
/ `fail_turn`. Agents run concurrently (one thread per busy agent), one turn per
agent at a time.

`local` agents with the same host in `base_url` also share a limit, one turn at
a time unless `[servers."HOST"]` sets `parallel`.

- Hosts are compared as lowercase text and never resolved, so a machine's name
  and its IP address count as two. Ports are ignored. `localhost`, `127.0.0.1`
  and `::1` are one host.
- `claim_wake` counts the running turns in the transaction that starts a turn,
  so separate `choir run` processes cannot exceed the limit.
- Each claim also checks which idle, unpaused agent on that host has the
  oldest unread message. A newly freed slot goes to that agent.
- While the server is full, mail stays unread and no timeout is running. The
  board shows the agent as `waiting`.
- The lead's planning line names the agents that share a server, not the host.
- A turn left behind by a stopped `choir run` keeps its place until its lease
  ends, 2 minutes after the turn timeout.
- After a timeout, the server may still be working on the abandoned request.
  The bridge cannot see this, or requests from other projects and apps.

## Provider interface (choir/providers/base.py)

```python
@dataclass
class ProviderStatus:
    name: str; available: bool; binary: str | None; version: str | None
    features: dict[str, bool]     # e.g. {"noninteractive": True, "json_usage": True}
    notes: list[str]              # provider limitations

@dataclass
class TurnRequest:
    agent: str; prompt: str; workdir: str
    model: str | None; effort: str | None    # passed through only if set
    env: dict[str, str]; timeout_s: int
    options: dict[str, str] = field(default_factory=dict)  # per-agent provider keys (gateways)

@dataclass
class Failure:
    kind: str; detail: str; reset_at: str | None

@dataclass
class TurnResult:
    ok: bool; text: str; usage: dict | None; model: str | None
    failure: Failure | None

class Provider(Protocol):
    name: str
    def detect(self) -> ProviderStatus: ...
    def run_turn(self, req: TurnRequest) -> TurnResult: ...

def get_provider(name: str) -> Provider   # in choir/providers/__init__.py
```

`offline` needs no credentials; it reads the prompt and replies
deterministically (for the demo it calls `choir reply` itself through the env
the bridge provides).

## Gateways (remote, metered) — choir/providers/gateway.py

Three providers share one OpenAI-compatible chat-completions transport
(`urllib`, POST `{base_url}/chat/completions`): `openrouter` (default base
`https://openrouter.ai/api/v1`), `vercel` (default base
`https://ai-gateway.vercel.sh/v1`) and `gateway` (any OpenAI-compatible
endpoint; `base_url` required). A gateway agent is configured in `crew.toml`:

```toml
[agents.scout]
provider = "openrouter"            # or vercel | gateway
model = "vendor/model-id"          # required, passed through verbatim
api_key_env = "OPENROUTER_API_KEY" # NAME of an env var; never the key itself
# base_url = "https://..."         # required for gateway; optional override otherwise
```

Rules:
- G1 Only an explicit request to a gateway agent triggers a call. Provider failures do not switch providers.
- G2 Metered, remote lane is labelled: `detect()` sets
  `features["metered"]=True, features["remote"]=True`; subscription CLIs set
  both False. `choir status`, `providers`, `board` and `capabilities` show
  "remote, metered (billed by the gateway)" vs "local subscription".
- G3 Missing model, missing `api_key_env`, or the env var unset → `auth` /
  `unsupported` failure before any network call. A literal key in
  `crew.toml` (`api_key = ...`) is refused with a clear message.
- G4 The adapter sets the API key in the Authorization header. Failure details are
  redacted (the key value and any `Bearer …`/`sk-…` shaped token).
- G5 HTTP 429 → `quota` with `reset_at` from `Retry-After` / reset headers if
  present; 401/403 → `auth`; 404/400 model errors → `unsupported`; timeouts →
  `timeout`; other → `crash`. Usage from the response `usage` object as
  reported; `model` as reported by the response.
- G6 Text-only: a gateway turn returns text; the bridge auto-posts it as the
  reply (rule on auto replies). It has no tools, no workdir access.
  Its prompt contains its messages and no commands, because it cannot run them.
- Tests use a local `http.server` stub on 127.0.0.1 only. No real calls.

### The user's own model server

`local` uses the same transport with these differences.

- `base_url` is required. `api_key_env` is optional. Without it, no
  Authorization header is sent. A turn needs a model from crew.toml or from the
  brief (`choir send --model`). Without one in crew.toml, `providers`,
  `capabilities`, the board and the lead's planning line say so.
- Plain `http` is accepted for loopback, private, link-local and shared
  (`100.64.0.0/10`) addresses and for names ending in `.local`. The check uses
  the configured text and does not resolve names. Proxy settings are ignored.
- `metered` and `remote` are `null` (unknown). The label is "self-hosted (configured)". It
  describes the configuration, not who runs the server or what it costs. A
  `base_url` outside this computer and private networks gets a note to check
  whether that server bills per use.
- `choir providers` checks each configured endpoint agent with its own settings
  and lists the result and its notes under "Your crew". For configured endpoints
  the provider summary is available if at least one agent is ready. These checks
  do not contact the server. The JSON output adds
  `available` and `notes` to those agents. Key values are never shown.
- If the server reports an empty answer or `finish_reason` of `length`, the reply
  starts with a bracketed note that says so. The turn is still `ok`, and the
  sender decides what to do with it.

## Capabilities (capabilities.py)

Opt-in: `choir capabilities fetch` downloads Prime Radiant's JSON to
`cache/capabilities.json` with fetch time and source version. `choir
capabilities [--json]` shows the cached evidence joined with the local crew,
detected providers, and recent observed usage/failures — without changing provider settings. The output includes attribution and instructions for fetching missing data.

## CLI (cli.py)

```
choir init [--demo]          create .choir/ with crew.toml (demo = offline crew)
choir send TO BODY [--thread T] [--parent ID] [--key K] [--from NAME]
choir reply ID BODY
choir inbox [AGENT]          previews only
choir read ID                full message (counts as pickup only rule 5)
choir thread ID              full message thread
choir status                 agents, turns, unread, held, failures, capacity notes
choir run [--once]           the bridge
choir resume AGENT
choir providers              detect() for each provider
choir capabilities [fetch|--json]
choir demo                   offline end-to-end in a temp home; prints each step
choir board [--html PATH]    activity + capacity view (static HTML from style)
choir board --serve [PORT]   the same page on 127.0.0.1, rendered per request; --allow-host NAME for a proxy
choir uninstall              prints exactly what to remove; removes .choir/ with --yes
```

`--from` defaults to `$CHOIR_AGENT`, else `you`.

## Integrating an existing worker

On POSIX, `choir.listener.Mailroom` runs one command per wake. It passes a
JSON message on stdin and expects a JSON array of handoffs on stdout. Each
handoff needs `to` and `body` and can include `model` and `effort`. Use an empty
array to finish without sending mail. The listener acknowledges the input
and posts the whole array in one transaction. Use stable message IDs to
deduplicate external side effects if a process dies before commit.

Choose one driver per mailbox. The command listener uses an inherited file
lock and explicit handoffs. The CLI bridge uses leases and automatic replies.
Both use the same messages, deliveries and per-message settings. A desktop
relay can call `choir.sessions.matches_binding` to check saved endpoints
against a current roster. The host owns identity checks and actual transport.

## Planning information

`choir status` lists delegated requests still awaiting a final reply and counts
the last 100 completed, failed or expired executions by reported model. A clean
exit says nothing about work quality. Missing model reports stay unknown.
The board shows the requested settings while an assignment runs and the
configured defaults when idle. These observations never dispatch work.

A command handoff to the requester answers the nearest matching brief in
its parent chain. Further messages to that requester are notes. The command
driver preserves all handoffs. An active CLI turn must have a valid lease to
send or reply. Separate turns can still share a work directory and an agent
can read earlier messages in its thread.
